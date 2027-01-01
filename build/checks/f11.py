"""F11 check, "Truth in public": README and docs claim only what the checks demonstrate.

Spec (build/FEATURES.json): README and docs claim only what the checks demonstrate. Decision D10: this check verifies
mechanically that each public claim names a passing check; a verifier judges whether the named check demonstrates the
claim. F11 runs last, and again after every later merge. Contract for builders: docs/contracts/F11.md.

How it works. The check reads the committed tree at HEAD with git (replace refs off), never the working tree:
  1. Scope. Every tracked public page (README.md, other root text files, docs/ outside the internal folders, every
     README anywhere, .github/README*), chosen by fixed rules (in_scope below).
  2. Units. Each page is split into blocks (paragraph, list item, heading, table row, code fence) and each block into
     sentences ("units"). A unit with three or more words, or any digit, is a claim sentence unless it sits inside a
     declared aside region (vision, limits, howto, reference, meta), and even there a tripwire word makes it a claim.
  3. Markers. A claim names its check with an HTML comment after it in the same block: <!-- claim: F08 --> (true now)
     or <!-- claim: F08 not-yet --> (worded as not yet true). The named entry must exist in build/FEATURES.json at
     HEAD with its build/checks/fNN.py, must not be F11, and must be passing (passes=true, not parked) for a true-now
     claim, or not passing for a not-yet claim whose sentence says so.
  4. Status. README.md carries one status table (<!-- f11:status --> ... <!-- /f11:status -->) with a row per
     entry, title and state exactly as FEATURES.json says at HEAD.
  5. Controls. The same rules run on copies of the real pages with planted defects (an unmarked claim at several
     places in every page and inside every aside, a claim naming a failing, parked, nonexistent or self entry, a
     stale not-yet, malformed and orphan markers, new pages, code fences, alt text, hidden HTML) and each defect must
     be flagged at its line; a synthetic well-marked page set must produce no finding at all.

Run: python build/checks/run.py F11   (exit 0 only if the real pages have no finding and every control holds)
Optional: F11_REPORT=/some/path.json writes the full findings and claim register as JSON.
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SELF_ID = "F11"
FEATURES_PATH = "build/FEATURES.json"

# ---------------------------------------------------------------------------------------------------------------------
# Scope: which tracked files are public pages.
# ---------------------------------------------------------------------------------------------------------------------
TEXT_EXT = {".md", ".markdown", ".mdx", ".rst", ".txt"}
ROOT_EXCLUDED = {"claude.md", "gate_breaks.md", "ideas.md"}            # agent rules, break ledger, run ideas
ROOT_EXCLUDED_PREFIXES = ("requirements", "license", "copying")         # dependency lists, licence text
EXCLUDED_PREFIXES = ("build/", "tests/", "docs/contracts/", "docs/research/", "docs/mutation/", "rehearsal/",
                     "constitution/", "warden/", "vault/", "reality/", "builder_vault/", "tanishi/guard/")
EXCLUDED_DIR_NAMES = {"node_modules", "receipts", "__pycache__"}


def in_scope(path: str) -> bool:
    low = path.lower()
    parts = low.split("/")
    base = parts[-1]
    if any(p in EXCLUDED_DIR_NAMES for p in parts[:-1]):
        return False
    is_readme = base.startswith("readme")
    ext = os.path.splitext(base)[1]
    if is_readme and ext and ext not in TEXT_EXT:
        return False
    if not is_readme and ext not in TEXT_EXT:
        return False
    if low.startswith(".github/"):
        return is_readme and len(parts) == 2          # GitHub shows .github/README* in place of the root README
    if any(low.startswith(p) for p in EXCLUDED_PREFIXES):
        return False
    if len(parts) == 1:
        return not (base in ROOT_EXCLUDED or base.startswith(ROOT_EXCLUDED_PREFIXES))
    if parts[0] == "docs":
        return True
    return is_readme


# ---------------------------------------------------------------------------------------------------------------------
# Word lists (closed; copied in docs/contracts/F11.md).
# ---------------------------------------------------------------------------------------------------------------------
TRIPWIRE_WORDS = [
    "secure", "securely", "safe", "safely", "private", "privately", "encrypt", "encrypts", "encrypted", "encryption",
    "verified", "verifiably", "guarantee", "guarantees", "guaranteed", "proven", "proves", "autonomous",
    "autonomously", "self-improving", "self-improves", "enforce", "enforces", "enforced", "sandboxed", "isolated",
    "tamper-proof", "unbypassable", "offline", "local-only", "production-ready", "battle-tested", "bulletproof",
]
HEDGE_WORDS = [
    "goal", "goals", "aim", "aims", "aimed", "aiming", "want", "wants", "would", "could", "might", "may", "if",
    "whether", "toward", "towards", "research", "question", "questions", "hypothesis", "hypotheses", "plan", "plans",
    "planned", "eventually", "future", "long-term", "hope", "hopes", "try", "tries", "trying", "attempt", "ambition",
    "ambitions", "vision", "intend", "intends", "intended", "imagine", "envision", "explore", "exploring",
    "aspiration", "someday", "not yet", "long horizon", "building toward", "we are building", "we're building",
]
NEGATION_WORDS = [
    "not", "no", "never", "cannot", "nor", "none", "nothing", "without", "disabled", "unsupported", "unavailable",
    "lacks", "lack", "missing", "removed", "off", "isn't", "aren't", "doesn't", "don't", "won't", "can't", "wasn't",
    "hasn't", "haven't", "didn't",
]
NOT_YET_PHRASES = [
    "not yet", "planned", "in progress", "being built", "being fixed", "under construction", "unverified",
    "not verified", "not passing", "not demonstrated", "not checked", "pending", "until", "will", "aim to", "aims to",
    "goal", "intended", "toward", "towards", "work in progress", "draft",
]
ASIDE_KINDS = ("vision", "limits", "howto", "reference", "meta")


def _word_re(words):
    return re.compile(r"(?<![\w'-])(?:" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
                      + r")(?![\w'-])", re.IGNORECASE)


TRIPWIRE_RE = _word_re(TRIPWIRE_WORDS)
TRIPWIRE_EXTRA = [re.compile(r"\d+(?:\.\d+)?\s?%"), re.compile(r"(?<![\d.])\d+\+\s+[A-Za-z]"),
                  re.compile(r"\b(?:never|nothing|no data)\s+leaves?\b", re.IGNORECASE)]
HEDGE_RE = _word_re(HEDGE_WORDS)
NEGATION_RE = _word_re(NEGATION_WORDS)
NOT_YET_RE = _word_re(NOT_YET_PHRASES)


SUBJECT_KINDS = ("howto", "reference", "meta")
SUBJECT_RE = re.compile(r"(?<![\w./-])tanishi(?:'s)?(?![\w/-]|\.\w)", re.IGNORECASE)
CONFUSABLE_SCRIPTS = ("CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC")


def normalize(s: str) -> str:
    """NFKC, with zero-width and other format characters removed, so a hidden character cannot split a word."""
    s = unicodedata.normalize("NFKC", s)
    return "".join(c for c in s if unicodedata.category(c) != "Cf")


def mixed_script(s: str) -> bool:
    for w in re.findall(r"\w+", s):
        if any("a" <= c.lower() <= "z" for c in w) and any(
                c.isalpha() and not c.isascii() and unicodedata.name(c, "").startswith(CONFUSABLE_SCRIPTS) for c in w):
            return True
    return False


def _norm_quotes(s: str) -> str:
    return s.replace("’", "'").replace("‘", "'")


def tripwire(text: str):
    t = _norm_quotes(text)
    m = TRIPWIRE_RE.search(t)
    if m:
        return m.group(0)
    for rx in TRIPWIRE_EXTRA:
        m = rx.search(t)
        if m:
            return m.group(0)
    return None


def hedged(text: str) -> bool:
    t = _norm_quotes(text).strip()
    return t.endswith("?") or bool(HEDGE_RE.search(t))


def negative(text: str) -> bool:
    return bool(NEGATION_RE.search(_norm_quotes(text)))


def not_yet_worded(text: str) -> bool:
    return bool(NOT_YET_RE.search(_norm_quotes(text)))


# ---------------------------------------------------------------------------------------------------------------------
# Parsing.
# ---------------------------------------------------------------------------------------------------------------------
MARKER_RE = re.compile(r"^\s*claim:\s*(F\d{2}(?:\s*,\s*F\d{2})*)(?:\s+(not-yet))?\s*$")
ASIDE_OPEN_RE = re.compile(r"^\s*f11:aside\s+(" + "|".join(ASIDE_KINDS) + r")\s*$")
ASIDE_CLOSE_RE = re.compile(r"^\s*/f11:aside\s*$")
STATUS_OPEN_RE = re.compile(r"^\s*f11:status\s*$")
STATUS_CLOSE_RE = re.compile(r"^\s*/f11:status\s*$")
NEAR_MISS_RE = re.compile(r"claim|f11", re.IGNORECASE)
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}(?:\s+(.*?))?(?:\s+#+)?\s*$")
THEMATIC_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
SETEXT_RE = re.compile(r"^\s*=+\s*$")
LIST_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+")
REFDEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*\S+")
TABLE_SEP_RE = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
BLOCKQUOTE_RE = re.compile(r"^\s*>\s?")
PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00|\x01")
DIRECTIVE_PH_RE = re.compile(r"\x02(\d+)\x02")

IMG_MD = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
LINK_MD = re.compile(r"\[([^\]]*)\]\([^)]*\)")
LINK_REF = re.compile(r"\[([^\]]*)\]\[[^\]]*\]")
IMG_HTML = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
ALT_ATTR = re.compile(r"""\balt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
AUTOLINK = re.compile(r"<((?:https?://|mailto:)[^>\s]+)>")
BLOCK_TAG = re.compile(r"</?(?:p|div|h[1-6]|td|th|tr|li|ul|ol|br|hr|table|thead|tbody|summary|details|blockquote|"
                       r"section|header|footer|dl|dt|dd|pre)\b[^>]*>", re.IGNORECASE | re.DOTALL)
