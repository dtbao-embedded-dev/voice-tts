# Running on a GPU

**A record: the GPU builds were dropped after 0.12.** For one listener the Rust engine on
the CPU reads twice as fast as CUDA did (RTF 0.16 against 0.33, side by side on the machine
below), starts in 1 s instead of 15-60 and takes a quarter of the disk (`docs/rust-engine.md`).
What was given up: a whole 82 s file took CUDA 1.3 s and takes the CPU 14, and eight
listeners at once each stayed at 3x real time. The commit that removed the code, "drop the GPU
builds", brings it back when reverted. The rest of this page is as it was.

Voice TTS ships in three Windows builds that differ only in where the engine runs:

| Build | Engine | Runtime |
| --- | --- | --- |
| cpu | vieneu's torch-free ONNX engine on the CPU | `onnxruntime` (the default; Docker and the Linux server too) |
| gpu-nvidia | vieneu's PyTorch engine on CUDA | `torch 2.8.0+cu128` (`requirements-nvidia.txt`) |
| amd (no installer) | the ONNX engine, its backbone on DirectML | `onnxruntime-directml 1.24.4` (`requirements-amd.txt`) |

The app picks the engine (`VOICE_TTS_DEVICE=auto`): CUDA when `torch` is importable
and sees a GPU, then DirectML when onnxruntime has it, then the CPU. The dev venv
per build comes from `tool-build.py --variant <name>` (`.venv`, `.venv-nvidia`,
`.venv-amd`). The amd build exists for trying DirectML out; it gained too little
here to ship (below).

## NVIDIA (CUDA)

What it needs:

- `torch==2.8.0` and `torchaudio==2.8.0` from `https://download.pytorch.org/whl/cu128`.
  cu128 is the first CUDA build with Blackwell kernels (RTX 50xx, `sm_120`); its arch
  list runs from `sm_61` to `sm_120`. PyPI's default torch for Windows is CPU-only,
  and vieneu would then quietly stay on the ONNX engine.
- `transformers==5.22.2` and `safetensors`. vieneu's batching code imports
  transformers' Qwen3 internals (`v3_turbo_serve/fused.py`), so this is pinned to the
  version measured here.
- Two more downloads from the Hub on the first load, beside the CPU build's: the
  backbone's PyTorch weights (`update/` in `pnnbao-ump/VieNeu-TTS-v3-Turbo`) and the
  PyTorch codec `OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano`. The codec is loaded with
  `trust_remote_code=True` at whatever revision the Hub serves; vieneu passes no
  revision, so its code can change under the app.

### Measured (2026-11-08, RTX 5060 Ti 16 GB, i5-14600K, driver 621.14)

The same 226-character paragraph (about 12.5 s of speech), default voice, read
with `infer_stream` the way the app streams it, after one warm-up reading. "RTF
each" is wall time over audio length per reading; "throughput" is the audio of all
readings over the wall time of the batch. Run back to back with the machine
otherwise idle (CPU ~8 %): an earlier round, taken while something else kept the
CPU busy, came out about twice as slow on *both* engines, which says how much the
GPU engine, too, leans on one fast CPU core.

