//! One reading: the prompt, then frame after frame of audio codes, decoded in pieces.
//!
//! Follows `engine.rs` of VieNeu-TTS-Rust v0.2.6 (Apache-2.0): the prompt rows, the
//! speaker anchor, the sampling of each codebook and the size of the pieces are its own,
//! so that what was measured of that program holds here.

use std::collections::{HashMap, VecDeque};
use std::path::Path;
use std::sync::Arc;
use std::time::Instant;

use rand::rngs::StdRng;
use rand::{Rng, SeedableRng};
use serde_json::Value;

use crate::audiocpp_gguf::AudiocppGguf;
use crate::candle_moss::{MossAudioCodec, MossStreamSession};
use crate::candle_v3_turbo::{CandleV3Turbo, SemanticKvCache};
use crate::fast_f32;

const SAMPLE_RATE: f64 = 48_000.0;
/// Frames in the first piece, and whenever playback is about to run dry: 0.32 s of audio.
const LEAD_IN_FRAMES: usize = 4;
/// Frames in a piece once playback is far enough ahead: larger ones decode faster.
const FULL_FRAMES: usize = 25;
/// `eps` of the LayerNorm in the speaker projection; the file does not carry it.
const ANCHOR_EPS: f64 = 1e-5;

/// Ids of the tokens that frame a prompt.
struct Marks {
    style: i64,
    text_start: i64,
    text_end: i64,
    speech: i64,
    speech_end: i64,
    reference: i64,
}

/// Everything read from the model file; never changes, so readings share it.
pub struct Weights {
    model: CandleV3Turbo,
    codec: MossAudioCodec,
    marks: Marks,
    pub config: String,
    pub tokenizer: String,
}

pub struct Sampling {
    pub temperature: f32,
    pub top_k: usize,
    pub top_p: f32,
    /// Divides the score of a code used in the last `repetition_window` frames (0: ever).
    pub repetition_penalty: f32,
    pub repetition_window: usize,
}

impl Weights {
    pub fn load(path: &Path) -> Result<Self, String> {
        let file = AudiocppGguf::from_file(path)?;
        let (model, config, tokenizer) = CandleV3Turbo::load_from_gguf(&file, false)?;
        let codec = MossAudioCodec::load_from_gguf(&file, &model.device)?;
        let values: Value =
            serde_json::from_str(&config).map_err(|e| format!("config.json: {e}"))?;
        let id = |key: &str| {
            values[key].as_i64().ok_or_else(|| format!("config.json has no {key}"))
        };
        let marks = Marks {
            style: id("default_style_token_id")?,
            text_start: id("text_prompt_start_token_id")?,
            text_end: id("text_prompt_end_token_id")?,
            speech: id("speech_generation_start_token_id")?,
            speech_end: id("speech_generation_end_token_id")?,
            reference: id("audio_ref_slot_token_id")?,
        };
        if codec.sample_rate as f64 != SAMPLE_RATE {
            return Err(format!("the codec runs at {} Hz, not 48000", codec.sample_rate));
        }
        for mark in [marks.style, marks.text_start, marks.text_end, marks.speech, marks.reference] {
            if mark < 0 || mark as usize >= model.text_vocab {
                return Err(format!("config.json: token {mark} is outside the vocabulary"));
            }
        }
        Ok(Self { model, codec, marks, config, tokenizer })
    }

    fn hidden(&self) -> usize {
        self.model.cfg.hidden_size
    }

    fn codebooks(&self) -> usize {
        self.model.cfg.n_vq
    }

    fn text_row(&self, token: i64) -> &[f32] {
        let h = self.hidden();
        &self.model.text_emb_f32[token as usize * h..][..h]
    }

    fn code_row(&self, book: usize, code: i64) -> &[f32] {
        let h = self.hidden();
        &self.model.audio_emb_f32[(book * self.model.audio_vocab + code as usize) * h..][..h]
    }

    /// The voice as an offset added to every input: a linear layer, then a LayerNorm.
    fn anchor(&self, speaker: &[f32]) -> Result<Vec<f32>, String> {
        let m = &self.model;
        let (Some(w), Some(b), Some(ln_w), Some(ln_b)) =
            (&m.xvec_w, &m.xvec_b, &m.xvec_ln_w, &m.xvec_ln_b)
        else {
            return Err("the model has no speaker projection".into());
        };
        if speaker.len() != m.spk_dim || speaker.iter().all(|&x| x == 0.0) {
            return Err(format!("a voice is {} numbers, not all zero", m.spk_dim));
        }
        let projected: Vec<f64> = w
            .chunks_exact(m.spk_dim)
            .zip(b)
            .map(|(row, bias)| {
                (bias + row.iter().zip(speaker).map(|(a, b)| a * b).sum::<f32>()) as f64
            })
            .collect();
        let n = projected.len() as f64;
        let mean = projected.iter().sum::<f64>() / n;
        let variance = projected.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / n;
        let scale = 1.0 / (variance + ANCHOR_EPS).sqrt();
        Ok(projected
            .iter()
            .zip(ln_w.iter().zip(ln_b))
            .map(|(x, (w, b))| ((x - mean) * scale) as f32 * w + b)
            .collect())
    }

