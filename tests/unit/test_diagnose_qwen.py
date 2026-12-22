"""Unit tests for scripts.diagnose_qwen (no network or GPU required)."""

from scripts.diagnose_qwen import (
    find_kokoro_voice_prefixes,
    has_kokoro_default_in_models_py,
    parse_local_tts_ports,
)


def test_has_kokoro_default_in_models_py():
    buggy = '''
class VoiceSettings(BaseModel):
    speed: float = 1.0

class TTSRequest(BaseModel):
    text: str
    model_id: str = "kokoro"
    voice_settings: VoiceSettings | None = None
'''
    fixed = '''
class TTSRequest(BaseModel):
    text: str
    model_id: str
    voice_settings: VoiceSettings | None = None
'''
    assert has_kokoro_default_in_models_py(buggy) is True
    assert has_kokoro_default_in_models_py(fixed) is False


def test_parse_local_tts_ports():
    ps_out = """
  PID ARGS
  101 /usr/bin/python -m app.main
  202 /agent/local-tts/.venv/bin/local-tts server --host 127.0.0.1 --port 8880 --disable-pocket
  303 /agent/local-tts/.venv/bin/python -m local_tts server --port=8881
"""
    assert parse_local_tts_ports(ps_out) == [(202, 8880), (303, 8881)]


def test_find_kokoro_voice_prefixes():
    assert find_kokoro_voice_prefixes(["ryan", "aiden", "ono_anna"]) == []
    assert find_kokoro_voice_prefixes(["af_heart", "ryan", "bm_lewis"]) == ["af_heart", "bm_lewis"]
