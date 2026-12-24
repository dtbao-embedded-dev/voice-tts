# Vendored from VieNeu-TTS-Rust

`audiocpp_gguf.rs`, `candle_moss.rs`, `candle_v3_turbo.rs`, `fast_f32.rs` and `prof.rs` are
byte-for-byte copies from `crates/vieneu-tts/src/` of
<https://github.com/vuisme/VieNeu-TTS-Rust> at `v0.2.6`, Apache-2.0 (`LICENSE`). Do not edit
them: to update, copy the five files of a newer tag and measure again
(`docs/rust-engine.md`). They refer to each other as `crate::<module>`, which is why
`lib.rs` declares them at the crate root.
