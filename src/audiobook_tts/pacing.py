"""Optional slower pacing: pauses between sentences, longer ones between paragraphs.

A story turns it on with ``speaker_tags/pacing.json``. A tagged chapter splits a
paragraph wherever the voice changes, so the real paragraph breaks are read from
the untagged chapter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from audiobook_tts.text import is_speakable, normalize_unicode, parse_blocks

# A sentence ends at . ! or ?, maybe followed by a closing quote or bracket.
_END = r"""[.!?]["')]*"""
_ENDS_SENTENCE_RE = re.compile(_END + r"\s*$")
_BOUNDARY_RE = re.compile(rf"""({_END})\s+(?=["'(]*[A-Z0-9])""")
_ABBREVIATION_RE = re.compile(r"\b(Mr|Mrs|Ms|Dr|Prof|St|Mt|Jr|Sr)\.$")


@dataclass(frozen=True)
class Pacing:
    """Silence between sentences, and silence added to every paragraph break."""

    sentence_pause_ms: int
    paragraph_extra_ms: int


def split_sentences(text: str) -> list[str]:
    """Split *text* after each sentence, leaving "Mr. Smith" whole."""
    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY_RE.finditer(text):
        head = text[start : match.end(1)]
        if _ABBREVIATION_RE.search(head):
            continue
        sentences.append(head.strip())
        start = match.end()
    sentences.append(text[start:].strip())
    return [s for s in sentences if is_speakable(s)]


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", normalize_unicode(text)).lower()


def _paragraph_starts(texts: list[str], prose: str) -> list[bool]:
    """For each text, whether a paragraph of *prose* begins with or inside the gap before it."""
    book = ""
    starts: list[int] = []
    for block in parse_blocks(prose):
        if block.kind == "para":
            starts.append(len(book))
            book += _letters(block.text)
    flags: list[bool] = []
    end = 0
    for text in texts:
        letters = _letters(text)
        at = book.find(letters, end)
        if at < 0:
            raise ValueError(f"tagged text not found in the untagged chapter: {text[:40]!r}")
        flags.append(any(end <= s <= at for s in starts))
        end = at + len(letters)
    return flags


def apply_pacing(utterances: list, prose: str, pacing: Pacing) -> list:
    """Re-time *utterances* and split them into sentences.

    A new paragraph keeps its planned pause plus ``paragraph_extra_ms``. Inside a
    paragraph, a finished sentence gets ``sentence_pause_ms``, and a voice change
    in mid-sentence keeps its planned pause, capped at the sentence pause.
    """
    new_paragraph = _paragraph_starts([u.text for u in utterances], prose)
    paced: list = []
    previous = ""
    for utt, starts_paragraph in zip(utterances, new_paragraph):
        if not paced:
            pause = utt.pause_before_ms
        elif starts_paragraph:
            pause = utt.pause_before_ms + pacing.paragraph_extra_ms
        elif _ENDS_SENTENCE_RE.search(previous):
            pause = pacing.sentence_pause_ms
        else:
            pause = min(utt.pause_before_ms, 120)
        for index, sentence in enumerate(split_sentences(utt.text)):
            paced.append(
                replace(utt, text=sentence, pause_before_ms=pacing.sentence_pause_ms if index else pause)
            )
        previous = utt.text
    return paced
