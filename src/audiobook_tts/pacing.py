"""Optional speaking speed for a chapter's opening lines.

A story turns it on with ``speaker_tags/pacing.json``. Engines estimate a line's
length from its characters, so short headings and date lines full of digits
tend to be rushed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Pacing:
    """Speed factors for the first paragraphs, in order. Below 1.0 is slower."""

    opening_speeds: list[float]


def apply_pacing(utterances: list, pacing: Pacing) -> list:
    """Give the opening utterances their speeds; the rest stay as they are."""
    speeds = pacing.opening_speeds
    return [
        replace(utt, speed=speeds[i]) if i < len(speeds) else utt
        for i, utt in enumerate(utterances)
    ]
