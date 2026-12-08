"""Build audiobook MP3s from a story folder: narrator, speaker voices, clone prompts.

Story folder layout (every path is relative to the story folder)::

    chapters/chNN_*.md              prose, read in one narrator voice
    speaker_tags/chNN_*.md          prose with [[Speaker]] tags (--speakers)
    speaker_tags/voices.json        engine and one voice per speaker
    speaker_tags/pronunciations.json  optional respellings, e.g. {"read by": "reed by"}
    speaker_tags/pacing.json        optional slower pacing, e.g.
                                    {"sentence_pause_ms": 500, "paragraph_extra_ms": 1000}
    speaker_tags/candidates.json    optional voice candidates, for choosing by ear
    speaker_tags/samples/           optional sample clips, one per candidate
    voices/<Speaker>.pt             clone prompts (written by --clone-voices)
    01_cover*                       optional cover image, embedded in the MP3s
    audiobook/                      output: one MP3 per chapter (rebuilt on --force)

``voices.json`` looks like this, with one entry per speaker. A ``design`` is an
engine voice-design string (OmniVoice), an engine voice name (edge), or for
chatterbox the path of a reference recording (``"default"`` for the bundled
voice). A relative ``.pt`` path is a clone prompt inside the story folder.
Chatterbox voices may add ``"emotion"`` (0 to 2, neutral 0.5), and a
``[[Name|0.8]]`` tag overrides it for one passage::

    {"engine": "omnivoice",
     "voices": {"Narrator": {"design": "voices/Narrator.pt"},
                "Gero": {"design": "male, middle-aged, low pitch, american accent"}}}

Usage::

    audiobook-build <story> [--speakers] [--voice VOICE] [--chapter C] [--force]
                    [--album TITLE] [--author NAME] [--no-heteronyms]
    audiobook-build <story> --samples [--seed N]        # one clip per candidate voice
    audiobook-build <story> --clone-voices [--seed N]   # lock each unlocked voice

``--speakers`` builds from the tagged chapters, one voice per speaker. Without
it, the chapters are read in the Narrator's voice. ``--voice`` overrides the
Narrator's voice for one run.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pydub import AudioSegment

from audiobook_tts.build import build_chapter
from audiobook_tts.chapters import chapter_files, select_chapter
from audiobook_tts.engines import get_engine
from audiobook_tts.engines.chatterbox import DEFAULT_VOICES
from audiobook_tts.heteronyms import apply_heteronyms
from audiobook_tts.pacing import Pacing
from audiobook_tts.text import apply_pronunciations, parse_emotion

NARRATOR = "Narrator"
TAGS_DIR = "speaker_tags"
PROSE_DIR = "chapters"
VOICES_DIR = "voices"
OUT_DIR = "audiobook"

# Fixed sample for choosing voices by ear: a narrator sentence, dialogue, and a
# homograph ("read"), so every candidate is heard on the same words.
SAMPLE_TEXT = (
    "The storyteller came in on the last of the light. "
    "\"Fair question,\" said Gero, who had read the letter twice."
)


def _resolve_design(story: Path, engine: str, design: str) -> str:
    """Make a file-based voice path absolute, inside the story folder.

    ``.pt`` clone prompts are files for every engine. For chatterbox, anything
    but the bundled voice is a file too: a reference recording.
    """
    if design.endswith(".pt") or (engine == "chatterbox" and design not in DEFAULT_VOICES):
        return str(story / Path(design).expanduser())
    return design


def _load_voices(story: Path) -> tuple[str, dict[str, str]]:
    """Read speaker_tags/voices.json: the engine name and each speaker's voice.

    A relative file design is resolved inside the story folder, so a story
    keeps its own clone prompts and reference recordings.
    """
    path = story / TAGS_DIR / "voices.json"
    if not path.is_file():
        raise SystemExit(
            f"no {path}; create it with the create-audiobook or audiobook-speakers skill"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    engine = data.get("engine")
    voices = data.get("voices", {})
    if not engine or not voices:
        raise SystemExit(f"{path} needs an 'engine' and a 'voices' map")
    if NARRATOR not in voices:
        raise SystemExit(f"{path} has no '{NARRATOR}' voice")
    resolved: dict[str, str] = {}
    for speaker, entry in voices.items():
        design = entry.get("design", "")
        if not design:
            raise SystemExit(f"{path}: '{speaker}' has no design")
        if engine == "omnivoice" and not design.endswith(".pt"):
            print(
                f"warning: '{speaker}' is a design string, so its voice drifts between "
                "paragraphs; run --clone-voices to lock it",
                file=sys.stderr,
            )
        resolved[speaker] = _resolve_design(story, engine, design)
    return engine, resolved


def _emotion(entry: object, what: str) -> float | None:
    """The optional ``"emotion"`` level of a voice or candidate entry."""
    if not isinstance(entry, dict) or entry.get("emotion") is None:
        return None
    try:
        return parse_emotion(entry["emotion"])
    except ValueError as exc:
        raise SystemExit(f"{what}: {exc}") from None


def _load_emotions(story: Path) -> dict[str, float]:
    """Each speaker's emotion level from voices.json, where one is set."""
    data = json.loads((story / TAGS_DIR / "voices.json").read_text(encoding="utf-8"))
    levels = {
        speaker: _emotion(entry, f"voice {speaker!r}")
        for speaker, entry in data.get("voices", {}).items()
    }
    return {speaker: level for speaker, level in levels.items() if level is not None}


