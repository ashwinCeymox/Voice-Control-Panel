"""Unit tests for Phase S2: ParakeetNativeEngine worker launcher, ABI gate, and crash isolation."""

import sys
import textwrap
import pytest

from services.streaming_bridge.engines.base import EngineABIMismatchError, EngineCrashedError
from services.streaming_bridge.engines.parakeet_native import (
    ParakeetNativeEngine,
    build_worker_command,
    build_worker_env,
)


def test_worker_env_cpu_bound_vs_gpu_defaults():
    # GPU / dedicated host must NOT be capped by default
    gpu_env = build_worker_env(is_cpu_bound=False, base_env={"PATH": "/usr/bin"})
    assert "OMP_NUM_THREADS" not in gpu_env
    assert "GOMP_WAIT_POLICY" not in gpu_env
    assert "OMP_PROC_BIND" not in gpu_env

    # CPU-bound host gets S0b safety defaults
    cpu_env = build_worker_env(is_cpu_bound=True, base_env={"PATH": "/usr/bin"})
    assert cpu_env["OMP_NUM_THREADS"] == "1"
    assert cpu_env["GOMP_WAIT_POLICY"] == "PASSIVE"
    assert cpu_env["OMP_PROC_BIND"] == "false"

    # Explicit config always overrides defaults
    ovr_env = build_worker_env(
        is_cpu_bound=True,
        omp_num_threads="2",
        gomp_wait_policy="ACTIVE",
        omp_proc_bind="true",
        base_env={"PATH": "/usr/bin"},
    )
    assert ovr_env["OMP_NUM_THREADS"] == "2"
    assert ovr_env["GOMP_WAIT_POLICY"] == "ACTIVE"
    assert ovr_env["OMP_PROC_BIND"] == "true"


def test_build_worker_command_wraps_bundled_ld_so_on_linux(tmp_path, monkeypatch):
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    lib_file = lib_dir / "libparakeet.so"
    lib_file.write_bytes(b"")
    ld_so = lib_dir / "ld.so"
    ld_so.write_bytes(b"")

    monkeypatch.setattr("services.streaming_bridge.engines.parakeet_native.platform.system", lambda: "Linux")
    cmd = build_worker_command(str(lib_file), expected_abi=11, nice_val=19, cpu_affinity="148,162")
    assert cmd[0] == str(ld_so)
    assert cmd[1:3] == ["--library-path", str(lib_dir)]
    assert "services.streaming_bridge.engines.parakeet_worker" in cmd
    assert "--expected-abi" in cmd and "11" in cmd
    assert "--nice" in cmd and "19" in cmd
    assert "--cpu-affinity" in cmd and "148,162" in cmd

    # Without Linux bundled ld.so, runs python directly
    ld_so.unlink()
    cmd_direct = build_worker_command(str(lib_file), expected_abi=11)
    assert cmd_direct[0] != str(ld_so)
    assert "-m" in cmd_direct


@pytest.mark.asyncio
async def test_worker_refuses_abi_mismatch(tmp_path):
    mock_worker = tmp_path / "bad_abi_worker.py"
    mock_worker.write_text(textwrap.dedent("""
        import json, sys
        sys.stdout.write(json.dumps({"ready": False, "code": "ABI_MISMATCH", "error": "ABI 10 != 11"}) + "\\n")
        sys.stdout.flush()
        raise SystemExit(2)
    """))
    engine = ParakeetNativeEngine(
        worker_cmd_factory=lambda: ([sys.executable, str(mock_worker)], {})
    )
    with pytest.raises(EngineABIMismatchError, match="ABI 10"):
        await engine.load("fake.gguf")
    assert engine.worker_pid is None


@pytest.mark.asyncio
async def test_worker_crash_ends_only_affected_streams_and_restarts(tmp_path):
    """If worker crashes mid-stream, active streams fail clearly and next stream auto-restarts worker."""
    mock_worker = tmp_path / "crashy_worker.py"
    marker = tmp_path / "crashed_once"
    mock_worker.write_text(textwrap.dedent(f"""
        import json, sys
        from pathlib import Path
        sys.stdout.write(json.dumps({{"ready": True, "abi": 11, "pid": 1}}) + "\\n")
        sys.stdout.flush()
        sid_seq = 0
        marker = Path({repr(str(marker))})
        for raw in sys.stdin:
            req = json.loads(raw)
            op = req.get("op")
            if op == "load":
                sys.stdout.write(json.dumps({{"ok": True}}) + "\\n")
            elif op == "open_stream":
                sid_seq += 1
                sys.stdout.write(json.dumps({{"ok": True, "stream_id": f"ws_{{sid_seq}}"}}) + "\\n")
            elif op == "feed":
                if not marker.exists():
                    marker.write_text("1")
                    sys.exit(139)  # simulate SIGSEGV crash on first feed
                sys.stdout.write(json.dumps({{"ok": True, "result": {{"text": "recovered", "eou": 1}}}}) + "\\n")
            elif op == "finalize":
                sys.stdout.write(json.dumps({{"ok": True, "result": {{"text": "", "eou": 0}}}}) + "\\n")
            elif op == "close_stream":
                sys.stdout.write(json.dumps({{"ok": True}}) + "\\n")
            elif op == "shutdown":
                sys.stdout.write(json.dumps({{"ok": True}}) + "\\n")
                sys.stdout.flush()
                break
            sys.stdout.flush()
    """))
    engine = ParakeetNativeEngine(
        worker_cmd_factory=lambda: ([sys.executable, str(mock_worker)], {})
    )
    await engine.load("fake-eou.gguf")
    pid_first = engine.worker_pid
    assert pid_first is not None

    s1 = await engine.open_stream("en")
    s2 = await engine.open_stream("en")
    assert engine.active_streams == 2

    # First feed crashes worker -> raises EngineCrashedError & ends affected streams s1, s2
    with pytest.raises(EngineCrashedError):
        await engine.feed(s1, b"\x00\x01" * 160)

    assert engine.crash_count == 1
    assert engine.active_streams == 0
    assert engine.worker_pid is None

    # Opening a new stream auto-restarts a fresh worker and reloads the model
    s3 = await engine.open_stream("en")
    assert engine.restart_count == 1
    assert engine.worker_pid is not None and engine.worker_pid != pid_first

    res = await engine.feed(s3, b"\x00\x01" * 160)
    assert res.text_delta == "recovered"
    fin = await engine.finalize(s3)
    assert fin.full_text == "recovered"

    await engine.close()
    assert engine.worker_pid is None