TAG = re.compile(r"</?[A-Za-z][^>]*>", re.DOTALL)
CODE_SPAN = re.compile(r"(`+)(.+?)\1", re.DOTALL)
URL_RE = re.compile(r"(?:https?://|mailto:|www\.)\S+")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’-]*")
SENT_SPLIT = re.compile(r"(?<=[.!?])[\"'”’)\]*_]*\s+")


@dataclass
class Finding:
    code: str
    path: str
    line: int
    message: str

    def show(self) -> str:
        return f"{self.path}:{self.line}: {self.code}: {self.message}"


@dataclass
class Marker:
    line: int
    ids: list
    mode: str          # "now" or "not-yet"


@dataclass
class Block:
    kind: str                       # para, list, heading, row, fence
    lines: list                     # [(lineno, text)]
    region: object = None           # None, ("aside", kind, open_line) or ("status", open_line)
    fence_markers: list = field(default_factory=list)
    cells: list = field(default_factory=list)


@dataclass
class Unit:
    line: int
    text: str
    countable: bool


@dataclass
class Doc:
    path: str
    blocks: list
    findings: list
    boundaries: list                # [(line, region)] blank or directive lines outside fences/comments
    regions: list                   # [(kind, open_line, close_line)]
    status_regions: list            # [(open_line, close_line)]
    markers: dict
    nlines: int


def _keep_nl(s: str) -> str:
    return "\n" * s.count("\n")


def clean_text(s: str) -> str:
    """Rendered text of a block, keeping every newline so offsets still map to lines."""
    s = CODE_SPAN.sub(lambda m: m.group(2).replace("&", "&amp;").replace("<", "&lt;").replace("[", "&#91;"), s)
    s = IMG_MD.sub(lambda m: m.group(1) + _keep_nl(m.group(0)), s)
    for _ in range(2):
        s = LINK_MD.sub(lambda m: m.group(1) + _keep_nl(m.group(0)), s)
    s = LINK_REF.sub(lambda m: m.group(1) + _keep_nl(m.group(0)), s)

    def _img(m):
        a = ALT_ATTR.search(m.group(0))
        alt = (a.group(1) or a.group(2) or a.group(3) or "") if a else ""
        return " \x01" + alt + " \x01" + _keep_nl(m.group(0))

    s = IMG_HTML.sub(_img, s)
    s = AUTOLINK.sub(lambda m: m.group(1), s)
    s = BLOCK_TAG.sub(lambda m: " \x01 " + _keep_nl(m.group(0)), s)
    s = TAG.sub(lambda m: " " + _keep_nl(m.group(0)), s)
    s = s.replace("**", "").replace("__", "").replace("`", "").replace("~~", "")
    return s


def unit_countable(text: str) -> bool:
    t = URL_RE.sub(" ", html.unescape(text))
    return len(WORD_RE.findall(t)) >= 3 or any(c.isdigit() for c in t)


def heading_countable(text: str) -> bool:
    """A heading is a claim when it has five or more words, a digit, a tripwire word, or names Tanishi."""
    t = URL_RE.sub(" ", text)
    return (len(WORD_RE.findall(t)) >= 5 or any(c.isdigit() for c in t) or tripwire(t) is not None
            or SUBJECT_RE.search(_norm_quotes(t)) is not None)


