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
readings over the wall time of the batch.

| Engine | Readings at once | First audio | RTF each | Throughput | VRAM peak |
| --- | --- | --- | --- | --- | --- |
| CPU (ONNX fp32) | 1 | 0.28 s | 0.42 | 2.4x real time | - |
| CPU (ONNX fp32) | 2 | 0.45 s | 1.73 | 1.1x | - |
| CPU (ONNX fp32) | 4 | 2.20 s | 3.61 | 1.0x | - |
| CUDA, `max_streams=8` | 1 | 0.16 s | 0.61 | 1.6x | 718 MiB |
| CUDA, `max_streams=8` | 8 | 0.25 s | 0.68 | 11.6x | 718 MiB |
| CUDA, `max_streams=16` (vieneu default) | 1 | 0.19 s | 0.70 | 1.4x | 1089 MiB |
| CUDA, `max_streams=16` | 16 | 0.40 s | 0.85 | 18.0x | 1089 MiB |

A whole reading (`infer`, what a WAV/MP3/OGG request runs), 1336 characters:

| Engine | Audio | Wall | RTF |
| --- | --- | --- | --- |
| CPU (ONNX fp32) | 81.5 s | 67.1 s | 0.82 |
| CUDA | 82.1 s | 2.3 s | **0.03** |

What that means:

- **Several listeners, or whole files: the GPU wins outright.** Eight streams at
  once each still run at 1.5x real time; on the CPU a second stream already falls
  behind. A whole reading is about 29x faster.
- **One stream: the GPU is slower than this CPU** (RTF 0.61 against 0.42), though
  still well ahead of real time, and its first audio comes sooner. The time goes to
  the codec: per frame the backbone's CUDA graph takes about 9 ms, decoding the
  frame's audio with the PyTorch MOSS codec about 39 ms. GPU load sits at 20-30 %,
  so it is launch-bound - many small eager kernels - not compute-bound. Decoding
  every 8 or 16 frames instead of every 4 changed nothing.
- `max_streams` sizes the CUDA graph the scheduler replays every frame, whether one
  slot is busy or all of them: 16 slots cost a single stream 0.70 against 0.61 at 8.
- The first stream after a load captures that graph: in `tool-build.py --check` it
  took 2.3 s to its first audio, the next one 0.09 s.
- The engine holds the CUDA graph and the weights in about 0.4-1.1 GB of VRAM
  (`max_streams` 1-16), against 1.2 GB of RAM for the CPU engine.

Not done, worth trying: stream on the GPU as a sequence of whole chunks - one
120-character chunk via `infer` took 0.7 s for 6.2 s of audio (RTF 0.12) - with the
first chunk through the scheduler for its 0.16 s start.

### Cloned voices across engines

A clip enrolled on each engine (`encode_reference`) gives the same speaker
embedding (cosine 1.0000) and reference codes that agree on 99.4 % of entries (the
first codebook on all of them). A voice enrolled on the CPU read on CUDA, and the
reverse, both came out at full length and level (12.3 s, peak 28978; 11.8 s, peak
25712), so `voices.json` moves between builds as it is.