@pytest.mark.asyncio
async def test_worker_spawn_receives_cpu_bound_env_and_nice(tmp_path, monkeypatch):
    """Verify ParakeetNativeEngine._build_launch_spec and spawned worker receive CPU-bound env and nice 19."""
    import json
    import os

    fake_lib = tmp_path / "libparakeet.so"
    fake_lib.write_bytes(b"")

    monkeypatch.setenv("OMP_NUM_THREADS", "64")
    monkeypatch.setenv("GOMP_WAIT_POLICY", "ACTIVE")
    monkeypatch.setenv("OMP_PROC_BIND", "true")

    engine = ParakeetNativeEngine(lib_path=str(fake_lib), is_cpu_bound=True)
    assert engine.worker_nice == 19
    cmd, env = engine._build_launch_spec()
    assert "--nice" in cmd and cmd[cmd.index("--nice") + 1] == "19"
    assert env["OMP_NUM_THREADS"] == "1"
    assert env["GOMP_WAIT_POLICY"] == "PASSIVE"
    assert env["OMP_PROC_BIND"] == "false"

    # Spawn a real subprocess using the built env and verify the child sees those exact env vars
    probe_worker = tmp_path / "env_probe_worker.py"
    probe_worker.write_text(textwrap.dedent("""
        import json, os, sys
        observed = {
            "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS"),
            "GOMP_WAIT_POLICY": os.environ.get("GOMP_WAIT_POLICY"),
            "OMP_PROC_BIND": os.environ.get("OMP_PROC_BIND"),
        }
        sys.stdout.write(json.dumps({"ready": True, "abi": 11, "pid": os.getpid()}) + "\\n")
        sys.stdout.flush()
        for raw in sys.stdin:
            req = json.loads(raw)
            op = req.get("op")
            if op == "load":
                sys.stdout.write(json.dumps({"ok": True, "observed": observed}) + "\\n")
            elif op == "open_stream":
                sys.stdout.write(json.dumps({"ok": True, "stream_id": "s1"}) + "\\n")
            elif op == "feed":
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": json.dumps(observed), "eou": 1}}) + "\\n")
            elif op == "finalize":
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": "", "eou": 0}}) + "\\n")
            elif op == "shutdown":
                sys.stdout.write(json.dumps({"ok": True}) + "\\n")
                sys.stdout.flush()
                break
            sys.stdout.flush()
    """))
    spawned = ParakeetNativeEngine(
        is_cpu_bound=True,
        worker_cmd_factory=lambda: ([sys.executable, str(probe_worker)], env),
    )
    await spawned.load("fake.gguf")
    sid = await spawned.open_stream()
    res = await spawned.feed(sid, b"\x00\x01" * 160)
    seen = json.loads(res.text_delta)
    assert seen == {
        "OMP_NUM_THREADS": "1",
        "GOMP_WAIT_POLICY": "PASSIVE",
        "OMP_PROC_BIND": "false",
    }
    await spawned.finalize(sid)
    await spawned.close()


@pytest.mark.asyncio
async def test_calibration_records_at_least_50_chunks_and_sample_count(tmp_path, monkeypatch):
    """Calibration must measure >=50 chunks while voice turns run and record chunk_samples."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    async def fake_turn(client, base_url, tts_url, headers, **kwargs):
        return (50.0, 50.0, 100.0)

    class FastFakeEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setenv("LOCALAI_LLM_MODEL", "test-llm")
    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", fake_turn)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", FastFakeEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    # Speed up 0.16s sleep in bg_feeder so 50 chunks complete in <0.2s
    real_sleep = cal.asyncio.sleep
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        turns=2,
        min_chunks=50,
    )
    assert res["measurements"]["total_chunk_samples"] >= 50
    assert (
        res["measurements"]["chunk_samples"] + res["measurements"]["topup_chunk_samples"]
        == res["measurements"]["total_chunk_samples"]
    )


@pytest.mark.asyncio
async def test_calibration_feeder_exception_records_error_and_zero_streams(tmp_path, monkeypatch, capsys):
    """If bg_feeder raises, calibration must record status='error', admitted_streams=0, and print the exception."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    async def fake_turn(client, base_url, tts_url, headers, **kwargs):
        return (50.0, 50.0, 100.0)

    class CrashingEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(crash_on_feed_call=2)

    monkeypatch.setenv("LOCALAI_LLM_MODEL", "test-llm")
    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", fake_turn)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", CrashingEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    real_sleep = cal.asyncio.sleep
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        turns=2,
        min_chunks=50,
    )
    assert res["status"] == "error"
    assert res["passed"] is False
    assert res["admitted_streams"] == 0
    assert "EngineCrashedError" in res["error"]
    captured = capsys.readouterr()
    assert "EngineCrashedError" in captured.err


