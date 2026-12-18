# MESSAGE TO THE AGENT: CPU parakeet backend missing on AMD-CPU pod — install path needed

## Situation
Fresh RunPod box, **AMD EPYC CPU, no GPU**, 16 vCPU (~8 effective cores — verified). `./start.sh up` completed and the base stack is healthy:
- Gateway `:8000`, LocalAI `:8080`, local-tts `:8880`, Sherpa `:8088` all ONLINE.
- Model present: `models/parakeet-cpp/realtime_eou_120m-v1-f16.gguf` (266 MB), plus `nemotron-3-diarization-q8_0.gguf`, `ced-tiny-q8_0.gguf`.

## The problem
The native streaming engine needs `backends/cpu-parakeet-cpp/lib/libparakeet.so`. It is **absent**. The only `libparakeet.so` on the box is the **ROCm** build:
```
backends/rocm-parakeet-cpp/lib/libparakeet.so        <- exists (AMD-GPU build, won't load without ROCm runtime)
backends/parakeet-cpp/metadata.json   (217 bytes)    <- stub only, no lib
backends/llama-cpp/metadata.json      (211 bytes)    <- stub only
backends/rocm-llama-cpp/...                           <- has content
```
`local-ai backends list` shows `localai@parakeet-cpp (installed)` and `localai@llama-cpp (installed)`.

## Root cause (hypothesis — confirm)
LocalAI's backend gallery auto-detected the AMD hardware and installed the **ROCm** variant of `parakeet-cpp` (and `llama-cpp`) instead of the CPU build. The repo's own scripts only detect NVIDIA CUDA (`scripts/lib/install.sh:63`, `scripts/setup.sh:41`, `scripts/preflight.sh:54`); a grep for `rocm|hip|cpu-parakeet|gpu_type` in `scripts/**.sh` found no CPU/ROCm parakeet selection logic. So on a non-NVIDIA Linux host the CPU parakeet backend never gets placed where the engine looks.

The LLM still works because LocalAI serves it through its own backend; only our streaming engine (which `dlopen`s `libparakeet.so` directly) is broken.

## What I need from you (read-only first, then the minimal fix — no push)
1. **The exact, reproducible command** that installs the **CPU** `parakeet-cpp` backend and places `libparakeet.so` at `backends/cpu-parakeet-cpp/lib/` on an AMD-**CPU** host. Is it `local-ai backends install <cpu-variant-name>`, an env/flag that forces the CPU build (e.g. disabling GPU detection), or a direct download? Give the literal command.
2. **How the old pod got it.** The previous pod was also AMD EPYC yet had `backends/cpu-parakeet-cpp/lib/libparakeet.so`. Check git history / install logs / notes for how that CPU build was placed, and whether it was a manual step that never made it into `./start.sh up`.
3. **Confirm the engine will resolve it** — either the default path `backends/cpu-parakeet-cpp/lib/libparakeet.so` or by setting `STREAMING_NATIVE_LIB_PATH`. Note the ABI must still be 11; the ROCm and CPU builds must both be ABI 11, but verify the CPU build is.
4. **Installer fix:** make `./start.sh up` (or `install.sh`) install the **CPU** parakeet backend on non-NVIDIA Linux hosts, so a fresh pod isn't broken. AMD-CPU must not be mistaken for AMD-GPU/ROCm. Keep the working LLM/LocalAI untouched.

## Constraints
- Read-only investigation, then the smallest fix. Do not break LocalAI or the running services. No kill-by-port.
- No secrets in output. No push/merge/tag without owner approval — report the commands and the diff, and stop.

## Report
The literal install command(s) to run on this pod now, the confirmed library path + ABI, the root-cause confirmation, and the installer patch (as a diff, unpushed). Also report `local-ai --version` and the full `local-ai backends list` output, so every available parakeet-cpp variant (cpu / rocm / cuda / metal) is visible and we can see whether a CPU build is installable directly. Then stop.