| Engine | Readings at once | First audio | RTF each | Throughput | VRAM peak |
| --- | --- | --- | --- | --- | --- |
| CPU (ONNX fp32) | 1 | 0.23 s | 0.38 | 2.6x real time | - |
| CPU (ONNX fp32) | 2 | 0.41 s | 0.61 | 2.7x | - |
| CPU (ONNX fp32) | 4 | 0.97 s | 1.28 | 2.8x | - |
| CUDA, `max_streams=8` (the app's) | 1 | 0.06 s | 0.30 | 3.3x | 718 MiB |
| CUDA, `max_streams=8` | 8 | 0.12 s | 0.34 | 22.3x | 718 MiB |
| CUDA, `max_streams=16` (vieneu's default) | 1 | 0.09 s | 0.37 | 2.7x | 1089 MiB |
| CUDA, `max_streams=16` | 16 | 0.17 s | 0.39 | 38.6x | 1089 MiB |

A whole reading (`infer`, what a WAV/MP3/OGG request runs), 1336 characters:

| Engine | Audio | Wall | RTF |
| --- | --- | --- | --- |
| CPU (ONNX fp32) | 81.2 s | 24.8 s | 0.31 |
| CUDA | 83.2 s | 1.2 s | **0.01** |

What that means:

- **Several listeners, or whole files: the GPU wins outright.** Eight streams at
  once each still run at about 3x real time, where the CPU tops out near 2.7x of
  audio per second however many share it. A whole reading is about 20x faster.
- **One stream: a little faster than this CPU** (RTF 0.30 against 0.38), with the
  first audio four times sooner. The time goes to the codec: per frame the
  backbone's CUDA graph takes about 6 ms, decoding the frame's audio with the
  PyTorch MOSS codec about 18 ms. GPU load stays around 20-30 %, so it is
  launch-bound - many small eager kernels on one CPU thread - not compute-bound.
  Decoding every 8 or 16 frames instead of every 4 changed nothing.
- `max_streams` sizes the CUDA graph the scheduler replays every frame, whether one
  slot is busy or all of them: 16 slots cost a single stream 0.37 against 0.30 at 8.
- The first stream after a load captures that graph: 2.4 s to its first audio, 0.06 s
  for the next one. The app reads a word during the load for that reason.
- The engine holds the CUDA graph and the weights in about 0.4-1.1 GB of VRAM
  (`max_streams` 1-16), against 1.2 GB of RAM for the CPU engine. The server process
  as a whole added 1.0 GB to the card's use (CUDA context included); dropping the
  model when idle hands back only ~0.1 GB of that - the context stays until the
  process ends.

Not done, worth trying: stream on the GPU as a sequence of whole chunks (one
120-character chunk via `infer` ran at RTF 0.12 in the loaded round), with the
first chunk through the scheduler for its quick start.

## DirectML (the amd build, not shipped)

`onnxruntime-directml` runs the ONNX engine on any DirectX 12 GPU - AMD, Intel or
NVIDIA. It installs the same `onnxruntime` module as the CPU package vieneu depends
on, so `tool-build.py --variant amd` installs everything, removes both packages and
puts DirectML back alone. Its builds stop at 1.24.4, behind the CPU package.

vieneu opens its sessions on the CPU provider, so the app swaps onnxruntime's
session constructor while the engine loads (`onnx_sessions_on` in `app.py`) and
moves only the backbone - `vieneu_prefill.onnx`, `vieneu_decode_step.onnx` - onto
DirectML. Measured on the RTX 5060 Ti (no AMD card was at hand, so these are not
AMD numbers), same paragraph, one stream, against the CPU engine in the same round:

| Sessions on DirectML | RTF |
| --- | --- |
| none (the CPU build) | 0.29-0.34 |
| all of them | **1.64** - slower than real time |
| `vieneu_acoustic_cached` alone | 1.63 |
| `vieneu_prefill` alone | 0.32 |
| `vieneu_decode_step` alone | 0.30 |
| `moss_audio_tokenizer_decode_step` alone | 0.35 |
| prefill + decode_step (what the app does) | 0.28 |

The acoustic decoder takes many tiny steps per frame, and each one pays
DirectML's dispatch: the GPU sat at 3 % while the reading ran five times slower.
With the backbone alone on DirectML, through the app: one stream RTF 0.30-0.32
(CPU 0.38), two at once 0.47 each (CPU 0.61), a whole 81 s reading 21.7 s (CPU
24.8 s). That is a few percent, not a reason to ship a third installer; a weaker
CPU beside a strong GPU may gain more, which is the case no one has measured.

### Cloned voices across engines

A clip enrolled on each engine (`encode_reference`) gives the same speaker
embedding (cosine 1.0000) and reference codes that agree on 99.4 % of entries (the
first codebook on all of them). A voice enrolled on the CPU read on CUDA, and the
reverse, both came out at full length and level (12.3 s, peak 28978; 11.8 s, peak
25712), so `voices.json` moves between builds as it is.