@pytest.mark.asyncio
async def test_calibration_tags_voice_turn_vs_topup_chunks(tmp_path, monkeypatch):
    """chunk_p50_ms and chunk_p95_ms must be computed only from chunks tagged during voice turns."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    real_sleep = cal.asyncio.sleep

    async def slow_turn(client, base_url, tts_url, headers, **kwargs):
        await real_sleep(0.03)
        return (15.0, 15.0, 30.0)

    class FastFakeEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setenv("LOCALAI_LLM_MODEL", "test-llm")
    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", slow_turn)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", FastFakeEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        turns=2,
        min_chunks=50,
    )
    m = res["measurements"]
    assert res["status"] in ("pass", "fail")
    assert m["chunk_samples"] > 0
    assert m["topup_chunk_samples"] > 0
    assert m["total_chunk_samples"] >= 50
    assert m["chunk_samples"] + m["topup_chunk_samples"] == m["total_chunk_samples"]


@pytest.mark.asyncio
async def test_engine_passes_engine_threads_and_worker_calls_set_concurrency(tmp_path):
    """ParakeetNativeEngine defaults engine_threads=4 on CPU-bound hosts and worker calls parakeet_capi_set_concurrency."""
    import json
    from services.streaming_bridge.engines.parakeet_worker import ParakeetWorkerBinding

    eng_cpu = ParakeetNativeEngine(is_cpu_bound=True)
    eng_gpu = ParakeetNativeEngine(is_cpu_bound=False)
    assert eng_cpu.engine_threads == 4
    assert eng_gpu.engine_threads is None

    # Verify load RPC includes engine_threads
    probe_worker = tmp_path / "threads_worker.py"
    probe_worker.write_text(textwrap.dedent("""
        import json, sys
        sys.stdout.write(json.dumps({"ready": True, "abi": 11, "pid": 1}) + "\\n")
        sys.stdout.flush()
        seen_threads = None
        for raw in sys.stdin:
            req = json.loads(raw)
            op = req.get("op")
            if op == "load":
                seen_threads = req.get("engine_threads")
                sys.stdout.write(json.dumps({"ok": True}) + "\\n")
            elif op == "open_stream":
                sys.stdout.write(json.dumps({"ok": True, "stream_id": "s1"}) + "\\n")
            elif op == "feed":
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": str(seen_threads), "eou": 1}}) + "\\n")
            elif op == "finalize":
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": "", "eou": 0}}) + "\\n")
            elif op == "shutdown":
                sys.stdout.write(json.dumps({"ok": True}) + "\\n")
                sys.stdout.flush()
                break
            sys.stdout.flush()
    """))
    eng = ParakeetNativeEngine(
        is_cpu_bound=True,
        engine_threads=4,
        worker_cmd_factory=lambda: ([sys.executable, str(probe_worker)], {}),
    )
    await eng.load("fake.gguf")
    sid = await eng.open_stream()
    res = await eng.feed(sid, b"\x00\x01" * 160)
    assert res.text_delta == "4"
    await eng.finalize(sid)
    await eng.close()

    # Verify ParakeetWorkerBinding.load invokes parakeet_capi_set_concurrency(ctx, 1, 4)
    from unittest.mock import MagicMock
    import ctypes

    fake_lib = MagicMock()
    fake_lib.parakeet_capi_abi_version.return_value = 11
    fake_lib.parakeet_capi_load.return_value = 12345
    fake_lib.parakeet_capi_set_concurrency.return_value = 0

    orig_cdll = ctypes.CDLL
    ctypes.CDLL = lambda path: fake_lib
    try:
        binding = ParakeetWorkerBinding("libparakeet.so", expected_abi=11)
        ctx = binding.load("fake.gguf", engine_threads=4)
        assert ctx == 12345
        fake_lib.parakeet_capi_set_concurrency.assert_called_once()
        args = fake_lib.parakeet_capi_set_concurrency.call_args[0]
        assert (args[0].value, args[1], args[2]) == (12345, 1, 4)
    finally:
        ctypes.CDLL = orig_cdll


@pytest.mark.asyncio
async def test_paused_mode_calibration_uses_scheduler_and_passes(tmp_path, monkeypatch):
    """Paused-mode calibration drives BridgeScheduler, records pause/catchup metrics, and admits host."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    real_sleep = cal.asyncio.sleep

    async def slow_turn(client, base_url, tts_url, headers, **kwargs):
        await real_sleep(0.02)
        return (10.0, 10.0, 20.0)

    class FastFakeEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setenv("LOCALAI_LLM_MODEL", "test-llm")
    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", slow_turn)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", FastFakeEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.002))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        turns=2,
        min_chunks=10,
        mode="paused",
    )
    assert res["calibration_mode"] == "paused"
    assert res["status"] == "pass"
    assert res["passed"] is True
    assert res["admitted_streams"] == 1
    m = res["measurements"]
    assert m["overflow_count"] == 0
    assert m["chunk_samples"] >= 10
    assert m["pause_duration_p50_ms"] > 0
    assert m["catchup_lag_p95_ms"] >= 0

    ok, _, _ = cal.is_host_calibrated_and_passing("parakeet-cpp-realtime_eou_120m-v1")
    assert ok is True


