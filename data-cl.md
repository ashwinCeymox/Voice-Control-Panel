# REQUEST TO THE AGENT: local-tts configuration and CPU facts (read-only investigation; answer, then stop)

## 1. Why
On the small pod (`nproc` 8, about 4.4 effective cores) the CPU recording during calibration showed `local-tts` (pid from `.run/local-tts.pid`, Kokoro, 39 threads, no caps) averaging **about 438% CPU** while the LLM backend averaged 168% and the stream-engine worker 19%. The reviewer needs to know whether this comes from how local-tts is **configured** or from how its **features are implemented**, and which knob would cap it. The reviewer cannot see the code.

## 2. Rules (non-negotiable)
- **Read-only.** No code changes, no config changes, no restarts, no network calls beyond local read-only commands. The only new files are `docs/TTS_FACTS.md` and `scripts/tts-facts.sh`.
- **Never print secrets.** Env var and config **names only**.
- Write from the actual source. Cite `path:line` for every answer. If you cannot verify something, write `UNVERIFIED` plus the reason. If the local-tts source is outside the repo and unreachable, write `SOURCE NOT AVAILABLE HERE` and say which pod command would answer it instead.
- Repo-relative paths only. Commit on `feat/stt-stream-native`. **No push, no merge, no tag.**

## 3. Questions (answer each with a short answer plus `path:line`)

### A. Runtime and model
1. Where does the local-tts source live (inside this repo, a sibling folder, or an installed package)? Name, version, and whether we can patch it.
2. Which runtime runs Kokoro: PyTorch, ONNX Runtime, or something else? Package versions.
3. Model file, size, precision (fp32 / fp16 / int8), and device selection logic.
4. Which other engines or models are loaded at startup, given `--disable-pocket --disable-kitten --disable-qwen`? Does disabling them skip loading, or only hide them?
5. Which phonemizer or G2P step is used (espeak or other)? Is it in-process or a subprocess per request?

### B. Threading and concurrency (the likeliest cause)
6. List every place threads are configured or implicitly defaulted: `torch.set_num_threads` / `set_num_interop_threads`, ONNX `intra_op_num_threads` / `inter_op_num_threads`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS`, and any env var the code reads. Which values apply when nothing is set?
7. How is synthesis run: on the event loop, in `run_in_executor` / `asyncio.to_thread`, or in a worker process? If the default executor is used, state `max_workers`. Python's default is `min(32, os.cpu_count() + 4)`, and `os.cpu_count()` is 256 on this host while the pod's affinity is 8. 39 observed threads would fit that pattern.
8. Is there any concurrency limit, lock, queue or semaphore around synthesis? If two requests arrive together, do they run in parallel (each with full intra-op threads) or one after the other?
9. How many uvicorn workers does the TTS server start? Is `--workers` configurable?
10. Does the server read `os.cpu_count()` or `sched_getaffinity` anywhere to size pools?

### C. Per-request work
11. For `POST /v1/text-to-speech/{voice}/stream`: how is text split (whole text, per sentence, per N characters)? Is audio generated chunk by chunk as the client reads, or fully generated and then streamed?
12. After synthesis: resampling, speed change (`LOCAL_TTS_SPEED`: model parameter or time-stretch post-process?), format encoding (PCM, WAV, MP3, opus), normalisation. Which of these run on CPU in Python or numpy, and in which thread?
13. Output sample rate, sample format and chunk size.
14. Is the WebSocket TTS path (`LOCAL_TTS_WS_BASE_URL`) used anywhere in a voice turn, or only HTTP?
15. Any caching, warm-up loop, background task, polling loop or health ping inside local-tts? Any `while True` with `sleep(0)` or very short sleeps?

### D. How the gateway uses it (voice turn)
16. In the voice turn, is TTS called once per turn with the full LLM answer, or per sentence while the LLM streams? Is there any overlap of LLM and TTS work?
17. In `bridge-calibrate`'s voice turns: LLM `max_tokens`, typical answer length in characters, voice id, and whether the TTS audio is fully read or discarded early. (The log shows one chat call and one TTS call per turn, about 1.4 s per turn.)
18. Values and meaning of `MAX_TTS_TEXT_CHARS`, `TIMEOUT_TTS_SECONDS`, `LOCAL_TTS_SPEED`, `LOCAL_TTS_VOICE_ID` (names and defaults, not secrets).
19. How `scripts/lib/services.sh` `start_local_tts` starts it: exact command line, env it passes, where it logs, and whether any thread env var could be passed through it today without code changes.

### E. Knobs
20. Which CLI flags and env vars of `local-tts server` affect CPU use (threads, workers, device, precision, concurrency, chunking)? Table: knob, default, effect, how to set via `start_local_tts`.
21. Is there a **safe** way to cap total TTS CPU without patching local-tts (env vars set before start, `taskset`, `nice`, cgroup)? State what each would and would not cover. Do not apply anything.

## 4. Companion script: `scripts/tts-facts.sh` (read-only, safe on the pod)
Create a script the owner runs once on the pod. It must refuse to run when `ENVIRONMENT=production`, never print values of tokens or keys, never kill or restart anything, and write `data/investigation/tts_facts.json` plus a short terminal summary. It reports:
1. The TTS pid from `.run/local-tts.pid`; `Threads` and `Cpus_allowed_list` from `/proc/<pid>/status`.
2. Thread-name histogram (`ps -Lo comm -p <pid> | sort | uniq -c`).
3. Environment variable **names only** from `/proc/<pid>/environ`.
4. **Idle CPU:** with no traffic, TTS CPU-seconds over 20 s from `/proc/<pid>/stat` deltas, as average cores. A non-zero idle number means spin-waiting or background work.
5. Versions of torch, onnxruntime, kokoro, numpy, and phonemizer packages from the local-tts venv.
6. **Cost of one synthesis:** one fixed 12-word sentence through `:8880`, full audio read. Print wall time, audio seconds, TTS CPU-seconds delta, and **CPU-seconds per audio-second**. Repeat 3 times.
7. **Concurrency test:** 1, 2 and 4 simultaneous requests of the same sentence. Print wall time and CPU-seconds for each. If 2 requests take about the same wall time as 1 and use about 2x the CPU, requests run in parallel and oversubscribe the cores.
Add a short `bash -n` test, and a test that no `.env` value appears in the output (fake secret in a temporary `.env`).

## 5. What the answers will decide
| If we learn | Then |
|---|---|
| Intra-op threads default to all CPUs or `os.cpu_count()` | Cap with an env var at start; test 2 threads |
| Default executor (32 workers), no concurrency limit | Add a semaphore (1 or 2) or patch `max_workers` |
| Idle CPU is non-zero | Spin-wait or background loop; fix or set `GOMP_WAIT_POLICY=PASSIVE` |
| Large post-processing share (resample, speed, encode) | Move to model-side speed or cheaper format |
| One synthesis costs less than 1 CPU-second per audio-second but 4 parallel requests multiply it | The cause is concurrency, not the model |

## Report, then stop
Paths of `docs/TTS_FACTS.md` and `scripts/tts-facts.sh`, the commit hash, every `UNVERIFIED` item, and the full answers to Q1 to Q21 in the final message. Nothing is pushed.