    /// Adds one input row to `out`: a text token, a code per codebook (or none), the voice.
    fn embed(&self, token: i64, codes: &[i64], anchor: &[f32], out: &mut Vec<f32>) {
        let from = out.len();
        out.extend_from_slice(self.text_row(token));
        let row = &mut out[from..];
        for (book, &code) in codes.iter().enumerate() {
            // The padding id lies past the last code and stands for nothing.
            if code >= 0 && (code as usize) < self.model.audio_vocab {
                add(row, self.code_row(book, code));
            }
        }
        add(row, anchor);
    }
}

fn add(to: &mut [f32], what: &[f32]) {
    for (a, b) in to.iter_mut().zip(what) {
        *a += b;
    }
}

/// The codes of the first codebook used lately, which are made less likely.
#[derive(Default)]
struct Recent {
    order: VecDeque<i64>,
    counts: HashMap<i64, usize>,
}

impl Recent {
    fn add(&mut self, code: i64, window: usize) {
        if window > 0 && self.order.len() >= window {
            if let Some(old) = self.order.pop_front() {
                if let Some(count) = self.counts.get_mut(&old) {
                    *count -= 1;
                    if *count == 0 {
                        self.counts.remove(&old);
                    }
                }
            }
        }
        self.order.push_back(code);
        *self.counts.entry(code).or_insert(0) += 1;
    }
}

/// Temperature, top-k and top-p of a codebook. The first carries the words, the next three
/// the timbre and the rest fine detail, where a stray pick is heard as hiss: the further
/// down, the closer to the best guess.
fn schedule(book: usize, s: &Sampling) -> (f32, usize, f32) {
    let (heat, hottest, k, p) = match book {
        0 => (0.90, 1.35, 20, 0.92),
        1..=3 => (0.68, 1.0, 12, 0.90),
        _ => (0.38, 0.75, 6, 0.85),
    };
    let k = if s.top_k > 0 { s.top_k.min(k) } else { k };
    ((s.temperature * heat).clamp(0.05, hottest), k, s.top_p.min(p))
}

/// Draws a code from `logits`; the best one when `s.temperature` is 0.
fn draw(mut logits: Vec<f32>, book: usize, s: &Sampling, recent: &Recent, rng: &mut StdRng) -> i64 {
    if book == 0 && s.repetition_penalty != 1.0 {
        for &code in recent.counts.keys() {
            let score = &mut logits[code as usize];
            *score = if *score < 0.0 { *score * s.repetition_penalty } else { *score / s.repetition_penalty };
        }
    }
    let mut candidates: Vec<(usize, f32)> = logits.into_iter().enumerate().collect();
    let best_first = |a: &(usize, f32), b: &(usize, f32)| b.1.total_cmp(&a.1);
    if s.temperature <= 0.0 {
        return candidates.into_iter().min_by(best_first).map_or(0, |c| c.0 as i64);
    }
    let (temperature, k, p) = schedule(book, s);
    if k < candidates.len() {
        candidates.select_nth_unstable_by(k - 1, best_first);
        candidates.truncate(k);
    }
    candidates.sort_unstable_by(best_first);
    let top = candidates[0].1;
    let mut weights: Vec<f64> =
        candidates.iter().map(|c| (((c.1 - top) / temperature) as f64).exp()).collect();
    let total: f64 = weights.iter().sum();
    // Keep the likeliest codes until they add up to `p`, the one that crosses it included.
    let mut sum = 0.0;
    let kept = weights.iter().take_while(|&&w| {
        let keep = sum < p as f64 * total;
        sum += w;
        keep
    });
    let kept = kept.count().max(1);
    weights.truncate(kept);
    let mut left = rng.r#gen::<f64>() * weights.iter().sum::<f64>();
    for (candidate, weight) in candidates.iter().zip(&weights) {
        left -= weight;
        if left <= 0.0 {
            return candidate.0 as i64;
        }
    }
    candidates[0].0 as i64
}

pub struct Reading {
    weights: Arc<Weights>,
    anchor: Vec<f32>,
    /// The prompt's embeddings until the first piece is asked for.
    prompt: Vec<f32>,
    state: Vec<f32>,
    cache: SemanticKvCache,
    codec: MossStreamSession,
    sampling: Sampling,
    recent: Recent,
    rng: StdRng,
    min_frames: usize,
    max_frames: usize,
    frames: usize,
    ended: bool,
    /// Samples handed out, and since when: how far ahead of playback this is.
    sent: usize,
    since: Option<Instant>,
}

