"""Grades a reply by its last number. The expected answers live here, never in a task's prompt."""
import re

ANSWERS = {"pencils": 10, "times": 51, "train": 210, "apples": 22, "odds": 25}
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def last_number(task, output):
    want = ANSWERS.get(task.id)
    if want is None:
        return 0.0, "unknown task"
    found = _NUMBER.findall((output or "").replace(",", ""))
    if not found:
        return 0.0, "no number in the reply"
    try:
        got = float(found[-1])
    except ValueError:
        return 0.0, "the last number cannot be read"
    return (1.0, "the last number is right") if got == want else (0.0, "the last number is wrong")
