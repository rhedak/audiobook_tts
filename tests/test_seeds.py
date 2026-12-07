"""Seeds for voice samples and clone prompts, using a fake engine (no model weights)."""

import json

import pytest
from pydub import AudioSegment

from audiobook_tts import cli


class _SeededEngine:
    name = "fake"

    def __init__(self):
        self.calls = []

    async def synthesize_seeded(self, text, voice, seed):
        self.calls.append((voice, seed))
        return AudioSegment.silent(duration=50)


class _UnseededEngine:
    name = "fake-unseeded"

    async def synthesize(self, text, voice):
        return AudioSegment.silent(duration=50)


def test_design_and_seed_accepts_string_or_dict():
    assert cli._design_and_seed("male, low pitch", None) == ("male, low pitch", None)
    assert cli._design_and_seed({"design": "x", "seed": 7}, 1) == ("x", 7)
    assert cli._design_and_seed({"design": "x"}, 3) == ("x", 3)


def test_seeded_engine_without_seed_is_an_error():
    import asyncio

    with pytest.raises(SystemExit, match="no seed"):
        asyncio.run(cli._synthesize(_SeededEngine(), "hi", "x", None, "voice 'A'"))


def test_unseeded_engine_ignores_seed():
    import asyncio

    seg = asyncio.run(cli._synthesize(_UnseededEngine(), "hi", "x", None, "voice 'A'"))
    assert len(seg) == 50


def test_build_samples_records_each_seed(tmp_path, monkeypatch):
    story = tmp_path / "story"
    (story / "speaker_tags").mkdir(parents=True)
    (story / "speaker_tags" / "candidates.json").write_text(
        json.dumps({
            "engine": "omnivoice",
            "candidates": {
                "a": {"design": "male, low pitch", "seed": 11},
                "b": "female, high pitch",
            },
        })
    )
    engine = _SeededEngine()
    monkeypatch.setattr(cli, "get_engine", lambda name, **kw: engine)

    cli.build_samples(story, seed=42)

    assert engine.calls == [("male, low pitch", 11), ("female, high pitch", 42)]
    seeds = json.loads((story / "speaker_tags" / "samples" / "seeds.json").read_text())
    spoken = cli._candidate_text({}, story)  # after respellings, as the model hears it
    assert seeds == {
        "a": {"design": "male, low pitch", "seed": 11, "text": spoken},
        "b": {"design": "female, high pitch", "seed": 42, "text": spoken},
    }


def test_candidate_can_speak_its_own_text(tmp_path, monkeypatch):
    story = tmp_path / "story"
    (story / "speaker_tags").mkdir(parents=True)
    (story / "speaker_tags" / "candidates.json").write_text(
        json.dumps({
            "engine": "omnivoice",
            "candidates": {
                "narr": {"design": "female, young adult", "seed": 1,
                         "text": "Draconia Malfoy was eleven years old."},
                "kid": {"design": "female, child", "seed": 2,
                        "text": "I'm always kind. To people who deserve it."},
            },
        })
    )
    engine = _SeededEngine()
    monkeypatch.setattr(cli, "get_engine", lambda name, **kw: engine)
    cli.build_samples(story)

    seeds = json.loads((story / "speaker_tags" / "samples" / "seeds.json").read_text())
    assert seeds["narr"]["text"] == "Draconia Malfoy was eleven years old."
    assert seeds["kid"]["text"] == "I'm always kind. To people who deserve it."


def test_build_samples_without_any_seed_fails(tmp_path, monkeypatch):
    story = tmp_path / "story"
    (story / "speaker_tags").mkdir(parents=True)
    (story / "speaker_tags" / "candidates.json").write_text(
        json.dumps({"engine": "omnivoice", "candidates": {"a": "male"}})
    )
    monkeypatch.setattr(cli, "get_engine", lambda name, **kw: _SeededEngine())
    with pytest.raises(SystemExit, match="no seed"):
        cli.build_samples(story, seed=None)
