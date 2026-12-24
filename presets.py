"""What this app changes in the engine's built-in voices, from ``presets.json``.

``voices``: eight more, taken from the VieNeu-TTS-Rust project (``source`` in the
file). Hữu Đức needed the repair below too, and is stored with it.

``repairs``: three presets lose the first consonant of a sentence that opens with
ph, s, kh or x ("Phần mềm" as "ần mềm"), in 17-46 % of 48 readings each. Their
speaker embedding does not match their own reference audio, and in two of them that
audio starts mid-word. An embedding recomputed from the reference, less its first
``skip`` frames, brought all three to 0 of 48, and the voice nearer to its reference.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

# Beside this file in a checkout, an install and the PyInstaller bundle alike.
DATA = Path(__file__).resolve().parent / "presets.json"


def apply(tts) -> None:
    """Change the voices of ``tts``, an engine that has just loaded, in place."""
    data = json.loads(DATA.read_text(encoding="utf-8"))
    for fix in data["repairs"]:
        if tts.resolve_voice_name(fix["name"]) != fix["name"]:
            continue
        preset = tts.get_preset_voice(fix["name"])
        emb = np.asarray(preset["speaker_emb"], dtype=np.float32).reshape(-1)
        # Only the preset it was made from: a later vieneu may ship its own repair.
        if (len(preset["codes"]) != fix["frames"]
                or not np.allclose(emb[:len(fix["was"])], fix["was"], atol=1e-4)):
            continue
        preset["speaker_emb"] = np.asarray(fix["speaker_emb"], dtype=np.float32)
        preset["codes"] = preset["codes"][fix["skip"]:]
    for voice in data["voices"]:
        if tts.resolve_voice_name(voice["name"]) is not None:
            continue  # this vieneu ships it itself
        # vieneu has no public way to add a voice that is already enrolled.
        tts._preset_voices[voice["name"]] = {
            "description": voice["description"],
            "gender": voice["gender"],
            "style": voice["style"],
            "featured": None,
            "aliases": [],
            "speaker_emb": np.asarray(voice["speaker_emb"], dtype=np.float32),
            "codes": np.asarray(voice["codes"], dtype=np.int64),
        }
