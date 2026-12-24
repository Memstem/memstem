# ADR 0061: Search previews show the passage that matched

Status: proposed. Date: 2026-12-24.

## Problem

Every search hit carried the first 240 characters of the record. When the match
was further in, the caller saw nothing that explained the hit. Agents either
opened the record, or concluded that MemStem had no answer.

An audit on the reference vault used 46 hand-labeled questions with known
answers. Of the relevant hits, 72% had the evidence past character 240. The
right record was in the top 10 for 45 questions, but the answer was visible in a
preview for 16. The set is small and was written by the person who ran the audit.

## Decision

`snippet` keeps its name, type and size (240 characters, plus ellipses) and now
comes from the matching part of the body. Both servers use one function,
`core/snippets.py`.

1. Find the query's words in the body, ignoring case, accents and common endings.
2. Take the window with the most distinct words. Words that are rarer in this
   record count for more, the exact phrase gets a bonus, and the best-matching
   embedded chunk (already found by the vector search, previously thrown away)
   gets a 1.5x preference.
3. With no query word in the body, show the best-matching chunk.
4. With neither, show the opening text as before.

A new field, `snippet_source`, reports `match`, `semantic` or `start`, so a
client can decide whether it still needs `memstem_get`.

`search.snippet_mode: start` restores the previous behavior exactly.

## Why change `snippet` itself

An opt-in field would leave every existing client with the problem. Clients
found in use pass the preview through as text, and none was found to rely on it
being the opening. Unknown response fields are already ignored by our client.

## Masking

A preview can now show text from deep inside a record that the caller never
asked to open. Known credential shapes are masked, and a window grows to cover
any credential it would cut in half (`core/masking.py`). This is not access
control. The same caller can already read the record with `memstem_get`, and a
credential in an unknown shape is not caught.

(Superseded by ADR 0062: one set of rules now serves both.) The rules are separate from the Jev reranker's `redact`. Those shape what is sent
to an external scorer (ADR 0044), and changing them is its own decision.

Previews are never logged. If building one fails, the exception type is logged
and the hit falls back to opening text.

## Measured

On the same 46 questions, answer visible in a top-10 preview:

| Path | Before | After | Lost |
|---|---|---|---|
| Read-only MCP (no Jev) | 15 | 33 | 0 |
| Served order (Jev) | 16 | 37 | 0 |

CPU time to build ten previews, over 40 real past queries on the reference vault:
median 35 ms, p95 87 ms. Without the scan limit, p95 was 271 ms, nearly all of
it one 4.8 MB transcript. So a record is read for its first 300,000 characters
plus the matched chunk, and in full only when those hold no query word. A match
later in a longer record can therefore lose to a weaker early one. Previews
stay the same size, so responses do too.

`match` means at least one query word, not all of them. A client deciding
whether to skip `memstem_get` should check the preview for the words it needs.

## Not in this change

Ranking, the candidate pool, `memstem_get`, the index and the database schema
are untouched. Alternatives measured on the same questions: 480 characters gave no
clear gain, 720 characters gave 39, whole chunks (up to 2,048 characters) gave
40, and a separate multi-record "deep" tool gave 38. None was worth the extra text.
