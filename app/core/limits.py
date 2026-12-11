"""
Backend concurrency semaphores, per-key concurrency caps, and request queue management.
Global limiters auto-configure from hardware (uncapped on GPU, conservative on Mac MPS)
and queue gracefully under load up to queue_timeout before returning 503 Retry-After.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import logging
import os
import time
from typing import Any, Dict, Optional
from fastapi import status
from app.core.capacity import resolve_runtime_capacity
from app.core.errors import AppError

logger = logging.getLogger("voice_agent.limits")


@dataclass
class LimiterLease:
    """Telemetry captured when acquiring a BackendLimiter slot."""

    queue_wait_ms: float
    active_concurrency: int


class ConcurrencyLimitExceededError(AppError):
    def __init__(self, message: str = "Per-key concurrency limit exceeded"):
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMIT_EXCEEDED",
            message=message,
        )


class BackendOverloadedError(AppError):
    def __init__(
        self,
        message: str = "Backend capacity reached. Please retry later.",
        retry_after: int = 5,
    ):
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="SERVICE_UNAVAILABLE",
            message=message,
        )
        self.headers = {"Retry-After": str(retry_after)}


class BackendLimiter:
    def __init__(
        self,
        backend_cap: Optional[int] = None,
        per_key_cap: Optional[int] = None,
        queue_timeout: float = 30.0,
        name: str = "generic",
    ):
        self.name = name
        self.backend_cap = backend_cap if (backend_cap is not None and backend_cap > 0) else None
        self.per_key_cap = per_key_cap if (per_key_cap is not None and per_key_cap > 0) else None
        self.queue_timeout = queue_timeout
        self._semaphore = (
            asyncio.Semaphore(self.backend_cap)
            if self.backend_cap is not None
            else None
        )
        self._key_counts: Dict[str, int] = {}
        self._active_total: int = 0
        self._waiters: int = 0
        self._lock = asyncio.Lock()

    def stats(self) -> Dict[str, Any]:
        return {
            "active_requests": self._active_total,
            "queued": self._waiters,
            "cap": self.backend_cap,
        }

    @asynccontextmanager
    async def acquire(
        self,
        key_id: str,
        backend: str = "generic",
        max_concurrent: int = None,
        request_id: Optional[str] = None,
    ):
        limiter_name = self.name if self.name != "generic" else f"{backend}_limiter"

        # 1. Check per-key limit only when per_key_cap is explicitly configured
        if self.per_key_cap is not None:
            cap = max_concurrent if max_concurrent is not None else self.per_key_cap
            async with self._lock:
                current = self._key_counts.get(key_id, 0)
                if current >= cap:
                    logger.warning(
                        json.dumps(
                            {
                                "event": "limiter_rejected",
                                "limiter": limiter_name,
                                "request_id": request_id,
                                "reason": "per_key_cap_exceeded",
                                "active": self._active_total,
                                "cap": self.backend_cap,
                                "per_key_cap": cap,
                            }
                        )
                    )
                    raise ConcurrencyLimitExceededError(
                        f"Concurrency limit of {cap} reached for key '{key_id}' on backend '{backend}'"
                    )
                self._key_counts[key_id] = current + 1

        # 2. Uncapped fast-path (no software semaphore limit)
        if self._semaphore is None:
            async with self._lock:
                self._active_total += 1
                active_now = self._active_total
            try:
                yield LimiterLease(queue_wait_ms=0.0, active_concurrency=active_now)
            finally:
                async with self._lock:
                    self._active_total = max(0, self._active_total - 1)
                    if self.per_key_cap is not None:
                        self._key_counts[key_id] = max(0, self._key_counts.get(key_id, 1) - 1)
            return

        # 3. Capped path: queue gracefully up to queue_timeout
        async with self._lock:
            self._waiters += 1
            waiters_now = self._waiters
            active_now = self._active_total

        if waiters_now > 1 or active_now >= (self.backend_cap or 0):
            logger.info(
                json.dumps(
                    {
                        "event": "limiter_wait_start",
                        "limiter": limiter_name,
                        "request_id": request_id,
                        "queue_depth": waiters_now,
                        "active": active_now,
                        "cap": self.backend_cap,
                    }
                )
            )

        acquired_sem = False
        wait_start = time.monotonic()
        try:
            try:
                await asyncio.wait_for(
                    self._semaphore.acquire(), timeout=self.queue_timeout
                )
                acquired_sem = True
            except asyncio.TimeoutError:
                logger.warning(
                    json.dumps(
                        {
                            "event": "limiter_rejected",
                            "limiter": limiter_name,
                            "request_id": request_id,
                            "reason": "backend_overloaded",
                            "active": self._active_total,
                            "cap": self.backend_cap,
                        }
                    )
                )
                raise BackendOverloadedError(
                    f"Backend '{backend}' capacity reached. Queue wait timed out after {self.queue_timeout}s.",
                    retry_after=5,
                )
            finally:
                async with self._lock:
                    self._waiters = max(0, self._waiters - 1)

            queue_wait_ms = round((time.monotonic() - wait_start) * 1000.0, 2)
            async with self._lock:
                self._active_total += 1
                active_now = self._active_total

            logger.info(
                json.dumps(
                    {
                        "event": "limiter_acquired",
                        "limiter": limiter_name,
                        "request_id": request_id,
                        "wait_ms": queue_wait_ms,
                        "active": active_now,
                    }
                )
            )

            yield LimiterLease(
                queue_wait_ms=queue_wait_ms,
                active_concurrency=active_now,
            )
        finally:
            if acquired_sem:
                async with self._lock:
                    self._active_total = max(0, self._active_total - 1)
                self._semaphore.release()
            if self.per_key_cap is not None:
                async with self._lock:
                    self._key_counts[key_id] = max(0, self._key_counts.get(key_id, 1) - 1)


def _resolve_limiter_cap(env_name: str, default_cap: Optional[int]) -> Optional[int]:
    raw = os.getenv(env_name, "").strip()
    if raw:
        try:
            val = int(raw)
            return val if val > 0 else None
        except ValueError:
            pass
    return default_cap


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


_initial_cap = resolve_runtime_capacity()["backend_cap"]

# Global backend limiters (auto-configured: uncapped on NVIDIA GPU, conservative on Mac MPS)
stt_limiter = BackendLimiter(
    backend_cap=_resolve_limiter_cap("STT_BACKEND_CAP", _initial_cap),
    per_key_cap=None,
    queue_timeout=_env_float("STT_QUEUE_TIMEOUT", 30.0),
    name="stt_limiter",
)
llm_limiter = BackendLimiter(
    backend_cap=_resolve_limiter_cap("LLM_BACKEND_CAP", _initial_cap),
    per_key_cap=None,
    queue_timeout=_env_float("LLM_QUEUE_TIMEOUT", 30.0),
    name="llm_limiter",
)
tts_limiter = BackendLimiter(
    backend_cap=_resolve_limiter_cap("TTS_BACKEND_CAP", _initial_cap),
    per_key_cap=None,
    queue_timeout=_env_float("TTS_QUEUE_TIMEOUT", 30.0),
    name="tts_limiter",
)
stream_limiter = BackendLimiter(
    backend_cap=_resolve_limiter_cap("STREAM_BACKEND_CAP", _initial_cap),
    per_key_cap=None,
    queue_timeout=_env_float("STREAM_QUEUE_TIMEOUT", 30.0),
    name="stream_limiter",
)
voice_limiter = BackendLimiter(
    backend_cap=_resolve_limiter_cap("VOICE_BACKEND_CAP", _initial_cap),
    per_key_cap=None,
    queue_timeout=_env_float("VOICE_QUEUE_TIMEOUT", 30.0),
    name="voice_limiter",
)
