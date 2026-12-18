"""Generic LocalAI YAML -> GGUF path resolver for Native Streaming STT (:8089)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

from app.core.config import settings


class ModelResolutionError(ValueError):
    """Raised when a streaming STT model name cannot be safely resolved to a GGUF file."""


def _parse_yaml_mapping(yaml_text: str) -> Dict[str, Any]:
    """Parse LocalAI model YAML safely using PyYAML if available, else minimal key parser."""
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(yaml_text)
        return data if isinstance(data, dict) else {}
    except ImportError:
        pass
    
    result: Dict[str, Any] = {}
    in_params = False
    params: Dict[str, Any] = {}
    for raw in yaml_text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0:
            in_params = False
            if ":" in line:
                k, v = line.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "parameters" and not v:
                    in_params = True
                else:
                    result[k] = v
        elif in_params and ":" in line:
            k, v = line.split(":", 1)
            params[k.strip()] = v.strip().strip('"').strip("'")
    if params:
        result["parameters"] = params
    return result


def _find_gguf_file(model_ref: str, base_dir: Path, yaml_dir: Path) -> Path:
    """Resolve a GGUF/weight file reference across CWD, models/, YAML dir, and subdirs."""
    target = Path(model_ref)
    candidates: list[Path] = []
    if target.is_absolute():
        candidates.append(target)
    else:
        candidates.extend([
            base_dir / target,
            yaml_dir / target,
            base_dir / target.name,
            base_dir / "parakeet-cpp" / target.name,
        ])

    for cand in candidates:
        resolved = cand.resolve()
        if resolved.is_relative_to(base_dir) and resolved.is_file():
            return resolved

    # Catch-all recursive search inside base_dir by filename (e.g. weights/stt/parakeet/)
    for hit in sorted(base_dir.rglob(target.name)):
        resolved = hit.resolve()
        if resolved.is_relative_to(base_dir) and resolved.is_file():
            return resolved

    # Return primary candidate for clear error reporting / traversal check
    return (base_dir / target).resolve()


def _infer_gguf_from_model_id(model_id: str, base_dir: Path) -> Optional[Path]:
    """Fallback: infer GGUF path from model ID when YAML has no explicit model field.

    Searches for .gguf files in base_dir and its subdirectories whose name
    matches a slug derived from the model ID. Handles the common layout where
    the model ID is 'parakeet-cpp-realtime_eou_120m-v1' and the file lives at
    'models/parakeet-cpp/realtime_eou_120m-v1-f16.gguf'.
    """
    slug = model_id.lower().replace(":", "-").replace("/", "-")

    # Normalised search: replace path separators with dashes so
    # "models/parakeet-cpp/realtime..." matches slug "parakeet-cpp-realtime..."
    for hit in sorted(base_dir.rglob("*.gguf")):
        if not hit.is_file():
            continue
        resolved = hit.resolve()
        if not resolved.is_relative_to(base_dir):
            continue
        # Check filename directly
        if slug in hit.name.lower():
            return resolved
        # Check normalised full path (slash -> dash)
        normalised = str(hit).lower().replace(os.sep, "-")
        if slug in normalised:
            return resolved
    return None


def resolve_streaming_model_gguf(
    model_name: str,
    *,
    models_dir: Optional[str | Path] = None,
) -> str:
    """Resolve a LocalAI streaming STT model name to a validated GGUF file path.

    Reads `${LOCALAI_MODELS_PATH:-models}/<model_name>.yaml`, extracts `parameters.model`
    (falling back to top-level `model`), verifies the resolved path stays inside
    `models_dir` (no `..` traversal), and verifies the target GGUF file exists.

    If the YAML has no explicit model path, falls back to slug-based GGUF discovery
    inside base_dir.
    """
    name = (model_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ModelResolutionError(f"Invalid streaming model name: {model_name!r}")
    if "diariz" in name.lower():
        raise ModelResolutionError(f"Model '{name}' is a diarization model, not an ASR model")

    raw_dir = models_dir or getattr(settings, "LOCALAI_MODELS_PATH", None) or os.environ.get("LOCALAI_MODELS_PATH") or "models"
    base_dir = Path(str(raw_dir)).resolve()

    yaml_path = (base_dir / f"{name}.yaml").resolve()
    if not yaml_path.is_file():
        for alt_yaml in (
            (base_dir / f"{name}.yml").resolve(),
            (base_dir / "configs" / f"{name}.yaml").resolve(),
            (base_dir / "configs" / f"{name}.yml").resolve(),
        ):
            if alt_yaml.is_file():
                yaml_path = alt_yaml
                break

    if not yaml_path.is_relative_to(base_dir):
        raise ModelResolutionError(
            f"Model '{name}' YAML path escapes models dir: {yaml_path}"
        )
    if not yaml_path.is_file():
        raise ModelResolutionError(
            f"Model '{name}' YAML not found (checked: {yaml_path})"
        )

    parsed = _parse_yaml_mapping(yaml_path.read_text(encoding="utf-8", errors="replace"))
    backend = str(parsed.get("backend", "") or "").strip().lower()
    if backend and "parakeet" not in backend:
        raise ModelResolutionError(
            f"Model '{name}' backend '{backend}' in {yaml_path} is not a native parakeet streaming backend"
        )

    params = parsed.get("parameters")
    raw_model_val = ""
    if isinstance(params, dict) and params.get("model"):
        raw_model_val = str(params["model"]).strip()
    elif parsed.get("model"):
        raw_model_val = str(parsed["model"]).strip()

    # --- FIX: fallback to slug-based GGUF discovery when YAML has no model path ---
    if not raw_model_val:
        inferred = _infer_gguf_from_model_id(name, base_dir)
        if inferred is not None:
            return str(inferred)
        raise ModelResolutionError(
            f"Model '{name}' YAML ({yaml_path}) does not specify parameters.model or model, "
            f"and no matching .gguf file found in '{base_dir}'"
        )

    resolved_gguf = _find_gguf_file(raw_model_val, base_dir, yaml_path.parent)

    if not resolved_gguf.is_relative_to(base_dir):
        raise ModelResolutionError(
            f"Model '{name}' resolved path '{resolved_gguf}' escapes models dir '{base_dir}' (from {yaml_path})"
        )

    if not resolved_gguf.is_file():
        raise ModelResolutionError(
            f"Model '{name}' GGUF missing: checked yaml={yaml_path}, resolved_path={resolved_gguf}"
        )

    return str(resolved_gguf)