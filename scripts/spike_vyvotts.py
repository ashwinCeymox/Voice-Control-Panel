#!/usr/bin/env python3
"""
Phase 1 Spike: Evaluate Praha-Labs/Qwen3-TTS-Malayalam (VyvoTTS Qwen3 0.6B + SNAC 24kHz).

VyvoTTS is an Orpheus-style LLM TTS built on Qwen3-0.6B that emits interleaved
SNAC audio tokens (7 tokens per frame, codebook size 4096). It is NOT compatible
with the `qwen_tts` package or local-tts's `qwen` engine.

Pod setup (run with system Python; protects existing torch/torchaudio):
    pip install --no-deps snac einops
    python3 scripts/spike_vyvotts.py

Outputs 24 kHz 16-bit mono WAV files to /tmp/vyvo_spike/ and prints per-clip
generation time, audio duration, RTF, and streaming Time-To-First-Audio (TTFA).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import wave
from pathlib import Path
from typing import List, Optional

import numpy as np
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, LogitsProcessor, LogitsProcessorList
from transformers.generation.streamers import BaseStreamer

# ---------------------------------------------------------------------------
# VyvoTTS Qwen3 special token constants (vyvotts/configs/inference/qwen3.yaml)
# ---------------------------------------------------------------------------
TOKENIZER_LENGTH = 151669
START_OF_TEXT = 151643
END_OF_TEXT = 151645
START_OF_SPEECH = 151670     # TOKENIZER_LENGTH + 1
END_OF_SPEECH = 151671       # TOKENIZER_LENGTH + 2
START_OF_HUMAN = 151672      # TOKENIZER_LENGTH + 3
END_OF_HUMAN = 151673        # TOKENIZER_LENGTH + 4
START_OF_AI = 151674         # TOKENIZER_LENGTH + 5
END_OF_AI = 151675           # TOKENIZER_LENGTH + 6
PAD_TOKEN = 151676           # TOKENIZER_LENGTH + 7
AUDIO_TOKENS_START = 151679  # TOKENIZER_LENGTH + 10

CODES_PER_GROUP = 7
CODEBOOK_SIZE = 4096
SAMPLE_RATE = 24000

DEFAULT_MODEL = "Praha-Labs/Qwen3-TTS-Malayalam"
DEFAULT_SNAC = "hubertsiuzdak/snac_24khz"
DEFAULT_OUT_DIR = "/tmp/vyvo_spike"

# Test clips (ASCII-safe \u escapes for Malayalam)
TEST_CLIPS = [
    (
        "01_ml_short.wav",
        "Malayalam (short greeting)",
        "\u0d28\u0d2e\u0d38\u0d4d\u0d15\u0d3e\u0d30\u0d02, \u0d38\u0d41\u0d16\u0d2e\u0d3e\u0d23\u0d4b?",
    ),
    (
        "02_ml_medium.wav",
        "Malayalam (medium interview question)",
        (
            "\u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 \u0d2e\u0d41\u0d7b "
            "\u0d1c\u0d4b\u0d32\u0d3f\u0d2f\u0d3f\u0d32\u0d46 \u0d0f\u0d31\u0d4d\u0d31\u0d35\u0d41\u0d02 "
            "\u0d35\u0d32\u0d3f\u0d2f \u0d35\u0d46\u0d32\u0d4d\u0d32\u0d41\u0d35\u0d3f\u0d33\u0d3f "
            "\u0d0e\u0d28\u0d4d\u0d24\u0d3e\u0d2f\u0d3f\u0d30\u0d41\u0d28\u0d4d\u0d28\u0d41?"
        ),
    ),
    (
        "03_ml_long.wav",
        "Malayalam (long 2-sentence turn)",
        (
            "\u0d07\u0d28\u0d4d\u0d28\u0d24\u0d4d\u0d24\u0d46 \u0d05\u0d2d\u0d3f\u0d2e\u0d41\u0d16\u0d24\u0d4d\u0d24\u0d3f\u0d32\u0d47\u0d15\u0d4d\u0d15\u0d4d "
            "\u0d38\u0d4d\u0d35\u0d3e\u0d17\u0d24\u0d02. "
            "\u0d26\u0d2f\u0d35\u0d3e\u0d2f\u0d3f \u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 "
            "\u0d05\u0d28\u0d41\u0d2d\u0d35\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d02 \u0d15\u0d34\u0d3f\u0d35\u0d41\u0d15\u0d33\u0d41\u0d02 "
            "\u0d15\u0d41\u0d31\u0d1a\u0d4d\u0d1a\u0d4d \u0d35\u0d3f\u0d36\u0d26\u0d2e\u0d3e\u0d2f\u0d3f "
            "\u0d2a\u0d31\u0d2f\u0d3e\u0d2e\u0d4b?"
        ),
    ),
    (
        "04_en_test.wav",
        "English (bilingual check)",
        "Hello, welcome to today's interview. Could you tell me a little about yourself?",
    ),
]


class AudioTokenLogitsProcessor(LogitsProcessor):
    """Enforce VyvoTTS START_OF_AI -> START_OF_SPEECH -> interleaved SNAC grammar."""

    def __init__(self, prompt_length: int, min_audio_frames: int = 1) -> None:
        self.prompt_length = prompt_length
        self.min_audio_tokens = min_audio_frames * CODES_PER_GROUP

    def __call__(self, input_ids: torch.LongTensor, scores: torch.FloatTensor) -> torch.FloatTensor:
        constrained = torch.full_like(scores, -torch.inf)
        for row_index, row in enumerate(input_ids):
            suffix = row[self.prompt_length :].detach().cpu().tolist()
            if not suffix:
                constrained[row_index, START_OF_AI] = scores[row_index, START_OF_AI]
                continue
            if len(suffix) == 1:
                constrained[row_index, START_OF_SPEECH] = scores[row_index, START_OF_SPEECH]
                continue
            if END_OF_SPEECH in suffix:
                constrained[row_index, PAD_TOKEN] = scores[row_index, PAD_TOKEN]
                continue

            audio_tokens = suffix[2:]
            phase = len(audio_tokens) % CODES_PER_GROUP
            lower = AUDIO_TOKENS_START + phase * CODEBOOK_SIZE
            upper = lower + CODEBOOK_SIZE
            constrained[row_index, lower:upper] = scores[row_index, lower:upper]

            if len(audio_tokens) >= self.min_audio_tokens and phase == 0:
                constrained[row_index, END_OF_SPEECH] = scores[row_index, END_OF_SPEECH]
        return constrained


def build_prompt_tokens(tokenizer: AutoTokenizer, text: str) -> torch.Tensor:
    """Wrap tokenized text with START_OF_HUMAN and END_OF_TEXT + END_OF_HUMAN."""
    input_ids = tokenizer(text, return_tensors="pt").input_ids
    start = torch.tensor([[START_OF_HUMAN]], dtype=torch.int64)
    end = torch.tensor([[END_OF_TEXT, END_OF_HUMAN]], dtype=torch.int64)
    return torch.cat([start, input_ids, end], dim=1)


def extract_snac_codes(token_ids: List[int]) -> List[int]:
    """Extract offset-adjusted SNAC codes between START_OF_SPEECH and END_OF_SPEECH."""
    if START_OF_SPEECH not in token_ids:
        return []
    start_idx = len(token_ids) - 1 - token_ids[::-1].index(START_OF_SPEECH)
    speech_tokens = token_ids[start_idx + 1 :]
    if END_OF_SPEECH in speech_tokens:
        speech_tokens = speech_tokens[: speech_tokens.index(END_OF_SPEECH)]

    n_complete = (len(speech_tokens) // CODES_PER_GROUP) * CODES_PER_GROUP
    speech_tokens = speech_tokens[:n_complete]
    return [tok - AUDIO_TOKENS_START for tok in speech_tokens]


def decode_snac_codes(snac_model, code_list: List[int], device: str) -> Optional[torch.Tensor]:
    """De-interleave 7-code SNAC frames and decode to 24 kHz waveform."""
    num_groups = len(code_list) // CODES_PER_GROUP
    if num_groups == 0:
        return None

    codes = torch.tensor(code_list[: num_groups * CODES_PER_GROUP], dtype=torch.int64).view(
        num_groups, CODES_PER_GROUP
    )
    layer_0 = codes[:, 0].clamp(0, CODEBOOK_SIZE - 1)
    layer_1 = torch.stack(
        [codes[:, 1] - CODEBOOK_SIZE, codes[:, 4] - 4 * CODEBOOK_SIZE], dim=1
    ).reshape(-1).clamp(0, CODEBOOK_SIZE - 1)
    layer_2 = torch.stack(
        [
            codes[:, 2] - 2 * CODEBOOK_SIZE,
            codes[:, 3] - 3 * CODEBOOK_SIZE,
            codes[:, 5] - 5 * CODEBOOK_SIZE,
            codes[:, 6] - 6 * CODEBOOK_SIZE,
        ],
        dim=1,
    ).reshape(-1).clamp(0, CODEBOOK_SIZE - 1)

    snac_inputs = [layer.unsqueeze(0).to(device) for layer in (layer_0, layer_1, layer_2)]
    with torch.inference_mode():
        audio = snac_model.decode(snac_inputs)
    return audio


def save_wav_24khz(path: Path, audio: torch.Tensor) -> float:
    """Save 24 kHz mono PCM16 WAV and return duration in seconds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = audio.detach().squeeze().float().cpu().numpy()
    arr = np.clip(arr, -1.0, 1.0)
    pcm16 = (arr * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())
    return len(pcm16) / float(SAMPLE_RATE)


