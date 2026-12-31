#!/usr/bin/env python3
"""Indic Parler-TTS: streaming test. Saves WAVs to frontend/dist/_spike/."""
import sys, threading, time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from parler_tts import ParlerTTSForConditionalGeneration, ParlerTTSStreamer
from transformers import AutoTokenizer, set_seed

REPO = "ai4bharat/indic-parler-tts"
OUT = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "_spike"
STYLE = ("{} speaks in a friendly, conversational tone at a moderate pace, "
         "in a close recording with very clear audio and no background noise.")
LINES = [
    ("ml_greet", "ml", "\u0d39\u0d3e\u0d2f\u0d4d, \u0d38\u0d41\u0d16\u0d2e\u0d3e\u0d23\u0d4b? \u0d36\u0d30\u0d3f, \u0d28\u0d2e\u0d41\u0d15\u0d4d\u0d15\u0d4d \u0d24\u0d41\u0d1f\u0d19\u0d4d\u0d19\u0d3e\u0d02."),
    ("ml_react", "ml", "\u0d13, \u0d05\u0d24\u0d4d \u0d15\u0d4a\u0d33\u0d4d\u0d33\u0d3e\u0d2e\u0d32\u0d4d\u0d32\u0d4b! \u0d05\u0d2a\u0d4d\u0d2a\u0d4b\u0d7e, \u0d05\u0d24\u0d3f\u0d7d \u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d7e \u0d28\u0d47\u0d30\u0d3f\u0d1f\u0d4d\u0d1f \u0d0f\u0d31\u0d4d\u0d31\u0d35\u0d41\u0d02 \u0d35\u0d32\u0d3f\u0d2f \u0d2c\u0d41\u0d26\u0d4d\u0d27\u0d3f\u0d2e\u0d41\u0d1f\u0d4d\u0d1f\u0d4d \u0d0e\u0d28\u0d4d\u0d24\u0d3e\u0d2f\u0d3f\u0d30\u0d41\u0d28\u0d4d\u0d28\u0d41?"),
    ("mix_proj", "ml", "\u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 last project-\u0d28\u0d46 \u0d15\u0d41\u0d31\u0d3f\u0d1a\u0d4d\u0d1a\u0d4d \u0d12\u0d28\u0d4d\u0d28\u0d4d \u0d2a\u0d31\u0d2f\u0d3e\u0d2e\u0d4b? Team-\u0d7d \u0d0e\u0d24\u0d4d\u0d30 \u0d2a\u0d47\u0d7c \u0d09\u0d23\u0d4d\u0d1f\u0d3e\u0d2f\u0d3f\u0d30\u0d41\u0d28\u0d4d\u0d28\u0d41?"),
    ("en_react", "en", "Oh nice, that sounds interesting! So, um, how did you handle it when things went wrong?"),
]


def load(repo):
    model = ParlerTTSForConditionalGeneration.from_pretrained(repo, torch_dtype=torch.bfloat16).to("cuda")
    model.audio_encoder.to(torch.float32)  # full precision for the sound decoder
    tok = AutoTokenizer.from_pretrained(repo)
    dtok = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)
    return model, tok, dtok


def speak(model, tok, dtok, text, voice, chunk_s=0.4):
    """Stream one line. Returns (audio, first_audio_s, total_s, longest_stall_s)."""
    dev = model.device
    d = dtok(STYLE.format(voice), return_tensors="pt").to(dev)
    p = tok(text, return_tensors="pt").to(dev)
    steps = max(int(model.audio_encoder.config.frame_rate * chunk_s), model.decoder.num_codebooks + 6)
    streamer = ParlerTTSStreamer(model, device=dev, play_steps=steps, timeout=120)
    err = []

    def run():
        try:
            model.generate(input_ids=d.input_ids, attention_mask=d.attention_mask,
                           prompt_input_ids=p.input_ids, prompt_attention_mask=p.attention_mask,
                           streamer=streamer, do_sample=True, temperature=1.0, min_new_tokens=10)
        except Exception as e:
            err.append(e)
            streamer.audio_queue.put(None)

    sr = model.config.sampling_rate
    set_seed(42)
    t0 = time.perf_counter()
    th = threading.Thread(target=run)
    th.start()
    parts, first, played, stall = [], None, 0.0, 0.0
    for a in streamer:
        if a.size == 0:
            continue
        now = time.perf_counter() - t0
        if first is None:
            first = now
        else:
            stall = max(stall, (now - first) - played)
        played += a.size / sr
        parts.append(a)
    total = time.perf_counter() - t0
    th.join()
    if err:
        raise err[0]
    if not parts:
        raise RuntimeError("no audio")
    return np.concatenate(parts), first, total, max(stall, 0.0)


def main():
    voices_ml = ["Anjali", "Harish"]
    voices_en = ["Mary", "Thoma", "Anjali"]  # Anjali in English: same voice for both languages?
    print("GPU:", torch.cuda.get_device_name(0))
    model, tok, dtok = load(REPO)
    speak(model, tok, dtok, "Hello, this is a warm up.", "Mary")
    OUT.mkdir(exist_ok=True)  # fails clearly if frontend/dist is missing
    for old in OUT.glob("*.wav"):
        old.unlink()
    names, sr = [], model.config.sampling_rate
    print(f"{'clip':34s} {'first':>7s} {'audio':>7s} {'total':>7s} {'RTF':>5s} {'stall':>6s}")
    for i, (lid, lang, text) in enumerate(LINES, 1):
        for v in (voices_en if lang == "en" else voices_ml):
            name = f"{i:02d}_{lid}_{v}.wav"
            try:
                a, first, total, stall = speak(model, tok, dtok, text, v)
            except Exception as e:
                print(f"FAIL {name}: {type(e).__name__}: {e}")
                continue
            sf.write(OUT / name, a, sr, subtype="PCM_16")
            names.append(name)
            dur = len(a) / sr
            print(f"{name:34s} {first*1000:5.0f}ms {dur:6.2f}s {total:6.2f}s {total/dur:5.2f} {stall*1000:4.0f}ms")
    (OUT / "index.txt").write_text("\n".join(names) + "\n")
    print(f"\nPeak GPU memory: {torch.cuda.max_memory_reserved()/1e9:.1f} GB")
    print(f"{len(names)} clips saved to {OUT}/")
    return 0 if names else 1


if __name__ == "__main__":
    sys.exit(main())
