# Decisions from studying other repositories

Append-only. Each entry is a pattern seen elsewhere and why it was or was not
taken here; a changed verdict gets a new entry and the old one a `Superseded-by`
line. Adopted patterns are not listed: their record is the commit that landed them.

### 2026-10-09 — Upgrade vieneu past 3.8.3
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432
- Verdict: reject
- Status: rejected
- Reason: the installed 3.8.3 is upstream HEAD for the whole text pipeline (`diff -w`); HEAD adds only `check_sampling`, a GPU guard for sampling settings this app never passes.
- Superseded-by: none

### 2026-10-09 — Upgrade sea-g2p to 0.10.0
- Upstream: https://github.com/pnnbao97/sea-g2p@e825173
- Verdict: reject
- Status: rejected
- Reason: 0.10.0 adds a C ABI and moves the PyO3 wrapper; the Vietnamese normalizer reads the same, so none of the unit or acronym faults it has is fixed by it.
- Superseded-by: none

### 2026-10-09 — Fork sea-g2p, or rebuild its sea_g2p.bin, to add embedded terms
- Upstream: https://github.com/pnnbao97/sea-g2p@e825173
- Verdict: reject
- Status: rejected
- Reason: its tables are compiled into the Rust crate and its dictionary path is ignored (`g2p.py:32`), so a fork means maintaining a Rust build; `respell.py` before it reaches the same words.
- Superseded-by: none

### 2026-10-09 — Sentence splitting, chunk packing, short-chunk merge, pause table, repetition window
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432
- Verdict: reject
- Status: rejected
- Reason: already in effect: the server reads through `infer_stream` / `infer`, which run `normalize_to_chunks_v3_with_gaps` and the rest; adopting them again would be two mechanisms for one job.
- Superseded-by: none

### 2026-10-09 — Guard against a repeated phrase by frames per phoneme character
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432
- Verdict: reject
- Status: rejected
- Reason: a measured loop adds 15-20 % frames to a 120-character chunk, inside the normal spread (p50 0.53, p99 1.10 frames per phoneme character), so no threshold catches it without rejecting good readings; `CHUNK_CHARS = 120` already gave 0 of 20.
- Superseded-by: none

### 2026-10-09 — Whisper verify and automatic re-read inside the server
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432 (and docs/verify-whisper.md here)
- Verdict: reject
- Status: rejected
- Reason: deliberately deferred here before: it adds ~1 GB to the installer and hit NSIS's 2 GB limit; scoring takes belongs to the client (OpenMontage `takes.py`).
- Superseded-by: none

### 2026-10-09 — Expose sampling settings (temperature, top_k...) in the API
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432
- Verdict: reject
- Status: rejected
- Reason: no failure here calls for them; they widen the API and the queue's cost per reading.
- Superseded-by: none

### 2026-10-09 — Codec padding of a cloned voice's reference audio
- Upstream: https://github.com/pnnbao97/VieNeu-TTS@8534432
- Verdict: reject
- Status: rejected
- Reason: the app reads with preset voices only and never clones one.
- Superseded-by: none

### 2026-10-09 — Move to another bilingual model (ZeroTTS, MOSS-TTS, Chatterbox...)
- Upstream: https://github.com/nguyenhungplatform/ZeroTTS (and others, fetched 2026-10-09)
- Verdict: reject
- Status: rejected
- Reason: the faults found were in the text front end, not the model; the alternatives' quality claims are their own, none compared against VieNeu, and most need a GPU this server lacks.
- Superseded-by: none

### 2026-10-09 — Report sea-g2p's unit and number faults upstream
- Upstream: https://github.com/pnnbao97/sea-g2p@e825173
- Verdict: decision-item
- Status: rejected
- Reason: the owner chose to fix them on this side only (mW read as megawatts, µ dropped, 1-2m as a date, 0x as times, "gi" without its vowel, "năm năm" before a number word losing a five).
- Superseded-by: none

### 2026-12-24 — Run the Rust model on the GPU (Candle CUDA)
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: upstream's own figures put one stream at RTF 0.37-0.39 on an RTX 3060, slower than the same model on its CPU (0.18) and than PyTorch on CUDA here (0.30).
- Superseded-by: none

### 2026-12-24 — Take the whole upstream server, or its text front end
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: it bundles sea-g2p 0.10 while the pronunciation rules here are tuned to 0.11, and starting this app's Python costs 0.7 s in all; only the model was taken (`native/`, docs/rust-engine.md).
- Superseded-by: none

### 2026-12-24 — Read a sentence again when it opens too loud
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: measured here: no fewer lost consonants; the voices that lost them had faulty preset data, repaired in `presets.py`.
- Superseded-by: none

### 2026-12-24 — Trim the tail of a cloned voice's reference
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: measured here: no gain in likeness or in lost consonants.
- Superseded-by: none

### 2026-12-24 — Split the sampling of the codebook layers in the ONNX engine
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: measured here: no gain in speed. The Rust engine has it, as part of the code taken unchanged.
- Superseded-by: none

### 2026-12-24 — Emotion and EQ shaping of the finished audio
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: it changes the voice after the model instead of how the text is read, and nothing here asks for it.
- Superseded-by: none

### 2026-12-24 — The nano model at 24 kHz
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: half the sample rate of the present model, for a speed the q8 model already gives.
- Superseded-by: none

### 2026-12-24 — Keep a GPU build beside the Rust CPU engine
- Upstream: https://github.com/vuisme/VieNeu-TTS-Rust@v0.2.6
- Verdict: reject
- Status: rejected
- Reason: one listener at a time is how the app is used, and there the CPU reads at RTF 0.16 against CUDA's 0.33 (docs/rust-engine.md); whole files and many listeners at once were faster on the GPU and were given up for one 1.3 GB build instead of a second one of 5.3 GB.
- Superseded-by: none