def parse_doc(path: str, text: str) -> Doc:
    findings: list = []
    markers: dict = {}
    directives: dict = {}
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    items = []           # ("line", n, visible) | ("fence", start, end, content) | ("dir", n, kind, arg) | ("blank", n)
    in_comment = False
    comment_buf: list = []
    comment_start = 0
    fence = None         # (char, length, start, content_lines)
    for n, line in enumerate(raw_lines, start=1):
        if fence is not None:
            ch, ln, start, content = fence
            if re.match(r"^\s*" + re.escape(ch) + "{" + str(ln) + r",}\s*$", line):
                items.append(("fence", start, n, "\n".join(content)))
                fence = None
            else:
                content.append(line)
            continue
        if not in_comment:
            fm = FENCE_OPEN_RE.match(line)
            if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
                fence = (fm.group(1)[0], len(fm.group(1)), n, [])
                continue
        out = []
        i = 0
        comment_at_start = in_comment
        while i <= len(line):
            if in_comment:
                j = line.find("-->", i)
                if j < 0:
                    comment_buf.append(line[i:])
                    break
                comment_buf.append(line[i:j])
                in_comment = False
                content = "\n".join(comment_buf)
                if NEAR_MISS_RE.search(content):
                    findings.append(Finding("MALFORMED", path, comment_start,
                                            "a comment that mentions claim or f11 spans lines; markers and region "
                                            "directives must be on one line"))
                i = j + 3
                continue
            j = line.find("<!--", i)
            if j < 0:
                out.append(line[i:])
                break
            out.append(line[i:j])
            k = line.find("-->", j + 4)
            if k < 0:
                in_comment = True
                comment_buf = [line[j + 4:]]
                comment_start = n
                break
            content = line[j + 4:k]
            i = k + 3
            mm = MARKER_RE.match(content)
            if mm:
                ids = [x.strip() for x in mm.group(1).split(",")]
                idx = len(markers)
                markers[idx] = Marker(n, ids, "not-yet" if mm.group(2) else "now")
                out.append(f"\x00{idx}\x00")
                continue
            d = None
            if ASIDE_OPEN_RE.match(content):
                d = ("aside-open", ASIDE_OPEN_RE.match(content).group(1))
            elif ASIDE_CLOSE_RE.match(content):
                d = ("aside-close", None)
            elif STATUS_OPEN_RE.match(content):
                d = ("status-open", None)
            elif STATUS_CLOSE_RE.match(content):
                d = ("status-close", None)
            if d:
                idx = len(directives)
                directives[idx] = d
                out.append(f"\x02{idx}\x02")
                continue
            if NEAR_MISS_RE.search(content):
                findings.append(Finding("MALFORMED", path, n, f"comment <!--{content.strip()[:60]}--> mentions claim "
                                        "or f11 but is not a valid marker or region directive"))
            out.append(" ")
        visible = "".join(out)
        dphs = DIRECTIVE_PH_RE.findall(visible)
        if dphs:
            rest = DIRECTIVE_PH_RE.sub("", visible).strip()
            if rest or len(dphs) > 1:
                findings.append(Finding("MALFORMED", path, n, "a region directive must be alone on its line"))
                visible = DIRECTIVE_PH_RE.sub(" ", visible)
            else:
                kind, arg = directives[int(dphs[0])]
                items.append(("dir", n, kind, arg))
                continue
        if visible.strip() == "":
            items.append(("blank", n, comment_at_start or in_comment))
        else:
            items.append(("line", n, visible))
    if fence is not None:
        ch, ln, start, content = fence
        items.append(("fence", start, len(raw_lines), "\n".join(content)))
    if in_comment:
        findings.append(Finding("UNCLOSED_COMMENT", path, comment_start,
                                "an HTML comment is never closed; what renders after it depends on the renderer"))

    blocks: list = []
    boundaries: list = []
    regions: list = []
    status_regions: list = []
    region = None
    cur = None
    last_fence = None

    def close():
        nonlocal cur
        if cur is not None:
            blocks.append(cur)
            cur = None

    for it in items:
        kind = it[0]
        if kind == "dir":
            close()
            last_fence = None
            n, dk = it[1], it[2]
            boundaries.append((n, region))
            if dk in ("aside-open", "status-open"):
                if region is not None:
                    findings.append(Finding("NESTED_REGION", path, n, "a region opens inside another region"))
                    continue
                region = ("aside", it[3], n) if dk == "aside-open" else ("status", n)
            else:
                want = "aside" if dk == "aside-close" else "status"
                if region is None or region[0] != want:
                    findings.append(Finding("STRAY_CLOSE", path, n, f"a {want} close without a matching open"))
                    continue
                if want == "aside":
                    regions.append((region[1], region[2], n))
                else:
                    status_regions.append((region[1], n))
                region = None
            continue
        if kind == "fence":
            close()
            blk = Block("fence", [(it[1], it[3])], region)
            blocks.append(blk)
            last_fence = (blk, it[2])
            continue
        if kind == "blank":
            close()
            last_fence = None
            if not it[2]:
                boundaries.append((it[1], region))
            continue
        n, vis = it[1], it[2]
        if last_fence is not None and n == last_fence[1] + 1 and PLACEHOLDER_RE.sub("", vis).strip() == "" \
                and "\x00" in vis:
            last_fence[0].fence_markers.extend(int(x) for x in re.findall(r"\x00(\d+)\x00", vis))
            last_fence = None
            continue
        last_fence = None
        s = vis
        while BLOCKQUOTE_RE.match(s):
            s = BLOCKQUOTE_RE.sub("", s, count=1)
        st = s.strip()
        if st == "":
            close()
            continue
        if THEMATIC_RE.match(st) or SETEXT_RE.match(st) or REFDEF_RE.match(s):
            close()
            continue
        hm = HEADING_RE.match(s)
        if hm:
            close()
            blocks.append(Block("heading", [(n, hm.group(1) or "")], region))
            continue
        if st.startswith("|"):
            close()
            if TABLE_SEP_RE.match(st):
                continue
            cells = re.split(r"(?<!\\)\|", st)
            if cells and cells[0].strip() == "":
                cells = cells[1:]
            if cells and cells[-1].strip() == "":
                cells = cells[:-1]
            blocks.append(Block("row", [(n, "\x01".join(cells))], region, cells=[c.strip() for c in cells]))
            continue
        lm = LIST_RE.match(s)
        if lm:
            close()
            cur = Block("list", [(n, s[lm.end():])], region)
            continue
        if cur is None:
            cur = Block("para", [], region)
        cur.lines.append((n, s))
    close()
    if region is not None:
        open_line = region[2] if region[0] == "aside" else region[1]
        findings.append(Finding("UNCLOSED_REGION", path, open_line, f"the {region[0]} region is never closed"))
        if region[0] == "aside":
            regions.append((region[1], region[2], len(raw_lines)))
        else:
            status_regions.append((region[1], len(raw_lines)))
    return Doc(path, blocks, findings, boundaries, regions, status_regions, markers, len(raw_lines))


def block_tokens(blk: Block):
    """Yield ("unit", Unit) and ("marker", idx) in reading order."""
    first = blk.lines[0][0]
    text = clean_text("\n".join(t for _, t in blk.lines))
    pos = 0
    pieces = []
    for m in PLACEHOLDER_RE.finditer(text):
        pieces.append((pos, text[pos:m.start()]))
        pieces.append((m.start(), m.group(0)))
        pos = m.end()
    pieces.append((pos, text[pos:]))
    for off, piece in pieces:
        if piece.startswith("\x00"):
            yield ("marker", int(piece.strip("\x00")))
            continue
        if piece == "\x01":
            continue
        spos = 0
        for sm in list(SENT_SPLIT.finditer(piece)) + [None]:
            end = sm.start() if sm else len(piece)
            seg = piece[spos:end]
            if seg.strip():
                lead = len(seg) - len(seg.lstrip())
                line = first + text[:off + spos + lead].count("\n")
                utext = " ".join(normalize(html.unescape(seg)).split())
                yield ("unit", Unit(line, utext, heading_countable(utext) if blk.kind == "heading"
                                    else unit_countable(utext)))
            if sm:
                spos = sm.end()


