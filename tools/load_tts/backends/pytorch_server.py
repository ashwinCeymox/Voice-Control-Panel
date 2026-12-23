"""Standalone FastAPI server for PyTorch-based HuggingFace TTS models (e.g. OmniVoice).

Launched by cli.py's `start` command as a subprocess.
Usage:
    python -m tools.load_tts.backends.pytorch_server \
        --model-name omnivoice \
        --hf-repo k2-fsa/OmniVoice \
        --backend omnivoice \
        --pip-package omnivoice \
        --port 8890
"""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
import importlib
import inspect
import io
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import wave

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, Response
import numpy as np
from pydantic import BaseModel
import uvicorn

from tools.load_tts.inspector import OMNIVOICE_FORK_COMMIT, resolve_omnivoice_engine
from tools.load_tts.voice_bank import (
    VOICES_ROOT,
    get_profile_dir,
    list_bank_profiles,
    resolve_profile_dir,
    validate_profile_id,
)

logger = logging.getLogger("load_tts.pytorch_server")

app = FastAPI(title="load-tts-pytorch")

model: Any = None
MODEL_NAME = ""
HF_REPO = ""
BACKEND_TYPE = ""
ENGINE_SOURCE = "pypi"
ATTN_IMPL = "default"
SAMPLE_RATE = 24000
_model_ready = False
_max_concurrent: int = 1
_gpu_semaphore: Optional[asyncio.Semaphore] = None
_gpu_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_gpu_semaphore() -> asyncio.Semaphore:
    global _gpu_semaphore, _gpu_semaphore_loop
    loop = asyncio.get_running_loop()
    if _gpu_semaphore is None or _gpu_semaphore_loop is not loop:
        _gpu_semaphore = asyncio.Semaphore(max(1, _max_concurrent))
        _gpu_semaphore_loop = loop
    return _gpu_semaphore

def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _extract_category_items(cat: Any) -> List[str]:
    if isinstance(cat, dict):
        return [str(k) for k in cat.keys()]
    if isinstance(cat, (set, frozenset)):
        return sorted(str(x) for x in cat)
    if isinstance(cat, (list, tuple)):
        return [str(x) for x in cat]
    return []


def build_omnivoice_voices(
    categories: Optional[List[Any]] = None,
) -> tuple[List[Dict[str, str]], Dict[str, str]]:
    """Build voice entries and voice_id -> instruct map dynamically from OmniVoice _INSTRUCT_CATEGORIES."""
    base_auto = {
        "voice_id": "auto",
        "id": "auto",
        "name": "Auto Voice",
        "category": "auto",
        "language": "multilingual",
        "instruct": "",
    }
    base_clone = {
        "voice_id": "clone",
        "id": "clone",
        "name": "Voice Clone (requires ref_audio)",
        "category": "clone",
        "language": "multilingual",
        "instruct": "",
    }

    if categories is None:
        try:
            from omnivoice.utils.voice_design import _INSTRUCT_CATEGORIES

            categories = list(_INSTRUCT_CATEGORIES)
        except Exception as exc:
            logger.warning(
                "Could not import omnivoice.utils.voice_design._INSTRUCT_CATEGORIES (%s); "
                "falling back to auto and clone voices only",
                exc,
            )
            return [base_auto, base_clone], {}

    cats = [_extract_category_items(c) for c in categories]
    voices: List[Dict[str, str]] = [base_auto]
    instruct_map: Dict[str, str] = {}
    seen_ids = {"auto", "clone"}

    def _add(instruct: str, category: str) -> None:
        vid = _slugify(instruct)
        if not vid or vid in seen_ids:
            return
        seen_ids.add(vid)
        instruct_map[vid] = instruct
        voices.append(
            {
                "voice_id": vid,
                "id": vid,
                "name": instruct.title(),
                "category": category,
                "language": "multilingual",
                "instruct": instruct,
            }
        )

    gender_items = cats[0] if len(cats) > 0 else []
    age_items = cats[1] if len(cats) > 1 else []
    whisper_items = cats[3] if len(cats) > 3 else []
    accent_items = cats[4] if len(cats) > 4 else []

    # 1. Gender x Age combinations
    for g in gender_items:
        for a in age_items:
            _add(f"{g}, {a}", "design")

    # 2. Gender x common Accents (first 4)
    for g in gender_items:
        for acc in accent_items[:4]:
            _add(f"{g}, {acc}", "accent")

    # 3. Gender x Whisper
    for g in gender_items:
        for w in whisper_items:
            _add(f"{g}, {w}", "whisper")

    # 4. All raw individual attributes across every category
    for idx, items in enumerate(cats):
        cat_label = "whisper" if idx == 3 else ("accent" if idx == 4 else "design")
        for item in items:
            _add(item, cat_label)

    voices.append(base_clone)
    return voices, instruct_map