def test_paused_mode_calibration_fails_on_overflow():
    """Paused-mode pass rule must reject if any chunk overflowed the pause buffer."""
    from services.streaming_bridge.calibrate import evaluate_paused_pass_rule

    passed, admitted, reason = evaluate_paused_pass_rule(
        turns_completed=20,
        turns_target=20,
        base_med_ms=900.0,
        base_p95_ms=1900.0,
        stream_med_ms=910.0,
        stream_p95_ms=1920.0,
        chunk_p95_ms=25.0,
        catchup_lag_p95_ms=800.0,
        overflow_count=2,
    )
    assert passed is False
    assert admitted == 0
    assert "overflowed" in reason


@pytest.mark.asyncio
async def test_stream_only_mode_calibration(tmp_path, monkeypatch):
    """stream-only mode feeds WAV with pause_enabled=False, no LLM/TTS turns, and reports chunk stats + transcript."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    real_sleep = cal.asyncio.sleep

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("run_voice_turn must not be called in stream-only mode")

    class FastFakeEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", fail_if_called)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", FastFakeEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        mode="stream-only",
        wav_path="tests/fixtures/audio/quiet_normal_speech.wav",
    )
    assert res["calibration_mode"] == "stream-only"
    assert res["status"] == "pass"
    assert res["passed"] is True
    assert res["admitted_streams"] == 1
    m = res["measurements"]
    assert m["overflow_count"] == 0
    assert m["chunk_samples"] >= 30
    assert m["chunk_p50_ms"] >= 0
    assert 0 < m["chunk_p95_ms"] < 160.0
    assert "partly cloudy" in m["transcript"]


@pytest.mark.asyncio
async def test_stream_only_omp_threads_override(monkeypatch, tmp_path):
    """stream-only passes omp_threads / STREAMING_NATIVE_OMP_NUM_THREADS to ParakeetNativeEngine."""
    import asyncio
    from services.streaming_bridge import calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    real_sleep = asyncio.sleep
    seen_omp = []

    class CapturingEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            seen_omp.append(kwargs.get("omp_num_threads"))
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", CapturingEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    # 1. Default unset -> None (preserves OMP_NUM_THREADS=1 on cpu-bound hosts)
    monkeypatch.setattr(cal.settings, "STREAMING_NATIVE_OMP_NUM_THREADS", None)
    await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        mode="stream-only",
        wav_path="tests/fixtures/audio/quiet_normal_speech.wav",
    )

    # 2. Env/settings override
    monkeypatch.setattr(cal.settings, "STREAMING_NATIVE_OMP_NUM_THREADS", "4")
    await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        mode="stream-only",
        wav_path="tests/fixtures/audio/quiet_normal_speech.wav",
    )

    # 3. Explicit CLI omp_threads overrides settings
    await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        mode="stream-only",
        omp_threads=8,
        wav_path="tests/fixtures/audio/quiet_normal_speech.wav",
    )

    assert seen_omp == [None, "4", "8"]


def test_resolve_parakeet_library_prefers_cuda_over_cpu(monkeypatch, tmp_path):
    """resolve_parakeet_library prefers cuda13 > cuda12 > cpu and accepts dir or file env override."""
    import platform as plat
    from services.streaming_bridge.engines.parakeet_native import resolve_parakeet_library

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STREAMING_NATIVE_LIB_PATH", raising=False)
    monkeypatch.setattr(plat, "system", lambda: "Linux")

    cpu_lib = tmp_path / "backends" / "cpu-parakeet-cpp" / "lib" / "libparakeet.so"
    cuda12_lib = tmp_path / "backends" / "cuda12-parakeet-cpp" / "lib" / "libparakeet.so"
    cuda13_lib = tmp_path / "backends" / "cuda13-parakeet-cpp" / "lib" / "libparakeet.so"
    cpu_lib.parent.mkdir(parents=True, exist_ok=True)
    cpu_lib.write_bytes(b"cpu")
    assert resolve_parakeet_library() == str(cpu_lib.resolve())

    cuda12_lib.parent.mkdir(parents=True, exist_ok=True)
    cuda12_lib.write_bytes(b"cuda12")
    assert resolve_parakeet_library() == str(cuda12_lib.resolve())

    cuda13_lib.parent.mkdir(parents=True, exist_ok=True)
    cuda13_lib.write_bytes(b"cuda13")
    assert resolve_parakeet_library() == str(cuda13_lib.resolve())

    # Directory override in STREAMING_NATIVE_LIB_PATH resolves to libparakeet.so inside it
    monkeypatch.setenv("STREAMING_NATIVE_LIB_PATH", str(cpu_lib.parent))
    assert resolve_parakeet_library() == str(cpu_lib.resolve())


def test_calibrate_dynamic_model_discovery(monkeypatch):
    """get_llm_model, get_stt_model, get_tts_voice resolve CLI > env > live API."""
    from services.streaming_bridge import calibrate as cal

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url, timeout=5.0):
        if url.endswith("/v1/models") and "8080" in url:
            return FakeResp(200, {"data": [
                {"id": "parakeet-cpp-realtime-scene"},
                {"id": "llama-3.2-1b-instruct:q4_k_m"},
            ]})
        if url.endswith("/v1/voices"):
            return FakeResp(200, {"voices": [{"voice_id": "af_sky"}]})
        return FakeResp(404, {})

    monkeypatch.delenv("LOCALAI_LLM_MODEL", raising=False)
    monkeypatch.delenv("LOCALAI_STT_MODEL", raising=False)
    monkeypatch.delenv("LOCALTTS_VOICE", raising=False)
    monkeypatch.delenv("LOCAL_TTS_VOICE_ID", raising=False)
    monkeypatch.setattr(cal.httpx, "get", fake_get)

    assert cal.get_llm_model("http://127.0.0.1:8080") == "llama-3.2-1b-instruct:q4_k_m"
    assert cal.get_stt_model("http://127.0.0.1:8080") == "parakeet-cpp-realtime-scene"
    assert cal.get_tts_voice("http://127.0.0.1:8880") == "af_sky"

    # CLI overrides win
    assert cal.get_llm_model("http://127.0.0.1:8080", cli_override="mistral:7b") == "mistral:7b"
    assert cal.get_stt_model("http://127.0.0.1:8080", cli_override="parakeet-eou") == "parakeet-eou"
    assert cal.get_tts_voice("http://127.0.0.1:8880", cli_override="bf_emma") == "bf_emma"


@pytest.mark.asyncio
async def test_calibration_prints_summary_and_verdict(tmp_path, monkeypatch, capsys):
    """Calibration prints CALIBRATION RESULTS and CALIBRATION VERDICT to stdout."""
    import services.streaming_bridge.calibrate as cal
    from services.streaming_bridge.engines.fake_engine import FakeStreamingEngine

    real_sleep = cal.asyncio.sleep

    async def fake_turn(client, base_url, tts_url, headers, **kwargs):
        return (20.0, 15.0, 35.0)

    class FastFakeEngine(FakeStreamingEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(feed_latency_s=0.0, finalize_latency_s=0.0)

    monkeypatch.setenv("LOCALAI_LLM_MODEL", "test-llm")
    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cal, "run_voice_turn", fake_turn)
    monkeypatch.setattr(cal, "ParakeetNativeEngine", FastFakeEngine)
    monkeypatch.setattr(cal, "resolve_parakeet_library", lambda: str(tmp_path / "libparakeet.so"))
    monkeypatch.setattr(cal, "inspect_host_service_threads", lambda: [])
    monkeypatch.setattr(cal.asyncio, "sleep", lambda s: real_sleep(0.001))

    res = await cal.run_calibration(
        model="parakeet-cpp-realtime_eou_120m-v1",
        model_path="fake.gguf",
        turns=2,
        min_chunks=10,
    )
    out = capsys.readouterr().out
    assert "CALIBRATION RESULTS" in out
    assert "CALIBRATION VERDICT:" in out
    assert "chunk_p95:" in out
    assert res["measurements"]["llm_median_ms"] == 20.0
    assert res["measurements"]["tts_median_ms"] == 15.0


def test_parakeet_scene_model_eligible_for_native_streaming(tmp_path, monkeypatch):
    """parakeet-cpp-realtime-scene is eligible for native :8089 streaming when calibrated."""
    from app.services import streaming_bridge_client as sbc
    from services.streaming_bridge import calibrate as cal

    models_dir = tmp_path / "models"
    gguf = models_dir / "parakeet-cpp" / "realtime-scene.gguf"
    gguf.parent.mkdir(parents=True, exist_ok=True)
    gguf.write_bytes(b"gguf")
    (models_dir / "parakeet-cpp-realtime-scene.yaml").write_text(
        "backend: parakeet-cpp\nname: parakeet-cpp-realtime-scene\n# optional diarization_model note\nparameters:\n  model: parakeet-cpp/realtime-scene.gguf\n"
    )

    monkeypatch.setattr(sbc.settings, "LOCALAI_MODELS_PATH", str(models_dir))
    monkeypatch.setattr(sbc.settings, "STT_STREAM_NATIVE_ENABLED", True)
    monkeypatch.setattr(sbc.settings, "STREAMING_BRIDGE_INTERNAL_TOKEN", "tok-test")
    monkeypatch.setattr(cal, "is_host_calibrated_and_passing", lambda m: (True, "ok", {"admitted_streams": 1}))

    assert sbc.is_native_parakeet_eligible("parakeet-cpp-realtime-scene") is True
    meta = sbc.resolve_stt_streaming_metadata("parakeet-cpp-realtime-scene")
    assert meta["streaming_mode"] == "native"
    assert meta["streaming_backend"] == "parakeet_native"
    assert "ws_stream_native" in meta["transports"]

    # Never raises even on invalid/unexpected inputs or resolver failures
    assert sbc.is_native_parakeet_eligible(None) is False
    assert sbc.is_native_parakeet_eligible("") is False
    assert sbc.is_native_parakeet_eligible("nonexistent-model") is False
    monkeypatch.setattr(sbc, "_find_parakeet_yaml_config", lambda m: (_ for _ in ()).throw(RuntimeError("boom")))
    assert sbc.is_native_parakeet_eligible("parakeet-cpp-realtime-scene") is False


def test_models_endpoint_with_real_yaml_files(tmp_path, monkeypatch):
    """Simulate pod environment with actual model YAML and GGUF files and call GET /v1/models."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.config import settings
    from app.services import streaming_bridge_client as sbc
    from app.services.model_registry import model_registry
    from services.streaming_bridge import calibrate as cal

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "parakeet-cpp-realtime-scene.yaml").write_text(
        "backend: parakeet-cpp\nknown_usecases:\n  - transcript\n"
        "name: parakeet-cpp-realtime-scene\nparameters:\n  model: parakeet-cpp/realtime_eou_120m-v1-f16.gguf\n"
    )
    gguf_dir = models_dir / "parakeet-cpp"
    gguf_dir.mkdir()
    (gguf_dir / "realtime_eou_120m-v1-f16.gguf").write_bytes(b"\x00")
    (models_dir / "sherpa-onnx-streaming-zipformer-en-20M-2023-02-17.yaml").write_text(
        "backend: sherpa-onnx\nname: sherpa-onnx-streaming-zipformer-en-20M-2023-02-17\n"
        "parameters:\n  model: sherpa-onnx/streaming-zipformer-en-20M-2023-02-17.onnx\n"
    )

    monkeypatch.setattr(settings, "LOCALAI_MODELS_PATH", str(models_dir))
    monkeypatch.setattr(settings, "STT_STREAM_NATIVE_ENABLED", True)
    monkeypatch.setattr(settings, "STREAMING_BRIDGE_INTERNAL_TOKEN", "tok-pod")
    monkeypatch.setattr(cal, "is_host_calibrated_and_passing", lambda m: (True, "ok", {"admitted_streams": 1}))

    assert sbc.is_native_parakeet_eligible("parakeet-cpp-realtime-scene") is True
    assert sbc.is_native_parakeet_eligible("sherpa-onnx-streaming-zipformer-en-20M-2023-02-17") is False

    async def fake_scan_localai():
        meta = sbc.resolve_stt_streaming_metadata("parakeet-cpp-realtime-scene", engine="localai", runtime="parakeet.cpp")
        return [{
            "id": "parakeet-cpp-realtime-scene",
            "display_name": "parakeet-cpp-realtime-scene",
            "task": "stt",
            "kind": "streaming",
            "engine": "localai",
            "runtime": "parakeet.cpp",
            "installed": True,
            "available": True,
            **meta,
        }]

    async def fake_empty():
        return []

    model_registry.invalidate_cache()
    monkeypatch.setattr(model_registry, "scan_localai_models", fake_scan_localai)
    monkeypatch.setattr(model_registry, "scan_streaming_stt_models", fake_empty)
    monkeypatch.setattr(model_registry, "scan_local_tts_models", fake_empty)

    with TestClient(app) as client:
        r = client.get("/v1/models?task=stt", headers={"Authorization": f"Bearer {settings.ADMIN_API_KEY}"})
        assert r.status_code == 200
        items = r.json()["data"]
        assert any(m["id"] == "parakeet-cpp-realtime-scene" and m["streaming_backend"] == "parakeet_native" for m in items)