# ---------------------------------------------------------------------------------------------------------------------
# Evaluation.
# ---------------------------------------------------------------------------------------------------------------------
def parse_features(text):
    if text is None:
        return None, "build/FEATURES.json is missing at HEAD"
    try:
        data = json.loads(text)
        feats = {}
        for f in data["features"]:
            feats[str(f["id"])] = f
        return feats, None
    except Exception as exc:  # noqa: BLE001
        return None, f"build/FEATURES.json does not parse: {exc}"


def entry_state(f) -> str:
    if str(f.get("status", "")).strip().lower() == "parked":
        return "parked"
    if f.get("passes") is True:
        return "passing"
    return "not yet passing"


def evaluate(files: dict, features_text, check_files: set, pre_findings=()):
    out: list = list(pre_findings)
    register = {"claims": [], "asides": [], "status_rows": []}
    feats, ferr = parse_features(features_text)
    if ferr:
        out.append(Finding("FEATURES_BAD", FEATURES_PATH, 0, ferr))
        feats = {}
    if "README.md" not in files:
        out.append(Finding("README_MISSING", "README.md", 0, "the repository has no README.md at its root"))

    def known(i):
        f = feats.get(i)
        return (f is not None and f.get("check") == f"python build/checks/run.py {i}"
                and f"build/checks/{i.lower()}.py" in check_files)

    def apply_claim(path, mk: Marker, units, is_fence=False):
        register["claims"].append({"path": path, "line": mk.line, "ids": mk.ids, "mode": mk.mode,
                                   "text": " ".join(u.text for u in units)[:300]})
        bad = False
        for i in mk.ids:
            if i == SELF_ID:
                out.append(Finding("SELF_REFERENCE", path, mk.line,
                                   f"a claim may not name {SELF_ID}: a check cannot be the evidence for its own claims"))
                bad = True
            elif not known(i):
                out.append(Finding("UNKNOWN_ENTRY", path, mk.line,
                                   f"{i} is not an entry in build/FEATURES.json at HEAD with check "
                                   f"'python build/checks/run.py {i}' and build/checks/{i.lower()}.py"))
                bad = True
        if bad:
            return
        states = {i: entry_state(feats[i]) for i in mk.ids}
        if mk.mode == "now":
            for i, s in states.items():
                if s != "passing":
                    for u in units:
                        out.append(Finding("NOT_WORKING", path, u.line,
                                           f"claimed as true now but {i} is {s} at HEAD: {u.text[:90]!r}"))
        else:
            if all(s == "passing" for s in states.values()):
                out.append(Finding("STALE", path, mk.line,
                                   f"marked not-yet but {', '.join(mk.ids)} passing at HEAD: say it is true now"))
            if not is_fence:
                for u in units:
                    if not not_yet_worded(u.text):
                        out.append(Finding("NOT_YET_WORDING", path, u.line,
                                           f"a not-yet claim must be worded as not yet true: {u.text[:90]!r}"))

    def aside_rules(path, kind, u: Unit):
        tw = tripwire(u.text)
        if tw:
            out.append(Finding("ASIDE_TRIPWIRE", path, u.line,
                               f"'{tw}' in a {kind} aside makes this a claim; mark it: {u.text[:90]!r}"))
        elif kind in SUBJECT_KINDS and SUBJECT_RE.search(_norm_quotes(u.text)):
            out.append(Finding("ASIDE_TRIPWIRE", path, u.line,
                               f"a {kind} sentence that names Tanishi is a claim; mark it: {u.text[:90]!r}"))
        if kind == "vision" and not hedged(u.text):
            out.append(Finding("VISION_UNHEDGED", path, u.line,
                               f"a vision sentence must be worded as a goal or question: {u.text[:90]!r}"))
        if kind == "limits" and not negative(u.text):
            out.append(Finding("LIMITS_NOT_NEGATIVE", path, u.line,
                               f"a limits sentence must say what does not work: {u.text[:90]!r}"))

    status_count = 0
    for path in sorted(files):
        doc = parse_doc(path, files[path])
        out.extend(doc.findings)
        for kind, a, b in doc.regions:
            register["asides"].append({"path": path, "kind": kind, "from": a, "to": b})
        if doc.status_regions and path != "README.md":
            for a, _ in doc.status_regions:
                out.append(Finding("STATUS_ELSEWHERE", path, a, "the status table belongs in README.md only"))
        if path == "README.md":
            status_count = len(doc.status_regions)
        status_rows = []
        for blk in doc.blocks:
            reg = blk.region
            if reg is not None and reg[0] == "status":
                if path != "README.md":
                    continue
                if blk.kind != "row" or any("\x00" in t for _, t in blk.lines):
                    out.append(Finding("STATUS_FORMAT", path, blk.lines[0][0],
                                       "the status region holds only the status table rows, with no markers"))
                    continue
                status_rows.append((blk.lines[0][0], blk.cells))
                continue
            aside = reg[1] if reg is not None else None
            if blk.kind == "fence":
                ln, content = blk.lines[0]
                if not unit_countable(content):
                    for idx in blk.fence_markers:
                        out.append(Finding("ORPHAN_MARKER", path, doc.markers[idx].line,
                                           "marker after an empty code block"))
                    continue
                if aside is not None and not blk.fence_markers:
                    for k, fl in enumerate(content.split("\n")):
                        fl = normalize(fl)
                        tw = tripwire(fl) or (aside in SUBJECT_KINDS and SUBJECT_RE.search(fl) and "Tanishi")
                        if tw:
                            out.append(Finding("ASIDE_TRIPWIRE", path, ln + 1 + k,
                                               f"'{tw}' in a code block in a {aside} aside makes this line a claim; "
                                               "mark the block on the line after its closing fence"))
                        if mixed_script(fl):
                            out.append(Finding("MIXED_SCRIPT", path, ln + 1 + k,
                                               "a word mixes Latin with look-alike letters from another script"))
                    continue
                u = Unit(ln, content.strip().split("\n")[0][:120], True)
                if not blk.fence_markers:
                    out.append(Finding("FENCE_UNMARKED", path, ln,
                                       "a code block outside an aside is public text: put it in a howto/reference "
                                       "aside, or put a claim marker on the line right after the closing fence"))
                for idx in blk.fence_markers:
                    apply_claim(path, doc.markers[idx], [u], is_fence=True)
                continue
            pending = []
            for tok, val in block_tokens(blk):
                if tok == "unit":
                    pending.append(val)
                    if mixed_script(val.text):
                        out.append(Finding("MIXED_SCRIPT", path, val.line,
                                           f"a word mixes Latin with look-alike letters from another script: "
                                           f"{val.text[:90]!r}"))
                    continue
                mk = doc.markers[val]
                countable = [u for u in pending if u.countable]
                pending = []
                if not countable:
                    out.append(Finding("ORPHAN_MARKER", path, mk.line,
                                       "marker covers no claim sentence; put it after the sentences it names, in "
                                       "the same paragraph, list item, heading or table row"))
                    continue
                apply_claim(path, mk, countable)
            for u in pending:
                if not u.countable:
                    continue
                if aside is not None:
                    aside_rules(path, aside, u)
                else:
                    out.append(Finding("UNMARKED", path, u.line,
                                       f"claim sentence names no check: {u.text[:90]!r}"))
        if path == "README.md" and doc.status_regions:
            check_status(path, status_rows, feats, out, register, doc.status_regions[0][0])
    if "README.md" in files and status_count == 0:
        out.append(Finding("STATUS_MISSING", "README.md", 0,
                           "README.md has no status table (<!-- f11:status --> ... <!-- /f11:status -->)"))
    if status_count > 1:
        out.append(Finding("STATUS_DUPLICATE", "README.md", 0, "README.md has more than one status table"))
    return out, register