DYNAMIC_VOICES: List[Dict[str, str]] = [
    {"voice_id": "auto", "id": "auto", "name": "Auto Voice", "category": "auto", "language": "multilingual", "instruct": ""},
    {"voice_id": "clone", "id": "clone", "name": "Voice Clone (requires ref_audio)", "category": "clone", "language": "multilingual", "instruct": ""},
]
_VOICE_INSTRUCT_MAP: Dict[str, str] = {}


class VoiceSettings(BaseModel):
    speed: float = 1.0
    deterministic: bool = False


class StreamTTSRequest(BaseModel):
    text: str
    model_id: str = ""
    language: Optional[str] = None
    deterministic: Optional[bool] = None
    voice_settings: Optional[VoiceSettings] = None


class OpenAITTSRequest(BaseModel):
    model: str = ""
    model_id: str = ""
    input: str = ""
    text: str = ""
    voice: str = ""
    voice_id: str = ""
    language: Optional[str] = None
    deterministic: Optional[bool] = None
    response_format: str = "wav"
    speed: float = 1.0
    voice_settings: Optional[VoiceSettings] = None


_PROMPT_CACHE_MAX = 32
_prompt_cache: "OrderedDict[Tuple[str, int], Any]" = OrderedDict()
_prompt_cache_lock = threading.Lock()


def _get_or_build_clone_prompt(
    profile_id: str,
    voices_root: Optional[Path] = None,
) -> Tuple[Any, Path, str]:
    """Return (cached_prompt_or_None, ref_wav_path, ref_text) using a bounded 32-entry LRU."""
    if voices_root is not None:
        profile_dir = get_profile_dir(profile_id, voices_root=voices_root)
    else:
        try:
            profile_dir = resolve_profile_dir(profile_id)
        except FileNotFoundError:
            profile_dir = get_profile_dir(profile_id, voices_root=VOICES_ROOT)
    ref_wav = profile_dir / "ref.wav"
    ref_txt = profile_dir / "ref.txt"
    if not ref_wav.is_file() or not ref_txt.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"Voice profile {profile_id!r} is missing ref.wav or ref.txt",
        )
    ref_text = ref_txt.read_text(encoding="utf-8").strip()
    if not ref_text:
        raise HTTPException(
            status_code=400,
            detail=f"Voice profile {profile_id!r} has an empty ref.txt",
        )

    mtime_ns = ref_wav.stat().st_mtime_ns
    cache_key = (profile_id, mtime_ns)
    with _prompt_cache_lock:
        if cache_key in _prompt_cache:
            _prompt_cache.move_to_end(cache_key)
            return _prompt_cache[cache_key], ref_wav, ref_text

    prompt: Any = None
    create_fn = getattr(model, "create_voice_clone_prompt", None)
    if callable(create_fn):
        try:
            sig = inspect.signature(create_fn).parameters
            kwargs: Dict[str, Any] = {}
            if "ref_audio" in sig:
                kwargs["ref_audio"] = str(ref_wav)
            elif "reference_audio" in sig:
                kwargs["reference_audio"] = str(ref_wav)
            else:
                kwargs["ref_audio"] = str(ref_wav)
            if "ref_text" in sig:
                kwargs["ref_text"] = ref_text
            elif "reference_text" in sig:
                kwargs["reference_text"] = ref_text
            else:
                kwargs["ref_text"] = ref_text
            prompt = create_fn(**kwargs)
        except Exception as exc:
            logger.warning("create_voice_clone_prompt failed for %s (%s); passing ref_audio directly", profile_id, exc)
            prompt = None

    if prompt is not None:
        with _prompt_cache_lock:
            _prompt_cache[cache_key] = prompt
            _prompt_cache.move_to_end(cache_key)
            while len(_prompt_cache) > _PROMPT_CACHE_MAX:
                _prompt_cache.popitem(last=False)

    return prompt, ref_wav, ref_text