def test_gallery_models_endpoint_with_eligible_parakeet(tmp_path, monkeypatch):
    """GET /v1/gallery/models handles eligible parakeet-cpp-realtime-scene without TypeError."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api import gallery as gal
    from app.core.config import settings
    from services.streaming_bridge import calibrate as cal

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "parakeet-cpp-realtime-scene.yaml").write_text(
        "backend: parakeet-cpp\nname: parakeet-cpp-realtime-scene\n"
        "parameters:\n  model: parakeet-cpp/realtime_eou_120m-v1-f16.gguf\n"
    )
    gguf_dir = models_dir / "parakeet-cpp"
    gguf_dir.mkdir()
    (gguf_dir / "realtime_eou_120m-v1-f16.gguf").write_bytes(b"\x00")

    monkeypatch.setattr(settings, "LOCALAI_MODELS_PATH", str(models_dir))
    monkeypatch.setattr(settings, "STT_STREAM_NATIVE_ENABLED", True)
    monkeypatch.setattr(settings, "STREAMING_BRIDGE_INTERNAL_TOKEN", "tok-pod")
    monkeypatch.setattr(cal, "is_host_calibrated_and_passing", lambda m: (True, "ok", {"admitted_streams": 1}))

    async def fake_installed():
        return {"stt": [], "llm": [], "tts": []}

    async def fake_available(force_refresh=False, raise_on_error=False):
        return [{
            "name": "parakeet-cpp-realtime-scene",
            "tags": ["asr", "transcript"],
            "known_usecases": ["transcript"],
        }]

    monkeypatch.setattr(gal, "get_installed_models_data", fake_installed)
    monkeypatch.setattr(gal, "fetch_localai_available_models", fake_available)

    with TestClient(app) as client:
        r = client.get("/v1/gallery/models?category=stt", headers={"Authorization": f"Bearer {settings.ADMIN_API_KEY}"})
        assert r.status_code == 200
        models = r.json()["models"]
        match = [m for m in models if m["id"] == "parakeet-cpp-realtime-scene"]
        assert len(match) == 1
        assert match[0]["streaming_backend"] == "parakeet_native"
        assert "ws_stream_native" in match[0]["transports"]


def test_ghost_install_status_and_models_reload_alias(tmp_path, monkeypatch):
    """Ghost entries (YAML without weight file) report install_status='incomplete' and /v1/models/reload works."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api import gallery as gal
    from app.core.config import settings

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "parakeet-cpp-realtime_eou_120m-v1.yaml").write_text(
        "backend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/missing.gguf\n"
    )
    (models_dir / "parakeet-cpp-realtime-scene.yaml").write_text(
        "backend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/present.gguf\n"
    )
    gguf_dir = models_dir / "parakeet-cpp"
    gguf_dir.mkdir()
    (gguf_dir / "present.gguf").write_bytes(b"\x00")

    monkeypatch.setattr(settings, "LOCALAI_MODELS_PATH", str(models_dir))

    assert gal.detect_model_install_status("parakeet-cpp-realtime_eou_120m-v1", installed_flag=True) == "incomplete"
    assert gal.detect_model_install_status("parakeet-cpp-realtime-scene", installed_flag=True) == "installed"

    with TestClient(app) as client:
        r = client.post("/v1/models/reload", headers={"Authorization": f"Bearer {settings.ADMIN_API_KEY}"})
        assert r.status_code == 200