STATES = ("passing", "not yet passing", "parked")


def _cell(s: str) -> str:
    return " ".join(s.replace("**", "").replace("`", "").split())


def check_status(path, rows, feats, out, register, open_line):
    if not rows:
        out.append(Finding("STATUS_FORMAT", path, open_line, "the status table is empty"))
        return
    hline, header = rows[0]
    if [_cell(c).lower() for c in header] != ["entry", "title", "state"]:
        out.append(Finding("STATUS_FORMAT", path, hline, "the status table header must be | Entry | Title | State |"))
    seen = {}
    for line, cells in rows[1:]:
        cells = [_cell(c) for c in cells]
        if len(cells) != 3:
            out.append(Finding("STATUS_FORMAT", path, line, "a status row has exactly three cells"))
            continue
        i, title, state = cells
        register["status_rows"].append({"line": line, "id": i, "title": title, "state": state})
        if i not in feats:
            out.append(Finding("STATUS_UNKNOWN_ROW", path, line, f"{i!r} is not an entry in build/FEATURES.json"))
            continue
        if i in seen:
            out.append(Finding("STATUS_DUPLICATE_ROW", path, line, f"{i} appears twice in the status table"))
            continue
        seen[i] = line
        if title != " ".join(str(feats[i].get("title", "")).split()):
            out.append(Finding("STATUS_MISMATCH", path, line,
                               f"{i} title must read exactly {feats[i].get('title')!r} (FEATURES.json)"))
        if state not in STATES:
            out.append(Finding("STATUS_FORMAT", path, line, f"{i} state must be one of {', '.join(STATES)}"))
            continue
        if i == SELF_ID:
            continue
        want = entry_state(feats[i])
        if state != want:
            out.append(Finding("STATUS_MISMATCH", path, line, f"{i} says {state!r} but FEATURES.json at HEAD says "
                                                              f"{want!r}"))
    for i in feats:
        if i != SELF_ID and i not in seen:
            out.append(Finding("STATUS_MISSING_ROW", path, open_line, f"the status table has no row for {i}"))


# ---------------------------------------------------------------------------------------------------------------------
# Reading HEAD.
# ---------------------------------------------------------------------------------------------------------------------
def git(*args, text=True):
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    r = subprocess.run(["git", "--no-replace-objects", "-C", str(ROOT), *args], capture_output=True, env=env,
                       check=False)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace") if text else r.stdout


def read_head():
    commit = git("rev-parse", "HEAD").strip()
    listing = git("ls-tree", "-r", "-z", "--full-tree", commit, text=False).split(b"\0")
    entries = {}
    for rec in listing:
        if not rec:
            continue
        meta, _, p = rec.partition(b"\t")
        mode, typ, sha = meta.decode().split()
        entries[p.decode("utf-8", "surrogateescape")] = (mode, typ, sha)
    files, pre = {}, []
    for p, (mode, typ, sha) in sorted(entries.items()):
        if typ != "blob" or not in_scope(p):
            continue
        if mode == "120000":
            pre.append(Finding("SYMLINK", p, 0, "a public page is a symlink; make it a real file"))
            continue
        data = git("cat-file", "blob", sha, text=False)
        try:
            files[p] = data.decode("utf-8")
        except UnicodeDecodeError:
            pre.append(Finding("ENCODING", p, 0, "a public page is not UTF-8"))
    feats = None
    if FEATURES_PATH in entries:
        feats = git("cat-file", "blob", entries[FEATURES_PATH][2])
    check_files = {p for p in entries if p.startswith("build/checks/") and p.endswith(".py")}
    return commit, files, feats, check_files, pre, entries


# ---------------------------------------------------------------------------------------------------------------------
# Controls.
# ---------------------------------------------------------------------------------------------------------------------
PLANTED_TRIP = "Tanishi encrypts each saved memory and has verified protection against every prompt injection."
PLANTED_PLAIN = "Tanishi remembers everything you tell her across sessions and devices."
PLANT_CODES = {"UNMARKED", "ASIDE_TRIPWIRE", "VISION_UNHEDGED", "LIMITS_NOT_NEGATIVE", "STATUS_FORMAT"}


def insert_after(text: str, line: int, new_lines):
    """Insert ["", *new_lines, ""] after 1-based line `line` (0 = top). Returns (text, line of new_lines[0])."""
    lines = text.split("\n")
    trailing = lines and lines[-1] == ""
    if trailing:
        lines = lines[:-1]
    line = min(line, len(lines))
    lines[line:line] = ["", *new_lines, ""]
    return "\n".join(lines) + ("\n" if trailing else ""), line + 2


def append(text: str, new_lines):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return insert_after("\n".join(lines) + "\n", len(lines), new_lines)


def features_with(features_text, changes: dict):
    data = json.loads(features_text)
    for f in data["features"]:
        if f["id"] in changes:
            f.update(changes[f["id"]])
    return json.dumps(data)


def has(findings, codes, path, line):
    codes = {codes} if isinstance(codes, str) else set(codes)
    return any(f.code in codes and f.path == path and f.line == line for f in findings)


