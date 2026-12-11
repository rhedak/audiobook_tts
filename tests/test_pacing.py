from audiobook_tts.build import plan_utterances
from audiobook_tts.pacing import Pacing, apply_pacing

CHAPTER = """# Chapter One

Monday, May 2, 1998

The story starts.
"""


def test_only_the_opening_lines_change_speed():
    planned = plan_utterances(CHAPTER, "Narrator")
    paced = apply_pacing(planned, Pacing(opening_speeds=[0.85, 0.7]))
    assert [u.speed for u in paced] == [0.85, 0.7, None]
    assert [u.pause_before_ms for u in paced] == [u.pause_before_ms for u in planned]
