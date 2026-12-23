"""Which saved facts bear on a message (F07: chat uses facts saved with /remember).

`MemoryManager.search()` matches the whole query as one substring, which is right for `/recall parrot` and never
matches a question ("What is my parrot called?"). Chat needs the other direction: given a message, the saved facts
that share its content words. This module scores that with the standard library only, so it works with no
embedding model and no network:

- words are lower-cased, possessives and plurals folded ("parrot's", "parrots" -> "parrot");
- stop words (question words, pronouns, articles, auxiliaries) never count;
- each shared word counts by how rare it is among all saved facts (inverse document frequency), so a word every
  fact has ("labelled") counts for little and a word only one fact has counts for a lot.

A fact scores 0 unless it shares at least one content word with the message, so nothing unrelated is ever offered.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence

_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)?")

_STOP_TEXT = """
a about above after again against all also am an and any are aren't as at be because been before being below
between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each few for
from further had hadn't has hasn't have haven't having he he'd he'll he's her here here's hers herself him himself
his how how's i i'd i'll i'm i've if in into is isn't it it's its itself just let's me more most mustn't my myself
no nor not now of off on once only or other ought our ours ourselves out over own please same shan't she she'd
she'll she's should shouldn't so some such tell than that that's the their theirs them themselves then there there's
these they they'd they'll they're they've this those through to too under until up us very was wasn't we we'd we'll
we're we've were weren't what what's when when's where where's which while who who's whom why why's will with won't
would wouldn't you you'd you'll you're you've your yours yourself yourselves
remember recall know knew told say said again ever still does
"""
STOP_WORDS = frozenset(_STOP_TEXT.split())


def _fold(word: str) -> str:
    """One form per word: lower case, no possessive, no plural ending."""
    w = word.lower()
    for suffix in ("'s", "s'", "’s"):
        if w.endswith(suffix):
            w = w[: -len(suffix)]
            break
    w = w.replace("'", "")
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 3 and w.endswith("es") and w[-3] in "sxz":
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w


def content_words(text: str) -> set[str]:
    """The folded content words of `text`: no stop words, nothing shorter than two letters."""
    words = set()
    for raw in _WORD.findall(text or ""):
        low = raw.lower().replace("’", "'")
        if low in STOP_WORDS:
            continue
        folded = _fold(low)
        if len(folded) >= 2 and folded not in STOP_WORDS:
            words.add(folded)
    return words


def rank(query: str, documents: Sequence[str], limit: int) -> list[tuple[int, float]]:
    """`(index, score)` of the documents that share a content word with `query`, best first, at most `limit`.

    Ties keep the documents' own order (callers pass newest first)."""
    if limit <= 0:
        return []
    wanted = content_words(query)
    if not wanted:
        return []
    doc_words = [content_words(d) for d in documents]
    n = len(doc_words)
    df: dict[str, int] = {}
    for words in doc_words:
        for w in words & wanted:
            df[w] = df.get(w, 0) + 1
    scored: list[tuple[float, int]] = []
    for i, words in enumerate(doc_words):
        shared = words & wanted
        if not shared:
            continue
        score = sum(math.log(1.0 + n / df[w]) for w in shared)
        scored.append((score, i))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [(i, round(score, 4)) for score, i in scored[:limit]]


def best_matches(query: str, documents: Iterable[str], limit: int = 8) -> list[str]:
    """The texts of `rank()`, for callers that only want the facts."""
    docs = list(documents)
    return [docs[i] for i, _ in rank(query, docs, limit)]
