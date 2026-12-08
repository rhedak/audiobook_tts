from audiobook_tts.build import plan_utterances
from audiobook_tts.pacing import Pacing, apply_pacing, split_sentences

PACING = Pacing(sentence_pause_ms=500, paragraph_extra_ms=1000)

PROSE = '''"Good morning," she called. He waved.

Mr. Potter left. It rained.
'''

TAGGED = '''[[Ann]]

"Good morning,"

[[Narrator]]

she called. He waved.

Mr. Potter left. It rained.
'''


def test_split_sentences_keeps_abbreviations():
    assert split_sentences('Mr. Potter left. "Why?" Nobody knew.') == [
        "Mr. Potter left.",
        '"Why?"',
        "Nobody knew.",
    ]


def test_pauses_follow_the_untagged_paragraphs():
    paced = apply_pacing(plan_utterances(TAGGED, "Narrator"), PROSE, PACING)
    assert [(u.text, u.pause_before_ms) for u in paced] == [
        ('"Good morning,"', 0),
        ("she called.", 120),
        ("He waved.", 500),
        ("Mr. Potter left.", 1450),
        ("It rained.", 500),
    ]