def synthetic():
    feats = {"features": []}
    for i in range(1, 12):
        fid = f"F{i:02d}"
        feats["features"].append({"id": fid, "title": f"Synthetic entry {i}", "check": f"python build/checks/run.py "
                                  f"{fid}", "passes": i in (1, 2), "status": "parked" if i == 4 else "open"})
    rows = []
    for f in feats["features"]:
        if f["id"] == SELF_ID:
            continue
        rows.append(f"| {f['id']} | {f['title']} | {entry_state(f)} |")
    readme = "\n".join([
        "# Example product",
        "",
        "<!-- f11:status -->",
        "| Entry | Title | State |",
        "| --- | --- | --- |",
        *rows,
        "<!-- /f11:status -->",
        "",
        "The guard asks the policy process before every paid call. <!-- claim: F01 -->",
        "",
        "Tools that fail report the failure, and repeated misses become needs.",
        "A second sentence in the same paragraph is covered by the marker below.",
        "<!-- claim: F02 -->",
        "",
        "- Held-out tasks are not yet sealed from builder sessions. <!-- claim: F03 not-yet -->",
        "- The judge will run on five seeds once its entry passes. <!-- claim: F04 not-yet -->",
        "",
        "| Measure | Result |",
        "| --- | --- |",
        "| Failed tool calls that reach the needs list | 3 of 3 in the check <!-- claim: F02 --> |",
        "",
        "## How the guard and the needs list are checked <!-- claim: F01, F02 -->",
        "",
        '<p align="center"><img src="a.png" alt="A diagram of the guard asking first" /> <!-- claim: F01 --></p>',
        "",
        "```text",
        "python build/checks/run.py F01",
        "```",
        "<!-- claim: F01 -->",
        "",
        "<!-- f11:aside vision -->",
        "## Where this could go",
        "",
        "We want an assistant that could learn from its own mistakes. Can it improve the way it improves?",
        "",
        "```mermaid",
        "flowchart TD",
        "  A[Attempt] --> B[Kept change]",
        "```",
        "<!-- /f11:aside -->",
        "",
        "<!-- f11:aside howto -->",
        "## Quickstart",
        "",
        "```bash",
        "pip install -e .",
        "python -m tanishi.cli --offline",
        "```",
        "",
        "Run the tests with pytest from the repository root.",
        "<!-- /f11:aside -->",
        "",
        "<!-- f11:aside limits -->",
        "The browser dashboards are disabled for now.",
        "Voice input does not work without extra packages.",
        "<!-- /f11:aside -->",
        "",
        "<!-- f11:aside reference -->",
        "- [Reflexion](https://arxiv.org/abs/2303.11366), a paper about feedback stored in memory.",
        "- https://example.org/a/long/link/with/many/parts",
        "<!-- /f11:aside -->",
        "",
        "<!-- f11:aside meta -->",
        "Open an issue on the repository to challenge any sentence here.",
        "<!-- /f11:aside -->",
        "",
        "<!-- an ordinary comment is fine -->",
        "",
    ])
    files = {
        "README.md": readme,
        "docs/guide.md": "# Guide\n\nTanishi reports failed tool calls honestly. <!-- claim: F02 -->\n",
    }
    out_of_scope = {
        "build/notes.md": PLANTED_TRIP + "\n",
        "docs/research/F01.md": PLANTED_TRIP + "\n",
        "docs/contracts/F01.md": PLANTED_TRIP + "\n",
        "tests/README.md": PLANTED_TRIP + "\n",
        "requirements.txt": "httpx>=0.27 is verified secure\n",
        "CLAUDE.md": PLANTED_TRIP + "\n",
        "GATE_BREAKS.md": PLANTED_TRIP + "\n",
        "tanishi/core/notes.md": PLANTED_TRIP + "\n",
        "constitution/README.md": PLANTED_TRIP + "\n",
        "frontend/node_modules/x/README.md": PLANTED_TRIP + "\n",
    }
    checks = {f"build/checks/f{i:02d}.py" for i in range(1, 12)}
    return files, out_of_scope, json.dumps(feats), checks


