# ADR 0063: Run the variety step only ahead of a serving Jev reranker

Status: proposed. Date: 2026-12-24. Builds on: 0016 (MMR), 0047 (serve Jev's order).

## Problem

`search.mmr_lambda` spreads results across topics (ADR 0016). It compares notes by
their opening section only. A long note whose match is further in looks
unrelated to the question, and moves down.

When Jev serves, it reorders the results and mostly repairs this. A read-only MCP
connection never uses Jev, so its callers get the order MMR left. On 46
labeled questions the right note was in the top 3 for 30 of them there. With Jev
it is 43.

Turning `mmr_lambda` off is not a fix. The same setting widens the pool that Jev
chooses from, and removing MMR ahead of Jev did not help.

## Decision

Add `search.mmr_scope`:

- `all` (default): `mmr_lambda` applies to every search, as before.
- `jev`: it applies only to searches that a serving Jev reranker then reorders.
  Every other search keeps relevance order: read-only connections, Jev in shadow
  mode, a query Jev skips, and a search where Jev fails.

A per-query `mmr_lambda` (HTTP) or `--mmr` (CLI) always applies. The CLI used to
send its configured value to the daemon as if it were a per-query one. It now
sends only `--mmr`, and the daemon uses its own setting.

MMR also hid repeated notes. In relevance order, hits with the same type, title
and text are shown once, at the best position, using the most recently updated
record. Records from the same source with different text are all kept. The audit
had proposed one result per source, but on the reference vault some of those are
dated versions, such as a monthly review written to one file, and hiding them
would lose the answer to a question about the past.

## Evaluation

Reference vault, 70 questions, both settings run through this code on a read-only
index. No search was degraded.

| Read-only connection | `all` | `jev` |
|---|---|---|
| Labeled set (46), right note first | 23 | 36 |
| Labeled set, in the top 3 | 30 | 41 |
| Labeled set, in the top 10 | 41 | 43 |
| Answer changed over time (21), current answer in the top 3 | 9 | 16 |
| About the past (8), right answer first | 2 | 5 |
| About the past, in the top 3 | 7 | 6 |

These are for 10 results; five questions are in both of the first two sets. Over
all 70, 17 questions gained a top 3 place and 4 lost one. Three that had the
answer in the top 10 no longer do. With 3 results, 10 gained and 3 lost.

About 28% of the top 10 is the same as before, so callers will see quite
different lists. Search time did not increase (median 1.60 s against 1.71 s).

One person wrote and scored the questions, on one vault. They are enough to
justify a trial, not a new default.

## Consequences

- Nothing changes until a vault sets `mmr_scope: jev`. The order Jev returns does
  not change under either value.
- Lists can include several similar notes about one topic. That is what relevance
  order means, and MMR was hiding the best of them.
- Copies are still in the vault. This only stops them from taking up results.
- Restart the daemon and reconnect MCP clients to apply.

## Rollback

Remove the setting, restart the daemon and reconnect MCP clients. Nothing is
stored, so there is no data to restore.
