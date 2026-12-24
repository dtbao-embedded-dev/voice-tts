# The Rust engine

The v3 Turbo model is run by `vieneu_native`, a Rust module in `native/`,
instead of ONNX Runtime. Only the model moved: voices, text, phonemes, chunks, pauses and
cloning are still vieneu's and sea-g2p's Python (`rust_engine.py`), so pronunciation is
the same by construction. The model code is five files of
[VieNeu-TTS-Rust](https://github.com/vuisme/VieNeu-TTS-Rust) v0.2.6 (Apache-2.0), copied
unchanged into `native/src/upstream/`; `reading.rs` is ours and drives them one frame at a
time.

The model is `gguf/vieneu-v3-turbo-q8_0.gguf` (188 MB, 8-bit) from
`pnnbao-ump/VieNeu-TTS-v3-Turbo`, the repo the ONNX graphs come from. It holds the
backbone, the codec and the tokenizer.

## Measured (2026-12-24, i5-14600K, RTX 5060 Ti)

Speed. Every engine through the app, taking turns, the voice Hải Đăng: nine streamed
readings of a paragraph of about 11.5 s and three of an 82 s text in one call. Medians;
the machine was not idle (other programs kept most of its cores busy), so expect less
time on a quiet one.

| Engine | Load | First audio | RTF, streamed | Whole, 82 s of audio | Peak RAM |
| --- | --- | --- | --- | --- | --- |
| **Rust q8, the default** | **1.2 s** | **0.13 s** | **0.16** | **14 s** | **562 MB** |
| ONNX fp32, the engine before | 3.4 s | 0.18 s | 0.35 | 28 s | 1509 MB |
| PyTorch on CUDA | 25 s | 0.08 s | 0.33 | 1.3 s | 2523 MB |

The app's load includes 0.7 s of starting Python; the model itself takes 0.4 s.

The GPU builds were to go if, for one listener, this engine was no slower than CUDA, had
its first audio within 0.4 s and wrote an 82 s file within 20 s. It did all three
(`docs/gpu.md` has what was given up).

**Windows slows down a process without a window in front**: low clocks, efficiency
cores. The app in the tray, or as a server, is one, and `keep_full_speed()` (`app.py`) opts
out of it. RTF of a streamed reading with and without, median of six:

| Engine | Throttled | On the fast cores |
| --- | --- | --- |
| Rust q8, throttling off | 0.35 | 0.13 |
| ONNX fp32, bound to the P-cores | 0.79 | 0.33 |
| PyTorch on CUDA, bound to the P-cores | 0.56 | 0.34 |

A figure measured on Windows 11 from a script, or from a hidden console, without that call is
two to three times too slow.

Quality. 96 readings with four voices, transcribed by Whisper large-v3-turbo (setup in
`docs/verify-whisper.md`):

| | ONNX fp32 | Rust, full precision | Rust q8 | Rust q8 in the app |
| --- | --- | --- | --- | --- |
| Character error rate | 0.80 % | 0.32 % | 0.32 % | 0.53 % |
| Similarity to the voice | 0.8520 | 0.8540 | 0.8489 | 0.8499 |
| First consonants lost | 0 of 96 | 0 of 96 | 0 of 96 | 0 of 96 |

Sampling is random, so a second run would move these figures a little. Token ids are the same as the ONNX path's on 5159 chunks of the pronunciation corpus. A
cloned voice reads as close to its owner as before (0.897 against 0.894).

Against the limits set beforehand - load in 2 s or less, RTF 0.8 of ONNX's or less, similarity
within 0.01, error rate within 0.5 points, no more consonants lost - q8 passes all of
them, so it is the one that ships. Full precision was slower (RTF 0.53 against q8's 0.35,
both throttled) and no better.

Threads, RTF of a streamed reading in the app, median of seven:

| 2 | 4 | 5 | **6** | 8 | 10 | 14 |
| --- | --- | --- | --- | --- | --- | --- |
| 0.21 | 0.16 | 0.16 | **0.16** | 0.15 | 0.15 | 0.14 |

Four are enough and the rest overlap; six is the default (`rust_engine.MAX_THREADS`).

Not measured: the i5-8500T server.

## Building it

`docs/scripts/tool-build.py` and `tool-install.py` build it when they set a venv up,
the Dockerfile in a stage of its own. By hand, with Rust 1.88 or newer:

```
.venv/Scripts/python.exe -m pip install --force-reinstall --no-deps ./native
```

It takes two to three minutes the first time. The wheel suits every Python from 3.12 on,
and any x86-64 CPU: the AVX2 and AVX-512 paths are chosen while it runs. Without the
module the app reads with the ONNX engine and says so in the log;
`VOICE_TTS_ENGINE=rust` makes that an error.

## Updating the vendored files

Copy the five files of a newer tag over the old ones without editing them, take
the versions of `candle-*`, `half` and `safetensors` from its `Cargo.lock`, build, then run
`test_cli.py` and `test_tts.py` and measure again as above. The file names and the tag are in
`native/src/upstream/README.md`.