class SNACStreamingProbe(BaseStreamer):
    """Incrementally decodes SNAC frame windows as tokens arrive from model.generate()."""

    def __init__(
        self,
        snac_model,
        device: str,
        prompt_length: int,
        gen_start: float,
        window_frames: int = 4,
    ) -> None:
        self.snac_model = snac_model
        self.device = device
        self.prompt_length = prompt_length
        self.gen_start = gen_start
        self.window_frames = max(1, window_frames)

        self._seen = 0
        self._in_speech = False
        self._done = False
        self._audio_tokens: List[int] = []
        self._decoded_frames = 0

        self.ttfa_s: Optional[float] = None
        self.chunk_count = 0

    def put(self, value: torch.Tensor) -> None:
        tokens = value.reshape(-1).detach().cpu().tolist()
        for tok in tokens:
            self._seen += 1
            if self._seen <= self.prompt_length or self._done:
                continue
            if not self._in_speech:
                if tok == START_OF_SPEECH:
                    self._in_speech = True
                continue
            if tok == END_OF_SPEECH:
                self._done = True
                break
            self._audio_tokens.append(int(tok))
            total_frames = len(self._audio_tokens) // CODES_PER_GROUP
            if total_frames - self._decoded_frames >= self.window_frames:
                self._decode_window(total_frames)

    def end(self) -> None:
        total_frames = len(self._audio_tokens) // CODES_PER_GROUP
        if total_frames > self._decoded_frames:
            self._decode_window(total_frames)

    def _decode_window(self, total_frames: int) -> None:
        # Use a 2-frame left context for SNAC continuity on subsequent chunks
        ctx_start = max(0, self._decoded_frames - 2)
        window_codes = [
            tok - AUDIO_TOKENS_START
            for tok in self._audio_tokens[ctx_start * CODES_PER_GROUP : total_frames * CODES_PER_GROUP]
        ]
        audio = decode_snac_codes(self.snac_model, window_codes, self.device)
        if audio is not None:
            if self.device.startswith("cuda") and torch.cuda.is_available():
                torch.cuda.synchronize(self.device)
            if self.ttfa_s is None:
                self.ttfa_s = time.perf_counter() - self.gen_start
            self.chunk_count += 1
        self._decoded_frames = total_frames