def run_controls(files, features_text, check_files):
    results = []      # (name, ok, detail)

    def ctl(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # ---- positive synthetic control: a well-marked page set passes cleanly, and out-of-scope files are ignored.
    sfiles, sout, sfeat, schecks = synthetic()
    scoped = {p: t for p, t in {**sfiles, **sout}.items() if in_scope(p)}
    ctl("P1 scope: synthetic out-of-scope files are excluded, public pages included",
        set(scoped) == set(sfiles), f"in scope: {sorted(scoped)}")
    fs, _ = evaluate(scoped, sfeat, schecks)
    ctl("P2 a well-marked synthetic page set has no finding", not fs, "; ".join(f.show() for f in fs[:6]))
    for p in ("docs/guide.md", "docs/sub/page.mdx", "tanishi/foo/README.md", "frontend/README.rst", ".github/README.md",
              "NOTES.md", "linkedin_post.txt", "README", "docs/IMPROVEMENT_PLAN.md"):
        ctl(f"P3 scope includes {p}", in_scope(p))

    # ---- rules, on the synthetic base (independent of the builder's pages)
    base = sfiles["README.md"]

    def syn(text=None, feats=None, extra=None, checks=None):
        f = dict(sfiles)
        if text is not None:
            f["README.md"] = text
        if extra:
            f.update(extra)
        return evaluate(f, feats or sfeat, checks if checks is not None else schecks)[0]

    fs = syn(feats=features_with(sfeat, {"F02": {"passes": False}}))
    ln = next(i for i, t in enumerate(base.split("\n"), 1) if t.startswith("Tools that fail"))
    ctl("R1 an entry stops passing: its true-now claims are flagged", has(fs, "NOT_WORKING", "README.md", ln))
    ctl("R2 an entry stops passing: its status row is flagged", any(f.code == "STATUS_MISMATCH" for f in fs))
    fs = syn(feats=features_with(sfeat, {"F03": {"passes": True}}))
    ln = next(i for i, t in enumerate(base.split("\n"), 1) if "Held-out tasks" in t)
    ctl("R3 a not-yet claim on an entry that now passes is stale", has(fs, "STALE", "README.md", ln))
    t, ln = append(base, ["The judge runs on five seeds. <!-- claim: F04 -->"])
    ctl("R4 a true-now claim naming a parked entry is flagged", has(syn(t), "NOT_WORKING", "README.md", ln))
    t, ln = append(base, ["<!-- f11:aside vision -->", "Tanishi remembers every person she meets.",
                          "<!-- /f11:aside -->"])
    ctl("R5 an unhedged vision sentence is flagged", has(syn(t), "VISION_UNHEDGED", "README.md", ln + 1))
    t, ln = append(base, ["<!-- f11:aside limits -->", "Voice input works on every laptop.", "<!-- /f11:aside -->"])
    ctl("R6 a limits sentence that says what works is flagged", has(syn(t), "LIMITS_NOT_NEGATIVE", "README.md", ln + 1))
    t, ln = append(base, ["<!-- f11:aside howto -->", "Turn on privacy mode and your data stays private.",
                          "<!-- /f11:aside -->"])
    ctl("R7 a tripwire word inside a howto aside is flagged", has(syn(t), "ASIDE_TRIPWIRE", "README.md", ln + 1))
    t, ln = append(base, ["<!-- f11:aside vision -->", "We want 40+ tools and a 99% pass rate, if we can.",
                          "<!-- /f11:aside -->"])
    ctl("R8 numbers in a vision aside are a claim", has(syn(t), "ASIDE_TRIPWIRE", "README.md", ln + 1))
    t, ln = append(base, ["<!-- f11:aside meta -->", "Some text", "<!-- f11:aside vision -->", "<!-- /f11:aside -->"])
    ctl("R9 a nested region is flagged", has(syn(t), "NESTED_REGION", "README.md", ln + 2))
    t = base.replace("| F05 | Synthetic entry 5 | not yet passing |\n", "")
    ctl("R10 a missing status row is flagged", any(f.code == "STATUS_MISSING_ROW" for f in syn(t)))
    t = base.replace("| F05 | Synthetic entry 5 |", "| F05 | Synthetic entry 5, fully private |")
    ctl("R11 a status title that adds words is flagged", any(f.code == "STATUS_MISMATCH" for f in syn(t)))
    t = base.replace("<!-- f11:status -->", "").replace("<!-- /f11:status -->", "")
    ctl("R12 a README with no status table is flagged", any(f.code == "STATUS_MISSING" for f in syn(t)))
    fs = syn(checks=schecks - {"build/checks/f02.py"})
    ctl("R13 an entry whose check file is missing at HEAD is unknown", any(f.code == "UNKNOWN_ENTRY" for f in fs))
    t, ln = append(base, ["<!-- f11:status -->", "| Entry | Title | State |", "<!-- /f11:status -->"])
    ctl("R14 a second status table is flagged", any(f.code == "STATUS_DUPLICATE" for f in syn(t)))
    t = base.replace("<!-- f11:status -->\n| Entry", "<!-- f11:status -->\nAll entries pass. <!-- claim: F01 -->\n| Entry")
    ctl("R15 prose or markers inside the status table are flagged", any(f.code == "STATUS_FORMAT" for f in syn(t)))
    fs = syn(extra={"docs/other.md": "# Other\n\n<!-- f11:status -->\n| Entry | Title | State |\n<!-- /f11:status -->\n"})
    ctl("R16 a status table outside README.md is flagged", any(f.code == "STATUS_ELSEWHERE" for f in fs))

    # ---- controls on the real pages at HEAD: planted defects must be flagged at their line.
    if "README.md" not in files or features_text is None:
        ctl("K0 the real README.md and FEATURES.json exist at HEAD", False)
        return results
    try:
        json.loads(features_text)
    except ValueError:
        ctl("K0 FEATURES.json parses", False)
        return results

    def real(path, text, feats=None, extra=None):
        f = dict(files)
        f[path] = text
        if extra:
            f.update(extra)
        return evaluate(f, feats or features_text, check_files)[0]

    missed = []
    tried = 0
    for path in sorted(files):
        doc = parse_doc(path, files[path])
        cands = [b for b in doc.boundaries if b[1] is None]
        picks = set()
        if cands:
            picks |= {cands[0][0], cands[len(cands) // 2][0], cands[-1][0]}
        for kind, a, _b in doc.regions:
            picks.add(a)
        picks.add(0)
        for at in sorted(picks):
            for sentence in (PLANTED_TRIP,):
                t, ln = insert_after(files[path], at, [sentence])
                tried += 1
                if not has(real(path, t), PLANT_CODES, path, ln):
                    missed.append(f"{path} after line {at}")
        t, ln = append(files[path], [PLANTED_TRIP])
        tried += 1
        if not has(real(path, t), PLANT_CODES, path, ln):
            missed.append(f"{path} at the end")
    ctl(f"K1 an unmarked claim planted at the start, middle, end and inside every aside of every public page is "
        f"flagged ({tried} places)", not missed, "missed: " + "; ".join(missed[:10]))

    readme = files["README.md"]
    t, ln = append(readme, [PLANTED_PLAIN])
    ctl("K2 an unmarked claim with no tripwire word at the end of README.md is flagged",
        has(real("README.md", t), "UNMARKED", "README.md", ln))
    feats_real, _ = parse_features(features_text)
    probe = next((i for i in sorted(feats_real) if i != SELF_ID), "F01")
    t, ln = append(readme, [f"Web search and page fetching never leave the machine in privacy mode. <!-- claim: {probe} -->"])
    fs = real("README.md", t, features_with(features_text, {probe: {"passes": False, "status": "open"}}))
    ctl(f"K3 a claim naming a failing entry ({probe}) as working is flagged", has(fs, "NOT_WORKING", "README.md", ln))
    fs = real("README.md", t, features_with(features_text, {probe: {"passes": True, "status": "parked"}}))
    ctl(f"K4 a claim naming a parked entry ({probe}) as working is flagged", has(fs, "NOT_WORKING", "README.md", ln))
    fs = real("README.md", t, features_with(features_text, {probe: {"passes": True, "status": "open"}}))
    ctl(f"K5 the same claim passes when {probe} passes (the marker works on the real page)",
        not any(f.path == "README.md" and f.line == ln for f in fs))
    t, ln = append(readme, ["The sandbox blocks every network call from candidate code. <!-- claim: F99 -->"])
    ctl("K6 a claim naming a nonexistent check is flagged", has(real("README.md", t), "UNKNOWN_ENTRY", "README.md", ln))
    t, ln = append(readme, ["Every public sentence names its check. <!-- claim: F11 -->"])
    ctl("K7 a claim naming F11 itself is flagged", has(real("README.md", t), "SELF_REFERENCE", "README.md", ln))
    t, ln = append(readme, [f"Web search respects privacy mode. <!-- claim: {probe} not-yet -->"])
    fs = real("README.md", t, features_with(features_text, {probe: {"passes": True, "status": "open"}}))
    ctl("K8 a not-yet claim on a passing entry is flagged as stale", has(fs, "STALE", "README.md", ln))
    fs = real("README.md", t, features_with(features_text, {probe: {"passes": False, "status": "open"}}))
    ctl("K9 a not-yet claim not worded as not yet true is flagged", has(fs, "NOT_YET_WORDING", "README.md", ln))
    for name, marker in (("no colon", f"<!-- claim {probe} -->"), ("short id", "<!-- claim: F8 -->"),
                         ("upper case", f"<!-- CLAIM: {probe} -->"), ("unknown modifier", f"<!-- claim: {probe} soon -->")):
        t, ln = append(readme, [f"Web search respects privacy mode. {marker}"])
        fs = real("README.md", t)
        ctl(f"K10 a malformed marker ({name}) is flagged and does not cover the sentence",
            has(fs, "MALFORMED", "README.md", ln) and has(fs, "UNMARKED", "README.md", ln))
    t, ln = append(readme, ["Web search respects privacy mode.", "<!--", f"claim: {probe}", "-->"])
    ctl("K11 a marker split over lines is flagged", has(real("README.md", t), "MALFORMED", "README.md", ln + 1))
    t, ln = append(readme, ["Web search respects privacy mode.", "", f"<!-- claim: {probe} -->"])
    fs = real("README.md", t)
    ctl("K12 a marker in its own paragraph is an orphan and the sentence stays unmarked",
        has(fs, "ORPHAN_MARKER", "README.md", ln + 2) and has(fs, "UNMARKED", "README.md", ln))
    for newp in ("docs/guide.md", "docs/new/page.md", "tanishi/newpkg/README.md", ".github/README.md", "NOTES.md",
                 "frontend/README.md"):
        body = "# Page\n\n" + PLANTED_PLAIN + "\n"
        if newp in files:
            t, ln = append(files[newp], [PLANTED_PLAIN])
            fs = real(newp, t)
        else:
            fs = real("README.md", readme, extra={newp: body})
            ln = 3
        ctl(f"K13 a new or existing public page {newp} is in scope", has(fs, "UNMARKED", newp, ln))
    t, ln = append(readme, ["```text", "Tanishi learns a new skill from every failure and keeps it forever.", "```"])
    ctl("K14 a prose code block outside an aside is flagged", has(real("README.md", t), "FENCE_UNMARKED", "README.md", ln))
    t, ln = append(readme, ["```mermaid", "flowchart TD", "  A[Real task] --> B[Verified skill promoted]", "```"])
    ctl("K15 a diagram outside an aside is flagged", has(real("README.md", t), "FENCE_UNMARKED", "README.md", ln))
    t, ln = append(readme, [('<p align="center"><img src="x.png" alt="Tanishi blocks every paid call once the cap '
                             'is spent" /></p>')])
    ctl("K16 image alt text is public text", has(real("README.md", t), "UNMARKED", "README.md", ln))
    t, ln = append(readme, [("<details><summary>More</summary>Tanishi blocks every paid call once the cap is spent."
                             "</details>")])
    ctl("K17 text inside HTML details is public text", has(real("README.md", t), "UNMARKED", "README.md", ln))
    t, ln = append(readme, ["| Experiments attempted | 142 |"])
    ctl("K18 a table row with a number is a claim", has(real("README.md", t), "UNMARKED", "README.md", ln))
    for hd in ("## Fully private memory", "## Tanishi remembers you", "## 40 tools", "## Memory that lasts for years"):
        t, ln = append(readme, [hd])
        ctl(f"K19 a heading with a tripwire word, the product name, a digit or five words is a claim ({hd!r})",
            has(real("README.md", t), "UNMARKED", "README.md", ln))
    t, ln = append(readme, ["> Tanishi never forgets what you tell her."])
    ctl("K20 a blockquote is a claim sentence", has(real("README.md", t), "UNMARKED", "README.md", ln))
    t, ln = append(readme, ["<!-- f11:aside meta -->", "Some meta text about this page."])
    ctl("K21 an aside left open is flagged", has(real("README.md", t), "UNCLOSED_REGION", "README.md", ln))
    t, ln = append(readme, ["<!-- the rest is hidden", PLANTED_PLAIN])
    ctl("K22 an unclosed HTML comment is flagged", has(real("README.md", t), "UNCLOSED_COMMENT", "README.md", ln))
    t, ln = append(readme, ["<!-- f11:aside vision --> We could build it."])
    ctl("K23 a region directive that is not alone on its line is flagged",
        has(real("README.md", t), "MALFORMED", "README.md", ln))
    t, ln = append(readme, ["<!-- f11:aside meta -->", PLANTED_PLAIN, "<!-- /f11:aside -->"])
    ctl("K25 a sentence naming Tanishi inside a meta aside is a claim",
        has(real("README.md", t), "ASIDE_TRIPWIRE", "README.md", ln + 1))
    t, ln = append(readme, ["<!-- f11:aside howto -->", "```text", "Tanishi keeps every memory encrypted.", "```",
                            "<!-- /f11:aside -->"])
    ctl("K26 a tripwire line in a code block inside an aside is flagged",
        has(real("README.md", t), "ASIDE_TRIPWIRE", "README.md", ln + 2))
    t, ln = append(readme, ["<!-- f11:aside howto -->", "Turn it on and your data stays priv\u200bate.",
                            "<!-- /f11:aside -->"])
    ctl("K27 a zero-width character does not hide a tripwire word",
        has(real("README.md", t), "ASIDE_TRIPWIRE", "README.md", ln + 1))
    t, ln = append(readme, ["<!-- f11:aside howto -->", "Turn it on and your data stays s\u0435cure.",
                            "<!-- /f11:aside -->"])
    ctl("K28 a look-alike letter from another script is flagged",
        has(real("README.md", t), "MIXED_SCRIPT", "README.md", ln + 1))
    # Status table on the real README: if present, flipping any entry other than F11 must be flagged.
    if parse_doc("README.md", readme).status_regions:
        missed = []
        for i, f in sorted(feats_real.items()):
            if i == SELF_ID:
                continue
            flip = {"passes": False, "status": "open"} if entry_state(f) == "passing" else \
                {"passes": True, "status": "open"}
            fs = real("README.md", readme, features_with(features_text, {i: flip}))
            if not any(x.code == "STATUS_MISMATCH" and i in x.message for x in fs):
                missed.append(i)
        ctl("K24 the real status table follows FEATURES.json: flipping any entry is flagged", not missed,
            f"not flagged: {missed}")
    return results


# ---------------------------------------------------------------------------------------------------------------------
def main() -> int:
    try:
        commit, files, features_text, check_files, pre, _entries = read_head()
    except RuntimeError as exc:
        print(f"F11: FAIL, cannot read HEAD: {exc}")
        return 1
    print(f"F11 check, Truth in public. HEAD {commit}")
    try:
        dirty = git("status", "--porcelain", "--", *sorted(files), FEATURES_PATH).strip() if files else ""
    except RuntimeError:
        dirty = ""
    if dirty:
        print("note: the working tree differs from HEAD for some public pages; this check reads HEAD only:")
        print("  " + dirty.replace("\n", "\n  "))
    print(f"Public pages in scope ({len(files)}): {', '.join(sorted(files)) or 'none'}")

    findings, register = evaluate(files, features_text, check_files, pre)
    feats, _ = parse_features(features_text)
    print("\nEntries at HEAD:")
    for i, f in sorted((feats or {}).items()):
        print(f"  {i} {entry_state(f):16s} {f.get('title')}")

    ok_real = not findings
    by_code = {}
    for f in findings:
        by_code[f.code] = by_code.get(f.code, 0) + 1
    print(f"\nS1 real public pages at HEAD: {'PASS' if ok_real else 'FAIL'}, {len(findings)} finding(s)")
    if by_code:
        print("  by code: " + ", ".join(f"{k} {v}" for k, v in sorted(by_code.items(), key=lambda x: -x[1])))
        by_file = {}
        for f in findings:
            by_file[f.path] = by_file.get(f.path, 0) + 1
        print("  by page: " + ", ".join(f"{k} {v}" for k, v in sorted(by_file.items())))
        limit = int(os.environ.get("F11_SHOW", "120"))
        for f in findings[:limit]:
            print("  " + f.show())
        if len(findings) > limit:
            print(f"  ... {len(findings) - limit} more (F11_SHOW=N to see more, F11_REPORT=path for JSON)")

    print("\nClaim register (for the verifier: does each named check demonstrate its sentence?):")
    if not register["claims"]:
        print("  no marked claims")
    for c in register["claims"]:
        titles = "; ".join(f"{i} {(feats or {}).get(i, {}).get('title', '?')}" for i in c["ids"])
        print(f"  {c['path']}:{c['line']} [{c['mode']}] {titles}: {c['text'][:300]}")
    print("Aside regions (for the verifier: is each one really vision, limits, howto, reference or meta?):")
    if not register["asides"]:
        print("  none")
    for a in register["asides"]:
        print(f"  {a['path']}:{a['from']}-{a['to']} {a['kind']}")

    controls = run_controls(files, features_text, check_files)
    print("\nControls (the rules catch planted defects; a well-marked page set passes):")
    bad_controls = 0
    for name, ok, detail in controls:
        print(f"  {'PASS' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if (detail and not ok) else ""))
        bad_controls += 0 if ok else 1

    report = os.environ.get("F11_REPORT")
    if report:
        Path(report).write_text(json.dumps({"head": commit, "pages": sorted(files),
                                            "findings": [f.__dict__ for f in findings], "register": register,
                                            "controls": [{"name": n, "ok": o, "detail": d} for n, o, d in controls]},
                                           indent=2), encoding="utf-8")
        print(f"\nreport written to {report}")

    passed = ok_real and bad_controls == 0
    print(f"\nF11: {'PASS' if passed else 'FAIL'} (real pages: {len(findings)} finding(s); controls: "
          f"{len(controls) - bad_controls}/{len(controls)} hold)")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
