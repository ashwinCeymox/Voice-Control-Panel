"""Unit tests for ModelValidator lifecycle validation pipeline."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.services.model_validator import BACKEND_REQUIREMENTS, ModelValidator


def test_backend_requirements_registry():
    for key in (
        "parakeet-cpp",
        "sherpa-onnx",
        "nemo-speech-cpp",
        "whisper-cpp",
        "llama-cpp",
        "kokoro-tts",
    ):
        assert key in BACKEND_REQUIREMENTS
        assert "runtime_port" in BACKEND_REQUIREMENTS[key]
        assert "runtime_name" in BACKEND_REQUIREMENTS[key]
        assert "supported_tasks" in BACKEND_REQUIREMENTS[key]

    assert BACKEND_REQUIREMENTS["parakeet-cpp"]["runtime_port"] == 8089
    assert BACKEND_REQUIREMENTS["parakeet-cpp"]["runtime_name"] == "native_bridge"
    assert "libparakeet.so" in BACKEND_REQUIREMENTS["parakeet-cpp"]["required_libs"]
    assert BACKEND_REQUIREMENTS["sherpa-onnx"]["runtime_port"] == 8088


def test_extract_backend_and_task():
    v = ModelValidator()

    assert (
        v._extract_backend("parakeet-cpp-nemotron-3.5-asr-streaming-0.6b")
        == "parakeet-cpp"
    )
    assert (
        v._extract_task("parakeet-cpp-nemotron-3.5-asr-streaming-0.6b") == "stt"
    )

    assert v._extract_backend("nemo-parakeet-tdt-0.6b") == "nemo-speech-cpp"
    assert v._extract_task("nemo-parakeet-tdt-0.6b") == "stt"

    assert (
        v._extract_backend("sherpa-onnx-streaming-zipformer-en-20m")
        == "sherpa-onnx"
    )
    assert (
        v._extract_backend("nemotron-3-embed-1b-q4", gallery_meta={"task": "embedding"})
        == "llama-cpp"
    )
    assert (
        v._extract_task("nemotron-3-embed-1b-q4", gallery_meta={"task": "embedding"})
        == "embedding"
    )

    # Explicit YAML backend overrides name heuristics
    assert (
        v._extract_backend(
            "custom-asr-model",
            yaml_data={"backend": "parakeet-cpp"},
        )
        == "parakeet-cpp"
    )


@pytest.mark.asyncio
async def test_validate_pre_download_parakeet_passes_when_lib_and_port_ok():
    v = ModelValidator()
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_pre_download(
            "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            yaml_content="name: parakeet-cpp-nemotron-3.5-asr-streaming-0.6b\nbackend: parakeet-cpp\n",
        )
    assert res.valid is True
    assert res.phase == "pre_download"
    assert res.backend == "parakeet-cpp"
    assert res.task == "stt"
    assert res.recommended_runtime == "native_bridge"
    assert res.errors == []


@pytest.mark.asyncio
async def test_validate_pre_download_fails_when_libparakeet_missing():
    v = ModelValidator()
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=False)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_pre_download(
            "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            yaml_content="backend: parakeet-cpp\n",
        )
    assert res.valid is False
    assert any("libparakeet.so" in err for err in res.errors)


@pytest.mark.asyncio
async def test_validate_pre_download_warns_when_port_offline():
    v = ModelValidator()
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=False)),
    ):
        res = await v.validate_pre_download("sherpa-onnx-streaming-zipformer-en-20m")
    assert res.valid is True
    assert any("8088" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_validate_pre_download_fails_on_task_mismatch():
    v = ModelValidator()
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_pre_download(
            "parakeet-embed-bad",
            yaml_content="backend: parakeet-cpp\n",
            gallery_meta={"task": "embedding"},
        )
    assert res.valid is False
    assert any("not supported" in err for err in res.errors)


@pytest.mark.asyncio
async def test_validate_post_install_checks_disk_files(tmp_path: Path):
    v = ModelValidator()
    model_id = "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"
    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    gguf = sub / "nemotron-3.5-asr-streaming-0.6b-f16.gguf"
    gguf.write_bytes(b"GGUF")

    yaml_path = tmp_path / f"{model_id}.yaml"
    yaml_path.write_text(
        "name: parakeet-cpp-nemotron-3.5-asr-streaming-0.6b\n"
        "backend: parakeet-cpp\n"
        "parameters:\n"
        "  model: parakeet-cpp/nemotron-3.5-asr-streaming-0.6b-f16.gguf\n",
        encoding="utf-8",
    )

    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        ok_res = await v.validate_post_install(model_id, models_dir=str(tmp_path))
        assert ok_res.valid is True
        assert ok_res.recommended_runtime == "native_bridge"

        # Now delete the GGUF file -> post-install must fail
        gguf.unlink()
        bad_res = await v.validate_post_install(model_id, models_dir=str(tmp_path))
        assert bad_res.valid is False
        assert any("No model files" in err for err in bad_res.errors)

        all_res = await v.validate_all_models(models_dir=str(tmp_path))
        assert len(all_res) == 1
        assert all_res[0].model_id == model_id


def test_validate_endpoints():
    from app.core.security import ApiKeyRecord, require_admin_key
    from app.main import app
    from app.services.model_validator import ValidationResult, model_validator

    fake_admin = ApiKeyRecord(
        id="admin-test",
        name="admin",
        role="admin",
        scopes=["admin", "stt", "llm", "tts"],
        rpm_limit=100,
        max_concurrent=10,
        monthly_token_quota=0,
        monthly_audio_seconds_quota=0,
        allowed_models=["*"],
        profile_id=None,
        created_at=0.0,
    )
    app.dependency_overrides[require_admin_key] = lambda: fake_admin
    try:
        client = TestClient(app)
        fake_post = ValidationResult(
            valid=True,
            phase="post_install",
            model_id="parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            backend="parakeet-cpp",
            task="stt",
            checks=[{"name": "yaml_exists", "passed": True, "detail": "ok"}],
            recommended_runtime="native_bridge",
        )
        fake_pre = ValidationResult(
            valid=True,
            phase="pre_download",
            model_id="parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            backend="parakeet-cpp",
            task="stt",
            checks=[{"name": "task_compatibility", "passed": True, "detail": "ok"}],
            recommended_runtime="native_bridge",
        )
        with (
            patch.object(
                model_validator,
                "validate_post_install",
                new=AsyncMock(return_value=fake_post),
            ),
            patch.object(
                model_validator,
                "validate_pre_download",
                new=AsyncMock(return_value=fake_pre),
            ),
        ):
            r1 = client.get("/v1/models/parakeet-cpp-nemotron-3.5-asr-streaming-0.6b/validate")
            assert r1.status_code == 200
            assert r1.json()["recommended_runtime"] == "native_bridge"

            r2 = client.post(
                "/v1/gallery/validate-before-install",
                json={"model_id": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"},
            )
            assert r2.status_code == 200
            assert r2.json()["valid"] is True
    finally:
        app.dependency_overrides.pop(require_admin_key, None)


@pytest.mark.asyncio
async def test_parakeet_routes_to_native_bridge():
    from app.providers.streaming_stt_client import StreamingSTTClient
    from app.services.model_registry import model_registry

    client = StreamingSTTClient()
    called = {"bridge": 0, "sherpa": 0}

    async def fake_bridge(audio_stream, target_model, target_lang, timeout=15.0):
        called["bridge"] += 1
        yield {
            "type": "transcript.completed",
            "text": "hello world",
            "model": target_model,
            "model_used": target_model,
            "runtime": "parakeet-cpp",
        }

    async def fake_sherpa(audio_stream, target_model, target_lang):
        called["sherpa"] += 1
        yield {"type": "transcript.completed", "text": "", "runtime": "sherpa-onnx"}

    async def empty_audio():
        if False:
            yield b""

    with (
        patch.object(
            model_registry,
            "get_model_streaming_spec",
            new=AsyncMock(
                return_value={
                    "transports": ["batch_http", "ws_stream_native"],
                    "streaming_mode": "native",
                    "streaming_backend": "parakeet_native",
                }
            ),
        ),
        patch("app.services.streaming_bridge_client.stream_via_bridge", side_effect=fake_bridge),
        patch.object(client, "_stream_sherpa", side_effect=fake_sherpa),
    ):
        events = [
            evt
            async for evt in client.stream(
                empty_audio(),
                model="parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            )
        ]

    assert called["bridge"] == 1
    assert called["sherpa"] == 0
    assert events[-1]["runtime"] == "parakeet-cpp"


@pytest.mark.asyncio
async def test_parakeet_never_routes_to_sherpa_when_backend_missing():
    from app.providers.streaming_stt_client import StreamingSTTClient
    from app.services.model_registry import model_registry

    client = StreamingSTTClient()
    called = {"localai": 0, "sherpa": 0}

    async def fake_localai(audio_stream, target_model, target_lang):
        called["localai"] += 1
        yield {"type": "transcript.completed", "text": "ok", "runtime": "parakeet-cpp"}

    async def fake_sherpa(audio_stream, target_model, target_lang):
        called["sherpa"] += 1
        yield {"type": "transcript.completed", "text": "", "runtime": "sherpa-onnx"}

    async def empty_audio():
        if False:
            yield b""

    with (
        patch.object(
            model_registry,
            "get_model_streaming_spec",
            new=AsyncMock(
                return_value={
                    "transports": ["ws_stream_native"],
                    "streaming_mode": "native",
                    "streaming_backend": None,
                }
            ),
        ),
        patch.object(client, "_stream_localai", side_effect=fake_localai),
        patch.object(client, "_stream_sherpa", side_effect=fake_sherpa),
    ):
        events = [
            evt
            async for evt in client.stream(
                empty_audio(),
                model="parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            )
        ]

    assert called["sherpa"] == 0
    assert called["localai"] == 1
    assert events[-1]["runtime"] == "parakeet-cpp"


@pytest.mark.asyncio
async def test_sherpa_routes_to_sherpa():
    from app.providers.streaming_stt_client import StreamingSTTClient
    from app.services.model_registry import model_registry

    client = StreamingSTTClient()
    called = {"bridge": 0, "sherpa": 0}

    async def fake_sherpa(audio_stream, target_model, target_lang):
        called["sherpa"] += 1
        yield {"type": "transcript.completed", "text": "hi", "runtime": "sherpa-onnx"}

    async def empty_audio():
        if False:
            yield b""

    with (
        patch.object(
            model_registry,
            "get_model_streaming_spec",
            new=AsyncMock(
                return_value={
                    "transports": ["ws_stream_native"],
                    "streaming_mode": "native",
                    "streaming_backend": "sherpa",
                }
            ),
        ),
        patch.object(client, "_stream_sherpa", side_effect=fake_sherpa),
    ):
        events = [
            evt
            async for evt in client.stream(
                empty_audio(),
                model="sherpa-onnx-streaming-zipformer-en-20m",
            )
        ]

    assert called["sherpa"] == 1
    assert events[-1]["runtime"] == "sherpa-onnx"


def test_map_bridge_event_includes_runtime():
    from app.services.streaming_bridge_client import _map_bridge_event

    mapped = _map_bridge_event(
        {
            "type": "transcript.completed",
            "text": "test transcript",
            "model_used": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            "duration": 1.2,
        },
        "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
    )
    assert mapped is not None
    assert mapped["runtime"] == "parakeet-cpp"
    assert mapped["model"] == "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"


def test_gallery_install_rejects_pre_download_failure():
    from app.core.security import ApiKeyRecord, require_admin_key
    from app.main import app
    from app.services.model_validator import ValidationResult, model_validator

    fake_admin = ApiKeyRecord(
        id="admin-test",
        name="admin",
        role="admin",
        scopes=["admin", "stt", "llm", "tts"],
        rpm_limit=100,
        max_concurrent=10,
        monthly_token_quota=0,
        monthly_audio_seconds_quota=0,
        allowed_models=["*"],
        profile_id=None,
        created_at=0.0,
    )
    app.dependency_overrides[require_admin_key] = lambda: fake_admin
    try:
        client = TestClient(app)
        failed_pre = ValidationResult(
            valid=False,
            phase="pre_download",
            model_id="parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            backend="parakeet-cpp",
            task="stt",
            errors=["Required native library 'libparakeet.so' not found"],
            recommended_runtime="native_bridge",
        )
        with patch.object(
            model_validator,
            "validate_pre_download",
            new=AsyncMock(return_value=failed_pre),
        ):
            resp = client.post(
                "/v1/models/install",
                json={"model_id": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"},
            )
            assert resp.status_code == 422
            assert "libparakeet.so" in str(resp.json())
    finally:
        app.dependency_overrides.pop(require_admin_key, None)


@pytest.mark.asyncio
async def test_ctc_model_not_streaming_eligible(tmp_path: Path):
    from app.services.streaming_bridge_client import (
        is_ctc_decoder_model,
        is_native_parakeet_eligible,
        resolve_stt_streaming_metadata,
    )

    for ctc_id in (
        "parakeet-cpp-tdt_ctc-110m",
        "parakeet-cpp-tdt_ctc-1.1b",
        "parakeet-tdt_ctc-110m-crispasr",
    ):
        assert is_ctc_decoder_model(ctc_id) is True
        assert is_native_parakeet_eligible(ctc_id) is False
        meta = resolve_stt_streaming_metadata(ctc_id)
        assert meta["streaming_mode"] == "none"
        assert meta["transports"] == ["batch_http"]

    # Post-install validator flags CTC decoder as batch-only warning
    v = ModelValidator()
    model_id = "parakeet-cpp-tdt_ctc-110m"
    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    (sub / "tdt_ctc-110m.gguf").write_bytes(b"GGUF")
    (tmp_path / f"{model_id}.yaml").write_text(
        f"name: {model_id}\nbackend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/tdt_ctc-110m.gguf\n",
        encoding="utf-8",
    )
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_post_install(model_id, models_dir=str(tmp_path))
    assert res.valid is True
    assert res.decoder_type == "ctc"
    assert res.streaming_eligible is False
    assert res.recommended_runtime == "localai_batch"
    assert any("CTC" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_tdt_model_streaming_eligible(tmp_path: Path):
    from app.services.streaming_bridge_client import (
        is_ctc_decoder_model,
        is_native_parakeet_eligible,
    )

    for tdt_id in (
        "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
        "parakeet-cpp-realtime-scene",
    ):
        assert is_ctc_decoder_model(tdt_id) is False
        assert is_native_parakeet_eligible(tdt_id) is True

    v = ModelValidator()
    model_id = "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"
    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    (sub / "nemotron-3.5-asr-streaming-0.6b.gguf").write_bytes(b"GGUF")
    (tmp_path / f"{model_id}.yaml").write_text(
        f"name: {model_id}\nbackend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/nemotron-3.5-asr-streaming-0.6b.gguf\n",
        encoding="utf-8",
    )
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_post_install(model_id, models_dir=str(tmp_path))
    assert res.valid is True
    assert res.decoder_type == "tdt"
    assert res.streaming_eligible is True
    assert res.recommended_runtime == "native_bridge"


@pytest.mark.asyncio
async def test_silero_vad_not_streaming_eligible(tmp_path: Path):
    """silero-vad models are not cache-aware -> batch only."""
    from app.services.streaming_bridge_client import is_native_parakeet_eligible

    model_id = "parakeet-cpp-tdt-0.6b-v3-silero-vad"
    assert is_native_parakeet_eligible(model_id) is False

    v = ModelValidator()
    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    (sub / "tdt-0.6b-v3-silero-vad.gguf").write_bytes(b"GGUF")
    (tmp_path / f"{model_id}.yaml").write_text(
        f"name: {model_id}\nbackend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/tdt-0.6b-v3-silero-vad.gguf\n",
        encoding="utf-8",
    )
    with (
        patch.object(v, "_check_library", new=AsyncMock(return_value=True)),
        patch.object(v, "_check_runtime_port", new=AsyncMock(return_value=True)),
    ):
        res = await v.validate_post_install(model_id, models_dir=str(tmp_path))
    assert res.valid is True
    assert res.streaming_eligible is False
    assert res.recommended_runtime == "localai_batch"
    assert any("not a cache-aware streaming model" in w for w in res.warnings)


def test_streaming_model_eligible():
    """Models with 'streaming' in name or explicit YAML flag are cache-aware -> streaming OK."""
    from app.services.streaming_bridge_client import is_native_parakeet_eligible

    assert is_native_parakeet_eligible("parakeet-cpp-nemotron-3.5-asr-streaming-0.6b") is True
    assert is_native_parakeet_eligible(
        "parakeet-cpp-custom-model",
        yaml_data={"backend": "parakeet-cpp", "parameters": {"cache_aware": True}},
    ) is True


def test_unknown_parakeet_defaults_to_batch():
    """Unknown parakeet-cpp models default to batch (safe default)."""
    from app.services.streaming_bridge_client import is_native_parakeet_eligible

    assert is_native_parakeet_eligible("parakeet-cpp-some-new-model-v4") is False


def test_gallery_shows_parakeet_with_backend_warning_when_lib_missing():
    """Gallery listing still returns parakeet-cpp models with backend_available=False when libparakeet.so is missing."""
    from unittest.mock import MagicMock
    from app.core.config import settings
    from app.main import app
    from app.services.model_validator import model_validator

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [
        {
            "name": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            "description": "Parakeet streaming ASR",
            "tags": ["stt", "asr"],
        }
    ]
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.return_value = mock_resp

    with (
        patch.object(settings, "LOCALAI_API_KEY", None),
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
        patch("app.api.gallery.httpx.AsyncClient", return_value=mock_client),
        patch.object(model_validator, "_check_library", new=AsyncMock(return_value=False)),
    ):
        client = TestClient(app)
        resp = client.get(
            "/v1/gallery/models",
            headers={"Authorization": "Bearer admin-shared-key"},
        )
        assert resp.status_code == 200
        models = resp.json()["models"]
        parakeet = [m for m in models if "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b" in m["id"]]
        assert len(parakeet) == 1
        assert parakeet[0]["backend_available"] is False
        assert "./start.sh install" in (parakeet[0].get("install_warning") or "")


@pytest.mark.asyncio
async def test_bridge_models_and_load_endpoints(tmp_path: Path):
    """Bridge GET /models and POST /models/load discover and load cache-aware parakeet models."""
    from unittest.mock import MagicMock
    from app.core.config import settings
    from services.streaming_bridge import server as bridge_server

    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    gguf = sub / "nemotron-3.5-asr-streaming-0.6b.gguf"
    gguf.write_bytes(b"GGUF")
    (tmp_path / "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b.yaml").write_text(
        "name: parakeet-cpp-nemotron-3.5-asr-streaming-0.6b\nbackend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/nemotron-3.5-asr-streaming-0.6b.gguf\n",
        encoding="utf-8",
    )

    fake_engine = MagicMock()
    fake_engine._model_path = None
    fake_engine.health.return_value = {"engine": "ParakeetNativeEngine", "ready": True, "worker_pid": 9999}
    fake_engine.load = AsyncMock()

    with (
        patch.object(settings, "LOCALAI_MODELS_PATH", str(tmp_path)),
        patch.object(settings, "STREAMING_BRIDGE_INTERNAL_TOKEN", "bridge-secret"),
        patch.object(bridge_server, "engine", fake_engine),
    ):
        client = TestClient(bridge_server.app)
        r_list = client.get("/models")
        assert r_list.status_code == 200
        mids = [m["id"] for m in r_list.json()["models"]]
        assert "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b" in mids

        r_load = client.post(
            "/models/load",
            json={"model": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"},
            headers={"X-Bridge-Token": "bridge-secret"},
        )
        assert r_load.status_code == 200
        assert r_load.json()["status"] == "loaded"
        assert r_load.json()["engine"]["worker_pid"] == 9999
        fake_engine.load.assert_awaited_once_with(str(gguf.resolve()))


@pytest.mark.asyncio
async def test_preflight_auto_loads_parakeet_on_bridge_when_not_ready():
    """StreamingSTTClient.preflight() loads parakeet model on :8089 if engine.ready is false."""
    from unittest.mock import MagicMock
    from app.providers.streaming_stt_client import StreamingSTTClient
    from app.services.model_registry import model_registry

    mock_health_resp = MagicMock()
    mock_health_resp.status_code = 200
    mock_health_resp.json.return_value = {
        "status": "healthy",
        "engine": {"engine": "ParakeetNativeEngine", "ready": False, "worker_pid": None},
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.return_value = mock_health_resp

    stt_client = StreamingSTTClient()
    with (
        patch.object(
            model_registry,
            "get_model_streaming_spec",
            new=AsyncMock(
                return_value={
                    "transports": ["batch_http", "ws_stream_native"],
                    "streaming_mode": "native",
                    "streaming_backend": "parakeet_native",
                }
            ),
        ),
        patch("app.providers.streaming_stt_client.httpx.AsyncClient", return_value=mock_client),
        patch(
            "app.services.streaming_bridge_client.load_model_on_bridge",
            new=AsyncMock(return_value={"status": "loaded"}),
        ) as mock_load,
    ):
        res = await stt_client.preflight("parakeet-cpp-nemotron-3.5-asr-streaming-0.6b")

    assert res["status"] == "ready"
    assert res["engine"] == "parakeet_native"
    mock_load.assert_awaited_once_with("parakeet-cpp-nemotron-3.5-asr-streaming-0.6b")


@pytest.mark.asyncio
async def test_bridge_startup_catches_base_exception_and_stays_alive(tmp_path: Path):
    """startup_event() catches SystemExit/CancelledError/TimeoutError during auto-load and keeps bridge alive."""
    import asyncio
    from unittest.mock import MagicMock
    from app.core.config import settings
    from services.streaming_bridge import server as bridge_server

    sub = tmp_path / "parakeet-cpp"
    sub.mkdir()
    (sub / "nemotron-3.5-asr-streaming-0.6b.gguf").write_bytes(b"GGUF")
    (tmp_path / "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b.yaml").write_text(
        "name: parakeet-cpp-nemotron-3.5-asr-streaming-0.6b\nbackend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/nemotron-3.5-asr-streaming-0.6b.gguf\n",
        encoding="utf-8",
    )

    for exc in (SystemExit(2), asyncio.TimeoutError(), asyncio.CancelledError()):
        fake_engine = MagicMock()
        fake_engine.health.return_value = {"engine": "ParakeetNativeEngine", "ready": False, "worker_pid": None}
        fake_engine.load = AsyncMock(side_effect=exc)
        fake_engine.close = AsyncMock()

        with (
            patch.object(settings, "LOCALAI_MODELS_PATH", str(tmp_path)),
            patch.object(settings, "STREAMING_BRIDGE_INTERNAL_TOKEN", "bridge-secret"),
            patch.object(bridge_server, "engine", fake_engine),
        ):
            await bridge_server.startup_event()
            try:
                assert bridge_server._engine_startup_status == "load_failed"
                assert bridge_server._engine_startup_error is not None
                client = TestClient(bridge_server.app)
                h = client.get("/health").json()
                assert h["engine"]["status"] == "load_failed"
                assert "startup_error" in h["engine"]
            finally:
                await bridge_server.shutdown_event()


def test_models_endpoint_enriches_parakeet_when_bridge_ready():
    """GET /v1/models enriches cache-aware parakeet-cpp models when :8089 bridge is ready."""
    from unittest.mock import MagicMock
    from app.core.config import settings
    from app.main import app
    from app.services.model_registry import model_registry

    sample_models = [
        {
            "id": "parakeet-cpp-realtime-scene-speakers",
            "display_name": "parakeet-cpp-realtime-scene-speakers",
            "task": "stt",
            "kind": "batch",
            "engine": "localai",
            "runtime": "parakeet.cpp",
            "backend": "parakeet.cpp",
            "available": True,
            "installed": True,
            "streaming_mode": "none",
            "streaming_backend": None,
            "transports": ["batch_http"],
        }
    ]
    mock_health_resp = MagicMock()
    mock_health_resp.status_code = 200
    mock_health_resp.json.return_value = {"status": "healthy", "engine": {"ready": True, "worker_pid": 10339}}

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.return_value = mock_health_resp

    with (
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
        patch.object(settings, "STT_STREAM_NATIVE_ENABLED", True),
        patch.object(model_registry, "list_models", new=AsyncMock(return_value=sample_models)),
        patch("httpx.AsyncClient", return_value=mock_client),
    ):
        client = TestClient(app)
        resp = client.get(
            "/v1/models?task=stt&available=true",
            headers={"Authorization": "Bearer admin-shared-key"},
        )
        assert resp.status_code == 200
        item = resp.json()["data"][0]
        assert item["id"] == "parakeet-cpp-realtime-scene-speakers"
        assert item["kind"] == "streaming"
        assert item["streaming_mode"] == "native"
        assert item["streaming_backend"] == "parakeet_native"
        assert "ws_stream_native" in item["transports"]


@pytest.mark.asyncio
async def test_transcriptions_endpoint_routes_parakeet_to_bridge():
    """POST /v1/audio/transcriptions routes parakeet-cpp models to StreamingSTTClient (:8089), not LocalAI (:8080)."""
    from app.core.config import settings
    from app.main import app
    from app.providers.streaming_stt_client import StreamingSTTClient
    from app.schemas.audio import TranscriptResponse
    from app.services.model_registry import model_registry

    with (
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
        patch.object(settings, "STT_STREAM_NATIVE_ENABLED", True),
        patch.object(model_registry, "list_models", new=AsyncMock(return_value=[])),
        patch.object(
            StreamingSTTClient,
            "transcribe",
            new=AsyncMock(
                return_value=TranscriptResponse(
                    text="hello from bridge",
                    language="en",
                    model="parakeet-cpp-realtime-scene-speakers",
                    duration=0.5,
                )
            ),
        ) as mock_bridge_tx,
    ):
        client = TestClient(app)
        resp = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer admin-shared-key"},
            data={"model": "parakeet-cpp-realtime-scene-speakers", "language": "en"},
            files={"file": ("test.wav", b"RIFF" + b"\x00" * 40 + b"\x01\x02" * 160, "audio/wav")},
        )
        assert resp.status_code == 200
        assert resp.json()["text"] == "hello from bridge"
        mock_bridge_tx.assert_awaited_once()


@pytest.mark.asyncio
async def test_crispasr_model_classified_as_batch_with_runtime(tmp_path: Path):
    from unittest.mock import MagicMock
    from app.services.model_registry import ModelRegistryService
    from app.core.config import settings

    (tmp_path / "parakeet-tdt_ctc-110m-crispasr.yaml").write_text(
        "name: parakeet-tdt_ctc-110m-crispasr\nparameters:\n  model: parakeet-tdt_ctc-110m-crispasr.gguf\n",
        encoding="utf-8",
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"data": [{"id": "parakeet-tdt_ctc-110m-crispasr"}]}

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.return_value = mock_resp

    reg = ModelRegistryService()
    with (
        patch.object(settings, "LOCALAI_MODELS_PATH", str(tmp_path)),
        patch("app.services.model_registry.httpx.AsyncClient", return_value=mock_client),
        patch("app.api.gallery.detect_model_install_status", return_value="installed"),
    ):
        models = await reg.scan_localai_models()

    assert len(models) == 1
    m = models[0]
    assert m["id"] == "parakeet-tdt_ctc-110m-crispasr"
    assert m["task"] == "stt"
    assert m["kind"] == "batch"
    assert m["runtime"] == "parakeet.cpp"
    assert m["backend"] == "parakeet.cpp"
    assert m["streaming_mode"] == "none"
