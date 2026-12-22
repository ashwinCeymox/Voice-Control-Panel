"""Unit tests for scripts.bench_omnivoice (no network or GPU required)."""

from scripts.bench_omnivoice import compute_compare_verdict, find_omnivoice_entry


def test_find_omnivoice_entry_case_insensitive():
    reg = {
        "vits-piper-en_US-lessac-medium": {"model_type": "piper", "port": 8891},
        "OmniVoice": {"hf_repo": "k2-fsa/OmniVoice", "model_type": "omnivoice", "port": 8890},
    }
    name, entry = find_omnivoice_entry(reg)
    assert name == "OmniVoice"
    assert entry is not None and entry["port"] == 8890

    assert find_omnivoice_entry({}) == (None, None)


def test_compute_compare_verdict_rules():
    # 1. Fork >= 20% faster on both languages + flex_attention -> fork wins
    pypi = {"languages": {"en": {"median_sec": 2.0}, "ml": {"median_sec": 3.0}}}
    fork_fast = {
        "attn_implementation": "flex_attention",
        "languages": {"en": {"median_sec": 1.4}, "ml": {"median_sec": 2.1}},
    }
    verdict, rows, warnings = compute_compare_verdict(pypi, fork_fast)
    assert verdict.startswith("fork wins")
    assert warnings == []
    assert rows[0]["change_pct"] == -30.0

    # 2. Under 10% difference + non-flex attention -> noise, keep pypi + warning
    fork_noise = {
        "attn_implementation": "sdpa",
        "languages": {"en": {"median_sec": 1.92}, "ml": {"median_sec": 2.88}},
    }
    verdict2, _, warnings2 = compute_compare_verdict(pypi, fork_noise)
    assert verdict2.startswith("noise, keep pypi")
    assert len(warnings2) == 1
    assert "flex_attention" in warnings2[0]

    # 3. Slower -> keep pypi
    fork_slow = {
        "attn_implementation": "flex_attention",
        "languages": {"en": {"median_sec": 2.5}, "ml": {"median_sec": 2.8}},
    }
    verdict3, _, _ = compute_compare_verdict(pypi, fork_slow)
    assert verdict3.startswith("keep pypi")
