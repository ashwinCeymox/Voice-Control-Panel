"""Model Lifecycle Validation Pipeline (Pre-Download Gate & Post-Install Validation)."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import yaml

from app.core.config import settings

logger = logging.getLogger("voice_agent.services.model_validator")

BACKEND_REQUIREMENTS: Dict[str, Dict[str, Any]] = {
    "parakeet-cpp": {
        "runtime_port": 8089,
        "runtime_name": "native_bridge",
        "required_libs": ["libparakeet.so"],
        "required_files": [".gguf"],
        "supported_tasks": ["stt"],
        "streaming_capable": True,
        "supported_decoders": ["tdt", "transducer"],
        "unsupported_decoders": ["ctc"],
        "description": "Parakeet C++ native streaming bridge (port 8089)",
    },
    "sherpa-onnx": {
        "runtime_port": 8088,
        "runtime_name": "sherpa-onnx",
        "required_libs": [],
        "required_files": [".onnx"],
        "supported_tasks": ["stt"],
        "streaming_capable": True,
        "description": "Sherpa-ONNX streaming STT service (port 8088)",
    },
    "nemo-speech-cpp": {
        "runtime_port": 8080,
        "runtime_name": "localai_batch",
        "required_libs": [],
        "required_files": [".nemo"],
        "supported_tasks": ["stt"],
        "streaming_capable": False,
        "description": "NeMo Speech C++ batch STT via LocalAI (port 8080)",
    },
    "whisper-cpp": {
        "runtime_port": 8080,
        "runtime_name": "localai_batch",
        "required_libs": [],
        "required_files": [".bin", ".gguf"],
        "supported_tasks": ["stt"],
        "streaming_capable": False,
        "description": "Whisper.cpp batch STT via LocalAI (port 8080)",
    },
    "llama-cpp": {
        "runtime_port": 8080,
        "runtime_name": "localai_batch",
        "required_libs": [],
        "required_files": [".gguf"],
        "supported_tasks": ["llm", "embedding", "rerank"],
        "streaming_capable": False,
        "description": "llama.cpp LLM/Embedding via LocalAI (port 8080)",
    },
    "kokoro-tts": {
        "runtime_port": 8080,
        "runtime_name": "localai_batch",
        "required_libs": [],
        "required_files": [".onnx", ".bin", ".pth"],
        "supported_tasks": ["tts"],
        "streaming_capable": False,
        "description": "Kokoro/Piper TTS via LocalAI (port 8080)",
    },
}

_BACKEND_ALIASES: Dict[str, str] = {
    "whisper": "whisper-cpp",
    "whisper.cpp": "whisper-cpp",
    "faster-whisper": "whisper-cpp",
    "llama": "llama-cpp",
    "llama.cpp": "llama-cpp",
    "vllm": "llama-cpp",
    "parakeet": "parakeet-cpp",
    "parakeet_native": "parakeet-cpp",
    "nemo": "nemo-speech-cpp",
    "nemo-speech": "nemo-speech-cpp",
    "sherpa": "sherpa-onnx",
    "streaming-stt": "sherpa-onnx",
    "kokoro": "kokoro-tts",
    "piper": "kokoro-tts",
}


@dataclass
class ValidationResult:
    """Structured result for pre-download or post-install model validation."""

    valid: bool
    phase: str
    model_id: str
    backend: str
    task: str
    checks: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    recommended_runtime: Optional[str] = None
    decoder_type: Optional[str] = None
    streaming_eligible: Optional[bool] = None
    backend_available: bool = True
    install_warning: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "phase": self.phase,
            "model_id": self.model_id,
            "backend": self.backend,
            "task": self.task,
            "checks": self.checks,
            "warnings": self.warnings,
            "errors": self.errors,
            "recommended_runtime": self.recommended_runtime,
            "decoder_type": self.decoder_type,
            "streaming_eligible": self.streaming_eligible,
            "backend_available": self.backend_available,
            "install_warning": self.install_warning,
        }


class ModelValidator:
    """Validates model dependencies, runtime availability, and routing metadata."""

    def _normalize_backend(self, raw_backend: Optional[str]) -> str:
        if not raw_backend:
            return "unknown"
        b = str(raw_backend).strip().lower().replace("_", "-")
        if b in BACKEND_REQUIREMENTS:
            return b
        if b in _BACKEND_ALIASES:
            return _BACKEND_ALIASES[b]
        for alias, canonical in _BACKEND_ALIASES.items():
            if alias in b:
                return canonical
        return b

    def _extract_backend(
        self,
        model_id: str,
        yaml_data: Optional[Dict[str, Any]] = None,
        gallery_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        yaml_data = yaml_data or {}
        gallery_meta = gallery_meta or {}

        for candidate in (
            yaml_data.get("backend"),
            gallery_meta.get("backend"),
            gallery_meta.get("engine"),
            gallery_meta.get("runtime"),
        ):
            norm = self._normalize_backend(candidate)
            if norm != "unknown":
                return norm

        low = (model_id or "").lower()
        # --- FIX #2 & #3: deduplicated checks, added plain "parakeet" fallback ---
        if any(k in low for k in ("embed", "bge", "rerank")):
            return "llama-cpp"
        if "parakeet" in low or "nemotron" in low:
            return "parakeet-cpp"
        if "nemo" in low:
            return "nemo-speech-cpp"
        if "sherpa" in low or "zipformer" in low:
            return "sherpa-onnx"
        if "whisper" in low:
            return "whisper-cpp"
        if "kokoro" in low or "piper" in low:
            return "kokoro-tts"
        if any(k in low for k in ("llama", "qwen", "mistral", "gemma", "instruct", "chat")):
            return "llama-cpp"
        return "unknown"

    def _extract_task(
        self,
        model_id: str,
        yaml_data: Optional[Dict[str, Any]] = None,
        gallery_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        yaml_data = yaml_data or {}
        gallery_meta = gallery_meta or {}

        for src in (gallery_meta, yaml_data):
            for key in ("task", "type", "category"):
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    v = val.strip().lower()
                    if v in ("stt", "llm", "tts", "embedding", "rerank", "diarization", "vision"):
                        return v
                    if "transcri" in v or "speech-to-text" in v or "asr" in v:
                        return "stt"
                    if "embed" in v:
                        return "embedding"
                    if "chat" in v or "completion" in v or "text-generation" in v:
                        return "llm"
                    if "tts" in v or "text-to-speech" in v:
                        return "tts"

        tags = []
        for src in (yaml_data, gallery_meta):
            raw_tags = src.get("tags")
            if isinstance(raw_tags, list):
                tags.extend(str(t).lower() for t in raw_tags)
        if any("embed" in t for t in tags):
            return "embedding"
        if any(t in ("stt", "asr", "transcription", "speech-to-text") for t in tags):
            return "stt"
        if any(t in ("tts", "speech", "audio-generation") for t in tags):
            return "tts"

        low = (model_id or "").lower()
        if "embed" in low or "bge" in low:
            return "embedding"
        if "rerank" in low:
            return "rerank"
        if "diarization" in low or "diarize" in low:
            return "diarization"
        if any(k in low for k in ("parakeet", "nemo", "whisper", "sherpa", "zipformer", "asr")) and "embed" not in low:
            return "stt"
        if any(k in low for k in ("kokoro", "piper", "tts")):
            return "tts"
        if any(k in low for k in ("llama", "qwen", "mistral", "gemma", "instruct", "chat")):
            return "llm"
        return "unknown"

    def _detect_decoder_type(
        self,
        model_id: str,
        yaml_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Detect ASR decoder architecture (tdt, ctc, transducer) from YAML or model ID."""
        yaml_data = yaml_data or {}
        for key in ("decoder", "decoder_type", "architecture", "model_type"):
            val = yaml_data.get(key)
            if isinstance(val, str) and val.strip():
                v = val.strip().lower()
                if "ctc" in v:
                    return "ctc"
                if "tdt" in v:
                    return "tdt"
                if "transducer" in v or "rnnt" in v:
                    return "transducer"

        low = (model_id or "").lower()
        if any(tok in low for tok in ("_ctc", "-ctc", "ctc_")):
            return "ctc"
        if any(tok in low for tok in ("tdt", "eou", "nemotron", "realtime", "scene")):
            return "tdt"
        if "transducer" in low or "rnnt" in low:
            return "transducer"
        return None

    async def _check_library(self, lib_name: str) -> bool:
        """Check whether a native shared library exists on this host."""
        if lib_name == "libparakeet.so":
            try:
                from services.streaming_bridge.engines.parakeet_native import resolve_parakeet_library

                if resolve_parakeet_library():
                    return True
            except Exception:
                pass

        search_dirs = [
            "/usr/lib",
            "/usr/local/lib",
            "/usr/lib/x86_64-linux-gnu",
            "/usr/lib/aarch64-linux-gnu",
        ]
        models_dir = Path(getattr(settings, "LOCALAI_MODELS_PATH", "./models"))
        for base in (models_dir.parent / "backends", Path("/backends"), Path("/app/backends")):
            if base.exists():
                for found in base.rglob(lib_name):
                    if found.is_file():
                        return True

        for d in search_dirs:
            if (Path(d) / lib_name).exists():
                return True

        ldconfig_bin = shutil.which("ldconfig")
        if ldconfig_bin:
            try:
                proc = subprocess.run(
                    [ldconfig_bin, "-p"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0 and lib_name in proc.stdout:
                    return True
            except Exception:
                pass
        return False

    async def _check_runtime_port(self, port: int) -> bool:
        """Probe local runtime HTTP health on 127.0.0.1:{port}."""
        endpoints = ["/health", "/v1/models", "/readyz"]
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                for ep in endpoints:
                    try:
                        resp = await client.get(f"http://127.0.0.1:{port}{ep}")
                        if resp.status_code < 500:
                            return True
                    except Exception:
                        continue
        except Exception:
            return False
        return False

    def _find_model_files(
        self,
        model_id: str,
        yaml_data: Dict[str, Any],
        models_dir: Path,
        extensions: List[str],
    ) -> List[str]:
        """Locate model weight files on disk by explicit YAML path or slug-based search.

        --- FIX #1: normalize path separators so subdirectory layouts
        (e.g. models/parakeet-cpp/realtime_eou_120m-v1-f16.gguf) match
        a model_id like parakeet-cpp-realtime_eou_120m-v1.
        """
        found: List[str] = []
        if not models_dir.exists():
            return found

        params = yaml_data.get("parameters") if isinstance(yaml_data.get("parameters"), dict) else {}
        explicit_model = params.get("model") or yaml_data.get("model")
        if isinstance(explicit_model, str) and explicit_model.strip():
            cand = Path(explicit_model.strip())
            if not cand.is_absolute():
                cand = models_dir / cand
            if cand.exists():
                found.append(str(cand))

        if not found and extensions:
            slug = model_id.lower().replace(":", "-").replace("/", "-")
            for ext in extensions:
                for p in models_dir.rglob(f"*{ext}"):
                    if not p.is_file():
                        continue
                    # Check 1: slug matches the filename directly
                    if slug in p.name.lower():
                        found.append(str(p))
                        continue
                    # Check 2: normalize the full path (replace os.sep with -)
                    # so "models/parakeet-cpp/realtime..." matches slug
                    # "parakeet-cpp-realtime..."
                    normalised_path = str(p).lower().replace(os.sep, "-")
                    if slug in normalised_path:
                        found.append(str(p))

        return found

    async def validate_pre_download(
        self,
        model_id: str,
        yaml_content: Optional[str] = None,
        gallery_meta: Optional[Dict[str, Any]] = None,
    ) -> ValidationResult:
        """Phase 1: Validate runtime/library/metadata readiness before downloading."""
        yaml_data: Dict[str, Any] = {}
        if yaml_content:
            try:
                parsed = yaml.safe_load(yaml_content)
                if isinstance(parsed, dict):
                    yaml_data = parsed
            except Exception as exc:
                logger.warning("Failed to parse YAML for %s: %s", model_id, exc)

        backend = self._extract_backend(model_id, yaml_data, gallery_meta)
        task = self._extract_task(model_id, yaml_data, gallery_meta)
        reqs = BACKEND_REQUIREMENTS.get(backend)

        checks: List[Dict[str, Any]] = []
        warnings: List[str] = []
        errors: List[str] = []

        if reqs is None:
            warnings.append(f"Unknown backend '{backend}'; skipping strict runtime gate.")
            checks.append({
                "name": "backend_known",
                "passed": True,
                "detail": f"Unregistered backend '{backend}' allowed with warning",
            })
            return ValidationResult(
                valid=True,
                phase="pre_download",
                model_id=model_id,
                backend=backend,
                task=task,
                checks=checks,
                warnings=warnings,
                errors=errors,
                recommended_runtime="localai_batch",
            )

        # 1. Task compatibility check
        supported_tasks = reqs.get("supported_tasks", [])
        if task != "unknown" and supported_tasks and task not in supported_tasks:
            msg = f"Task '{task}' is not supported by backend '{backend}' (supported: {supported_tasks})"
            errors.append(msg)
            checks.append({"name": "task_compatibility", "passed": False, "detail": msg})
        else:
            checks.append({
                "name": "task_compatibility",
                "passed": True,
                "detail": f"Task '{task}' compatible with '{backend}'",
            })

        # 2. Required shared libraries check
        backend_available = True
        install_warning: Optional[str] = None
        for lib in reqs.get("required_libs", []):
            lib_ok = await self._check_library(lib)
            if not lib_ok:
                backend_available = False
                msg = (
                    f"Required native library '{lib}' not found on host for backend '{backend}'. "
                    f"To install {backend} models, run './start.sh install' first to set up the native backend."
                )
                install_warning = msg
                errors.append(msg)
                checks.append({"name": f"library:{lib}", "passed": False, "detail": msg})
            else:
                checks.append({"name": f"library:{lib}", "passed": True, "detail": f"Found {lib}"})

        # 3. Runtime port availability check (warning if offline pre-download)
        port = reqs.get("runtime_port")
        if port:
            port_ok = await self._check_runtime_port(int(port))
            if not port_ok:
                msg = f"Runtime '{reqs['runtime_name']}' on port {port} is not currently reachable"
                warnings.append(msg)
                checks.append({"name": f"runtime_port:{port}", "passed": False, "detail": msg})
            else:
                checks.append({
                    "name": f"runtime_port:{port}",
                    "passed": True,
                    "detail": f"Runtime '{reqs['runtime_name']}' reachable on :{port}",
                })

        return ValidationResult(
            valid=len(errors) == 0,
            phase="pre_download",
            model_id=model_id,
            backend=backend,
            task=task,
            checks=checks,
            warnings=warnings,
            errors=errors,
            recommended_runtime=reqs.get("runtime_name"),
            backend_available=backend_available,
            install_warning=install_warning,
        )

    async def check_backend_available(self, backend: str) -> tuple[bool, Optional[str]]:
        """Check if required native libraries for a backend exist on host."""
        norm = self._normalize_backend(backend)
        reqs = BACKEND_REQUIREMENTS.get(norm)
        if not reqs:
            return True, None
        for lib in reqs.get("required_libs", []):
            if not await self._check_library(lib):
                return (
                    False,
                    f"Backend '{norm}' requires native library '{lib}'. Run './start.sh install' to set up the native backend.",
                )
        return True, None

    async def validate_post_install(
        self,
        model_id: str,
        models_dir: Optional[str] = None,
    ) -> ValidationResult:
        """Phase 2: Verify installed model YAML, disk artifacts, and runtime routing."""
        base_dir = Path(models_dir or getattr(settings, "LOCALAI_MODELS_PATH", "./models"))
        yaml_path = base_dir / f"{model_id}.yaml"
        yaml_data: Dict[str, Any] = {}
        checks: List[Dict[str, Any]] = []
        warnings: List[str] = []
        errors: List[str] = []

        if yaml_path.exists():
            try:
                parsed = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    yaml_data = parsed
                checks.append({"name": "yaml_exists", "passed": True, "detail": str(yaml_path)})
            except Exception as exc:
                msg = f"Failed to parse model YAML '{yaml_path}': {exc}"
                errors.append(msg)
                checks.append({"name": "yaml_exists", "passed": False, "detail": msg})
        else:
            msg = f"Model YAML not found at '{yaml_path}'"
            warnings.append(msg)
            checks.append({"name": "yaml_exists", "passed": False, "detail": msg})

        backend = self._extract_backend(model_id, yaml_data)
        task = self._extract_task(model_id, yaml_data)
        reqs = BACKEND_REQUIREMENTS.get(backend)
        recommended_runtime = reqs.get("runtime_name") if reqs else "localai_batch"

        if reqs:
            extensions = reqs.get("required_files", [])
            files = self._find_model_files(model_id, yaml_data, base_dir, extensions)
            if extensions and not files:
                msg = f"No model files matching {extensions} found for '{model_id}' in '{base_dir}'"
                errors.append(msg)
                checks.append({"name": "model_files", "passed": False, "detail": msg})
            else:
                checks.append({
                    "name": "model_files",
                    "passed": True,
                    "detail": f"Found {len(files)} file(s)" if files else "No file extensions required",
                })

            for lib in reqs.get("required_libs", []):
                lib_ok = await self._check_library(lib)
                if not lib_ok:
                    msg = f"Required native library '{lib}' missing for '{model_id}'"
                    errors.append(msg)
                    checks.append({"name": f"library:{lib}", "passed": False, "detail": msg})
                else:
                    checks.append({"name": f"library:{lib}", "passed": True, "detail": f"Found {lib}"})

            port = reqs.get("runtime_port")
            if port:
                port_ok = await self._check_runtime_port(int(port))
                if not port_ok:
                    msg = f"Runtime '{recommended_runtime}' on port {port} is unreachable"
                    warnings.append(msg)
                    checks.append({"name": f"runtime_port:{port}", "passed": False, "detail": msg})
                else:
                    checks.append({
                        "name": f"runtime_port:{port}",
                        "passed": True,
                        "detail": f"Runtime '{recommended_runtime}' reachable on :{port}",
                    })

        decoder_type: Optional[str] = None
        streaming_eligible: Optional[bool] = bool(reqs.get("streaming_capable")) if reqs else False
        if backend == "parakeet-cpp":
            from app.services.streaming_bridge_client import is_cache_aware_streaming_model

            decoder_type = self._detect_decoder_type(model_id, yaml_data)
            supported = reqs.get("supported_decoders", []) if reqs else []
            unsupported = reqs.get("unsupported_decoders", []) if reqs else []
            is_cache_aware = is_cache_aware_streaming_model(model_id, yaml_data=yaml_data)

            checks.append({
                "name": "streaming_capable",
                "passed": True,
                "detail": "Streaming (cache-aware)" if is_cache_aware else "Batch only (not cache-aware)",
            })

            if decoder_type in unsupported:
                streaming_eligible = False
                recommended_runtime = "localai_batch"
                msg = (
                    f"Model uses {decoder_type.upper()} decoder which is not supported for "
                    "streaming by libparakeet.so. Model will work in batch mode only."
                )
                warnings.append(msg)
                checks.append({"name": "decoder_architecture", "passed": False, "detail": msg})
            elif not is_cache_aware:
                streaming_eligible = False
                recommended_runtime = "localai_batch"
                msg = (
                    "Model is parakeet-cpp but not cache-aware streaming. "
                    "Will work in batch mode only. Error if streamed: "
                    "'model is not a cache-aware streaming model'"
                )
                warnings.append(msg)
            elif decoder_type and decoder_type not in supported:
                msg = f"Unknown decoder type '{decoder_type}'. Streaming may not work."
                warnings.append(msg)
                checks.append({"name": "decoder_architecture", "passed": False, "detail": msg})
            else:
                streaming_eligible = True
                # --- FIX #4: warn when decoder type is undetected ---
                if decoder_type:
                    checks.append({
                        "name": "decoder_architecture",
                        "passed": True,
                        "detail": f"Decoder '{decoder_type}' supported for native streaming",
                    })
                else:
                    msg = (
                        "Decoder type could not be detected from model ID or YAML. "
                        "Assuming streaming-eligible based on cache-aware classification."
                    )
                    warnings.append(msg)
                    checks.append({
                        "name": "decoder_architecture",
                        "passed": True,
                        "detail": msg,
                    })

        return ValidationResult(
            valid=len(errors) == 0,
            phase="post_install",
            model_id=model_id,
            backend=backend,
            task=task,
            checks=checks,
            warnings=warnings,
            errors=errors,
            recommended_runtime=recommended_runtime,
            decoder_type=decoder_type,
            streaming_eligible=streaming_eligible,
        )

    async def validate_all_models(
        self,
        models_dir: Optional[str] = None,
    ) -> List[ValidationResult]:
        """Validate all installed YAML models in models_dir."""
        base_dir = Path(models_dir or getattr(settings, "LOCALAI_MODELS_PATH", "./models"))
        results: List[ValidationResult] = []
        if not base_dir.exists():
            return results

        for yaml_file in sorted(base_dir.glob("*.yaml")):
            model_id = yaml_file.stem
            res = await self.validate_post_install(model_id, models_dir=str(base_dir))
            results.append(res)
        return results


model_validator = ModelValidator()