"""The VieNeu engine with its model run by Rust instead of ONNX Runtime.

vieneu's own class still does everything around the model - voices, text, phonemes,
chunks, pauses, cloning - so what is read is the same; only the numbers are worked out by
``vieneu_native`` (``native/``), from one quantised 188 MB file. ``docs/rust-engine.md``
has what that changed: half the time per second of audio, a third of the memory.
"""
from __future__ import annotations

import os
import random
import threading
from functools import cached_property
from pathlib import Path

import numpy as np

MODEL_REPO = "pnnbao-ump/VieNeu-TTS-v3-Turbo"
MODEL_FILE = "gguf/vieneu-v3-turbo-q8_0.gguf"
# More hardly helps - the steps are too small to share further - and would take the whole
# machine for it: RTF 0.16 with four to six, 0.135 with fourteen (docs/rust-engine.md).
MAX_THREADS = 6


def available() -> str | None:
    """Why the Rust engine cannot be used here, or None when it can."""
    try:
        import vieneu_native  # noqa: F401
    except ImportError as exc:
        return f"no vieneu_native module ({exc})"
    return None


def load(threads: int = 0):
    """A ``vieneu.Vieneu`` whose model runs in Rust.

    :param threads: CPU threads for a reading; 0 picks them. The first load in a process
        settles it.
    :raises Exception: the module, or the model file, cannot be had.
    """
    from vieneu import Vieneu
    from vieneu._v3_turbo_engine import onnx_runtime_lite

    why = available()
    if why:
        raise RuntimeError(why)
    engine = _engine_class(onnx_runtime_lite.OnnxV3LiteEngine)
    # vieneu picks its engine class by this name while it is being constructed.
    plain, onnx_runtime_lite.OnnxV3LiteEngine = onnx_runtime_lite.OnnxV3LiteEngine, engine
    try:
        return Vieneu(device="cpu", threads=threads)
    finally:
        onnx_runtime_lite.OnnxV3LiteEngine = plain


def _min_frames(phonemes: str) -> int:
    """The fewest 80 ms frames ``phonemes`` can take: an end the model calls for before
    that would cut the last syllables off. VieNeu-TTS-Rust's figures."""
    from vieneu_utils.core_utils import is_cue_only, syllable_count

    if is_cue_only(phonemes):
        return 2
    syllables = syllable_count(phonemes)
    return max(4, syllables * 3 // 2) if syllables > 1 else (1, 3)[syllables]


def _engine_class(base):
    """``base`` (vieneu's ``OnnxV3LiteEngine``) reading with ``vieneu_native``.

    What it inherits is cloning, which stays on ONNX Runtime: the encoders have no Rust
    version, and are opened by the first clone rather than at every start.
    """
    from vieneu._v3_turbo_engine import onnx_runtime_lite as lite
    from vieneu_utils import core_utils

    class RustEngine(base):
        def __init__(self, checkpoint_path: str = MODEL_REPO, threads: int = 0, **_):
            import json

            from huggingface_hub import hf_hub_download
            from tokenizers import Tokenizer

            threads = threads or min(os.cpu_count() or 1, MAX_THREADS)
            # Candle sizes the pool that reads the prompt from these, once per process.
            for name in ("RAYON_NUM_THREADS", "CANDLE_NUM_THREADS"):
                os.environ[name] = str(threads)
            import vieneu_native

            self._model = vieneu_native.Model(hf_hub_download(checkpoint_path, MODEL_FILE),
                                              threads)
            self.tokenizer = Tokenizer.from_str(self._model.tokenizer)
            self.cfg = config = json.loads(self._model.config)
            self.checkpoint_path = checkpoint_path
            self.use_speaker_embedding = True
            self.speaker_encoder_filename = config.get("speaker_encoder_filename",
                                                       "speaker_encoder.onnx")
            self.speaker_encoder = None
            self._sess_codec_enc = None
            self._lock = threading.RLock()
            self._threads = threads
            self.device = lite._Dev()

        @cached_property
        def _so(self):
            import onnxruntime as ort

            options = ort.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = self._threads
            # Waiting threads that spin would take the cores a reading is using.
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            return options

        @cached_property
        def denoiser(self):
            return self._load_denoiser()

        @cached_property
        def _codec_enc_path(self):
            files = [name for name in lite._CODEC_FILES if "_encode" in name]
            return str(Path(self._fetch(lite._CODEC_REPO, files, None)) / files[0])

        def infer_stream(self, phonemes, speaker_emb, ref_codes=None, use_ref_codes=True,
                         temperature=0.8, top_k=25, top_p=0.95, max_new_frames=300,
                         repetition_penalty=1.2,
                         repetition_window=lite.DEFAULT_REP_WINDOW, **_):
            """Float32 pieces at 48 kHz, each worked out when it is asked for."""
            most = min(max_new_frames, core_utils.max_expected_frames(phonemes))
            codes = ref_codes if use_ref_codes and ref_codes is not None else []
            pieces = self._model.read(
                self.tokenizer.encode(phonemes, add_special_tokens=False).ids,
                np.asarray(speaker_emb, dtype=np.float32).reshape(-1).tolist(),
                np.asarray(codes, dtype=np.int64).tolist(),
                max_frames=most, min_frames=min(_min_frames(phonemes), most),
                temperature=temperature, top_k=top_k, top_p=top_p,
                repetition_penalty=repetition_penalty, repetition_window=repetition_window,
                seed=random.getrandbits(64))
            for piece in pieces:
                yield np.frombuffer(piece, dtype=np.float32)

        def infer(self, phonemes, max_new_frames=300, **how):
            """The whole reading of ``phonemes``. A very short one that says more than it
            was given is read again, as vieneu's own engines do."""
            most = min(max_new_frames, core_utils.max_expected_frames(phonemes))

            def once():
                pieces = list(self.infer_stream(phonemes, max_new_frames=most, **how))
                wav = np.concatenate([np.zeros(0, dtype=np.float32), *pieces])
                frames = len(wav) // core_utils.CODEC_SAMPLES_PER_FRAME
                return wav, core_utils.babble_suspect(wav, self.SAMPLE_RATE, phonemes, most,
                                                      frames)

            wav, verdict = once()
            for _ in range(getattr(self, "babble_retries", core_utils.BABBLE_MAX_RETRIES)):
                if not verdict[0]:
                    break
                again, better = once()
                if len(again) and core_utils.babble_prefer(better, verdict):
                    wav, verdict = again, better
            return wav

    return RustEngine
