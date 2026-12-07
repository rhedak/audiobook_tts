"""Chatterbox engine and its CLI wiring, using fake models (no weights needed)."""

import json

import numpy as np
import pytest
from pydub import AudioSegment

from audiobook_tts import cli
from audiobook_tts.build import build_chapter, plan_utterances
from audiobook_tts.engines import get_engine
from audiobook_tts.engines.chatterbox import MAX_CHUNK_CHARS, ChatterboxEngine, split_text
from audiobook_tts.speakers import split_speaker_segments

SR = 24_000


class _Wav:
    """Stands in for the torch tensor that ``generate`` returns."""

    def squeeze(self, dim):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return np.zeros(SR // 2, dtype=np.float32)


class _FakeModel:
    sr = SR

    def __init__(self):
        self.conds = "bundled"
        self.calls = []
        self.prepared = []

    def prepare_conditionals(self, path, exaggeration):
        self.prepared.append(path)
        self.conds = f"clone of {path}"

    def generate(self, text, **kwargs):
        self.calls.append((text, self.conds, kwargs))
        return _Wav()


def _engine_with_fake_model(**options):
    engine = ChatterboxEngine(**options)
    engine._model = _FakeModel()
    engine._voices = {"": "bundled", "default": "bundled"}
    return engine


def test_get_engine_returns_chatterbox_without_loading_model():
    engine = get_engine("chatterbox")
    assert engine.name == "chatterbox"
    assert engine._model is None


def test_bundled_voice_returns_after_a_clone(tmp_path):
    ref = tmp_path / "mara.wav"
    ref.write_bytes(b"x")
    engine = _engine_with_fake_model()
    for voice in (str(ref), "", str(ref), "default"):
        engine._generate("Hi.", voice)

    clone = f"clone of {ref}"
    assert [conds for _, conds, _ in engine._model.calls] == [clone, "bundled", clone, "bundled"]
    assert engine._model.prepared == [str(ref)]  # each recording is encoded once


def test_options_are_passed_to_the_model():
    engine = _engine_with_fake_model(exaggeration=0.7, cfg_weight=0.3)
    seg = engine._generate("Hi.", "")
    assert engine._model.calls[0][2] == {"exaggeration": 0.7, "cfg_weight": 0.3}
    assert seg.frame_rate == SR


def test_design_description_is_a_clear_error():
    with pytest.raises(ValueError, match="not a reference recording"):
        _engine_with_fake_model()._generate("Hi.", "male, low pitch")


def test_long_paragraph_is_spoken_in_pieces_without_losing_words():
    text = " ".join(f'"Sentence number {i} is here," she said.' for i in range(40))
    engine = _engine_with_fake_model()
    seg = engine._generate(text, "")

    chunks = [chunk for chunk, _, _ in engine._model.calls]
    assert len(chunks) > 1
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in chunks)
    assert " ".join(chunks) == text
    assert len(seg) > 500 * len(chunks)


def test_split_text_cuts_a_long_sentence_between_words():
    text = "word " * 100 + "end."
    chunks = split_text(text, limit=50)
    assert all(len(chunk) <= 50 for chunk in chunks)
    assert " ".join(chunks) == text


class _CliEngine:
    name = "chatterbox"

    def __init__(self):
        self.voices = []
        self.saved = []

    async def synthesize_seeded(self, text, voice, seed):
        self.voices.append(voice)
        return AudioSegment.silent(duration=50)

    def save_clone_prompt(self, ref_audio, ref_text, out_path):
        self.saved.append((ref_audio, out_path))


def _story(tmp_path, monkeypatch):
    story = tmp_path / "story"
    (story / "speaker_tags").mkdir(parents=True)
    (story / "refs").mkdir()
    (story / "refs" / "mara.wav").write_bytes(b"x")
    engine = _CliEngine()
    monkeypatch.setattr(cli, "get_engine", lambda name, **kw: engine)
    return story, engine


def _write_voices(story, voices):
    path = story / "speaker_tags" / "voices.json"
    path.write_text(json.dumps({"engine": "chatterbox", "voices": voices}))
    return path


def test_recordings_resolve_inside_the_story(tmp_path, monkeypatch):
    story, _ = _story(tmp_path, monkeypatch)
    _write_voices(story, {"Narrator": {"design": "default"}, "Mara": {"design": "refs/mara.wav"}})

    _, voices = cli._load_voices(story)
    assert voices == {"Narrator": "default", "Mara": str(story / "refs" / "mara.wav")}


def test_samples_clone_the_story_recording(tmp_path, monkeypatch):
    story, engine = _story(tmp_path, monkeypatch)
    (story / "speaker_tags" / "candidates.json").write_text(
        json.dumps({"engine": "chatterbox", "candidates": {"mara": "refs/mara.wav"}})
    )
    cli.build_samples(story, seed=3)
    assert engine.voices == [str(story / "refs" / "mara.wav")]


