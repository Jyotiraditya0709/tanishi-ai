"""Whether the user's next message says the last answer was right (F07: a wrong answer is never saved as a skill).

A skill is a procedure Tanishi will reuse, so it must come from a turn that is known to be right. The model's own
judgement cannot be that signal (it was the model that got it wrong), so the signal is the user's: a turn becomes a
skill only when the user's very next message confirms it, and never when that message corrects it.

`verdict(message)` reads that next message:

- CORRECTED when it says the answer was wrong ("That's wrong", "No, I told you it is ...", "incorrect"), asks for
  it to be put right ("Please correct that: ...", "Correct your records"), or puts something in its place ("It is
  X, not Y", "Perfect, except ...", "Actually it is ..."). A message that both thanks and corrects ("thanks, but
  that's wrong") is a correction. "Correct" as a verb is a correction; only "correct" as a verdict confirms.
- NONE, never CONFIRMED, when praise comes with a reservation ("perfect, but ...", "almost right"): only an
  unqualified verdict can make a skill.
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
    # "correct" as a verb: asking for the answer to be put right
    | \bcorrect\s+(that|this|it|them|those|these|yourself|your|the|its|their|my|me|his|her|our|what)\b
    | \b(please|pls|kindly|let\s+me|need\s+to|have\s+to|got\s+to|must|should|to|can\s+you|could\s+you)\s+correct\b
    | \bcorrect(ed|ing|ion|ions)\b
    # something put in the answer's place
    | \bexcept\b | \bapart\s+from\b | \bother\s+than\b | \binstead\b | \brather\s+than\b
    | ,\s*not\b | \bnot\s+(exactly|perfect|accurate|really|so|quite|entirely|all)\b
    | ^\s*(actually|well,?\s+actually)\b | \bit'?s\s+actually\b | \bactually\s+(it|my|the|his|her|their)\b
    | \b(should|would)\s+(be|have\s+been)\b | \bmeant\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Praise with a reservation is not a plain verdict. Not a correction either ("perfect, but can you also ..."), so
# NONE: the turn is dropped either way.
_RESERVATION = re.compile(
    r"""
    \bbut\b | \bhowever\b | \balthough\b | \bthough\b | \byet\b
    | \b(almost|nearly|mostly|partly|partially|half|sort\s+of|kind\s+of|kinda|close)\b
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
    if len(text) > MAX_VERDICT_CHARS or text.endswith("?") or _RESERVATION.search(text):
        return NONE
    if _CONFIRMATION.search(text):
        return CONFIRMED
    return NONE
