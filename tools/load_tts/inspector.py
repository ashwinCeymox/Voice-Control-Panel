"""HuggingFace repository inspection and ONNX TTS model download helpers."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

OMNIVOICE_FORK_COMMIT = "94c3710a13247cc9dd46df55dbfab6d4fc5237da"
OMNIVOICE_ENGINE_SOURCES: Dict[str, str] = {
    "pypi": "omnivoice",
    "fork": f"omnivoice @ git+https://github.com/groxaxo/omnivoice-streaming@{OMNIVOICE_FORK_COMMIT}",
}


def resolve_omnivoice_engine(engine_source: Optional[str] = None) -> Tuple[str, str]:
    """Return (source_key, pip_spec) for OMNIVOICE_ENGINE ('pypi' or 'fork')."""
    raw = (engine_source or os.environ.get("OMNIVOICE_ENGINE", "pypi") or "pypi").strip().lower()
    if raw not in OMNIVOICE_ENGINE_SOURCES:
        raise ValueError(
            f"Unsupported OMNIVOICE_ENGINE={raw!r}; expected one of: {', '.join(OMNIVOICE_ENGINE_SOURCES)}"
        )
    return raw, OMNIVOICE_ENGINE_SOURCES[raw]


MAYA2_PYTHON_DEFAULT = os.environ.get("MAYA2_PYTHON") or (
    f"{os.environ['POD_CACHE_DIR']}/maya2/.venv/bin/python"
    if os.environ.get("POD_CACHE_DIR")
    else "/agent/maya2/.venv/bin/python"
)
MAYA2_LANGUAGES = ["ml", "hi", "en", "ta", "te", "kn", "bn", "gu", "mr", "or", "pa", "as"]
PARLER_PYTHON_DEFAULT = os.environ.get("PARLER_PYTHON") or "/agent/parler/.venv/bin/python"

PYTORCH_MODELS: Dict[str, Dict[str, Any]] = {
    "omnivoice": {
        "hf_repo": "k2-fsa/OmniVoice",
        "pip_package": "omnivoice",
        "pip_sources": OMNIVOICE_ENGINE_SOURCES,
        "default_engine": "pypi",
        "backend": "omnivoice",
        "sample_rate": 24000,
    },
    "maya2": {
        "hf_repo": "maya-research/maya2-native",
        "pip_package": "",
        "backend": "maya2",
        "server_module": "tools.load_tts.backends.maya2_server",
        "python_executable": MAYA2_PYTHON_DEFAULT,
        "setup_script": "scripts/setup_maya2_spike.sh",
        "sample_rate": 24000,
        "languages": MAYA2_LANGUAGES,
    },
    "parler": {
        "hf_repo": "ai4bharat/indic-parler-tts",
        "pip_package": "",
        "backend": "parler",
        "server_module": "tools.load_tts.backends.parler_server",
        "python_executable": PARLER_PYTHON_DEFAULT,
        "setup_script": "scripts/setup_parler_test.sh",
        "sample_rate": 24000,
        "languages": ["ml", "en", "hi"],
    },
}

_PYTORCH_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth")

SIGNATURES: Dict[str, List[str]] = {
    "omnivoice": ["omnivoice_backbone", "omnivoice_decoder"],
    "kokoro": ["kokoro", "tokens.txt"],
    "piper": ["MODEL_CARD"],  # + any .onnx file
    "vits": ["vits", "tokens.txt"],
    "matcha": ["matcha", "vocoder"],
    "cosyvoice": ["cosyvoice"],
}

_ALLOWED_FILENAMES = {
    "tokens.txt",
    "lexicon.txt",
    "config.json",
    "model_card",
    "voices.bin",
}
_ALLOWED_SUFFIXES = (".onnx", ".onnx_data")


def parse_repo_id(hf_url: str) -> str:
    """Extract 'owner/repo' from a HuggingFace URL or shorthand repo ID."""
    raw = hf_url.strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"Invalid HuggingFace URL: {hf_url}")
        return f"{parts[0]}/{parts[1]}"
    parts = [p for p in raw.strip("/").split("/") if p]
    if len(parts) != 2:
        raise ValueError(f"Invalid HuggingFace repo ID: {hf_url}")
    return f"{parts[0]}/{parts[1]}"


def resolve_pytorch_model(model_or_repo: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Match a short name (e.g. 'omnivoice') or HF repo/URL to a known PyTorch model config."""
    raw = (model_or_repo or "").strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower in PYTORCH_MODELS:
        return lower, PYTORCH_MODELS[lower]
    for name, cfg in PYTORCH_MODELS.items():
        repo_short = cfg["hf_repo"].split("/", 1)[-1].lower()
        if lower == repo_short:
            return name, cfg
    try:
        repo_id = parse_repo_id(raw)
        for name, cfg in PYTORCH_MODELS.items():
            if cfg["hf_repo"].lower() == repo_id.lower():
                return name, cfg
    except ValueError:
        pass
    return None