def main() -> int:
    parser = argparse.ArgumentParser(description="VyvoTTS Malayalam Phase 1 Spike")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--snac", default=DEFAULT_SNAC)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument("--stream-frames", type=int, default=4, help="SNAC frames per streaming chunk (1 frame ~ 85 ms)")
    parser.add_argument("--max-new-tokens", type=int, default=1400)
    args = parser.parse_args()

    try:
        from snac import SNAC
    except ImportError:
        print("ERROR: `snac` package not installed. Run: pip install --no-deps snac einops", file=sys.stderr)
        return 1

    device = args.device
    if device.startswith("cuda") and not torch.cuda.is_available():
        print("WARNING: CUDA not available; falling back to cpu", file=sys.stderr)
        device = "cpu"

    dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
    print(f"Loading model {args.model} ({dtype}) on {device}...")
    t_load = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model)
    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        torch_dtype=dtype,
        attn_implementation="sdpa" if device.startswith("cuda") else "eager",
    ).to(device)
    model.eval()

    print(f"Loading SNAC {args.snac} on {device}...")
    snac_model = SNAC.from_pretrained(args.snac).to(device)
    snac_model.eval()
    print(f"Loaded in {time.perf_counter() - t_load:.2f}s")

    # Warmup pass so CUDA kernels / caches do not skew clip 1
    print("Running warmup...")
    warm_ids = build_prompt_tokens(tokenizer, "Hi.").to(device)
    with torch.no_grad():
        _ = model.generate(
            input_ids=warm_ids,
            max_new_tokens=35,
            do_sample=True,
            temperature=0.6,
            top_p=0.95,
            eos_token_id=END_OF_SPEECH,
            pad_token_id=PAD_TOKEN,
            logits_processor=LogitsProcessorList([AudioTokenLogitsProcessor(warm_ids.shape[1])]),
        )
    if device.startswith("cuda"):
        torch.cuda.synchronize(device)

    out_dir = Path(args.out_dir)
    print(f"\nGenerating {len(TEST_CLIPS)} clips into {out_dir}/ (stream window = {args.stream_frames} frames)...")
    print("-" * 88)

    for fname, label, text in TEST_CLIPS:
        prompt_ids = build_prompt_tokens(tokenizer, text).to(device)
        prompt_len = prompt_ids.shape[1]
        logits_proc = LogitsProcessorList([AudioTokenLogitsProcessor(prompt_len, min_audio_frames=1)])

        if device.startswith("cuda"):
            torch.cuda.synchronize(device)
        gen_start = time.perf_counter()
        streamer = SNACStreamingProbe(
            snac_model=snac_model,
            device=device,
            prompt_length=prompt_len,
            gen_start=gen_start,
            window_frames=args.stream_frames,
        )

        with torch.no_grad():
            generated_ids = model.generate(
                input_ids=prompt_ids,
                max_new_tokens=args.max_new_tokens,
                do_sample=True,
                temperature=0.6,
                top_p=0.95,
                repetition_penalty=1.1,
                eos_token_id=END_OF_SPEECH,
                pad_token_id=PAD_TOKEN,
                logits_processor=logits_proc,
                streamer=streamer,
            )
        if device.startswith("cuda"):
            torch.cuda.synchronize(device)
        gen_time = time.perf_counter() - gen_start

        seq = generated_ids[0].detach().cpu().tolist()
        codes = extract_snac_codes(seq)
        audio = decode_snac_codes(snac_model, codes, device=device)
        if audio is None:
            print(f"[FAIL] {fname} ({label}): 0 decodable SNAC frames (generated {len(seq) - prompt_len} tokens)")
            continue

        # 50 ms fade-out to avoid end click
        fade_samples = min(int(0.05 * SAMPLE_RATE), audio.shape[-1])
        if fade_samples > 0:
            fade = torch.linspace(1.0, 0.0, fade_samples, device=audio.device)
            audio = audio.clone()
            audio[..., -fade_samples:] *= fade

        out_path = out_dir / fname
        dur_s = save_wav_24khz(out_path, audio)
        rtf = gen_time / dur_s if dur_s > 0 else float("inf")
        ttfa_str = f"{streamer.ttfa_s:.3f}s" if streamer.ttfa_s is not None else "n/a"
        frames = len(codes) // CODES_PER_GROUP

        print(
            f"[OK] {fname:18s} | {label:35s} | "
            f"gen={gen_time:.2f}s | dur={dur_s:.2f}s | RTF={rtf:.3f} | "
            f"TTFA={ttfa_str} ({streamer.chunk_count} chunks, {frames} frames)"
        )

    print("-" * 88)
    print(f"WAV files written to: {out_dir}")
    print("Listen for: (1) Malayalam intelligibility & naturalness, (2) whether voice sounds like a game character (Neuvillette).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
