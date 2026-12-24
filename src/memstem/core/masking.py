"""Mask recognizable credentials before text is shown or sent (ADR 0061, 0062).

A preview can now come from anywhere in a record, so a password in the middle
of a setup log could show up in a result list nobody asked to see it in. This
covers *known shapes* only. It is not access control: ``memstem_get`` returns
the same record in full to the same caller.

The Jev reranker uses the same rules on everything it sends to its external
scorer: passages, titles and the query.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MASK = "[REDACTED]"

MARGIN = 4096
"""Context scanned on each side of a window, so a credential that straddles
the window's edge is recognized as a whole. Longer than a 4096-bit RSA key."""

_NAMES = (
    r"password|passwd|pwd|passphrase|api[ _-]?key|client[ _-]?secret|"
    r"(?:access|refresh|auth|bearer|session)[ _-]?token|"
    r"(?:access|private|secret|signing|encryption)[ _-]?key|authorization"
)
# DB_PASSWORD=x, "apiKey": "x", **Password:** x, | password | x |
_SEPARATOR = r"[\"'*`]*[ \t]*[=:|][ \t*]*"
_NEXT_LINE = r"(?:(?<=[=:])\s*\n\s*(?:```\w*\s*\n\s*)?)?"
"""`Password:` with the value on the line below, fenced or not."""
_VALUE = r"(?:(?:bearer|basic)[ \t]+)?(?:\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|[^\s;,]+)"
_MIXED = r"(?=\S*[0-9])(?=\S*[A-Za-z])[^\s;,]{6,}"
"""Letters and digits: tells `token: x7Kq92` from `token: see the vault`."""


@dataclass(frozen=True, slots=True)
class _Rule:
    pattern: re.Pattern[str]
    replacement: str
    gate: tuple[str, ...]
    """Lowercase literals; the pattern runs only when one is present."""


_RULES = (
    _Rule(
        # An END line past the scanned text still masks everything after BEGIN.
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
        ),
        "[REDACTED PRIVATE KEY]",
        ("private key-----",),
    ),
    _Rule(
        # Base64 lines of a key whose BEGIN line is out of range.
        re.compile(r"(?m)^[ \t]*[A-Za-z0-9+/]{60,}={0,2}[ \t]*$"),
        MASK,
        ("",),
    ),
    _Rule(
        re.compile(
            r"(?<![A-Za-z0-9])(?:"
            r"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"glpat-[A-Za-z0-9_-]{16,}|xox[abeprs]-[A-Za-z0-9-]{10,}|A(?:KIA|SIA)[A-Z0-9]{16}|"
            r"AIza[A-Za-z0-9_-]{30,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}|"
            r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+)"
        ),
        MASK,
        ("sk-", "gh", "glpat-", "xox", "akia", "asia", "aiza", "sk_", "rk_", "eyj"),
    ),
    _Rule(
        re.compile(rf"(?i)({_NAMES})({_SEPARATOR}{_NEXT_LINE}){_VALUE}"),
        rf"\1\2{MASK}",
        ("passw", "pwd", "passphrase", "key", "secret", "token", "authorization"),
    ),
    _Rule(
        # SCREAMING_CASE settings: STRIPE_SECRET=x, TELEGRAM_BOT_TOKEN=x
        re.compile(rf"\b([A-Z0-9_]+_(?:SECRET|TOKEN|PASS|KEY))({_SEPARATOR}){_VALUE}"),
        rf"\1\2{MASK}",
        ("_secret", "_token", "_pass", "_key"),
    ),
    _Rule(
        # Looser names, only when the value looks generated: token: x7Kq92ab,
        # pw=x7Kq92, password is x7Kq92
        re.compile(
            r"(?i)(?<![A-Za-z])((?:secret|token|passcode|pass|pw)"
            rf"{_SEPARATOR}|passw(?:or)?d[ \t]+(?:is|was)[ \t]+[\"'`]?){_MIXED}"
        ),
        rf"\1{MASK}",
        ("secret", "token", "pass", "pw"),
    ),
    _Rule(
        re.compile(r"(?i)\b(bearer[ \t]+)[A-Za-z0-9._~+/=-]{12,}"),
        rf"\1{MASK}",
        ("bearer",),
    ),
    _Rule(
        re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]*:)[^\s/@]+(@)"),
        rf"\1{MASK}\2",
        ("://",),
    ),
    _Rule(
        # tsql / sqlcmd -P value
        re.compile(r"(?m)(?<!\w)(-P[ \t]+).*?(?=[ \t]+-[A-Za-z](?:\s|$)|\r?\n|$)"),
        rf"\1{MASK}",
        ("-p",),
    ),
    _Rule(
        # mysql -pvalue
        re.compile(r"(?i)(\bmysql(?:dump|admin)?\b[^\n]{0,300}?[ \t]-p)[^\s-]\S*"),
        rf"\1{MASK}",
        ("mysql",),
    ),
)


def mask_text(text: str) -> str:
    """Mask a whole short text, such as a title."""
    return mask_window(text, 0, len(text))


def mask_window(body: str, start: int, end: int) -> str:
    """Return ``body[start:end]`` with credentials masked.

    The window grows to take in any credential it cuts through, so half a
    secret is never shown. The result can therefore be longer than the window.
    """
    spans: list[tuple[int, int]] = []
    lo, hi = max(0, start - MARGIN), min(len(body), end + MARGIN)
    region = body[lo:hi]
    lowered = region.lower()
    rules = [r for r in _RULES if any(g in lowered for g in r.gate)]
    for rule in rules:
        spans += [(lo + m.start(), lo + m.end()) for m in rule.pattern.finditer(region)]
    grown = True
    while grown:
        grown = False
        for s, e in spans:
            if s < end and e > start and (s < start or e > end):
                start, end = min(s, start), max(e, end)
                grown = True
    text = body[start:end]
    for rule in rules:
        text = rule.pattern.sub(rule.replacement, text)
    return text