def resolve_omnivoice_mode(voice_id: str, voices_root: Optional[Path] = None) -> Dict[str, str]:
    """Map a voice_id string to OmniVoice generation mode, profile_id, or instruct text."""
    vid = (voice_id or "auto").strip()
    lower = vid.lower()
    if lower in ("", "auto", "default"):
        return {"mode": "auto"}
    if lower == "clone":
        raise HTTPException(
            status_code=400,
            detail="Voice cloning ('clone') requires ref_audio upload, which is not yet supported.",
        )
    if lower.startswith("profile:"):
        raw_pid = vid.split(":", 1)[1].strip()
        try:
            pid = validate_profile_id(raw_pid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if voices_root is not None:
            pdir = get_profile_dir(pid, voices_root=voices_root)
        else:
            try:
                pdir = resolve_profile_dir(pid)
            except FileNotFoundError:
                pdir = get_profile_dir(pid, voices_root=VOICES_ROOT)
        if not (pdir / "ref.wav").is_file() or not (pdir / "ref.txt").is_file():
            raise HTTPException(status_code=404, detail=f"Voice profile {pid!r} not found")
        return {"mode": "profile", "profile_id": pid}
    if lower.startswith("custom:"):
        instruct = vid[len("custom:") :].strip()
        if not instruct:
            raise HTTPException(
                status_code=400,
                detail="custom: prefix requires an instruct string (e.g. 'custom:female, low pitch').",
            )
        return {"mode": "design", "instruct": instruct}
    if lower in _VOICE_INSTRUCT_MAP:
        return {"mode": "design", "instruct": _VOICE_INSTRUCT_MAP[lower]}
    available = ", ".join(v["voice_id"] for v in DYNAMIC_VOICES)
    raise HTTPException(
        status_code=400,
        detail=f"Unknown voice_id {voice_id!r}. Available voices: {available} (or 'profile:<id>', 'custom:<instruct>').",
    )


def tensor_to_pcm16(audio_output: Any) -> bytes:
    """Convert OmniVoice tensor/list output to 16-bit signed mono PCM bytes."""
    item = audio_output[0] if isinstance(audio_output, (list, tuple)) else audio_output
    if hasattr(item, "detach"):
        arr = item.detach().cpu().float().numpy()
    else:
        arr = np.asarray(item, dtype=np.float32)
    arr = np.atleast_1d(np.squeeze(arr))
    if arr.ndim > 1:
        arr = arr[0]
    if arr.size == 0:
        raise RuntimeError("PyTorch TTS model returned empty audio")
    samples_int16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
    return samples_int16.tobytes()


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf.read()


def _synthesize_pcm(
    text: str,
    voice_id: str,
    language: Optional[str] = None,
    deterministic: bool = False,
) -> bytes:
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text/input is empty")
    if model is None:
        raise HTTPException(status_code=503, detail="PyTorch TTS model not initialized")

    mode_cfg = resolve_omnivoice_mode(voice_id)
    clean_lang = (language or "").strip()
    if clean_lang.lower() in ("", "auto", "multilingual"):
        clean_lang = ""

    logger.info(
        "Synthesizing with %s (mode=%s, voice_id=%r, language=%r, deterministic=%s, chars=%d)",
        MODEL_NAME,
        mode_cfg["mode"],
        voice_id,
        clean_lang or None,
        deterministic,
        len(text),
    )
    try:
        gen_kwargs: Dict[str, Any] = {"text": text}
        if mode_cfg["mode"] == "design":
            gen_kwargs["instruct"] = mode_cfg["instruct"]
        elif mode_cfg["mode"] == "profile":
            prompt, ref_wav, ref_text = _get_or_build_clone_prompt(mode_cfg["profile_id"])
            if prompt is not None:
                gen_kwargs["voice_clone_prompt"] = prompt
            else:
                gen_kwargs["ref_audio"] = str(ref_wav)
                gen_kwargs["ref_text"] = ref_text

        try:
            params = inspect.signature(model.generate).parameters
        except (TypeError, ValueError):
            params = {}

        if clean_lang:
            if "lang" in params and "language" not in params:
                gen_kwargs["lang"] = clean_lang
            else:
                gen_kwargs["language"] = clean_lang

        if deterministic:
            if "position_temperature" in params:
                gen_kwargs["position_temperature"] = 0.0
            if "class_temperature" in params:
                gen_kwargs["class_temperature"] = 0.0
            if "generation_config" in params:
                try:
                    from omnivoice import OmniVoiceGenerationConfig

                    gen_kwargs["generation_config"] = OmniVoiceGenerationConfig(
                        position_temperature=0.0,
                        class_temperature=0.0,
                    )
                except Exception:
                    pass
            elif "position_temperature" not in params and "generation_config" not in params:
                gen_kwargs["position_temperature"] = 0.0
                gen_kwargs["class_temperature"] = 0.0

        audio = model.generate(**gen_kwargs)
        return tensor_to_pcm16(audio)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PyTorch TTS synthesis failed (voice_id=%r): %s", voice_id, exc)
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")


@app.get("/health")
async def health():
    payload = {
        "status": "ok" if _model_ready else "warming_up",
        "ready": _model_ready,
        "model": MODEL_NAME,
        "hf_repo": HF_REPO,
        "type": BACKEND_TYPE,
        "backend": "pytorch",
        "engine_source": ENGINE_SOURCE,
        "attn_implementation": ATTN_IMPL,
        "sample_rate": SAMPLE_RATE,
        "temporary": True,
    }
    if not _model_ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/v1/models")
async def list_models():
    return {
        "models": [
            {
                "id": MODEL_NAME,
                "model_id": MODEL_NAME,
                "name": MODEL_NAME,
                "backend": BACKEND_TYPE,
                "hf_repo": HF_REPO,
            }
        ]
    }


@app.get("/v1/voices")
async def list_voices():
    return {"voices": list_bank_profiles() + DYNAMIC_VOICES}


@app.post("/v1/text-to-speech/{voice_id}/stream")
async def stream_tts(
    voice_id: str,
    request: StreamTTSRequest,
    output_format: str = Query(default="pcm_24000"),
):
    is_det = bool(
        request.deterministic
        if request.deterministic is not None
        else (request.voice_settings.deterministic if request.voice_settings else False)
    )
    async with _get_gpu_semaphore():
        pcm_bytes = await asyncio.to_thread(
            _synthesize_pcm,
            request.text,
            voice_id,
            language=request.language,
            deterministic=is_det,
        )
    if output_format.startswith("wav"):
        return Response(content=pcm_to_wav_bytes(pcm_bytes, SAMPLE_RATE), media_type="audio/wav")
    return Response(
        content=pcm_bytes,
        media_type="audio/pcm",
        headers={
            "Content-Type": f"audio/pcm;rate={SAMPLE_RATE};encoding=signed-int;bits=16",
            "x-audio-sample-rate": str(SAMPLE_RATE),
            "x-audio-format": "s16le",
            "x-audio-channels": "1",
        },
    )


@app.post("/v1/audio/speech")
async def openai_speech(request: OpenAITTSRequest):
    resolved_text = request.input or request.text
    resolved_voice = request.voice or request.voice_id or "auto"
    is_det = bool(
        request.deterministic
        if request.deterministic is not None
        else (request.voice_settings.deterministic if request.voice_settings else False)
    )
    async with _get_gpu_semaphore():
        pcm_bytes = await asyncio.to_thread(
            _synthesize_pcm,
            resolved_text,
            resolved_voice,
            language=request.language,
            deterministic=is_det,
        )
    if request.response_format.lower() == "pcm":
        return Response(
            content=pcm_bytes,
            media_type="audio/pcm",
            headers={
                "Content-Type": f"audio/pcm;rate={SAMPLE_RATE};encoding=signed-int;bits=16",
                "x-audio-sample-rate": str(SAMPLE_RATE),
                "x-audio-format": "s16le",
                "x-audio-channels": "1",
            },
        )
    return Response(content=pcm_to_wav_bytes(pcm_bytes, SAMPLE_RATE), media_type="audio/wav")


def _detect_installed_omnivoice_source() -> Optional[str]:
    """Detect whether PyPI or fork omnivoice is currently installed via fork-only symbol check."""
    try:
        importlib.import_module("omnivoice")
    except ImportError:
        return None
    try:
        ov_mod = importlib.import_module("omnivoice.models.omnivoice")
        if hasattr(ov_mod, "_build_block_mask_document_ids"):
            return "fork"
    except Exception:
        pass
    return "pypi"


def _clear_imported_module(prefix: str) -> None:
    importlib.invalidate_caches()
    for mod_name in list(sys.modules.keys()):
        if mod_name == prefix or mod_name.startswith(f"{prefix}."):
            sys.modules.pop(mod_name, None)


def _run_pip_install(pip_args: List[str]) -> None:
    cmd = [sys.executable, "-m", "pip", "install", "--break-system-packages", *pip_args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 and "no such option: --break-system-packages" in (res.stderr or "").lower():
        cmd.remove("--break-system-packages")
        res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"pip install failed ({' '.join(pip_args)}): {(res.stderr or res.stdout or '').strip()}"
        )


def _build_torch_constraints() -> Optional[Path]:
    """Write a temporary pip constraints file pinning installed torch/torchaudio versions."""
    lines: List[str] = []
    for pkg in ("torch", "torchaudio"):
        try:
            mod = importlib.import_module(pkg)
            ver = getattr(mod, "__version__", None)
            if ver:
                lines.append(f"{pkg}=={ver}")
        except ImportError:
            pass
    if not lines:
        return None
    tf = tempfile.NamedTemporaryFile("w", suffix=".txt", prefix="ov_constraints_", delete=False)
    try:
        tf.write("\n".join(lines) + "\n")
    finally:
        tf.close()
    return Path(tf.name)


def _ensure_package(pip_package: str, import_name: str, engine_source: str = "pypi") -> None:
    if import_name == "omnivoice":
        source_key, spec = resolve_omnivoice_engine(engine_source)
        installed = _detect_installed_omnivoice_source()
        if installed == source_key:
            logger.info("OmniVoice package already matches engine=%s", source_key)
            return

        if installed is None:
            # First install on fresh pod: install with deps, protecting torch/torchaudio
            logger.info("First install of OmniVoice (%s): %s", source_key, spec)
            constraints_path = _build_torch_constraints()
            try:
                args = ["-c", str(constraints_path), spec] if constraints_path else [spec]
                _run_pip_install(args)
            finally:
                if constraints_path and constraints_path.exists():
                    constraints_path.unlink(missing_ok=True)
        else:
            # Engine switch: omnivoice already present -> --no-deps to preserve torch/torchaudio
            logger.info(
                "Switching OmniVoice package: installed=%r -> target=%r (%s)",
                installed,
                source_key,
                spec,
            )
            _run_pip_install(["--no-deps", "--force-reinstall", spec])

        if source_key == "fork":
            _run_pip_install(["--no-deps", "inflect", "pysbd"])

        chk = subprocess.run(
            [sys.executable, "-m", "pip", "check"],
            capture_output=True,
            text=True,
        )
        chk_out = ((chk.stdout or "") + "\n" + (chk.stderr or "")).strip()
        logger.info("pip check (rc=%d): %s", chk.returncode, chk_out or "No broken requirements found.")
        if chk.returncode != 0:
            raise RuntimeError(f"pip check failed after installing OmniVoice ({source_key}): {chk_out}")
        _clear_imported_module("omnivoice")
        return

    if not pip_package:
        return
    try:
        importlib.import_module(import_name)
    except ImportError:
        logger.info("Installing missing PyTorch TTS package: %s", pip_package)
        subprocess.check_call([sys.executable, "-m", "pip", "install", pip_package])


def _configure_cuda_inference() -> None:
    import torch

    if not torch.cuda.is_available():
        return
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True
    torch.backends.cudnn.benchmark = True


def _read_attn_implementation(loaded_model: Any) -> str:
    cfg = getattr(loaded_model, "config", None)
    for attr in ("_attn_implementation", "attn_implementation"):
        val = getattr(cfg, attr, None)
        if val:
            return str(val)
    return "default"


def _load_model(hf_repo: str, backend_type: str, engine_source: str = "pypi") -> Any:
    import torch

    if backend_type == "omnivoice":
        from omnivoice import OmniVoice

        _configure_cuda_inference()
        if torch.cuda.is_available():
            device = "cuda:0"
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        else:
            device = "cpu"
            dtype = torch.float32

        try:
            loaded = OmniVoice.from_pretrained(hf_repo, device_map=device, dtype=dtype)
        except Exception as exc:
            msg = str(exc).lower()
            if "flex" in msg or "attn" in msg:
                logger.warning(
                    "Default/flex_attention initialization failed (%s); falling back to sdpa/default attention",
                    exc,
                )
                try:
                    loaded = OmniVoice.from_pretrained(
                        hf_repo, device_map=device, dtype=dtype, attn_implementation="sdpa"
                    )
                except Exception as sdpa_exc:
                    logger.warning(
                        "sdpa attention initialization failed (%s); falling back to eager",
                        sdpa_exc,
                    )
                    loaded = OmniVoice.from_pretrained(
                        hf_repo, device_map=device, dtype=dtype, attn_implementation="eager"
                    )
            else:
                raise

        global ATTN_IMPL
        ATTN_IMPL = _read_attn_implementation(loaded)
        commit_tag = f" @{OMNIVOICE_FORK_COMMIT[:7]}" if engine_source == "fork" else ""
        logger.info(
            "OmniVoice engine: %s%s (attn=%s, dtype=%s)",
            engine_source,
            commit_tag,
            ATTN_IMPL,
            str(dtype).replace("torch.", ""),
        )
        return loaded

    raise ValueError(f"Unsupported PyTorch TTS backend: {backend_type}")


def _prewarm_model() -> None:
    t0 = time.monotonic()
    logger.info("Running startup prewarm synthesis...")
    _ = _synthesize_pcm("Hello world.", "auto")
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    logger.info("Startup prewarm completed in %.1f ms", elapsed_ms)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="load-tts PyTorch FastAPI server")
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--hf-repo", required=True)
    parser.add_argument("--backend", default="omnivoice")
    parser.add_argument("--pip-package", default="")
    parser.add_argument("--engine-source", default=None)
    parser.add_argument("--sample-rate", type=int, default=24000)
    parser.add_argument("--max-concurrent", type=int, default=1)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    global model, MODEL_NAME, HF_REPO, BACKEND_TYPE, ENGINE_SOURCE, SAMPLE_RATE, _max_concurrent, _gpu_semaphore, _gpu_semaphore_loop, _model_ready, DYNAMIC_VOICES, _VOICE_INSTRUCT_MAP
    MODEL_NAME = args.model_name
    HF_REPO = args.hf_repo
    BACKEND_TYPE = args.backend
    ENGINE_SOURCE, _ = resolve_omnivoice_engine(args.engine_source)
    SAMPLE_RATE = args.sample_rate
    _max_concurrent = max(1, args.max_concurrent)
    _gpu_semaphore = None
    _gpu_semaphore_loop = None
    _model_ready = False

    _ensure_package(args.pip_package, args.backend, engine_source=ENGINE_SOURCE)
    DYNAMIC_VOICES, _VOICE_INSTRUCT_MAP = build_omnivoice_voices()
    logger.info("Discovered %d dynamic OmniVoice voice options", len(DYNAMIC_VOICES))
    model = _load_model(args.hf_repo, args.backend, engine_source=ENGINE_SOURCE)
    try:
        _prewarm_model()
    except Exception as exc:
        logger.warning("Startup prewarm failed (%s); continuing to serve", exc)
    _model_ready = True
    logger.info("PyTorch model loaded: %s (%s), sample_rate=%s", MODEL_NAME, BACKEND_TYPE, SAMPLE_RATE)
    uvicorn.run(app, host="0.0.0.0", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