def detect_backend(repo_files: Optional[List[str]] = None, model_name_or_repo: str = "") -> str:
    """Detect whether a model uses 'onnx' or 'pytorch' backend."""
    if resolve_pytorch_model(model_name_or_repo) is not None:
        return "pytorch"
    if repo_files:
        lower_files = [f.lower() for f in repo_files]
        if any(f.endswith(".onnx") for f in lower_files):
            return "onnx"
        if any(f.endswith(_PYTORCH_WEIGHT_SUFFIXES) for f in lower_files):
            return "pytorch"
    return "onnx"


def detect_type(repo_files: List[str]) -> Optional[str]:
    """Match repository filenames against SIGNATURES. Return best match or None."""
    lower_files = [f.lower() for f in repo_files]
    has_onnx = any(f.endswith(".onnx") for f in lower_files)
    if not has_onnx:
        return None

    for family, patterns in SIGNATURES.items():
        if family == "piper":
            if any(Path(f).name == "model_card" for f in lower_files) and has_onnx:
                return "piper"
            continue
        if all(any(pat.lower() in f for f in lower_files) for pat in patterns):
            return family
    return None


def _extract_languages(info: Any, api: Any, repo_id: str, files: List[str]) -> List[str]:
    from huggingface_hub import hf_hub_download
    card_data = getattr(info, "card_data", None)
    if card_data is not None:
        lang = getattr(card_data, "language", None)
        if isinstance(lang, list) and lang:
            return [str(x) for x in lang]
        if isinstance(lang, str) and lang.strip():
            return [lang.strip()]

    readme_name = next((f for f in files if f.lower() == "readme.md"), None)
    if readme_name:
        try:
            local_readme = hf_hub_download(repo_id=repo_id, filename=readme_name)
            text = Path(local_readme).read_text(encoding="utf-8", errors="ignore")
            fm_match = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
            if fm_match:
                fm = fm_match.group(1)
                lang_match = re.search(r"^language:\s*(.+)$", fm, re.MULTILINE)
                if lang_match:
                    val = lang_match.group(1).strip().strip("[]")
                    langs = [v.strip().strip("'\"") for v in val.split(",") if v.strip()]
                    if langs:
                        return langs
                block_match = re.search(r"^language:\s*\n((?:\s*-\s*.+\n?)+)", fm, re.MULTILINE)
                if block_match:
                    langs = [
                        line.strip().lstrip("-").strip().strip("'\"")
                        for line in block_match.group(1).splitlines()
                        if line.strip().startswith("-")
                    ]
                    if langs:
                        return langs
        except Exception:
            pass
    return []


def inspect_repo(hf_url: str) -> Dict[str, Any]:
    """Inspect a HuggingFace repo for ONNX TTS compatibility, size, type, and metadata."""
    from huggingface_hub import HfApi

    repo_id = parse_repo_id(hf_url)
    api = HfApi()
    files = list(api.list_repo_files(repo_id))
    info = api.repo_info(repo_id, files_metadata=True)

    onnx_files = [f for f in files if f.lower().endswith(".onnx")]
    is_pytorch = any(f.lower().endswith(_PYTORCH_WEIGHT_SUFFIXES) for f in files)
    backend = detect_backend(files, repo_id)
    total_bytes = sum(getattr(s, "size", None) or 0 for s in (getattr(info, "siblings", None) or []))
    total_size_mb = round(total_bytes / (1024 * 1024), 1)

    card_data = getattr(info, "card_data", None)
    license_val = (
        getattr(card_data, "license", None) if card_data is not None else None
    ) or getattr(info, "license", None) or "unknown"
    if isinstance(license_val, list):
        license_val = ", ".join(str(x) for x in license_val)

    return {
        "repo_id": repo_id,
        "model_type": detect_type(files),
        "backend": backend,
        "files": files,
        "onnx_files": onnx_files,
        "total_size_mb": total_size_mb,
        "languages": _extract_languages(info, api, repo_id, files),
        "license": str(license_val),
        "is_onnx": len(onnx_files) > 0,
        "is_pytorch": is_pytorch,
    }


def _should_download(filename: str, onnx_only: bool) -> bool:
    if not onnx_only:
        return True
    lower = filename.lower()
    base = Path(lower).name
    if lower.endswith(_ALLOWED_SUFFIXES):
        return True
    if base in _ALLOWED_FILENAMES:
        return True
    if lower.startswith("espeak-ng-data/") or "/espeak-ng-data/" in lower:
        return True
    return False


def download_model(repo_id: str, target_dir: Path, onnx_only: bool = True) -> Path:
    """Download ONNX TTS model files from HuggingFace into target_dir."""
    from huggingface_hub import snapshot_download

    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if onnx_only:
        allow_patterns = [
            "*.onnx",
            "*.onnx_data",
            "tokens.txt",
            "lexicon.txt",
            "config.json",
            "MODEL_CARD",
            "voices.bin",
            "espeak-ng-data/**",
            "**/tokens.txt",
            "**/lexicon.txt",
            "**/config.json",
            "**/MODEL_CARD",
            "**/voices.bin",
            "**/espeak-ng-data/**",
        ]
        snapshot_download(
            repo_id=repo_id,
            local_dir=str(target_dir),
            allow_patterns=allow_patterns,
        )
    else:
        snapshot_download(repo_id=repo_id, local_dir=str(target_dir))
    return target_dir
