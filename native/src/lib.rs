//! The VieNeu-TTS v3 Turbo model on the CPU, as a Python module.
//!
//! Token ids and a voice go in, 48 kHz audio comes out piece by piece. Everything before
//! (text, phonemes, tokens) and after (pauses, speed) stays in Python. The mathematics is
//! VieNeu-TTS-Rust's, vendored unchanged in `upstream/`; `reading.rs` is its frame loop.

#[path = "upstream/audiocpp_gguf.rs"]
#[allow(dead_code, clippy::all)]
mod audiocpp_gguf;
#[path = "upstream/candle_moss.rs"]
#[allow(dead_code, clippy::all)]
mod candle_moss;
#[path = "upstream/candle_v3_turbo.rs"]
#[allow(dead_code, clippy::all)]
mod candle_v3_turbo;
#[path = "upstream/fast_f32.rs"]
#[allow(dead_code, clippy::all)]
mod fast_f32;
#[path = "upstream/prof.rs"]
#[allow(dead_code, clippy::all)]
mod prof;
mod reading;

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use reading::{Reading, Sampling, Weights};

/// The model's weights, shared by every reading. Loading takes a fraction of a second.
#[pyclass(frozen)]
struct Model {
    weights: Arc<Weights>,
}

#[pymethods]
impl Model {
    /// `Model(path, threads)`: a `.gguf` file with the model, its codec, config and
    /// tokenizer. `threads` applies to the whole process and only to the first model
    /// loaded. Raises RuntimeError when the file cannot be read.
    #[new]
    fn new(py: Python<'_>, path: PathBuf, threads: usize) -> PyResult<Self> {
        fast_f32::set_kernel_threads(threads);
        let weights = py
            .detach(|| Weights::load(&path))
            .map_err(PyRuntimeError::new_err)?;
        Ok(Self { weights: Arc::new(weights) })
    }

    /// The model's `config.json`.
    #[getter]
    fn config(&self) -> &str {
        &self.weights.config
    }

    /// The model's `tokenizer.json`, for the `tokenizers` library.
    #[getter]
    fn tokenizer(&self) -> &str {
        &self.weights.tokenizer
    }

    /// A reading of `tokens` (phoneme token ids, without the prompt's own marks): an
    /// iterator of `bytes`, native-endian float32 mono at 48 kHz.
    ///
    /// Each step computes the next piece on the calling thread with the GIL released, so
    /// readings on different threads run side by side, and one that is no longer asked
    /// for more costs nothing. `codes` holds the reference frames, 16 numbers each.
    /// Reading stops after `max_frames` frames of 80 ms, and not before `min_frames`.
    #[pyo3(signature = (tokens, speaker, codes, *, max_frames, min_frames, temperature,
                        top_k, top_p, repetition_penalty, repetition_window, seed))]
    #[allow(clippy::too_many_arguments)]
    fn read(
        &self,
        tokens: Vec<i64>,
        speaker: Vec<f32>,
        codes: Vec<Vec<i64>>,
        max_frames: usize,
        min_frames: usize,
        temperature: f32,
        top_k: usize,
        top_p: f32,
        repetition_penalty: f32,
        repetition_window: usize,
        seed: u64,
    ) -> PyResult<Pieces> {
        let sampling = Sampling {
            temperature,
            top_k,
            top_p,
            repetition_penalty,
            repetition_window,
        };
        let reading = Reading::new(
            self.weights.clone(), &tokens, &speaker, &codes, min_frames, max_frames, sampling, seed,
        )
        .map_err(PyValueError::new_err)?;
        Ok(Pieces { reading: Mutex::new(reading) })
    }
}

/// What `Model.read` returns.
#[pyclass(frozen)]
struct Pieces {
    reading: Mutex<Reading>,
}

#[pymethods]
impl Pieces {
    fn __iter__(this: PyRef<'_, Self>) -> PyRef<'_, Self> {
        this
    }

    fn __next__<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyBytes>>> {
        let piece = py.detach(|| {
            // Poisoned: an earlier step panicked and its state is not to be trusted.
            let mut reading = self.reading.lock().map_err(|_| "the reading failed earlier")?;
            reading.next_piece()
        });
        let piece = piece.map_err(PyRuntimeError::new_err)?;
        Ok(piece.map(|wav| {
            let bytes: Vec<u8> = wav.iter().flat_map(|x| x.to_ne_bytes()).collect();
            PyBytes::new(py, &bytes)
        }))
    }
}

#[pymodule]
fn vieneu_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Model>()?;
    m.add_class::<Pieces>()?;
    Ok(())
}