def test_resolve_gguf_multi_path_and_diarization_filter(tmp_path, monkeypatch):
    """resolve_streaming_model_gguf finds GGUF via models/-prefixed or bare paths and rejects diarization."""
    from services.streaming_bridge.model_resolver import ModelResolutionError, resolve_streaming_model_gguf
    from app.services.streaming_bridge_client import is_native_parakeet_eligible

    models_dir = tmp_path / "models"
    gguf_dir = models_dir / "parakeet-cpp"
    gguf_dir.mkdir(parents=True)
    eou_gguf = gguf_dir / "realtime_eou_120m-v1-f16.gguf"
    tdt_gguf = gguf_dir / "tdt-0.6b-v2-f16.gguf"
    eou_gguf.write_bytes(b"eou")
    tdt_gguf.write_bytes(b"tdt")

    # Case 1: bare filename in YAML
    (models_dir / "parakeet-cpp-realtime_eou_120m-v1.yaml").write_text(
        "backend: parakeet-cpp\nparameters:\n  model: realtime_eou_120m-v1-f16.gguf\n"
    )
    # Case 2: models/-prefixed path in YAML
    (models_dir / "parakeet-cpp-tdt-0.6b-v2.yaml").write_text(
        "backend: parakeet-cpp\nparameters:\n  model: models/parakeet-cpp/tdt-0.6b-v2-f16.gguf\n"
    )
    # Case 3: diarization model rejected
    (models_dir / "parakeet-cpp-nemotron-3-diarization-speakers.yaml").write_text(
        "backend: parakeet-cpp\nparameters:\n  model: parakeet-cpp/nemotron-3-diarization-q8_0.gguf\n"
    )
    (gguf_dir / "nemotron-3-diarization-q8_0.gguf").write_bytes(b"diar")

    monkeypatch.setenv("LOCALAI_MODELS_PATH", str(models_dir))
    assert resolve_streaming_model_gguf("parakeet-cpp-realtime_eou_120m-v1", models_dir=models_dir) == str(eou_gguf.resolve())
    assert resolve_streaming_model_gguf("parakeet-cpp-tdt-0.6b-v2", models_dir=models_dir) == str(tdt_gguf.resolve())
    assert is_native_parakeet_eligible("parakeet-cpp-nemotron-3-diarization-speakers") is False
    with pytest.raises(ModelResolutionError):
        resolve_streaming_model_gguf("parakeet-cpp-nemotron-3-diarization-speakers", models_dir=models_dir)


