"""Whether the user's next message says the last answer was right (F07: a wrong answer is never saved as a skill).

A skill is a procedure Tanishi will reuse, so it must come from a turn that is known to be right. The model's own
judgement cannot be that signal (it was the model that got it wrong), so the signal is the user's: a turn becomes a
skill only when the user's very next message confirms it, and never when that message corrects it.

`verdict(message)` reads that next message:

- CORRECTED when it says the answer was wrong ("That's wrong", "No, I told you it is ...", "incorrect"). A message
  that both thanks and corrects ("thanks, but that's wrong") is a correction.
- CONFIRMED when it plainly says the answer was right ("that was exactly right", "perfect", "correct, thanks",
  "that worked"). A question is never a confirmation: "what is the correct time?" asks, it does not judge.
- NONE otherwise. Silence, a new question or a bare "thanks" is not evidence that the answer was right.
"""

from __future__ import annotations

import re

CONFIRMED = "confirmed"
CORRECTED = "corrected"
NONE = "none"

# Longer than this, a message is a new request rather than a verdict on the last answer.
MAX_VERDICT_CHARS = 200

_CORRECTION = re.compile(
    r"""
    \b(wrong|incorrect|inaccurate|mistaken|untrue|false|nonsense|made\s+(that|it)\s+up|not\s+what\s+i\s+(said|told))\b
    | \bnot\s+(right|correct|true|it|quite)\b
    | \b(isn'?t|wasn'?t|aren'?t|is\s+not|was\s+not)\s+(right|correct|true|it)\b
    | \bi\s+(already\s+)?(told|said\s+to)\s+you\b
    | \bthat'?s\s+not\b
    | \b(doesn'?t|didn'?t|does\s+not|did\s+not)\s+work\b
    | ^\s*(no|nope|nah|wrong)\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

_CONFIRMATION = re.compile(
    r"""
    \b(exactly|precisely|absolutely)\s+(right|correct|it)\b
    | \b(that'?s|that\s+is|that\s+was|you'?re|you\s+are|you\s+were|it'?s|it\s+is|it\s+was|all)\s+(right|correct|spot\s+on|accurate)\b
    | \b(correct|perfect|spot\s+on|nailed\s+it|bang\s+on|accurate)\b
    | \b(that|it)\s+(worked|works|did\s+it|helped)\b
    | \b(well\s+done|good\s+job|great\s+job|just\s+what\s+i\s+(needed|wanted)|exactly\s+what\s+i\s+(needed|wanted))\b
    | ^\s*(yes|yep|yup)\b[\s,.!]*(that'?s\s+)?(it|right|correct)\b
    """,
    re.IGNORECASE | re.VERBOSE,
)


def verdict(message: str) -> str:
    """CONFIRMED, CORRECTED or NONE for the message that follows an answer."""
    text = (message or "").strip()
    if not text:
        return NONE
    if _CORRECTION.search(text):
        return CORRECTED
    if len(text) > MAX_VERDICT_CHARS or text.endswith("?"):
        return NONE
    if _CONFIRMATION.search(text):
        return CONFIRMED
    return NONE
