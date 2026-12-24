"""Search previews that show the passage a record matched on (ADR 0061).

Shared by the MCP and HTTP servers. The preview is the window with the most
distinct query words, the rarer ones in this record counting for more. The
best-matching embedded chunk nudges that choice and is the preview when no
query word appears in the body. With neither, it is the opening text, as every
preview was before.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from functools import cache
from typing import Literal

from memstem.core.embeddings import DEFAULT_CHUNK_CHARS
from memstem.core.masking import mask_window

logger = logging.getLogger(__name__)

SNIPPET_CHARS = 240
SnippetMode = Literal["match", "start"]
SnippetSource = Literal["match", "semantic", "start"]

_LEAD_IN = 60
"""Characters of context kept before the first matching word."""
_WINDOW = SNIPPET_CHARS - 40
"""Span in which query words count as appearing together."""
_MAX_SCAN = 300_000
"""Characters read from the start of a record, plus the matched chunk. The rest
is read only when they hold no query word. Keeps a multi-megabyte transcript
from slowing a search."""
_CHUNK_BIAS = 1.5
_PHRASE_BONUS = 3.0
_MAX_TERMS = 16
_MAX_HITS = 2000
"""Places examined per query word, so a common word in a multi-megabyte
transcript cannot stall a search. The matched chunk is always searched."""

_WORD = re.compile(r"\w+")
_ACCENTED = re.compile("[\u00c0-\u024f\u1e00-\u1eff]")
_STOP = frozenset(
    "a an the is are was were do does did to of for in on and or what how why when who whom "
    "where which we i it my our me you your he she they with about from at by be been has have "
    "had that this these those as if can could should would will not".split()
)


@dataclass(frozen=True, slots=True)
class Snippet:
    text: str
    source: SnippetSource
    """``match``: contains a query word. ``semantic``: the closest chunk by
    meaning. ``start``: the opening of the record."""


def make_snippet(
    query: str, body: str, chunk_index: int | None = None, mode: SnippetMode = "match"
) -> Snippet:
    """Build one hit's preview. Never raises: the hit itself is already good."""
    if mode == "match":
        try:
            return _matching(query, body, chunk_index)
        except Exception as exc:
            # The type only: the message could quote the record.
            logger.warning("snippet: %s, using the opening text", type(exc).__name__)
    return Snippet(_collapse(body), "start")


def _matching(query: str, body: str, chunk_index: int | None) -> Snippet:
    terms = _query_terms(query)
    span = chunk_span(body, chunk_index) if chunk_index is not None else None
    at = _best_place(query, terms, body, span)

    if at is not None:
        start = max(0, at - _LEAD_IN)
        if start:
            space = body.find(" ", start, at)
            start = space + 1 if space >= 0 else start
        source: SnippetSource = "match"
    elif span is not None:
        start, source = span[0], "semantic"
    else:
        start, source = 0, "start"

    if start and len(body) <= SNIPPET_CHARS:
        start = 0
    # Several times the size, because runs of whitespace collapse.
    end = min(len(body), start + 4 * SNIPPET_CHARS)
    prefix = "…" if start else ""
    text = mask_window(body, start, end)
    return Snippet(
        prefix + _collapse(text, SNIPPET_CHARS - len(prefix), more=end < len(body)), source
    )


def _best_place(
    query: str, terms: list[str], body: str, span: tuple[int, int] | None
) -> int | None:
    """Offset of the first word of the best passage, or ``None`` without a match."""
    phrase = " ".join(_WORD.findall(_fold(query))) if len(terms) > 1 else ""
    scanned = body[:_MAX_SCAN]
    if span is not None and span[1] > _MAX_SCAN:
        # Joined on, with the offsets put right below.
        scanned += body[span[0] : span[1]]
        near: tuple[int, int] | None = (_MAX_SCAN, len(scanned))
    else:
        near = span
    folded = _fold(scanned)
    hits = _find_hits(terms, folded, near)
    if not hits and len(body) > _MAX_SCAN:
        folded, near = _fold(body), span
        hits = _find_hits(terms, folded, near)
        return _best_window(hits, folded, phrase, near) if hits else None
    if not hits:
        return None
    at = _best_window(hits, folded, phrase, near)
    if span is not None and span[1] > _MAX_SCAN and at >= _MAX_SCAN:
        at += span[0] - _MAX_SCAN
    return at


def _collapse(text: str, length: int = SNIPPET_CHARS, *, more: bool = False) -> str:
    """Whitespace-collapsed first ``length`` characters."""
    text = " ".join(text.split())
    if len(text) <= length:
        return text + "…" if more else text
    return text[:length].rstrip() + "…"


