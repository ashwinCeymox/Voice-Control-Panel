"""Unit tests for OmniVoice voice bank profiles, prompt LRU cache, deterministic flag, and CLI."""

import json
from pathlib import Path
import wave

from httpx import ASGITransport, AsyncClient
import numpy as np
import pytest

from tools.load_tts import cli, voice_bank
from tools.load_tts.backends import pytorch_server as ps


def _write_test_wav(path: Path, sample_rate: int = 44100, channels: int = 2, duration_s: float = 4.0) -> None:
    n_frames = int(sample_rate * duration_s)
    samples = np.zeros((n_frames, channels), dtype=np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def test_validate_profile_id_and_resample(tmp_path: Path):
    assert voice_bank.validate_profile_id("ml_female-1") == "ml_female-1"
    for bad in ("../evil", "Upper", "with space", "a/b", ""):
        with pytest.raises(ValueError):
            voice_bank.validate_profile_id(bad)

    src = tmp_path / "in.wav"
    dst = tmp_path / "out.wav"
    _write_test_wav(src, sample_rate=44100, channels=2, duration_s=4.0)
    dur = voice_bank.resample_wav_to_24k_mono(src, dst)
    assert 3.9 <= dur <= 4.1
    with wave.open(str(dst), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 24000


def test_voice_cli_import_list_save_remove(tmp_path: Path, monkeypatch, capsys):
    voices_root = tmp_path / "voices"
    monkeypatch.setattr(voice_bank, "VOICES_ROOT", voices_root)
    monkeypatch.setattr(cli, "VOICES_ROOT", voices_root)
    monkeypatch.setattr(
        cli,
        "get_profile_dir",
        lambda pid: voice_bank.get_profile_dir(pid, voices_root=voices_root),
    )
    monkeypatch.setattr(
        cli,
        "list_bank_profiles",
        lambda: voice_bank.list_bank_profiles(voices_root=voices_root),
    )

    src = tmp_path / "recorded.wav"
    _write_test_wav(src, sample_rate=16000, channels=1, duration_s=5.0)
    assert (
        cli.main(
            [
                "voice",
                "import",
                "ml_speaker",
                "--wav",
                str(src),
                "--text",
                "Namaskaram",
                "--language",
                "ml",
                "--gender",
                "female",
            ]
        )
        == 0
    )
    assert (voices_root / "ml_speaker" / "ref.wav").is_file()
    assert (voices_root / "ml_speaker" / "ref.txt").read_text(encoding="utf-8").strip() == "Namaskaram"

    assert cli.main(["voice", "list"]) == 0
    assert "profile:ml_speaker" in capsys.readouterr().out

    assert cli.main(["voice", "remove", "ml_speaker"]) == 0
    assert not (voices_root / "ml_speaker").exists()


@pytest.mark.asyncio
async def test_profile_prompt_lru_cache_and_deterministic(tmp_path: Path, monkeypatch):
    voices_root = tmp_path / "voices"
    pdir = voices_root / "asha_ml"
    pdir.mkdir(parents=True)
    _write_test_wav(pdir / "ref.wav", sample_rate=24000, channels=1, duration_s=5.0)
    (pdir / "ref.txt").write_text("Test transcript", encoding="utf-8")
    (pdir / "meta.json").write_text(
        json.dumps({"name": "Asha ML", "language": "ml", "gender": "female", "source": "designed"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(ps, "VOICES_ROOT", voices_root)
    monkeypatch.setattr(ps, "list_bank_profiles", lambda: voice_bank.list_bank_profiles(voices_root))

    ps._prompt_cache.clear()
    prompt_builds = []
    gen_calls = []

    class FakeOmniProfile:
        def create_voice_clone_prompt(self, ref_audio, ref_text):
            prompt_builds.append((ref_audio, ref_text))
            return {"prompt_for": ref_text, "count": len(prompt_builds)}

        def generate(self, text, voice_clone_prompt=None, language=None, position_temperature=5.0, class_temperature=0.0):
            gen_calls.append(
                {
                    "text": text,
                    "voice_clone_prompt": voice_clone_prompt,
                    "language": language,
                    "position_temperature": position_temperature,
                    "class_temperature": class_temperature,
                }
            )
            return [np.zeros((1, 2400), dtype=np.float32)]

    ps.model = FakeOmniProfile()
    ps.MODEL_NAME = "omnivoice"

    transport = ASGITransport(app=ps.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        vr = await client.get("/v1/voices")
        assert vr.status_code == 200
        prof = next(v for v in vr.json()["voices"] if v["voice_id"] == "profile:asha_ml")
        assert prof["category"] == "profile"
        assert prof["gender"] == "female"
        assert prof["language"] == "ml"

        # First call builds prompt; second reuses cached prompt
        r1 = await client.post(
            "/v1/audio/speech",
            json={"input": "Sentence 1", "voice": "profile:asha_ml", "language": "ml", "response_format": "pcm"},
        )
        r2 = await client.post(
            "/v1/audio/speech",
            json={
                "input": "Sentence 2",
                "voice": "profile:asha_ml",
                "language": "ml",
                "deterministic": True,
                "response_format": "pcm",
            },
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert len(prompt_builds) == 1
        assert gen_calls[0]["voice_clone_prompt"]["count"] == 1
        assert gen_calls[1]["voice_clone_prompt"]["count"] == 1
        assert gen_calls[0]["position_temperature"] == 5.0
        assert gen_calls[1]["position_temperature"] == 0.0
        assert gen_calls[1]["class_temperature"] == 0.0
