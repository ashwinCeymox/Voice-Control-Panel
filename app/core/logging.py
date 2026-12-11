"""Structured logging, IST timezone formatting, and secret redaction."""

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import sys
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

# Redact patterns like sk-..., Bearer ..., xi-api-key, tickets, secrets
SENSITIVE_PATTERNS = [
    re.compile(r"(Bearer\s+)[a-zA-Z0-9_\-\.]{8,}", re.IGNORECASE),
    re.compile(
        r"((?:xi-api-key|api[_-]?key|ticket|token|secret|password)\s*[:=]\s*)[a-zA-Z0-9_\-\.]{8,}",
        re.IGNORECASE,
    ),
    re.compile(
        r'("?(?:ticket|api_key|apiKey|token|secret|password)"?\s*:\s*")[^"]+(")',
        re.IGNORECASE,
    ),
]

_FALLBACK_IST = timezone(timedelta(hours=5, minutes=30))


def get_log_tz():
    """Return configured ZoneInfo timezone (defaults to Asia/Kolkata / IST)."""
    try:
        from app.core.config import settings

        tz_name = getattr(settings, "LOG_TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata"
        return ZoneInfo(tz_name)
    except Exception:
        return _FALLBACK_IST


def format_iso_timestamp(ts: Optional[float] = None) -> str:
    """Format epoch seconds (or now) as an ISO-8601 string in LOG_TIMEZONE (IST)."""
    tz = get_log_tz()
    dt = datetime.fromtimestamp(ts, tz=tz) if ts is not None else datetime.now(tz)
    return dt.isoformat(timespec="milliseconds")


class RedactingFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=get_log_tz())
        if datefmt:
            return dt.strftime(datefmt)
        return dt.isoformat(timespec="milliseconds")

    def format(self, record: logging.LogRecord) -> str:
        original = super().format(record)
        redacted = original
        for pattern in SENSITIVE_PATTERNS:
            if pattern.groups == 2:
                redacted = pattern.sub(r"\g<1>[REDACTED]\g<2>", redacted)
            else:
                redacted = pattern.sub(r"\g<1>[REDACTED]", redacted)
        return redacted


def _get_concurrency_profile() -> str:
    try:
        from app.core.config import settings

        return getattr(settings, "CONCURRENCY_PROFILE", "safe")
    except Exception:
        return "safe"


telemetry_logger = logging.getLogger("voice_agent.telemetry")


def log_request_telemetry(**fields: Any) -> Dict[str, Any]:
    """Emit a structured JSON request telemetry record with IST timestamp."""
    payload: Dict[str, Any] = {
        "timestamp": format_iso_timestamp(fields.get("ts")),
        "request_id": fields.get("request_id"),
        "session_id": fields.get("session_id"),
        "turn_id": fields.get("turn_id"),
        "stage": fields.get("stage"),
        "engine": fields.get("engine"),
        "model": fields.get("model"),
        "quantization": fields.get("quantization"),
        "device": fields.get("device"),
        "endpoint": fields.get("endpoint"),
        "streaming": fields.get("streaming"),
        "http_status": fields.get("http_status"),
        "finish_reason": fields.get("finish_reason"),
        "queue_wait_ms": fields.get("queue_wait_ms"),
        "model_load_ms": fields.get("model_load_ms"),
        "ttfb_ms": fields.get("ttfb_ms"),
        "latency_ms": fields.get("latency_ms"),
        "rtf": fields.get("rtf"),
        "audio_input_ms": fields.get("audio_input_ms"),
        "audio_output_ms": fields.get("audio_output_ms"),
        "sample_rate_hz": fields.get("sample_rate_hz"),
        "prompt_tokens": fields.get("prompt_tokens"),
        "cached_tokens": fields.get("cached_tokens"),
        "completion_tokens": fields.get("completion_tokens"),
        "tokens_per_sec": fields.get("tokens_per_sec"),
        "prompt_eval_ms": fields.get("prompt_eval_ms"),
        "generation_ms": fields.get("generation_ms"),
        "input_characters": fields.get("input_characters"),
        "output_characters": fields.get("output_characters"),
        "voice": fields.get("voice"),
        "audio_format": fields.get("audio_format"),
        "bytes_in": fields.get("bytes_in"),
        "bytes_out": fields.get("bytes_out"),
        "active_concurrency": fields.get("active_concurrency"),
        "concurrency_profile": fields.get("concurrency_profile") or _get_concurrency_profile(),
        # TODO: Query pynvml / nvidia-smi or backend telemetry when GPU metrics are available
        "gpu_memory_used_mb": fields.get("gpu_memory_used_mb"),
        "gpu_memory_free_mb": fields.get("gpu_memory_free_mb"),
        "gpu_utilization_pct": fields.get("gpu_utilization_pct"),
        "error_code": fields.get("error_code"),
        "error_message": fields.get("error_message"),
    }
    try:
        telemetry_logger.info("REQUEST_TELEMETRY %s", json.dumps(payload, default=str))
    except Exception:
        pass
    return payload


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        RedactingFormatter(
            fmt="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        )
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    # Replace handlers
    root_logger.handlers = [handler]