@pytest.mark.asyncio
async def test_model_registry_embedding_guard_and_tightened_stt_keywords(tmp_path, monkeypatch):
    """Embedding/reranker models classify as 'embedding', not 'stt', even with 'nemotron' in name."""
    from unittest.mock import AsyncMock, MagicMock
    from app.services.model_registry import model_registry
    from app.core.config import settings

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "nemo-parakeet-tdt-0.6b.yaml").write_text(
        "backend: nemo-speech-cpp\nname: nemo-parakeet-tdt-0.6b\nparameters:\n  model: nemo/tdt.nemo\n"
    )
    monkeypatch.setattr(settings, "LOCALAI_MODELS_PATH", str(models_dir))

    sample_ids = [
        "nemotron-3-embed-1b-q4",
        "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
        "parakeet-cpp-realtime-scene",
        "nemo-parakeet-tdt-0.6b",
        "llama-3.2-1b-instruct:q4_k_m",
        "mxbai-embed-large-v1-q4",
        "qwen3-vl-reranker-8b",
        "wemm-embedding-2b",
    ]

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            if url.endswith("/system"):
                return FakeResp(200, {"backends": ["parakeet-cpp", "nemo-speech-cpp", "llama-cpp"], "loaded_models": []})
            if url.endswith("/v1/models/capabilities"):
                return FakeResp(200, {"data": []})
            if url.endswith("/v1/models"):
                return FakeResp(200, {"data": [{"id": mid} for mid in sample_ids]})
            return FakeResp(404, {})

    import app.services.model_registry as mr_mod
    monkeypatch.setattr(mr_mod.httpx, "AsyncClient", lambda *a, **kw: FakeClient())

    scanned = await model_registry.scan_localai_models()
    by_id = {m["id"]: m for m in scanned}

    assert by_id["nemotron-3-embed-1b-q4"]["task"] == "embedding"
    assert by_id["mxbai-embed-large-v1-q4"]["task"] == "embedding"
    assert by_id["qwen3-vl-reranker-8b"]["task"] == "embedding"
    assert by_id["wemm-embedding-2b"]["task"] == "embedding"
    assert by_id["parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"]["task"] == "stt"
    assert by_id["parakeet-cpp-realtime-scene"]["task"] == "stt"
    assert by_id["nemo-parakeet-tdt-0.6b"]["task"] == "stt"
    assert by_id["nemo-parakeet-tdt-0.6b"]["runtime"] == "nemo-speech-cpp"
    assert by_id["llama-3.2-1b-instruct:q4_k_m"]["task"] == "llm"


