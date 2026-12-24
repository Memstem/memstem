# ADR 0062: One set of masking rules for previews and Jev

Status: proposed. Date: 2026-12-24.

## Problem

The Jev reranker sends selected passages, titles and the query to an outside
scoring service (ADR 0044). It masked passages and titles with its own short list
of patterns and sent the query as typed. ADR 0061 added a fuller list for search
previews. Checked with made-up values, Jev's list missed all five of these:

- `DB_PASSWORD=x` and `STRIPE_API_KEY=x` (the name had a prefix)
- `**Password:** x`
- `{"password": "x"}`
- `Authorization: Bearer x` (it masked the word Bearer and left the value)

## Decision

Jev uses `core/masking.py` for passages, titles and the query. Its own list is
removed. A shape added for one is now covered for the other.

The shared rules also gained what the old list had and they lacked, plus gaps
found while comparing them:

- a value on the line below its label, fenced or not
- `API key: x`, with a space in the name
- a `|` inside a value
- `token:`, `secret:`, `pass:`, `pw:` and `password is`, only when the value
  mixes letters and digits, so ordinary sentences are left alone
- 4096 characters of context on each side of a passage, as Jev had, so a long
  private key is recognized from its end

## Consequences

- Previews and Jev passages can show `[REDACTED]` where they did not before,
  sometimes over a harmless word after a label such as `Password:`.
- A masked value in a query is not scored by Jev. Keyword and vector search still
  use the query as typed, and a configured cloud embedder still receives it.
- Queries about credentials still skip Jev altogether.
- This covers known shapes only. An unlabeled password in a sentence is not
  recognized. Turning Jev off is the only way to send nothing.
- What was already sent cannot be recalled. This change does not look for it.

## Rollback

Revert the commit. Nothing is stored, so there is no data to restore.