@cache
def _plain_letter(char: str) -> str:
    """An accented letter without its accent, or ``char`` when it has none."""
    base = unicodedata.normalize("NFKD", char)
    if len(base) > 1 and all(unicodedata.combining(c) for c in base[1:]):
        return base[0]
    return char


def _fold(text: str) -> str:
    """Lowercase and strip accents, as the keyword index does, keeping offsets."""
    if not text.isascii():
        # Not str.translate: ten times slower over a multi-megabyte transcript.
        text = _ACCENTED.sub(lambda m: _plain_letter(m[0]), text)
    lowered = text.lower()
    return lowered if len(lowered) == len(text) else text


def _query_terms(query: str) -> list[str]:
    terms: list[str] = []
    for word in _WORD.findall(_fold(query)):
        if word in _STOP or (len(word) == 1 and not word.isdigit()):
            continue
        for suffix in ("ings", "ing", "ies", "ed", "es", "s"):
            if len(word) - len(suffix) >= 4 and word.endswith(suffix):
                word = word[: -len(suffix)]
                break
        if word not in terms:
            terms.append(word)
    return terms[:_MAX_TERMS]


def _find_hits(
    terms: list[str], folded: str, span: tuple[int, int] | None
) -> list[tuple[int, str]]:
    """Places where a word starts with a query term, in order. Longest term wins."""
    found: dict[int, str] = {}
    for term in sorted(terms, key=len, reverse=True):
        ranges = [(0, len(folded), _MAX_HITS)]
        if span is not None:
            ranges.append((*span, _MAX_HITS))
        for lo, hi, budget in ranges:
            at = folded.find(term, lo, hi)
            while at >= 0 and budget:
                budget -= 1
                if at == 0 or not folded[at - 1].isalnum():
                    found.setdefault(at, term)
                at = folded.find(term, at + len(term), hi)
    return sorted(found.items())


def _best_window(
    hits: list[tuple[int, str]], folded: str, phrase: str, span: tuple[int, int] | None
) -> int:
    """Start of the best window; the earliest wins a tie."""
    counts: dict[str, int] = {}
    for _, term in hits:
        counts[term] = counts.get(term, 0) + 1
    weight = {term: 1 / math.log(1.7 + n) for term, n in counts.items()}

    best_score, best_at = -1.0, 0
    inside: dict[str, int] = {}
    score, right = 0.0, 0
    for at, term in hits:
        while right < len(hits) and hits[right][0] < at + _WINDOW:
            entering = hits[right][1]
            inside[entering] = inside.get(entering, 0) + 1
            if inside[entering] == 1:
                score += weight[entering]
            right += 1
        total = score
        if span is not None and span[0] <= at < span[1]:
            total *= _CHUNK_BIAS
        if phrase and folded.startswith(phrase, at):
            total += _PHRASE_BONUS
        if total > best_score + 1e-9:
            best_score, best_at = total, at
        inside[term] -= 1
        if inside[term] == 0:
            score -= weight[term]
    return best_at


def chunk_span(
    body: str, index: int, max_chars: int = DEFAULT_CHUNK_CHARS
) -> tuple[int, int] | None:
    """Where chunk ``index`` of :func:`~memstem.core.embeddings.chunk_text` sits.

    Same rules, but it stops at the chunk instead of building them all, and
    returns offsets. ``None`` when there is no such chunk, which happens when
    the record changed after it was embedded.
    """
    if index < 0:
        return None
    n = -1  # last completed chunk
    current: tuple[int, int] | None = None
    size = 0  # length of the chunk text, which joins paragraphs with "\n\n"
    if len(body) <= max_chars:
        start, end = _strip(body, 0, len(body))
        return (start, end) if index == 0 and start < end else None
    pos = 0
    while pos <= len(body):
        stop = body.find("\n\n", pos)
        stop = len(body) if stop < 0 else stop
        start, end = _strip(body, pos, stop)
        pos = stop + 2
        length = end - start
        if length <= 0:
            continue
        if length > max_chars:
            if current is not None:
                n += 1
                if n == index:
                    return current
                current = None
            pieces = -(-length // max_chars)
            if index <= n + pieces:
                offset = start + (index - n - 1) * max_chars
                return offset, min(end, offset + max_chars)
            n += pieces
            continue
        if current is not None and size + 2 + length > max_chars:
            n += 1
            if n == index:
                return current
            current = None
        if current is None:
            current, size = (start, end), length
        else:
            current, size = (current[0], end), size + 2 + length
    return current if current is not None and index == n + 1 else None


def _strip(body: str, start: int, end: int) -> tuple[int, int]:
    while start < end and body[start].isspace():
        start += 1
    while end > start and body[end - 1].isspace():
        end -= 1
    return start, end