def test_clone_voices_encodes_the_recording_itself(tmp_path, monkeypatch):
    story, engine = _story(tmp_path, monkeypatch)
    path = _write_voices(
        story, {"Narrator": {"design": "default"}, "Mara": {"design": "refs/mara.wav"}}
    )
    cli.build_clone_prompts(story)  # no seed: nothing is synthesized

    assert engine.saved == [
        (str(story / "refs" / "mara.wav"), str(story / "voices" / "Mara.pt"))
    ]
    assert engine.voices == []
    voices = json.loads(path.read_text())["voices"]
    assert voices == {"Narrator": {"design": "default"}, "Mara": {"design": "voices/Mara.pt"}}


def test_clone_voices_with_a_missing_recording_fails(tmp_path, monkeypatch):
    story, _ = _story(tmp_path, monkeypatch)
    _write_voices(story, {"Narrator": {"design": "refs/nobody.wav"}})
    with pytest.raises(SystemExit, match="no recording"):
        cli.build_clone_prompts(story)


def test_emotion_overrides_the_default_level():
    engine = _engine_with_fake_model(exaggeration=0.4)
    engine._generate("Hi.", "", 0.9)
    engine._generate("Hi.", "")
    assert [kwargs["exaggeration"] for _, _, kwargs in engine._model.calls] == [0.9, 0.4]


def test_tag_sets_the_level_for_the_character_not_the_attribution():
    content = '[[Mara|0.9]]\n\n"Run!" she said.\n\n[[Mara]]\n\n"Fine."\n'
    utts = plan_utterances(content, default_speaker="Narrator")
    assert [(u.speaker, u.emotion) for u in utts] == [
        ("Mara", 0.9),
        ("Narrator", None),
        ("Mara", None),
    ]


@pytest.mark.parametrize("tag", ["Mara|angry", "Mara|3", "Mara|"])
def test_bad_emotion_in_a_tag_is_an_error(tag):
    with pytest.raises(ValueError, match="emotion must be"):
        plan_utterances(f"[[{tag}]]\n\nHi.\n")


def test_emotion_tag_is_not_part_of_the_speaker_name():
    assert split_speaker_segments("[[Mara|0.9]]\n\nHi.\n")[0][0] == "Mara"


class _EmotionEngine:
    name = "chatterbox"
    supports_emotion = True

    def __init__(self):
        self.calls = []

    async def synthesize(self, text, voice, emotion=None):
        self.calls.append((voice, emotion))
        return AudioSegment.silent(duration=50)


async def test_build_uses_tag_then_voice_level(tmp_path):
    chapter = tmp_path / "ch01_x.md"
    chapter.write_text(
        'Dawn.\n\n[[Mara]]\n\n"Hello."\n\n[[Mara|1.2]]\n\n"Run!"\n\n[[Guard]]\n\n"Halt."\n'
    )
    engine = _EmotionEngine()
    await build_chapter(
        chapter,
        tmp_path / "out",
        "n.pt",
        speaker_voices={"Narrator": "n.pt", "Mara": "m.pt"},
        default_speaker="Narrator",
        speaker_emotions={"Narrator": 0.3, "Mara": 0.7},
        engine=engine,
    )
    assert engine.calls == [("n.pt", 0.3), ("m.pt", 0.7), ("m.pt", 1.2), ("n.pt", 0.3)]


def test_voice_levels_are_read_and_checked(tmp_path, monkeypatch):
    story, _ = _story(tmp_path, monkeypatch)
    _write_voices(story, {"Narrator": {"design": "default"}, "Mara": {"design": "x", "emotion": 0.8}})
    assert cli._load_emotions(story) == {"Mara": 0.8}
    _write_voices(story, {"Narrator": {"design": "default", "emotion": "loud"}})
    with pytest.raises(SystemExit, match="emotion must be"):
        cli._load_emotions(story)


def test_clone_voices_handles_a_shared_recording_and_compact_json(tmp_path, monkeypatch):
    story, _ = _story(tmp_path, monkeypatch)
    path = story / "speaker_tags" / "voices.json"
    path.write_text(
        '{"engine":"chatterbox","voices":{'
        '"Narrator":{"design":"refs/mara.wav"},'
        '"Zoë":{"design":"refs/mara.wav","emotion":0.9}}}',
        encoding="utf-8",
    )
    cli.build_clone_prompts(story)

    voices = json.loads(path.read_text(encoding="utf-8"))["voices"]
    assert voices == {
        "Narrator": {"design": "voices/Narrator.pt"},
        "Zoë": {"design": "voices/Zoë.pt", "emotion": 0.9},
    }