def _load_pronunciations(story: Path) -> dict[str, str]:
    path = story / TAGS_DIR / "pronunciations.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def _load_pacing(story: Path) -> Pacing | None:
    path = story / TAGS_DIR / "pacing.json"
    if not path.is_file():
        return None
    return Pacing(**json.loads(path.read_text(encoding="utf-8")))


def _design_and_seed(entry: object, default_seed: int | None) -> tuple[str, int | None]:
    """A voice entry is a design string, or {"design": ..., "seed": ...}.

    A seed on the entry wins over *default_seed* (the ``--seed`` flag).
    """
    if isinstance(entry, dict):
        seed = entry.get("seed")
        return str(entry.get("design", "")), (int(seed) if seed is not None else default_seed)
    return str(entry), default_seed


async def _synthesize(
    engine, text: str, design: str, seed: int | None, what: str, emotion: float | None = None
):
    """Synthesize with a fixed seed when the engine supports one.

    Engines without seeding (edge, kokoro, ...) ignore the seed. For OmniVoice and
    Chatterbox a missing seed is an error, because the audio could not be reproduced.
    """
    if not hasattr(engine, "synthesize_seeded"):
        return await engine.synthesize(text, design)
    options = {}
    if emotion is not None and getattr(engine, "supports_emotion", False):
        options["emotion"] = emotion
    if seed is None:
        raise SystemExit(
            f"{what} has no seed; add \"seed\" to it or pass --seed N, "
            "so the audio can be reproduced"
        )
    return await engine.synthesize_seeded(text, design, seed, **options)


def _candidate_text(entry: object, story: Path) -> str:
    """The text a candidate speaks: its own ``"text"`` if set, else the generic sample.

    The text is run through the story's pronunciations and homograph respellings,
    as the build is.
    """
    raw = entry.get("text", SAMPLE_TEXT) if isinstance(entry, dict) else SAMPLE_TEXT
    return apply_heteronyms(apply_pronunciations(raw, _load_pronunciations(story)))


