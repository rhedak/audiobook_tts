"""Chatterbox (Resemble AI, MIT code) via the ``chatterbox-tts`` package (local).

``voice`` selects one of three modes, so each character can have its own:

- ``""`` or ``"default"``: the bundled voice.
- a path ending in ``.pt``: a saved clone prompt, made once with
  ``ChatterboxEngine.save_clone_prompt`` from a short reference recording.
- any other text: the path of a reference recording to clone. The model uses
  about its first 10 seconds. Only clone a voice you have the right to use.

``emotion`` sets how expressive one call is (the library's ``exaggeration``):
0.5 is neutral, higher is more dramatic. It is independent of the voice, so one
clone prompt serves every level.

Chatterbox has no voice-design descriptions. Output carries an imperceptible
Perth watermark added by the library.

Needs its own environment: it pins transformers versions that conflict with
``qwen-tts`` and ``omnivoice``.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from pydub import AudioSegment

from audiobook_tts.engines.base import LocalEngine, pcm_to_segment

DEFAULT_VOICES = ("", "default")

# chatterbox 0.1.7 stops after 1000 speech tokens (about 40 s of audio) and drops
# the rest of the text, so long paragraphs are spoken a few sentences at a time.
MAX_CHUNK_CHARS = 300
_CHUNK_GAP_MS = 150


def split_text(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split *text* into pieces of at most *limit* characters.

    Cuts fall between sentences; a sentence longer than *limit* is cut between
    clauses, then between words.
    """
    pieces = [text.strip()]
    for boundary in (r"(?<=[.!?…])\s+|(?<=[.!?…][\"'”’])\s+", r"(?<=[,;:—])\s+", r"\s+"):
        pieces = [
            part
            for piece in pieces
            for part in (re.split(boundary, piece) if len(piece) > limit else [piece])
        ]
    chunks: list[str] = []
    for piece in pieces:
        if chunks and len(chunks[-1]) + 1 + len(piece) <= limit:
            chunks[-1] = f"{chunks[-1]} {piece}"
        else:
            chunks.append(piece)
    return chunks


class ChatterboxEngine(LocalEngine):
    name = "chatterbox"
    default_voice = ""
    supports_emotion = True

    def __init__(
        self,
        device: str = "mps",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
    ) -> None:
        self.device = device
        # Library defaults. exaggeration is the level for calls that give no
        # emotion; raising it also speeds speech up, and a lower cfg_weight
        # slows the pacing again.
        self.exaggeration = exaggeration
        self.cfg_weight = cfg_weight
        self._model = None
        # Voice string -> the model's conditionals for that voice.
        self._voices: dict[str, object] = {}

    def _load(self):
        if self._model is None:
            from chatterbox.tts import ChatterboxTTS

            self._model = ChatterboxTTS.from_pretrained(device=self.device)
            # Cloning overwrites model.conds, so keep the bundled voice.
            self._voices.update(dict.fromkeys(DEFAULT_VOICES, self._model.conds))
        return self._model

    def _prepare(self, ref_audio: str):
        """Encode a reference recording and return its conditionals."""
        path = Path(ref_audio).expanduser()
        if not path.is_file():
            raise ValueError(
                f"chatterbox voice {ref_audio!r} is not a reference recording, a .pt "
                'clone prompt or "default"'
            )
        model = self._load()
        model.prepare_conditionals(str(path), exaggeration=self.exaggeration)
        return model.conds

    def _conditionals(self, voice: str):
        model = self._load()
        if voice not in self._voices:
            if voice.endswith(".pt"):
                from chatterbox.tts import Conditionals

                path = Path(voice).expanduser()
                # model.device, not self.device: the library falls back to CPU without MPS.
                self._voices[voice] = Conditionals.load(path, map_location="cpu").to(model.device)
            else:
                self._voices[voice] = self._prepare(voice)
        return self._voices[voice]

    def save_clone_prompt(self, ref_audio: str, ref_text: str, out_path: str) -> None:
        """Encode a reference recording once and save it for reuse.

        *ref_text* is not used: Chatterbox needs no transcript. It is accepted so
        every engine with clone prompts has the same signature.
        """
        self._prepare(ref_audio).save(out_path)

    async def synthesize(
        self, text: str, voice: str, emotion: float | None = None
    ) -> AudioSegment:
        return await asyncio.to_thread(self._generate, text, voice, emotion)

    async def synthesize_seeded(
        self, text: str, voice: str, seed: int, emotion: float | None = None
    ) -> AudioSegment:
        """Like ``synthesize``, but the same inputs and seed give the same audio."""
        return await asyncio.to_thread(self._generate_seeded, text, voice, seed, emotion)

    def _generate_seeded(
        self, text: str, voice: str, seed: int, emotion: float | None = None
    ) -> AudioSegment:
        import torch

        torch.manual_seed(seed)
        return self._generate(text, voice, emotion)

    def _generate(self, text: str, voice: str, emotion: float | None = None) -> AudioSegment:
        model = self._load()
        model.conds = self._conditionals(voice)
        level = self.exaggeration if emotion is None else emotion
        audio: AudioSegment | None = None
        for chunk in split_text(text):
            wav = model.generate(
                chunk, exaggeration=level, cfg_weight=self.cfg_weight
            )
            segment = pcm_to_segment(wav.squeeze(0).cpu().numpy(), model.sr)
            if audio is None:
                audio = segment
            else:
                gap = AudioSegment.silent(duration=_CHUNK_GAP_MS, frame_rate=model.sr)
                audio = audio + gap + segment
        return audio