impl Reading {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        weights: Arc<Weights>,
        tokens: &[i64],
        speaker: &[f32],
        codes: &[Vec<i64>],
        min_frames: usize,
        max_frames: usize,
        sampling: Sampling,
        seed: u64,
    ) -> Result<Self, String> {
        let vocab = weights.model.text_vocab as i64;
        if let Some(bad) = tokens.iter().find(|t| !(0..vocab).contains(*t)) {
            return Err(format!("token {bad} is outside the vocabulary"));
        }
        if codes.iter().any(|frame| frame.len() != weights.codebooks()) {
            return Err(format!("a reference frame is {} codes", weights.codebooks()));
        }
        let anchor = weights.anchor(speaker)?;
        let marks = &weights.marks;
        let mut prompt = Vec::with_capacity((tokens.len() + codes.len() + 3) * weights.hidden());
        let text = [marks.style, marks.text_start].into_iter().chain(tokens.iter().copied());
        for token in text.chain([marks.text_end]) {
            weights.embed(token, &[], &anchor, &mut prompt);
        }
        for frame in codes {
            weights.embed(marks.reference, frame, &anchor, &mut prompt);
        }
        Ok(Self {
            anchor,
            prompt,
            state: Vec::new(),
            cache: weights.model.new_semantic_cache(),
            codec: weights.codec.new_decode_session(),
            sampling,
            recent: Recent::default(),
            rng: StdRng::seed_from_u64(seed),
            min_frames,
            max_frames,
            frames: 0,
            ended: false,
            sent: 0,
            since: None,
            weights,
        })
    }

    /// The next piece of audio, or None at the end.
    pub fn next_piece(&mut self) -> Result<Option<Vec<f32>>, String> {
        let weights = self.weights.clone();
        let hidden = weights.hidden();
        if !self.prompt.is_empty() {
            let prompt = std::mem::take(&mut self.prompt);
            self.state = weights.model.semantic_forward_last(
                &prompt, prompt.len() / hidden, &mut self.cache)?;
        }
        while !self.ended && self.frames < self.max_frames {
            let mut group: Vec<Vec<i64>> = Vec::with_capacity(FULL_FRAMES);
            let wanted = self.piece_frames();
            while group.len() < wanted && !self.ended && self.frames < self.max_frames {
                let (codes, end) = self.frame(&weights)?;
                self.frames += 1;
                self.ended = end && self.frames >= self.min_frames;
                if !self.ended && self.frames < self.max_frames {
                    let mut input = Vec::with_capacity(hidden);
                    weights.embed(weights.marks.speech, &codes, &self.anchor, &mut input);
                    self.state = weights.model.semantic_forward_last(&input, 1, &mut self.cache)?;
                }
                group.push(codes);
            }
            let wav = weights.codec.decode_step(&mut self.codec, &group)?;
            if !wav.is_empty() {
                self.since.get_or_insert_with(Instant::now);
                self.sent += wav.len();
                return Ok(Some(wav));
            }
        }
        Ok(None)
    }

    /// How many frames the next piece takes: few while the listener is about to run out.
    fn piece_frames(&self) -> usize {
        let Some(since) = self.since else { return LEAD_IN_FRAMES };
        let ahead = self.sent as f64 / SAMPLE_RATE - since.elapsed().as_secs_f64();
        match ahead {
            a if a < 0.20 => LEAD_IN_FRAMES,
            a if a < 0.55 => 6,
            a if a < 1.10 => 8,
            _ => FULL_FRAMES,
        }
    }

    /// The codes of one frame, and whether the model says the text ends with it.
    fn frame(&mut self, weights: &Weights) -> Result<(Vec<i64>, bool), String> {
        let (model, h) = (&weights.model, weights.hidden());
        let mut cache = model.new_acoustic_cache();
        let mut input = Vec::with_capacity(2 * h);
        input.extend_from_slice(&self.state);
        input.extend_from_slice(weights.text_row(weights.marks.speech));
        let first = model.acoustic_forward(&input, &[0, 1], &mut cache)?;
        let mut out = first[h..2 * h].to_vec();
        let mut codes = Vec::with_capacity(weights.codebooks());
        for book in 0..weights.codebooks() {
            if book > 0 {
                let previous = weights.code_row(book - 1, codes[book - 1]);
                out = model.acoustic_forward(previous, &[book as u32 + 1], &mut cache)?;
            }
            let table = &model.audio_emb_f32[book * model.audio_vocab * h..][..model.audio_vocab * h];
            let mut logits = vec![0.0; model.audio_vocab];
            fast_f32::gemv(table, &out[..h], &mut logits);
            let code = draw(logits, book, &self.sampling, &self.recent, &mut self.rng);
            if book == 0 {
                self.recent.add(code, self.sampling.repetition_window);
            }
            codes.push(code);
        }
        let mut likeliest = (0, f32::NEG_INFINITY);
        for (token, row) in model.text_emb_f32.chunks_exact(h).enumerate() {
            let score = fast_f32::dot(&first[..h], row);
            if score > likeliest.1 {
                likeliest = (token as i64, score);
            }
        }
        Ok((codes, likeliest.0 == weights.marks.speech_end))
    }
}