def build_samples(story: Path, seed: int | None = None) -> None:
    """Write one clip per candidate voice to speaker_tags/samples/.

    Reads speaker_tags/candidates.json: {"engine": ..., "candidates": {label: design}},
    where a candidate may also be {"design": ..., "seed": N, "emotion": 0.7}. ``--seed`` sets the
    seed for candidates without one. Each clip's design and seed are listed in
    samples/seeds.json so the sample can be made again.
    """
    path = story / TAGS_DIR / "candidates.json"
    if not path.is_file():
        raise SystemExit(f"no {path}; write the candidate voices first")
    data = json.loads(path.read_text(encoding="utf-8"))
    candidates = data.get("candidates", {})
    if not candidates:
        raise SystemExit(f"{path} has no 'candidates'")
    engine = get_engine(data.get("engine", "omnivoice"))
    out_dir = story / TAGS_DIR / "samples"
    out_dir.mkdir(parents=True, exist_ok=True)
    used: dict[str, dict[str, object]] = {}

    async def run() -> None:
        for label, entry in candidates.items():
            design, cand_seed = _design_and_seed(entry, seed)
            text = _candidate_text(entry, story)
            voice = _resolve_design(story, engine.name, design)
            level = _emotion(entry, f"candidate {label!r}")
            audio = await _synthesize(
                engine, text, voice, cand_seed, f"candidate {label!r}", level
            )
            out = out_dir / f"{label}.mp3"
            audio.export(str(out), format="mp3")
            used[label] = {"design": design, "seed": cand_seed, "text": text}
            if level is not None:
                used[label]["emotion"] = level
            print(f"  wrote {out} (seed {cand_seed})")

    asyncio.run(run())
    (out_dir / "seeds.json").write_text(
        json.dumps(used, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _json_string(value: str) -> str:
    """A regex for *value* as a JSON string, with or without ``\\u`` escapes."""
    forms = {json.dumps(value), json.dumps(value, ensure_ascii=False)}
    return "(?:" + "|".join(re.escape(form) for form in sorted(forms)) + ")"


def build_clone_prompts(story: Path, seed: int | None = None) -> None:
    """Lock every unlocked voice to a saved clone prompt in voices/.

    A design string is sampled again for every call, so the voice drifts after
    each pause. A clone prompt keeps one voice throughout. The reference clip is
    the candidate sample already heard for that design when there is one, else
    a fresh synthesis with the voice's ``"seed"`` (or ``--seed``). voices.json is
    updated to point at the prompts; the reference's seed and source are written
    to voices/references.json.

    A chatterbox design is already a reference recording, so the prompt is made
    from that file, with no sample or seed. Its bundled voice needs no prompt.
    """
    path = story / TAGS_DIR / "voices.json"
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    engine = get_engine(data.get("engine", "omnivoice"))
    if not hasattr(engine, "save_clone_prompt"):
        raise SystemExit(f"engine {engine.name!r} has no clone prompts")

    cand_path = story / TAGS_DIR / "candidates.json"
    candidates = {}
    if cand_path.is_file():
        candidates = json.loads(cand_path.read_text(encoding="utf-8")).get("candidates", {})
    label_by_design: dict[str, str] = {}
    for label, entry in candidates.items():
        label_by_design.setdefault(_design_and_seed(entry, None)[0], label)
    # Keep the entries of speakers locked earlier: a run that locks only some voices must not drop the rest.
    refs_path = story / VOICES_DIR / "references.json"
    references: dict[str, dict[str, object]] = (
        json.loads(refs_path.read_text(encoding="utf-8")) if refs_path.is_file() else {}
    )
    seeds_path = story / TAGS_DIR / "samples" / "seeds.json"
    sample_seeds = json.loads(seeds_path.read_text(encoding="utf-8")) if seeds_path.is_file() else {}

    spoken = _candidate_text({}, story)
    out_dir = story / VOICES_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp())
    try:
        for speaker, entry in data.get("voices", {}).items():
            design, voice_seed = _design_and_seed(entry, seed)
            if not design or design.endswith(".pt"):
                continue
            recording = engine.name == "chatterbox"
            if recording and design in DEFAULT_VOICES:
                continue
            ref_wav = tmp / f"{speaker}.wav"
            # A voice can name its sample ("sample": "ron_D"). Without that, the sample is
            # found by design string, which is ambiguous when two candidates share a design.
            label = entry.get("sample") if isinstance(entry, dict) else None
            if label is None:
                label = label_by_design.get(design)
            sample = story / TAGS_DIR / "samples" / f"{label}.mp3"
            if recording:
                # Clone the recording itself, not a sample synthesized from it.
                ref_wav = Path(_resolve_design(story, engine.name, design))
                if not ref_wav.is_file():
                    raise SystemExit(f"{path}: '{speaker}': no recording {ref_wav}")
                ref_text = ""
                source = "recording"
                ref_seed = None
            elif label and sample.is_file():
                AudioSegment.from_file(sample).export(ref_wav, format="wav")
                source = f"sample {label}"
                # The seed and text the sample was actually made with, from samples/seeds.json.
                ref_seed = sample_seeds.get(label, {}).get("seed", voice_seed)
                # The clone prompt needs the words spoken in the reference clip.
                ref_text = _candidate_text(candidates[label], story)
            else:
                ref_text = spoken
                audio = asyncio.run(
                    _synthesize(engine, ref_text, design, voice_seed, f"voice {speaker!r}")
                )
                audio.export(ref_wav, format="wav")
                source = "fresh synthesis"
                ref_seed = voice_seed
            out = out_dir / f"{speaker}.pt"
            engine.save_clone_prompt(str(ref_wav), ref_text, str(out))
            rel = f"{VOICES_DIR}/{speaker}.pt"
            # Targeted replacement keeps voices.json's layout. It is scoped to the
            # speaker's own entry, because speakers may share a design.
            entry_design = re.compile(
                rf'({_json_string(speaker)}\s*:\s*\{{[^{{}}]*?"design"\s*:\s*){_json_string(design)}'
            )
            text, found = entry_design.subn(
                lambda m: m.group(1) + json.dumps(rel), text, count=1
            )
            if not found:
                raise SystemExit(f"{path}: cannot find the design of '{speaker}'; edit by hand")
            references[speaker] = {"design": design, "seed": ref_seed, "source": source}
            seeded = "" if ref_seed is None else f", seed {ref_seed}"
            print(f"  {speaker}: {rel} (from {source}{seeded})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    path.write_text(text, encoding="utf-8")
    refs_path.write_text(
        json.dumps(references, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"updated {path}")


def _find_cover(story: Path) -> Path | None:
    found = sorted(story.glob("01_cover*"))
    return found[0] if found else None


def _default_album(story: Path) -> str:
    return story.name.replace("_", " ").replace("-", " ").title()


def _default_author() -> str | None:
    try:
        name = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, check=True
        ).stdout.strip()
        return name or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


async def build_story(
    story: Path,
    *,
    speakers: bool,
    voice: str | None,
    chapter: str | None,
    force: bool,
    album: str,
    author: str | None,
    heteronyms: bool,
) -> None:
    engine_name, voices = _load_voices(story)
    engine = get_engine(engine_name)
    narrator_voice = voice or voices[NARRATOR]
    pronunciations = _load_pronunciations(story)
    emotions = _load_emotions(story)
    pacing = _load_pacing(story)

    if speakers:
        chapters_dir = story / TAGS_DIR
        speaker_voices: dict[str, str] | None = voices
    else:
        chapters_dir = story / PROSE_DIR
        speaker_voices = None
    out_dir = story / OUT_DIR

    if not chapters_dir.is_dir():
        raise SystemExit(f"no {chapters_dir.name}/ directory in {story}")
    chapters = chapter_files(chapters_dir)
    if not chapters:
        raise SystemExit(f"no chNN_*.md files found in {chapters_dir}")
    if chapter is not None:
        matches = select_chapter(chapters, chapter)
        if not matches:
            raise SystemExit(f"no chapter matching {chapter!r}")
        chapters = matches

    out_dir.mkdir(parents=True, exist_ok=True)
    cover = _find_cover(story)
    track_by_stem = {p.stem: i + 1 for i, p in enumerate(chapter_files(chapters_dir))}
    track_total = len(track_by_stem)

    print(f"Engine: {engine_name}")
    if speakers:
        print(f"Speakers: {', '.join(voices)}")
    print(f"Narrator voice: {narrator_voice}")
    print(f"Respellings: {len(pronunciations)}")
    if heteronyms and importlib.util.find_spec("spacy") is None:
        print(
            "note: spaCy is not installed, so homographs such as 'read' are not "
            "respelled (install audiobook-tts[heteronyms])",
            file=sys.stderr,
        )
    print(f"Output: {out_dir}")
    print(f"Cover: {cover if cover else '(none)'}")
    print(f"Album: {album}")
    print(f"Author: {author if author else '(unknown)'}")
    print(f"Chapters: {len(chapters)}\n")

    failed: list[str] = []
    for path in chapters:
        try:
            prose_path = story / PROSE_DIR / path.name
            await build_chapter(
                path,
                out_dir,
                narrator_voice,
                pronunciations=pronunciations,
                speaker_voices=speaker_voices,
                default_speaker=NARRATOR if speakers else "",
                engine=engine,
                heteronyms=heteronyms,
                speaker_emotions=emotions,
                pacing=pacing,
                prose=prose_path.read_text(encoding="utf-8") if prose_path.is_file() else None,
                cover_image=cover,
                force=force,
                album=album,
                artist=author,
                track=track_by_stem.get(path.stem),
                track_total=track_total,
            )
        except Exception as exc:  # noqa: BLE001 - reported, and re-run per chapter
            failed.append(path.stem)
            print(f"  FAILED {path.stem}: {type(exc).__name__}: {exc}", file=sys.stderr)

    if failed:
        print(f"\n{len(failed)} chapter(s) failed:", file=sys.stderr)
        for stem in failed:
            print(f"  --chapter {stem}", file=sys.stderr)
        raise SystemExit(1)
    print("\nDone.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="audiobook-build", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("story", type=Path, help="the story folder")
    parser.add_argument("--speakers", action="store_true", help="multi-voice build from speaker_tags/")
    parser.add_argument("--voice", help="narrator voice (design string or .pt path) for this run")
    parser.add_argument("--chapter", help='build only this chapter ("1", "ch01", or its stem)')
    parser.add_argument("--force", action="store_true", help="rebuild existing MP3s")
    parser.add_argument("--album", help="book title for the ID3 tags")
    parser.add_argument("--author", help="author for the ID3 tags")
    parser.add_argument("--no-heteronyms", action="store_true", help="do not respell homographs")
    parser.add_argument("--samples", action="store_true", help="write candidate sample clips and exit")
    parser.add_argument("--clone-voices", action="store_true", help="lock voices to clone prompts and exit")
    parser.add_argument(
        "--seed",
        type=int,
        help="seed for --samples and --clone-voices (an entry's own seed wins); "
        "OmniVoice and Chatterbox samples need one so the audio can be reproduced",
    )
    args = parser.parse_args(argv)

    story: Path = args.story
    if not story.is_dir():
        raise SystemExit(f"no such directory: {story}")
    if args.samples:
        build_samples(story, args.seed)
        return
    if args.clone_voices:
        build_clone_prompts(story, args.seed)
        return

    asyncio.run(
        build_story(
            story,
            speakers=args.speakers,
            voice=args.voice,
            chapter=args.chapter,
            force=args.force,
            album=args.album or _default_album(story),
            author=args.author or _default_author(),
            heteronyms=not args.no_heteronyms,
        )
    )


if __name__ == "__main__":
    main()