def test_family_aware_calibration_admits_parakeet_cpp_siblings(tmp_path, monkeypatch):
    """Passing calibration for one parakeet-cpp model admits sibling parakeet-cpp models on same host."""
    import json
    from services.streaming_bridge import calibrate as cal

    monkeypatch.setattr(cal, "DATA_DIR", tmp_path)
    fp = cal.get_host_fingerprint()["fingerprint"]
    cal_file = tmp_path / f"bridge_calibration_{fp}_parakeet-cpp-realtime-scene.json"
    cal_file.write_text(json.dumps({
        "model": "parakeet-cpp-realtime-scene",
        "host": {"fingerprint": fp},
        "passed": True,
        "admitted_streams": 1,
    }))

    for mid in (
        "parakeet-cpp-realtime-scene",
        "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
        "parakeet-cpp-realtime_eou_120m-v1",
        "parakeet-cpp-tdt-0.6b-v2",
    ):
        ok, reason, _ = cal.is_host_calibrated_and_passing(mid)
        assert ok is True, f"Expected {mid} to pass via family calibration, got: {reason}"

    ok_nemo, _, _ = cal.is_host_calibrated_and_passing("nemo-parakeet-tdt-0.6b")
    assert ok_nemo is False


def test_models_filter_by_backend_and_streaming_mode(monkeypatch):
    """GET /v1/models supports ?backend= and ?streaming_mode= combined with ?task=."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.config import settings
    from app.services.model_registry import model_registry

    sample = [
        {
            "id": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            "display_name": "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            "task": "stt",
            "kind": "streaming",
            "engine": "localai",
            "runtime": "parakeet.cpp",
            "backend": "parakeet-cpp",
            "streaming_mode": "native",
            "streaming_backend": "parakeet_native",
            "transports": ["batch_http", "ws_stream_native"],
            "installed": True,
            "available": True,
        },
        {
            "id": "nemo-parakeet-tdt-0.6b",
            "display_name": "nemo-parakeet-tdt-0.6b",
            "task": "stt",
            "kind": "batch",
            "engine": "localai",
            "runtime": "nemo-speech-cpp",
            "backend": "nemo-speech-cpp",
            "streaming_mode": "none",
            "streaming_backend": None,
            "transports": ["batch_http"],
            "installed": True,
            "available": True,
        },
        {
            "id": "sherpa-onnx-streaming-zipformer-en-20M",
            "display_name": "Sherpa Zipformer",
            "task": "stt",
            "kind": "streaming",
            "engine": "streaming-stt",
            "runtime": "sherpa-onnx",
            "backend": "sherpa-onnx",
            "streaming_mode": "native",
            "streaming_backend": "sherpa",
            "transports": ["ws_stream_native"],
            "installed": True,
            "available": True,
        },
    ]

    model_registry.invalidate_cache()
    monkeypatch.setattr(model_registry, "scan_localai_models", lambda: __import__("asyncio").sleep(0, result=[sample[0], sample[1]]))
    monkeypatch.setattr(model_registry, "scan_streaming_stt_models", lambda: __import__("asyncio").sleep(0, result=[sample[2]]))
    monkeypatch.setattr(model_registry, "scan_local_tts_models", lambda: __import__("asyncio").sleep(0, result=[]))

    headers = {"Authorization": f"Bearer {settings.ADMIN_API_KEY}"}
    with TestClient(app) as client:
        r_par = client.get("/v1/models?backend=parakeet-cpp", headers=headers)
        assert r_par.status_code == 200
        assert [m["id"] for m in r_par.json()["data"]] == ["parakeet-cpp-nemotron-3.5-asr-streaming-0.6b"]
        assert r_par.json()["data"][0]["backend"] == "parakeet-cpp"

        r_nat = client.get("/v1/models?streaming_mode=native", headers=headers)
        assert r_nat.status_code == 200
        assert {m["id"] for m in r_nat.json()["data"]} == {
            "parakeet-cpp-nemotron-3.5-asr-streaming-0.6b",
            "sherpa-onnx-streaming-zipformer-en-20M",
        }

        r_comb = client.get("/v1/models?task=stt&streaming_mode=native", headers=headers)
        assert r_comb.status_code == 200
        assert all(m["task"] == "stt" and m["streaming_mode"] == "native" for m in r_comb.json()["data"])
