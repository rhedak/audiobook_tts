#!/usr/bin/env python3
"""Check tagged chapters for quoted speech that sits under the wrong tag.

Reads ``<story>/speaker_tags/ch*.md``, the tagged text the builder uses. A tag is a
line like ``[[Draconia]]``; it applies to the paragraphs below it until the next tag.

Flags:
  quote-under-Narrator  a paragraph with a double quote (") under [[Narrator]]
  mixed[<tag>]          quoted speech and narration in one paragraph under a speaker

Exempt, so they are not flagged:
  - quoted names and shouted words under [[Narrator]] ("Malfoy, Draconia!", "RUN!")
  - phrases listed one per line in ``<story>/speaker_tags/narration_quotes.txt``,
    for a narrator quoting a word or phrase ("we'll see")

A flag is a prompt to look, not proof of a fault. Narration that quotes a phrase can
still be flagged; allow it in narration_quotes.txt once it has been checked.

Usage:
    scripts/check_dialogue_tags.py <story>            # all chapters
    scripts/check_dialogue_tags.py <story> ch43       # one chapter (filename prefix)

Exit status 0 when nothing is flagged, 1 when something is.
"""

from __future__ import annotations

import glob
import re
import sys
from pathlib import Path

# The optional "|0.8" is an emotion level, not part of the speaker's name.
TAG = re.compile(r"^\[\[([^\]|]+)(?:\|[^\]]*)?\]\]\s*$")
# Quoted names and shouted words, such as the Sorting Hat's calls.
CALL = re.compile(r"^(?:[A-Z][a-z]+(?:, [A-Z][a-z]+)*|[A-Z ]+)[.!]?$")


def load_allowed(story: Path) -> set[str]:
    """Quoted phrases that narration may use, from speaker_tags/narration_quotes.txt."""
    f = story / "speaker_tags" / "narration_quotes.txt"
    if not f.exists():
        return set()
    return {line.strip() for line in f.read_text(encoding="utf-8").splitlines() if line.strip()}


def check_file(path: Path, allowed: frozenset[str] | set[str] = frozenset()) -> list[tuple[int, str, str]]:
    """Return (line_no, kind, text) for each flagged paragraph in one tagged chapter."""
    issues: list[tuple[int, str, str]] = []
    tag: str | None = None
    para: list[tuple[int, str]] = []  # (line_no, text) for the current paragraph

    def flush() -> None:
        if not para:
            return
        text = " ".join(t for _, t in para).strip()
        if '"' not in text:
            return
        first = para[0][0]
        if tag == "Narrator":
            quotes = re.findall(r'"([^"]*)"', text)
            if not all(CALL.match(q) or q in allowed for q in quotes):
                issues.append((first, "quote-under-Narrator", text[:140]))
        else:
            outside = re.sub(r'"[^"]*"', "", text).strip()
            if outside and re.search(r"[A-Za-z]", outside):
                issues.append((first, f"mixed[{tag}]", text[:140]))

    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = TAG.match(line)
        if m:
            flush()
            para = []
            tag = m.group(1)
        elif not line.strip():
            flush()
            para = []
        else:
            para.append((no, line.strip()))
    flush()
    return issues


def main(argv: list[str]) -> int:
    if not argv:
        sys.exit(__doc__)
    story = Path(argv[0]).resolve()
    only = argv[1] if len(argv) > 1 else ""
    files = sorted(glob.glob(str(story / "speaker_tags" / "ch*.md")))
    files = [f for f in files if Path(f).name.startswith(only)]
    if not files:
        sys.exit(f"no tagged chapters found in {story / 'speaker_tags'}")
    allowed = load_allowed(story)
    total = 0
    for f in files:
        issues = check_file(Path(f), allowed)
        if not issues:
            continue
        print(f"== {Path(f).name} ({len(issues)})")
        for no, kind, text in issues:
            print(f"  line {no}  {kind}: {text}")
        total += len(issues)
    print(f"TOTAL flagged: {total}")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
