# Running on a GPU

Voice TTS ships in three Windows builds that differ only in where the engine runs:

| Build | Engine | Runtime |
| --- | --- | --- |
| cpu | vieneu's torch-free ONNX engine on the CPU | `onnxruntime` (the default; Docker and the Linux server too) |
| gpu-nvidia | vieneu's PyTorch engine on CUDA | `torch 2.8.0+cu128` (`requirements-nvidia.txt`) |

vieneu chooses the engine itself: once `torch` is importable and sees a CUDA device,
`Vieneu()` loads the PyTorch engine in bf16; otherwise it loads the ONNX one. The
dev venv per build comes from `tool-build.py --variant <name>` (`.venv`,
`.venv-nvidia`).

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

### Cloned voices across engines

A clip enrolled on each engine (`encode_reference`) gives the same speaker
embedding (cosine 1.0000) and reference codes that agree on 99.4 % of entries (the
first codebook on all of them). A voice enrolled on the CPU read on CUDA, and the
reverse, both came out at full length and level (12.3 s, peak 28978; 11.8 s, peak
25712), so `voices.json` moves between builds as it is.
