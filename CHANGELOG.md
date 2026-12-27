# Changelog

All notable changes to Memstem will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Opt-in Antigravity CLI (`agy`) conversation capture (ADR 0060). With `adapters.antigravity.enabled: true`, the daemon polls agy's plain-text transcripts (`brain/<id>/.system_generated/logs/transcript_full.jsonl`) and titles from `conversation_summaries.db`, read-only, and keeps one session record per conversation: what the person typed and the visible replies, with the model that answered. Subagent conversations and configured probe workspaces are skipped. Unchanged transcripts are not re-read between polls. Off by default; see `docs/antigravity.md`.
- Opt-in handoff-note ingestion (ADR 0057). With `adapters.handoff.enabled: true` and one or more `roots`, the daemon polls those project directories for handoff notes (`*handoff*.md` by default) and keeps one searchable record per note, titled with the project and the note's date and tagged `handoff` and `project:<name>`. Copies of a note across git worktrees are one record, built from the most recently written copy, so an edited note replaces itself in search instead of appearing beside its older copies. A root marked `newest_only` treats every same-named file below it as one rolling note. Off by default; see `docs/handoff-notes.md`.
- Opt-in OpenCode SQLite session capture for Pocket OpenRouter conversations, with actual per-response model/provider provenance, retryable polling and shared MemStem MCP setup instructions (ADR 0055).
- Vector dedupe (ADR 0056, schema v16). The vector table now stores each distinct vector once: a chunk whose embedding is byte-equal to an existing row's is recorded as an alias of that row, so every search scans fewer vectors. Results are unchanged except for the order of exact ties, and nothing is re-embedded. New vectors are deduped on write; run `memstem vec-dedupe` once to dedupe an existing index (batched and resumable; it compacts afterwards). `memstem vec-dedupe --undo`, run with the daemon stopped, reverses it before a downgrade.

### Changed
- Vector compaction now copies live rows that appeared during the copy without an `embed_state` change, instead of aborting the swap on the count mismatch (needed for ADR 0056 alias promotion).

### Fixed
- `GET /health` no longer puts exception text in its `error` fields when the hygiene state or embed queue can't be read (`/health` stays open even with bearer auth on). It now reports `unreadable; see the daemon log` and logs the exception there. The `problems` codes are unchanged.
- With a bearer token configured (`MEMSTEM_HTTP_TOKEN`), `GET /health` without the token no longer returns the vault path, the per-file entries of `skipped_files` (full source paths and up to 300 characters of parser or OS error text) or the path of an accelerated sqlite-vec build. It reports status, problem codes and counts only (`skipped_files` is `{"count": N}`, `sqlite_vec.extension` is `"accelerated"` or `"bundled"`); `?detail=false` drops `vault` the same way. A caller with the token gets the full response as before, and so does every caller when no token is configured (the loopback default, where `/search` and `/memory` are open to the same callers anyway). `memstem search` now sends the token when `MEMSTEM_HTTP_TOKEN` (or the variable named by `http.auth_token_env`) is set in its shell, so it keeps using a token-protected daemon; without it, it falls back to direct index access as it did when `/search` refused it.
- The OpenAI-host check (embedder batch cap, summarizer `openai:` provenance label) now matches `openai.com` and its subdomains only, so a look-alike host such as `notopenai.com` is treated as an OpenAI-compatible server.
- Served Jev searches (ADR 0047) with a `limit` above `search.jev_shadow.pool_size` (default 20) returned only `pool_size` results. Jev's order is now followed by the remaining hits in their normal order, so the caller gets the number it asked for.
- Project records (ADR 0021) are no longer regenerated when only the wording of `prompts/distill_project.txt` changes. The hygiene stage called the summarizer for every project on every run and skipped unchanged ones only through the summarizer cache, whose key is a hash of the full prompt including the template text, so any template edit (this release changes the example customer name in both distillation templates) made every project record regenerate once, one model call per project. The stage now compares an input hash stored on the record (`provenance.input_hash`: the template's inputs, the summarizer name and `PROJECT_PROMPT_VERSION`, not its wording) and keeps the body when it matches. Records written by earlier releases have no hash; while `PROJECT_PROMPT_VERSION` is 1 they are kept when they link the same sources, their body is the summarizer's cached output and no source's `updated` is later than the time that output was cached (time-zone-less timestamps are read as UTC), and are stamped on that run; after a version bump they are regenerated like any other record. Session distillations were never affected: they are redone only when a session grows (ADR 0037/0038), whatever the prompt says. Upgrading makes no model calls for sessions, and none for a project whose record passes that check. A project whose record fails it is summarized once (one model call) and stamped: its sessions or distillations differ from the record's links, a source's `updated` was moved after the summary was cached, or the cache no longer holds the summary (for example after the index was rebuilt). Earlier releases would have made that call too after this release's template change (`tests/test_hygiene_prompt_wording.py`). To regenerate deliberately, bump `PROJECT_PROMPT_VERSION` together with the template change, or run `memstem hygiene project-records --force --apply`, which now bypasses the summarizer cache as well.

## [0.33.4] - 2026-12-27

Search previews show the matching passage, and one set of masking rules covers previews and Jev reranking.

### Added
- New setting `search.mmr_scope` (ADR 0063), off by default. With `jev`, the `mmr_lambda` variety step runs only on searches that a serving Jev reranker then reorders. Every other search, including read-only MCP connections and searches where Jev fails or is skipped, keeps relevance order and shows identical texts once. The default `all` changes nothing. `memstem search` now lets the daemon apply its own MMR settings unless `--mmr` is given.
- The MCP server now sends a version in its handshake, such as `0.33.4+tools.1`. It was empty. The number after `tools.` goes up whenever a tool's name, description or parameters change, so a client that reviews tool definitions can tell an intended update from an unexpected one.

### Changed
- Search previews show the passage that matched instead of the record's first 240 characters (ADR 0061). `snippet` keeps its name, type and size in the MCP tool and HTTP `/search`, and a new `snippet_source` field says whether it is a `match`, the closest passage in meaning (`semantic`) or the opening text (`start`). Recognizable credentials in a preview are masked. Ranking, `memstem_get` and the index are unchanged. **Check any client that expects a preview to begin with the record's first words** (for example `**User:**` on a session): previews from mid-record begin with `…`. `search.snippet_mode: start` restores the old previews.
- The `memstem_search` tool description changed to match, so a client that pins tool definitions asks for approval once.

### Fixed
- Jev reranking could send some credentials to its scoring service unmasked (ADR 0062). Its own masking list missed shapes such as `DB_PASSWORD=x`, `STRIPE_API_KEY=x`, `**Password:** x`, `{"password": "x"}` and `Authorization: Bearer x`. Passages and titles now go through the same rules as search previews, and so does the query. Both also cover `API key: x`, `password is x`, `token: x` when the value looks generated, and a value on the line below its label. Only known shapes are masked. Affects vaults with `search.jev_shadow.enabled: true`.
- `docs/mcp-api.md` no longer lists a `tags` argument that `memstem_search` never had, and `memstem search` help no longer says the daemon and direct paths always return the same order (only the daemon applies Jev reranking).

## [0.33.3] - 2026-12-15

MCP sessions stay connected through idle periods and large reads.

### Fixed
- The MCP server keeps stdio sessions connected across long pauses. Idle sessions release their SQLite connections and reopen them on demand. On Linux, the server also cleans up after disconnected clients. See [connection lifetime](docs/mcp-api.md#connection-lifetime).
- Large MCP memory and skill reads now return pages with a continuation cursor. This prevents a single large reply from disconnecting Codex. Small reads retain their original shape. See [MCP paging](docs/mcp-api.md#memstem_get).

## [0.33.2] - 2026-12-01

Patch release: the daemon no longer watches a whole OpenClaw workspace, and `watchdog` is held below 7.1, where one inotify queue overflow on a large watched tree never ends (ADR 0059).

### Fixed
- The daemon could burn more than a CPU core indefinitely on a large OpenClaw workspace (ADR 0059). The OpenClaw adapter put a recursive file watch on each whole workspace root, one kernel watch per directory, although it reads only the layout's memory, skills and session directories and a few top-level files. With `watchdog` 7.1.0 or later, one inotify queue overflow on a tree with more directories than `fs.inotify.max_queued_events` (16,384 by default) started a watch rebuild that overflowed the queue again, forever: `Inotify queue overflowed` in the daemon log every few seconds, and file events lost while it ran. Three changes: the adapter now watches only the directories it ingests from (a configured directory created after startup is picked up on the next poll tick, 30 seconds by default, with the files already in it); every adapter asks for file created, modified and moved events only, so `open()` and `close()` under a watched tree no longer queue events; and the dependency is bounded to `watchdog>=4.0.0,<7.1`. Nothing that was ingested stops being ingested. An install that already has watchdog 7.1.x moves to 7.0.x when Memstem is next reinstalled or upgraded.

## [0.33.1] - 2026-11-27

Patch release: write-time filters no longer hide substantive records, and a short embedding-provider outage no longer fails saves (ADR 0058).

### Added
- `memstem hygiene lift-noise-expiry` (ADR 0058): lists, and with `--apply` lifts, expiries that the retired transient-task rule or the old heartbeat / cron / tool-dump rules set on records the filter now keeps, and re-queues their embeds. Dry-run by default; expiries on records that match none of those rules are never touched.

### Changed
- The write-time noise filter no longer hides substantive records (ADR 0058). A record with at least 1,000 characters of prose outside machine, heartbeat and cron lines is kept even when it contains a heartbeat or cron line (a daily note that logs heartbeat runs, a pasted log) or is mostly pasted JSON by line count. OpenClaw agent session transcripts keep the strict heartbeat/cron rule. The transient-task rule ("deploy by Friday" expired the record 28 days after its last save) is retired. An expiry the filter sets is now stamped `provenance.noise_expiry` and lifted, with a re-embed, once the filter stops tagging the record.
- Embedding replies 408, 425 and 429 are now transient (ADR 0058): the worker backs off and retries without spending the record's retries. A failover sidecar answers 429 when every route is down, so a record saved during a provider outage of a few minutes used to end up `failed` until `memstem embed --retry-failed`.

### Fixed
- `memstem hygiene lift-noise-expiry` does not lift an expired copy whose source is already stored under a different record (the source was re-ingested under a new id after the copy lost its `(source, ref)` mapping); lifting it would leave two live records with the same content.

## [0.33.0] - 2026-10-22

Minor release: opt-in recency for search ranking and for Jev's judgement (ADR 0054). Both switches are off by default, so behaviour is unchanged until a vault turns one on.

### Added

- Query-time recency weighting, off by default (ADR 0054). `search.recency.enabled: true` multiplies each hit's score by `1 + weight * 2^(-age / half_life)` (defaults 0.10 and 30 days), with age taken at search time from the record's content date (a distillation's source session date, else `updated`). Skills, decisions, people and pinned records count as current; queries that name an earlier time are searched without it. Nothing is written to the vault.
- `search.jev_shadow.prefer_recent: true` (off by default) tells Jev that a document contradicted by a more recently updated one in the pool is stale unless the query asks about an earlier time, and sends content dates. Ledger rows gain a `variant` column (`base` / `prefer-recent`); existing ledgers are migrated in place.
- `scripts/run_eval.py --production-ranking --recency/--no-recency --recency-weight --recency-half-life --jev off|base|prefer-recent`, plus `eval/recency_queries.example.yaml`, a template for a private set of questions whose answer changed over time. The eval now opens the index read-only and logs Jev runs to a temporary ledger.

## [0.32.0] - 2026-10-16

Minor release: a read-only MCP mode for letting another person's agent search a vault it must never change.

### Added

- `memstem mcp --read-only` (also `mcp.read_only: true` in `config.yaml`) serves only the read tools: `memstem_upsert` is not registered, the index is opened `mode=ro` + `query_only` (no migration, no vec-table or signature writes, no write lock, so it is safe beside a running daemon), and the server writes nothing — no query log, no Jev shadow ledger, no rerank cache. `memstem_get` also refuses paths into underscore-prefixed vault directories in this mode. For letting another person's agent search a vault it must never change, e.g. over an SSH forced command. A missing index, an index below the current schema, or a vec-dimension mismatch is reported instead of being migrated or rebuilt. See `docs/mcp-api.md`.

## [0.31.1] - 2026-10-13

Patch release: finishes the 0.31.0 Codex cleanup by retiring stale session copies (ADR 0053 addendum).

### Fixed

- A session whose source now parses to exactly another memory's body, or to content the noise filter drops, is retired instead of being left with its previous content (ADR 0053 addendum). After 0.31.0 stripped Codex's injected context, many scheduled agent runs became identical; the exact-body dedup skipped each later copy and its old, boilerplate-heavy version stayed searchable. Only `session` records are retired; authored memories, skills and dailies are never removed this way. Deleting a memory from the index now also clears its body-hash rows.
- `Vault.walk` skips a file deleted between the directory listing and the read instead of raising; a hygiene stage scanning the vault while an ingest removed files failed its cycle.

## [0.31.0] - 2026-10-13

Minor release: Codex sessions stop indexing the context Codex injects into every rollout (ADR 0053). Existing sessions shrink on the next daemon start.

### Fixed

- Codex sessions no longer index the context Codex injects into every rollout (ADR 0053). The AGENTS.md instructions, the `<recommended_plugins>` catalogue and `<environment_context>` arrive as separate blocks in the first user message; only a message *starting* with `<environment_context>` was dropped, so the rest was stored as if the user had typed it and often became the session title. User turns are now filtered per block, and an invoked `<skill>` becomes a one-line `[skill: name]` marker. On Codex-fed vaults this was 66–91% of all indexed text. Existing sessions are rewritten and re-embedded by the next daemon start (startup reconcile); distillations are not regenerated.

## [0.30.0] - 2026-10-11

Minor release: a source file whose YAML frontmatter does not parse is read leniently and indexed instead of being skipped (ADR 0052).

### Fixed

- A memory or skill file whose YAML frontmatter does not parse is no longer skipped whole (ADR 0052). The most common cause is a plain-prose `description:` or `title:` containing `: ` (`Browser support: Chrome 114+`), which YAML reads as a nested mapping and rejects. Strict YAML is still tried first; when it fails, the header is read one `key: value` line at a time (values keep their YAML type when YAML accepts them alone, otherwise the literal string; bare `key:` lines take their indented block as a list or nested mapping) and the file is indexed. The daemon logs `frontmatter read leniently for <path>` at INFO so the header can still be tidied. Headers that are not `key: value` lines at all are still reported on `/health` `skipped_files` and by `memstem doctor`.

## [0.29.1] - 2026-10-10

Patch release: fixes Claude Code skills being skipped when the Codex copy is a symlink to them (ADR 0051).

### Fixed

- A Claude Code skill is no longer skipped as a "duplicate" of a Codex copy that is a symlink (ADR 0051). The Codex adapter does not index symlinked skills, and on some installs `~/.codex/skills/<name>` points at the Claude Code copy, so the skill ended up indexed nowhere.

## [0.29.0] - 2026-10-10

Minor release: Claude Code user skills are now indexed, like Codex and OpenClaw skills (ADR 0051).

### Added

- Claude Code user skills are indexed (ADR 0051). `~/.claude/skills/<name>/SKILL.md` (or `$CLAUDE_CONFIG_DIR/skills`) becomes a `type: skill` record tagged `agent:claude-code`, stored at `skills/claude-code/<slug>.md`, and the watcher picks up new or edited skills within seconds. Only that one level is read, as Claude Code loads it; hidden folders, symlinked skills (indexed from their canonical copy), vendor skills synced into `skills/synced/…`, and byte-identical copies of a Codex skill of the same name are skipped. Configure with `adapters.claude_code.skills_root` and `adapters.claude_code.ingest_skills` (default `true`).

## [0.28.0] - 2026-10-03

Minor release: OpenClaw heartbeat and cron-job sessions can now expire instead of piling up in search (ADR 0049), expired records can shed their vectors, and MemStem now tells you when a new version is out (ADR 0050).

### Added

- Daily update check (ADR 0050). The daemon checks once a day for a newer release and reports it in the log, `/health` (`update` block), `memstem doctor` and once per version on an interactive terminal. MemStem never updates itself. By default the check also sends an anonymous count (version, OS, Python version, install type, random install ID) to `updates.memstem.dev` so the maintainers can see how many installs exist; no memories, paths, hostnames or IP addresses are kept. Opt out with `updates.anonymous_stats: false` or `DO_NOT_TRACK=1`; disable the check with `updates.check: false` or `MEMSTEM_NO_UPDATE_CHECK=1`. See `docs/privacy.md`.
- OpenClaw scheduled-job sessions can now expire (ADR 0049). Set `adapters.openclaw.scheduled_session_ttl_days` (for example `28`) and sessions whose transcript opens with OpenClaw's `[cron:<job uuid> …]` marker are tagged transient with `valid_to = run time + N days`, so heartbeats and cron runs stop piling up in search. Off by default. `hygiene cleanup-retro` gains `--noise-kind` to replay just this rule over existing records (`--noise-kind openclaw_scheduled_session`).
- `memstem hygiene strip-expired-vectors` (dry-run by default, `--apply`, `--type`) removes the vector chunks of records whose `valid_to` has passed. Search already hides them, but scanned their vectors on every query. The markdown, index row, FTS and `embed_state` stay, and the pipeline no longer enqueues already-expired records for embedding, so nothing re-embeds them.

## [0.27.0] - 2026-10-03

Minor release: searches no longer hang when the vector scan stalls on a cold page cache; they return keyword results after 15 s (ADR 0048).

### Added

- Searches from the daemon and MCP server now have a deadline on their semantic half (ADR 0048). If query embedding plus the vector scan take longer than `search.semantic_timeout_seconds` (default 15 s), the search returns its keyword results flagged `degraded` instead of hanging, and the overrunning scan is interrupted. Cold page-cache scans had been stalling Atlas's searches past the 60 s client timeout. Set the option to `null` to restore the unbounded behaviour.

## [0.26.0] - 2026-09-30

Minor release: Jev reranking can be served (opt-in, ADR 0047) after a 60-query blind-labelled shadow evaluation; timeout and score-validation changes cut the shadow fallback rate.

### Added

- Jev reranking can now be served, not just shadowed (ADR 0047). `search.jev_shadow.serve: true` runs the Jev call inside the search and returns its order (top `limit` of the served hits plus the search's next-best candidates); any failure, timeout, budget stop or filtered query returns the normal order unchanged. Runs are logged to `_meta/jev-shadow.db` with a new `mode` column (`shadow`/`served`, migrated in place), so `scripts/jev_shadow_report.py` keeps working. Decided on a 60-query blind-labelled sample of the shadow ledger: nDCG@10 0.49 → 0.82, better on 54, worse on 3, no harmful top result.

### Changed

- Jev `timeout_seconds` default 2.0 → 3.0, and a score that disagrees with its probability distribution is used (logged at debug) instead of failing the batch. Together these were 8 of 348 shadow runs (2.3%).

## [0.25.3] - 2026-09-28

Patch release: adapter file parsing moved off the event loop, so a reconcile pass no longer stalls `/search` (or delays `/health` after a restart).

### Fixed

- Reconcile no longer blocks `/search` while parsing a transcript. The Claude Code, Codex, and OpenClaw adapters' `reconcile()` and `watch()` async generators read and JSON/frontmatter-parsed each file inline on the event loop; a py-spy capture on main-server caught one such parse holding the loop (and `/search`) for 18.5s. `_reconcile_into_pipeline` already offloaded the per-record pipeline write via `asyncio.to_thread` (issue #142 / 0.24.2), but the read+parse feeding it did not. Each adapter's per-file parse now runs in a worker thread the same way.

## [0.25.2] - 2026-09-26

Patch release: Codex subagent threads no longer overwrite their parent session (same class of churn 0.25.1 fixed for Claude Code).

### Fixed

- Codex subagent threads no longer overwrite their parent session (ADR 0046 addendum). A spawned agent's rollout replays its parent's `session_meta` after its own, and the adapter kept the last one, so the thread was filed under the parent's `sessions/<id>.md` and the two displaced each other on every reconcile. The rollout's identity now comes from its first `session_meta`, and threads with `thread_source: "subagent"` are skipped like Claude Code subagents. User forks keep their own id. Leftover Codex subagent records are removed after each reconcile.

## [0.25.1] - 2026-09-26

Patch release: Claude Code subagent transcripts no longer overwrite their parent session (the main remaining source of re-embed churn), and chunk-hash reuse is safe across a rollback.

### Fixed

- Claude Code subagent and workflow-agent transcripts are no longer ingested (ADR 0046). They carry the parent's `sessionId`, so they were written to the parent's `sessions/<id>.md`. Each re-emit displaced the other record, deleting its vectors and overwriting its markdown, so the survivor re-embedded from scratch on every reconcile. The parent transcript keeps each subagent's final report. Records left by earlier versions are removed after each reconcile. A parent that has reclaimed its path is never touched.
- Per-chunk embedding reuse no longer trusts chunk hashes after vectors were rewritten by code that doesn't maintain them (for example after a rollback to 0.24.x). Hashes are tied to the body they describe, so no manual `vec_chunk_hashes` cleanup is needed before re-upgrading.

## [0.25.0] - 2026-09-26

Faster search and far less vector churn: MMR ~30x faster, optional AVX-accelerated sqlite-vec, per-chunk embedding reuse with in-place vector updates, and shadow-mode Jev reranking (off by default). Schema v15 (adds `vec_chunk_hashes`; migrates automatically).

### Performance

- Re-embedding a record keeps the vectors of chunks whose text did not change (ADR 0045). A new `vec_chunk_hashes` table (schema v15) stores each chunk's sha256; when the record's embed signature still matches, unchanged chunks are left alone, moved chunks are copied, and only the rest go to the embedder. A growing session now re-embeds its last chunk and new ones instead of the whole transcript. Vector rows are updated in place (`UPDATE ... WHERE chunk_id`) rather than deleted and re-inserted, so a rewrite no longer leaves a dead vec0 slot per chunk (main-server was accumulating ~2.6K dead slots/hour, each one read by every search until the nightly compaction).
- A memory's vector rows are found through the vec0 `_rowids` shadow table's unique index instead of `DELETE FROM memories_vec WHERE memory_id = ?`, which scanned the whole vector table (1.4 s on a 280K-slot index) under the writer lock on every re-embed and record delete.
- MMR diversification is ~30x faster: cosine similarity uses `math.sumprod` (C, Python 3.12+; pure-Python fallback on 3.11) with per-candidate norms computed once, and the greedy loop updates each candidate's redundancy against only the newest pick instead of re-scanning every pick. Same selection rule; on 25 recent real queries the order was identical in all 25 and MMR time fell from 644 ms to 22 ms per search (~0.6–1.1 s of a ~4 s search on a 4096-dim vault).

### Changed

- Jev shadow mode no longer runs a second, wider search per query: the candidate pool is the served hits plus the next-best candidates the search already materialized, and the background job waits until no search is in flight. The first version slowed back-to-back served searches (median 5.5 s vs 4.2–4.8 s in an 8-search burst). The ledger column `pool_search_ms` is replaced by `wait_ms`.

### Added

- Optional AVX-accelerated sqlite-vec (`memstem vec-accel build` / `memstem vec-accel status`, config `sqlite_vec_path: auto | <path>`). The PyPI `sqlite-vec` wheels are built without SIMD on Linux; `build` compiles the tag matching the installed package with `-mavx -DSQLITE_VEC_ENABLE_AVX` (needs gcc; source and header downloads are sha256-pinned), exports only the extension entry points so the bundled build loaded in the same process cannot hijack its hot paths, verifies it against the bundled build and installs it atomically under `~/.local/share/memstem/sqlite-vec/`. On load, the platform (Linux x86_64), CPU AVX flag, version match and a numeric/KNN self-test must all pass, otherwise the bundled build is used with a warning. `/health` gains a `sqlite_vec` block (version, build flags, extension). On a 280K-slot x 4096-dim index the KNN scan fell from 2.45 s to 1.65 s with an identical top-50.
- Shadow-mode Jev reranking (ADR 0044), off by default. With `search.jev_shadow.enabled: true`, each HTTP/MCP search is re-scored by Jev (`typesafe/jev-1.13` via OpenRouter) in a background thread after its results are returned, and the order Jev would have served is logged to `_meta/jev-shadow.db` with timings and cost. Served results never change. Includes a shared daily budget, redaction of passages before they leave the host, watchdog/credential-query skips, and `scripts/jev_shadow_report.py`.

## [0.24.2] - 2026-09-26

Patch release: live ingestion no longer blocks search, and native OpenClaw SQLite polling replays only the sessions that changed.

### Fixed

- Live ingestion no longer blocks search. The watcher drain called `Pipeline.process` (synchronous markdown writes + index upserts) directly on the event loop, so a burst of records held the loop and the HTTP/MCP server could not accept a `/search` until it finished — the same stall #142 fixed for the startup reconcile. Each live record now runs in a worker thread; one shared lock keeps records processed one at a time across watchers, as before.
- Native OpenClaw SQLite polling emits only sessions that changed. The database fingerprint moves on every agent write, and each poll re-emitted every stored session — on a busy agent, ~250 unchanged transcripts rewritten about once a minute, ~35 s per pass. Polls now remember each session's (row count, seq range, byte size) and replay only sessions whose signature moved; reconcile still replays everything.

## [0.24.1] - 2026-09-25

Patch release: session distillation no longer re-summarises a session every cycle when a migrated duplicate distillation sits beside the canonical one.

### Fixed

- Session distillation no longer loops when two distillation files link the same session. A record migrated in under its memory id, next to the canonical `<session-id>.md` written by a later refresh, left the staleness check reading whichever copy the vault walk returned last; an older copy with a redo marker re-queued the session every cycle, spending a summarizer call and a re-embed (one dead vector slot) each time, indefinitely. Staleness is now judged against the most recently updated copy, a refresh reuses the record at the canonical path, and after a rewrite the session's displaced hygiene-worker copies are removed from the vault and the index. Found on a client vault that re-distilled the same three June sessions every 10 minutes for a month.

## [0.24.0] - 2026-09-17

The vec_compact threshold check runs twice a day, source files the adapters skip for unparseable frontmatter are finally visible (`/health` `skipped_files`, `memstem doctor`), searches no longer queue behind ingestion bursts, and native OpenClaw SQLite trajectory ingestion arrives as an opt-in (ADR 0042).

### Added

- Source files the adapters cannot ingest (frontmatter that does not parse, unreadable files) are now visible instead of only a startup WARNING: the daemon reports them as `skipped_files` on `/health` (count + paths + parse error; informational, never degrades status), and `memstem doctor` scans the configured source roots and lists every such file. A fixed file drops off the list on its next parse. Reported by a client whose memory file sat outside the index for sixteen days.
- Opt-in native OpenClaw SQLite trajectory ingestion with WAL-safe reads, agent discovery, reset/retention-safe session history, and bridge/archive identity reuse. See ADR 0042 and the migration guide.
- Configurable plugin skill roots and approved symlink destinations, with cycle protection and canonical file deduplication.

### Fixed

- CLI daemon discovery uses lightweight health identity and allows older daemons time to complete their diagnostic probe. Vault identity checks remain mandatory.
- Query-log writes use a separate immediate transaction and bounded durable overflow queue during ingestion bursts, preserving telemetry without blocking independent CLI searches or promoting stale read snapshots.

### Changed

- `vec_compact_interval_seconds` default 24h → 12h. The stage's threshold check is a single count query and only rebuilds past the 20% gate (ADR 0041), so checking twice a day is free when nothing is due and halves the longest a heavy day can leave a vault dirty. Prompted by a small-vault user whose heavy days add ~5 points of dead slots every three hours. Operators who set the key explicitly are unaffected.

### Documentation

- README: a plain statement of what a session record keeps per adapter and what becomes a marker or is dropped (tool I/O, images). Prompted by a user who enabled 30-day transcript deletion on the assumption that Memstem held the whole conversation.

## [0.23.0] - 2026-09-11

Vec compaction is lock-free (ADR 0039/0040) and its gate now scales with the vault (ADR 0041), so small vaults compact themselves instead of accumulating dead slots below a floor sized for the largest one.

### Fixed

- **Vec compaction is now fully non-blocking (ADR 0040).** ADR 0039's final
  step still refilled the vec0 table under the writer lock — ~20 minutes on
  a 149k-row vault, freezing search nightly. The compacted copy is now built
  beside the live table and swapped in by renaming the vec0 table and all of
  its shadow tables in one short transaction. The old table is renamed
  aside and dropped after the swap, and the prune uses the `memories`
  table, so nothing O(table size) runs under the lock; per-step swap
  timings are logged. The build loop pauses briefly between batches to
  keep concurrent searches responsive, scratch-table drops run with
  `secure_delete` off (Ubuntu's SQLite zero-fills freed pages, which made
  dropping the old table a 48 s I/O storm), and the delta pass touches
  vec0 by primary key only. Any failure rolls back with the old table
  untouched.

- **Vec compaction no longer freezes search (ADR 0039).** The weekly
  `vec_compact` stage rebuilt the vec0 table in one transaction under
  the writer lock — 47 minutes on a 147k-row vault — and every `/search`
  in that window hung. Three fixes: (1) `compact_vectors` now bulk-copies
  live rows off a read-only snapshot in small per-batch locked writes,
  then catches up re-embeds/deletes and swaps the table in one short
  locked transaction, so the lock is never held for the whole rebuild;
  (2) the embed worker claims its queue batch via a worker thread instead
  of on the asyncio event loop, so a lock held elsewhere can no longer
  freeze the daemon (HTTP server included); (3) query-log writes on the
  search path acquire the shared lock with a 2s timeout and skip on
  contention rather than blocking — the log is non-canonical by design.

### Changed

- **`vec_compact_min_dead_slots` default 25,000 → 1,024** (ADR 0041). The
  absolute floor was sized against a 185k-vector vault, where 25k dead
  slots is a day of churn, and it silently disabled compaction on every
  smaller vault: a 31k-vector vault sat at 41% dead (19k slots) and the
  stage logged a skip every cycle because it could not reach the floor,
  while a 13k-vector vault reached 54% dead. The occupancy gate
  (`vec_compact_max_occupancy`, compact when >20% dead) is now the
  operative threshold at every vault size; the floor is one vec0 chunk,
  the least a rebuild can reclaim. Large vaults are unaffected (their
  occupancy gate already binds first). Skip log lines now include the
  dead-slot percentage.

- **`vec_compact` cadence is now daily and threshold-gated** (ADR 0039):
  `vec_compact_interval_seconds` 7d → 1d and `vec_compact_max_occupancy`
  0.6 → 0.8 (compact once >20% of slots are dead). With compaction no
  longer blocking search, running it sooner keeps KNN scans near the live
  table size instead of letting a week of dead slots accumulate.

## [0.22.0] - 2026-08-25

### Fixed

- **Summarizer-cache I/O is now serialized with the daemon's index
  lock.** `generate_cached`'s cache read/write ran on the daemon's
  shared SQLite connection without the `Index.lock` every other writer
  uses, racing the embed workers' commits — observed as
  `SystemError: error return without exception set` aborting a whole
  distill cycle mid-plan once ADR 0038's raised cap made cycles long
  enough to reliably overlap embed traffic. The lock is held only
  around the cache I/O, never across the LLM call (which can take
  minutes at a raised cap).

### Added

- **`hygiene.distill_concurrency` config knob** (default 1 — serial,
  unchanged). At a raised ADR 0038 cap a single summarizer call takes
  minutes, so a 50-candidate cycle is wall-clock-bound on the backend;
  a small thread pool runs plan-phase calls concurrently (order
  preserved, transient-failure semantics unchanged; safe because the
  summarizer cache is lock-serialized). 4 is a good cloud-route
  default.
- **`hygiene.summarizer_timeout_seconds` config knob** (default 120 —
  unchanged). A raised ADR 0038 input cap can push single distill
  prompts to ~100k tokens, where one call can legitimately exceed 120s
  on a per-token cloud route; the affected session then re-skipped as
  transient every cycle. Raise this alongside
  `summarizer_max_input_chars`.

- **`hygiene.distill_recency_days` config knob.** The daemon's
  distill-sessions recency window (previously fixed at 30 days) is now
  configurable; `0` disables the window so every session is a
  candidate. Widen it deliberately for a historical backfill — e.g.
  after an ADR 0038 cap raise, a wider window lets the self-backfill
  rule re-summarize truncated summaries from months back, paced by
  `distill_max_per_cycle`.

- **The summarizer input cap is now config, and raising it backfills
  itself** ([ADR 0038](docs/decisions/0038-route-aware-summarizer-input-cap.md)).
  `hygiene.summarizer_max_input_chars` (default 32,000 — unchanged
  behavior) replaces the hardcoded distillation cap; the CLI gains
  `--max-input-chars`. Field measurement showed the old cap was no edge
  case: 46% of distilled sessions on the maintainer's vault exceed it,
  so day-scale sessions were routinely summarized from a head+tail
  slice that can miss mid-session decisions. Raise the knob only on a
  host whose summarizer route reaches a large-context model (a
  16k-context host 400s on oversized prompts, and the sidecar doesn't
  fail over on 4xx). Every distillation now records
  `provenance.source_read_chars` — how much transcript it actually
  read — and "the current cap could read ≥10k chars more than this
  summary saw" is a new staleness condition, so a cap raise turns every
  harder-truncated summary into an ordinary ADR 0037 refresh candidate
  that drains through normal hygiene cycles. No backfill tooling, no
  flag day; pre-0038 records are assumed to have read the old 32k.

## [0.21.0] - 2026-08-24

### Added

- **Stale session summaries now refresh automatically**
  ([ADR 0037](docs/decisions/0037-stale-distillation-refresh.md)). Session
  distillation was one-shot: the candidate scan skipped any session with an
  existing linked distillation, so a summary written early in a long-running
  or reopened session was never rewritten — and because distillations are
  deliberately boosted in search, the stale summary outranked the fresh
  transcript (the follow-up ADR 0020 deferred; reported from observed recall
  lapses by a customer). Every distillation now records a snapshot of its
  source transcript (`provenance.source_word_count` / `source_turn_count` /
  `source_updated`), and the default scan re-distills a session once its
  transcript outgrows that snapshot by ≥ 500 words or ≥ 10 turns
  (`--min-new-words` / `--min-new-turns`; `--no-refresh-stale` restores the
  old existence-only skip). Pre-0037 distillations with no snapshot refresh
  once on a timestamp check, then become delta-gated. Refreshes overwrite in
  place (same id, `created` preserved — previously a `--force` rewrite reset
  it), re-enqueue for embedding, ride the existing empty-summary retry cap,
  and are queued after never-distilled sessions so a refresh backlog can't
  starve first-time distillation under `distill_max_per_cycle`.

### Fixed

- **MCP tool errors surface their message again on mcp 2.1.** mcp 2.1.0
  masks generic exceptions raised inside tools as `Error executing tool
  <name>` (upstream hardening), which hid Memstem's intentional guidance —
  `no memory found for ...`, `no skill named ...`, and the underscore-path
  upsert refusal that tells the agent how to recover (and broke CI on every
  fresh install). Those raises now use `ToolError` (present since mcp
  2.0.0, so no pin change), which passes through verbatim on 2.0.x and
  2.1.x alike.

- **Vector searches no longer scan unbounded dead space; recurring
  multi-minute search stalls fixed**
  ([ADR 0036](docs/decisions/0036-vec-table-compaction.md)). sqlite-vec's
  `vec0` preallocates full 1024-slot chunks (16 MB each at 4096 dims) and
  frees a chunk only when every slot in it is dead, so a mass delete that
  leaves scattered survivors — large trajectories re-chunked, bulk purges,
  slice rebuilds — pins the table at its peak size forever. One production
  vault reached 5.3%
  occupancy — a 36.8 GB vector table holding ~2 GB of live vectors — and
  every KNN query scanned all of it: 10–20 s warm, 15–60+ min when the page
  cache was cold (the recurring "search stall / burst release" incidents).
  New: `Index.compact_vectors()` rebuilds the table keeping only live rows
  (byte-identical, no re-embedding); a weekly `vec_compact` hygiene stage
  runs it automatically past occupancy/dead-slot thresholds (configurable
  via `hygiene.vec_compact_*`); and `memstem vec-compact [--vacuum]
  [--force]` is the offline operator form.
- **The daemon now emits INFO-level logs.** Nothing ever configured Python
  logging, so only WARNING+ reached stderr via the last-resort handler and
  multi-day daemon runs produced zero log lines — hygiene cycle timings,
  embed worker state, and compaction results were invisible to the process
  manager. `memstem daemon` now calls `logging.basicConfig` (level from
  `MEMSTEM_LOG_LEVEL`, default `INFO`).

- **Searches no longer queue behind bulk ingestion**
  ([ADR 0035](docs/decisions/0035-search-read-connections-and-ingest-backpressure.md)).
  The daemon serialized every index touch — ingest upserts, embed writes, and
  search reads — through one shared SQLite connection and one lock, so a large
  reconcile (e.g. newly added session directories backfilling months of
  trajectories) made every MCP/CLI search time out for the duration (~28 min
  observed on the vault that surfaced this; issue #142 was an earlier, partial
  mitigation). Searches now read on dedicated read-only connections from a small
  pool — WAL was already enabled, so readers get a consistent snapshot concurrent
  with the writer — and fall back to the shared locked connection when a reader
  can't be opened. Two supporting changes land with it: the reconcile loop yields
  (0.1 s ticks, max 10 s per record) while any search is in flight, and the
  openclaw adapter skips trajectory files larger than the new
  `layout.max_trajectory_bytes` (default 64 MiB, `0` = unlimited) with a warning
  instead of parsing them — a single 151 MB stuck-session log was the trigger for
  the observed outage.

- **Claude Code sessions are tagged with the project they worked in, not the directory
  the CLI was launched from** ([ADR 0034](docs/decisions/0034-claude-code-project-tag-from-session-cwd.md)).
  Claude Code files sessions under an encoded copy of the *launch* cwd, so anyone who
  starts in `$HOME` and `cd`s into a project had every session collapse into one tag —
  625 of 633 transcripts on the vault that surfaced this. ADR 0021 then aggregated that
  single tag into one project record linking 948 sessions across ~40 unrelated projects,
  whose "Latest known state" described infrastructure retired months earlier. The adapter
  now derives the tag from the per-entry `cwd` already present in every transcript,
  preferring directories the session moved into over the one it started in, and falling
  back to the launch directory when it never left. Two related defects are fixed in the
  same path: subagent and workflow transcripts (`<cwd>/subagents/`, `<cwd>/wf_<id>/`)
  previously resolved to a parent directory that isn't dash-prefixed and so were emitted
  with **no project tag at all** — they now inherit their session's project. Users who
  launch Claude Code inside a project directory are unaffected: with no `cd` the tag is
  unchanged, and a `cd` into a subdirectory of a project root (`.git`, `package.json`,
  `pyproject.toml`, `go.mod`, `Cargo.toml`) is held at the root rather than split off.
  Existing project records keyed to old tags persist until regenerated; see the ADR.

- **`memstem_list_skills` and `memstem_get_skill` now honor ADR 0026 tombstones.**
  Both tools queried `memories` by `type='skill'` without a `deleted_at` filter, so
  skills whose source files had been deleted (and correctly tombstoned by the
  source-liveness sweep) kept appearing in listings and resolving by title —
  recommending skills that no longer exist. They now exclude tombstoned records by
  default, matching search's visibility contract; a new `include_deleted` parameter
  restores the old behavior when explicitly requested. Tombstoned content remains
  reachable via `memstem_get` by id/path, per the ADR.

## [0.20.0] - 2026-08-01

The MCP SDK v2 release. Verified end-to-end before tagging: official v2 client →
`memstem mcp` stdio subprocess → production vault, all five tools exercised
including a live upsert + round-trip search.

### Changed

- **Migrated to MCP Python SDK v2 (`mcp>=2,<3`).** The 0.19.1 `mcp<2` pin was a
  stopgap; SDK 1.x is now security-fixes-only upstream. The server moves from
  `FastMCP` to its v2 rename `MCPServer` — the tool decorator API is unchanged, so
  the five tools, lazy resource init, and the idle-timeout self-exit all carry over
  as-is. v2 also serves both protocol eras over stdio with automatic negotiation
  (existing 2025-era clients keep working, nothing to configure) and keeps stray
  stdout prints off the wire — the failure class behind past stdio corruption.
  In-process tests now consume v2's `CallToolResult` shape.

### Fixed

- **`__version__` is now read from package metadata instead of a hardcoded
  string.** The literal in `memstem/__init__.py` was still `"0.18.0"` through two
  releases — so `/health`, `GET /version`, and `memstem doctor` reported 0.18.0
  on 0.19.x installs. Single-sourcing from `importlib.metadata` removes the
  second version that release PRs had to remember to bump. Note for editable
  installs: the reported version refreshes on reinstall (`pip install -e .`),
  not on `git pull` alone.

## [0.19.1] - 2026-08-01

Fix release. Most importantly: **0.19.0 installs are broken for new users** — the
unpinned `mcp` dependency now resolves to the incompatible 2.0.0 release. Upgrade
straight to 0.19.1.

### Fixed

- **Pinned `mcp<2`.** The MCP Python SDK's 2.0.0 release (2026-07-28) removed the
  `mcp.server.fastmcp` import path the MCP server is written against, so a fresh
  `pip install memstem` (which resolved `mcp>=1.0.0` to 2.0.0) produced a broken
  MCP server and failing type checks. Existing installs with `mcp` 1.x are
  unaffected. Migration to the 2.x API is tracked separately.

- **Docs caught up with the dedup-judge removal (ADR 0028).** The README still
  advertised four hygiene stages and OpenAI-compatible dedup judging,
  `docs/recall-models.md` still recommended models for the removed LLM-judge
  dedup service, and `docs/operations.md` still walked operators through
  `hygiene dedup-candidates` / `dedup-judge` smoke steps that no longer exist.
  All three now reflect the three-stage hygiene loop and Layer-1-only dedup;
  stale code comments in `cli.py`, `hyde.py`, and `summarizer.py` were
  corrected along the way. No behavior change.

- **Daily logs no longer overwrite each other (ADR 0033).** The vault path for a `daily`
  record was `daily/<agent>/<created-date>.md`, where `created` falls back to the source
  file's mtime in UTC. Two consequences, both observed in production: an agent in a
  western timezone appending to `2026-02-01.md` in the evening stamped `2026-02-02` and
  displaced the next day's log, cascading through the run; and every dated file in a
  workspace — `memory/2026-04-15.md`, `memory/dreaming/rem/2026-04-15.md`,
  `memory/voice-reviews/2026-04-15.md` — competed for one slot, last writer winning. In
  the vault this was found on, 250 dated source files had collapsed into 159 slots and
  39 daily journals were unreachable through search. The date now comes from the source
  *filename* (`daily_date`) and dated sub-directories get their own namespace
  (`daily_scope`), so the main journal keeps `daily/<agent>/<date>.md` while
  `memory/dreaming/rem/` lands under `daily/<agent>/dreaming/rem/`. Both are validated at
  the pipeline boundary against path traversal. Existing vaults need a one-shot
  relocation — `scripts/migrate_daily_paths.py` (dry run by default) moves each daily
  memory to its correct path, preserving ids, links and embeddings; the next reconcile
  refills the freed slots.

- **`migrate_daily_paths.py` hardened against tombstoned path slots.** Running the
  ADR 0033 migration on a production vault surfaced three failure modes:
  `memories.path` is UNIQUE regardless of `deleted_at`, so tombstoned rows could block
  both renames and the slots freed by parking superseded duplicates; and a mid-loop
  failure left files moved with the index update uncommitted. The script now seeds its
  taken-path map from every row, moves parked duplicates' index paths with their files,
  commits per move, and converges when re-run after a partial run.

## [0.19.0] - 2026-07-11

### Added

- **Daemon self-heals the cold-spawn key fallback (ADR 0031).** On startup, when the
  embedder API key was resolved from the daemon's environment and
  `~/.config/memstem/secrets.yaml` is missing the provider entry or holds a different
  (stale) value, the daemon persists the env key into the secrets file
  (`auth.sync_env_secret_to_file`). Cold-spawned processes — the per-session
  `memstem mcp` server and the plain CLI — fall back to that file when they run without
  the env var; a stale file key meant embedder 401s and silent BM25-only search for
  weeks. Idempotent (no write when equal), guarded to keyed providers (never
  ollama/local), one masked info log line on write, non-fatal on write failure.

- **`memstem doctor embedder` — cold-path embedder auth self-test.** Resolves the API
  key exactly the way a cold-spawned process would (env var first, then
  `~/.config/memstem/secrets.yaml`) and performs one tiny embedding round-trip against
  the configured endpoint, reporting OK/FAIL with the HTTP status, key source
  (env/file, masked), dimensions, and latency. `--json` emits a structured report;
  exits 1 on failure. This is the check that catches a stale `secrets.yaml` key while
  the daemon (env-keyed) stays green. Bare `memstem doctor` is unchanged.

- **Search results now say when they're degraded (ADR 0032).** When an embedder
  failure (auth, connection, timeout, open breaker) forces the BM25 keyword-only
  fallback, the degradation is surfaced instead of hidden in a log line: every hit
  from MCP `memstem_search` and HTTP `POST /search` carries an additive
  `embedder_degraded: bool` field, `memstem search` prints a stderr notice, and the
  new `Search.search_with_status()` returns a `SearchOutcome` with
  `degraded`/`degraded_reason` for internal callers. `Search.search()` keeps its
  list-only shape, older clients ignore the extra field, and the existing
  `vec query failed; falling back to BM25` warning is preserved.

- **Embed-client resilience (ADR 0030): interactive searches no longer hang when the
  embedder has a transient blip.** A separate short `query_timeout` (default 5s) for
  search-query embedding — distinct from the generous document `timeout` (default 120s,
  now wired from `EmbeddingConfig` — previously the 120s was hardcoded) — so a search
  degrades to BM25 in seconds instead of hanging up to 120s. Plus a shared **circuit
  breaker** (`circuit_breaker_failures` / `circuit_breaker_cooldown_s`): after N
  consecutive transient failures the embedder fails fast for a cooldown (search → BM25
  instantly, workers back off) instead of hammering a struggling endpoint — the amplifier
  behind the 2026-07 embed-storm incident. All defaults preserve prior behavior for
  healthy endpoints. New `EmbeddingConfig` keys: `timeout`, `query_timeout`,
  `circuit_breaker_failures`, `circuit_breaker_cooldown_s`.

### Fixed

- **MMR no longer full-scans the vector table once per candidate — hybrid
  search dropped from ~9.3s to ~2.5s on an 8.5k-memory / 68k-chunk 4096-dim
  vault.** `Search._first_chunk_embedding` filtered on the `memory_id` /
  `chunk_index` metadata columns of the `memories_vec` vec0 virtual table;
  vec0 answers non-`MATCH` metadata predicates with a full table scan
  (~0.4s per lookup at this scale), and MMR calls the helper for every
  materialized candidate. It now does a point query on the vec0 PRIMARY KEY
  (`chunk_id = f"{memory_id}:0"`, the format `Index.upsert_vectors` writes).
  Same rows returned; ranking unchanged. This was the dominant term in the
  "daemon-search takes 7-15s and MCP clients declare the server dead"
  incident (2026-07-01).

### Removed

- **The LLM-judge dedup service (ADR 0012 Layers 2–3) is removed (ADR 0028).**
  The semantic near-duplicate candidate finder, the Gemma/LLM-as-judge stage,
  and the merge/audit pipeline were the heaviest intermittent GPU job in the
  system and bought audit inventory that nothing acted on automatically. Gone:
  the `hygiene/dedup_candidates.py` and `hygiene/dedup_judge.py` modules and the
  `prompts/dedup_judge.txt` template; the `dedup_judge` in-daemon hygiene stage;
  the `hygiene dedup-candidates` and `hygiene dedup-judge` CLI subcommands; and
  the service-only config fields (`dedup_interval_seconds`, `dedup_max_per_cycle`,
  `dedup_max_outer_memories`, `dedup_threshold`, and the `judge_*` block). **Kept:**
  Layer-1 write-time exact normalized-body-hash dedup (`core/dedup.py` +
  `core/pipeline.py`), the `hygiene cleanup-retro --dedup` retro body-hash pass,
  and the `dedup_audit` table definition (now unused but left in place to avoid a
  schema migration). Existing `config.yaml` files with the removed keys still load
  unchanged (unknown keys are ignored).

## [0.18.0] - 2026-06-19

### Fixed

- **Transient summarizer failures no longer poison the distill-retry cap
  (ADR 0027).** A connection-refused / timeout / 5xx from the summarizer backend
  was caught and returned as the empty string — indistinguishable from
  "unsummarizable content" — so the distill applier counted it toward the
  3-strike `distill_fail` cap and **permanently excluded** the session, with no
  self-recovery. A brief backend blip (a stopped summarizer sidecar, a CF-tunnel
  530) therefore silently stalled distillation for days (the June 2026 host-b /
  operator-b / operator-c stalls). Now `Summarizer.generate` raises
  `TransientSummarizerError` on a retryable failure (network / timeout / 5xx /
  429 / 408) — propagated by `generate_cached` — and `compute_distillation_plan`
  skips the session that cycle **without** recording a failure, so it retries
  next cycle like the embed worker. A `distill_fail_at:` companion timestamp
  also expires the cap after a 24h cool-down (`DEFAULT_DISTILL_FAIL_TTL`), so any
  stray cap — including pre-upgrade ones — self-heals. New plan stat:
  `skipped_transient`.

## [0.18.0] - 2026-06-19

### Fixed

- **Reconciliation no longer starves the `/search` handler (#142).** A
  reconcile pass ran `Pipeline.process` (synchronous markdown writes + index
  upserts) inline on the asyncio event loop, pinning the loop thread at 100%
  CPU and holding `Index._lock` in back-to-back upserts — so HTTP/MCP
  `/search` saw ~15–20s latency mid-reconcile. The per-record
  `await asyncio.sleep(0)` added in 0.12.2 was insufficient (it cedes one tick,
  then the loop immediately resumes the next upsert). Reconcile now runs each
  `process` in a worker thread (`asyncio.to_thread`), freeing the loop;
  `Index._lock` keeps the shared SQLite connection safe across the reconcile,
  embed, and search workers. The MCP `memstem_search` tool is likewise moved
  off the event loop (the HTTP `/search` handler already did this), so a slow
  embedder or a running reconcile can't block it.

- **README hero image and intro no longer overclaim adapter support.** Both
  listed Cursor/Aider (and Hermes in the text) as connectable clients; only
  Claude Code, OpenClaw, and Codex adapters ship today. The hero is rebuilt
  from an editable HTML source (`docs/images/src/hero.html` — the original
  was AI-generated with no source) showing the three live adapters plus a
  dashed roadmap card, and the vault tree now includes `distillations/` with
  correct (sibling) nesting. README also now mentions the optional HTTP
  bearer-token auth from 0.17.0.

### Added

- **Source-deletion tombstone (ADR 0026).** Deleting an authored source file
  (a `memory`, `skill`, or `daily` log) in a connected agent's workspace now
  removes the corresponding memory from search. A reconcile-time
  source-liveness sweep marks such records with a new `deleted_at` frontmatter
  field (filtered out of search by default like `valid_to`/`deprecated_by`, and
  recoverable via `include_deleted=True`); the marker is cleared automatically
  if the source is restored. Session logs (`type=session`) and generated
  records (distillations, project records) are never affected — the guard is
  the record's `type`, not its ref shape. Includes a per-source safety valve
  (a vanished workspace mount is skipped, not mass-tombstoned), a containing-
  directory guard, and orphan `record_map` cleanup. Schema v14.
- **Memstem is on PyPI**: `pip install memstem` / `pipx install memstem`
  ([pypi.org/project/memstem](https://pypi.org/project/memstem/), first
  published release: 0.17.0). The release workflow now builds sdist + wheel
  and publishes via PyPI Trusted Publishing (OIDC) on every version tag, with
  a tag/pyproject version-mismatch guard. README and install guide flipped to
  the PyPI-first install path; PyPI version badge added.

## [0.17.0] - 2026-06-12

Security hardening: request-edge clamps, vault-internals path guard,
optional HTTP bearer auth, Gemini key header. Plus docs/CI housekeeping.

### Security

- **Caller-supplied `limit`/`rerank_top_n` are clamped at the request edge.**
  An agent passing a pathological `limit` (MCP or HTTP search) no longer
  triggers an unbounded scan/MMR pass, and a huge HTTP `rerank_top_n` no
  longer fans that many documents out to the shared reranker LLM. Limits
  clamp to `[1, 100]`, `rerank_top_n` to `[1, 50]`; operator-configured
  defaults are not clamped.
- **`memstem_upsert` rejects underscore-prefixed path components.** An
  explicit `path` like `_meta/...` could previously write inside the vault's
  internals directory (`index.db` and `config.yaml` live there). Such paths
  now fail with a clear error telling the agent to retry without `path`;
  metadata normalization (coerce-never-reject) is unaffected.
- **Optional bearer-token auth for the HTTP server.** Setting the env var
  named by `http_server.auth_token_env` (default `MEMSTEM_HTTP_TOKEN`)
  requires `Authorization: Bearer <token>` on every endpoint except
  `/health` (kept open for monitoring; it exposes counts/version, never
  vault content). Default remains no-auth on loopback; the non-loopback
  no-auth startup warning now points at the env var.
- **Gemini embedder sends its API key in the `x-goog-api-key` header**
  instead of a `?key=` URL query parameter, which leaked into access/proxy
  logs and URL-bearing error messages.

### Fixed

- **README install instructions actually work now.** The quickstart pointed at
  `https://memstem.com/install.sh` (domain not yet live) and the manual path at
  `pipx install memstem` (not yet published to PyPI) — both replaced with the
  raw.githubusercontent.com installer URL and a from-source
  `pipx install git+…` install. `scripts/install.sh` header and macOS re-run
  hints updated to match.
- README Status section was stuck at v0.11.0; refreshed for the 0.13–0.16
  releases, stale `memstem doctor` sample output updated, and per-feature
  "(new in 0.X)" tags dropped in favor of the changelog
- ROADMAP: Phase 0 no longer labeled "(current)"; Codex adapter marked shipped
  (0.11.0)

### Changed

- Moved the installer flag table, API-key notes, macOS instructions, and
  `connect-clients` wiring details from README to the new
  [docs/install.md](./docs/install.md); README quickstart slimmed accordingly
- README now asks for a star once, without the star-history chart
- Maintainer-specific references (host names, personal example paths,
  personal workspace names) genericized across ADRs, docs, README examples,
  ARCHITECTURE, and ROADMAP — the docs now read for any operator
- CLAUDE.md rewritten as contributor guidance (was stale Phase-1 session
  notes referencing internal systems)

### Removed

- `PLAN.md` and `RECALL-PLAN.md` (internal session-planning documents) are no
  longer tracked in the public repo; superseded by ROADMAP.md + the ADRs

### Added

- ADR 0010 tombstone documenting the withdrawn Obsidian-plugin scaffold, so
  the decision-record numbering has no unexplained gap

## [0.16.1] - 2026-06-12

Dedup-judge correctness: bodies in the prompt, recency-oriented pairs,
newest-first capped sweeps.

### Fixed

- **Dedup judge now sees record bodies, not titles.** Both live judges
  (`OllamaDedupJudge`, `OpenAIDedupJudge`) formatted the verdict prompt with
  the pair's *titles* (falling back to bare UUIDs) in the NEW/EXISTING body
  slots, so DUPLICATE/CONTRADICTS verdicts were judged on labels instead of
  content. The candidate generator now captures full bodies during the vault
  read it already performed, and the judges interpolate them (capped at 4k
  chars per side, with a truncation marker; title → id fallback for empty
  bodies).
- **Dedup candidate pairs are oriented by recency, not UUID order.** Pairs
  were canonicalized `a_id < b_id` lexicographically, so the judge prompt's
  NEW slot — whose CONTRADICTS rule reads "the newer fact invalidates the
  older one" — held an arbitrary side. Side `a` is now the more recently
  updated record (tie → lexicographic; pair identity still collapses a→b/b→a),
  and `dedup_audit.new_id`/`existing_id` are now semantically truthful.
- **Capped dedup sweeps scan newest-first.** The candidate generator's outer
  loop ordered by `memory_id`, so a `dedup_max_outer_memories`-capped hygiene
  cycle re-examined the same lexicographic-first slice every time and never
  reached newer memories. The sweep now orders by `updated DESC`, covering the
  records where new duplicates actually appear.

## [0.16.0] - 2026-06-12

Third reliability batch — embed-queue claim/lease, embedder-change guards,
config validation, and vault-delete pruning.

### Fixed

- **Concurrent embed workers no longer double-embed.** Workers (and a parallel
  `memstem embed` run) used to pull the same pending rows and embed them
  simultaneously — idempotent on the vec table, but each duplicate burned an
  embedder round trip. Rows are now claimed atomically (`claimed_at`/
  `claimed_by`, schema v12) with a 5-minute lease; a crashed worker's claim
  expires and the row is reclaimed instead of stranded. Transient failures
  release the claim immediately.
- **A record re-enqueued mid-embed survives the stale dequeue.** If content
  changed (re-enqueue) while a worker was still embedding the old body, the
  worker's unconditional queue DELETE erased the fresher request and the new
  content stayed unembedded until a reconcile noticed. Dequeues are now guarded
  on the claim token (the row's `enqueued_at` at claim time).
- **Embedder dimension changes fail loud at startup.** The vec table was
  created `IF NOT EXISTS`, so changing `embedding.dimensions` left a
  mismatched table and surfaced only as per-record insert failures (or
  silently degraded vector search). `connect()` now compares the configured
  dimensions against the table's actual DDL and refuses to start, naming both
  values; `memstem reindex` opts into a rebuild (drop vectors, clear
  `embed_state`, re-embed everything).
- **Same-dimensions embedder switches re-embed stale records.** The index now
  persists the `<provider>:<model>:<dimensions>` signature (`index_meta`,
  schema v13). On a signature change it warns and re-enqueues every record
  still carrying the old per-memory signature — records that never re-emit
  (MCP upserts, settled vaults) previously kept old-model vectors forever,
  silently mixing vector spaces.
- **Nonsense numeric config is rejected at load time.** `workers: 0` crashed
  the daemon at startup; `batch_size: 0` silently stalled embedding forever;
  negative intervals busy-looped the hygiene scheduler. All numeric knobs now
  carry validation constraints — bad values fail config parsing with the field
  named. Documented `0`-means-disabled knobs keep accepting `0`.
- **Deleted vault files no longer leave ghost search results.** The index kept
  serving memories whose canonical markdown had been deleted. A prune sweep
  now runs after the startup and periodic reconciles (with a safety valve: if
  most records are "missing", it assumes a bad vault mount and refuses rather
  than wiping a healthy index), `memstem reindex` prunes unconditionally, and
  the embed worker prunes a record whose file is gone at embed time.

## [0.15.0] - 2026-06-11

Second reliability batch — the three fixes deferred from the 0.14.0 review.

### Fixed

- **Hygiene stage locks are atomic across processes.** `acquire_stage_lock` was
  check-then-set, so a daemon hygiene cycle and a CLI `memstem hygiene` run in
  separate processes could both win the same stage. The claim is now a single
  atomic SQL statement (insert-if-absent, or compare-and-swap for stale-lock
  reclaim) — exactly one acquirer wins regardless of interleaving.
- **Rerank backend failures are no longer cached as `0.0` scores.** A rerank
  outage used to write `0.0` into `rerank_cache` for every (query, doc) pair it
  touched, permanently burying those pairs until the document body changed.
  Failed calls still score `0.0` for that query but skip the cache write, so
  the pair is re-scored once the backend recovers.

### Added

- **`/health` reports watcher-thread liveness.** A new `watchers` block shows
  each adapter's watchdog observer state (`true` healthy / `false` dead /
  `null` not running); a dead observer degrades `status` with
  `watcher_dead:<name>`. Previously a watcher thread could die silently and
  the daemon dropped file events while reporting green.
- **Periodic catch-up reconcile.** The daemon re-runs every adapter's
  reconcile sweep on a low cadence (`adapters.reconcile_interval_seconds`,
  default 6h, `0` disables), so records missed by a dead watcher or inotify
  overflow are ingested without a daemon restart.

## [0.14.0] - 2026-06-11

Reliability batch from a full-codebase review — durability, concurrency, and
failure-visibility fixes across the storage, serving, and hygiene paths.

### Fixed

- **`Vault.write` is atomic.** Writes go to a sibling temp file, fsync, then
  `os.replace` (and the directory is fsynced), so a crash or OOM-kill mid-write
  can no longer leave a truncated canonical markdown file. The vault is the
  source of truth; the index is rebuildable, the markdown isn't.
- **Closed the remaining `SQLITE_MISUSE` races.** The `InterfaceError: bad
  parameter or other API misuse` class (PRs #103/#105) still had live sites that
  read the shared connection from a daemon thread without the Index lock — the
  pipeline and reconcile dedup-hash reads, the `hygiene_state` helpers, the
  dedup-audit write, and the importance cursor. All now serialize through a
  locked `Index.find_memory_id_for_body_hash` or a threaded `Index.lock`. Under
  an embedder outage these could crash the daemon.
- **`/search` and `/memory` no longer block the event loop.** Both routes ran
  blocking embedder/reranker HTTP (up to the embedder's ~120s timeout) and
  synchronous SQLite on the async loop; a hung backend froze the whole daemon
  (ingestion, hygiene, `/health`). They now run in a worker thread.
- **Reranking no longer holds the index lock across LLM calls.** The lock is
  scoped to the rerank/HyDE cache DB ops only, not the per-candidate model
  round-trips, honoring the lock's documented contract and freeing embed workers
  and concurrent searches during a rerank.
- **`/health` is truthful.** `status` is computed (`degraded` when
  `embed_queue.failed > 0` or a state read errors) instead of a hardcoded
  `"ok"`, and the response now includes the `embed_queue` `{pending, failed,
  total}` stats. Previously the daemon reported green while every embed silently
  failed.
- **MCP `memstem_upsert` enqueues an embedding.** Memories saved via the MCP
  tool were keyword-findable but never got a vector (no semantic search) until a
  manual reindex, and bypassed Layer-1 dedup. The upsert now records the body
  hash and enqueues the embed (the daemon shares the index DB and drains it).
- **Re-ingest preserves hygiene-written frontmatter.** Rebuilding frontmatter
  from the adapter record alone reset importance bumps and dropped
  `deprecated_by`/`valid_to` on every source-file change — so importance never
  accumulated on frequently-updated files and a re-ingest could resurrect a
  deprecated record. The existing memory is now read once and importance,
  `deprecated_by`, `valid_to`, and `valid_from` are carried over.
- **Distillation remembers failures and keeps the session ending.** A session
  whose summary kept coming back empty was retried every cycle forever and then
  aged silently out of the recency window; failures are now tracked in
  `hygiene_state`, a session is excluded after `DEFAULT_MAX_DISTILL_ATTEMPTS`
  (logged, not silent), and the record clears on success. The transcript cap now
  keeps the head **and** the tail (reserving a quarter for the tail) so the
  prompt's mandatory "where the work ended" Status section is visible on long
  sessions.

## [0.13.1] - 2026-06-10

### Fixed

- **Ingestion never rejects agent-authored memories — it normalizes them.** A new
  `frontmatter.coerce()` fills missing/odd metadata instead of raising: missing
  `type`/`created`/`updated`/`id`/`source` are defaulted, and an unrecognized
  `type` (e.g. an agent inventing `site_scan`) is kept as a tag and stored as a
  `memory`. All three ingestion boundaries now use it — the `memstem_upsert` MCP
  tool, `Vault.read` (so `walk`/reindex normalize sloppy files instead of
  skipping them), and the adapter pipeline. This restores MemStem's agent-agnostic
  contract (ADR 0005): an agent writes memories however it natively does and
  MemStem adapts to ingest them — the agent is never required to produce
  schema-perfect frontmatter. Previously `memstem_upsert` and `Vault.read`
  strict-validated and **dropped** the content (the upsert tool returned a
  Pydantic error to the agent; `walk` silently skipped the file), so saves with
  partial metadata were lost. `validate()` stays strict for MemStem's own records.
- **CLI warns instead of silently falling back to the default (ollama) config.**
  When `_load_config` can't find a usable `config.yaml` at the resolved vault
  path (missing, empty, or malformed), it now logs a clear warning naming the
  path and the built-in default embedder, and points at `--vault` /
  `MEMSTEM_VAULT`. Previously the fallback was silent, so a wrong `--vault` — or
  a container whose vault is mounted off the default path — surfaced only as a
  confusing "connection refused" / empty-result at query time.

## [0.13.0] - 2026-06-08

### Added

- **Reranker + MMR wired into config, daemon, MCP, and CLI.** The
  cross-encoder reranker (ADR 0017) and MMR diversification (ADR 0016) —
  previously reachable only from Python via `Search.search(...)` — are now
  first-class config knobs and run automatically on the daemon/MCP/CLI search
  paths. New `SearchConfig` fields: `mmr_lambda`, `rerank_top_n`, and a
  `reranker` block (`enabled`, `provider`, `model`, `base_url`, `api_key_env`)
  via the new `RerankerConfig`. A `build_reranker()` factory constructs an
  `OpenAIReranker` (covers OpenAI *and* self-hosted OpenAI-compatible servers
  like a vLLM Gemma box) or `OllamaReranker` from config; `effective_rerank_top_n()`
  resolves the pool size (falls back to `DEFAULT_RERANK_TOP_N` when the reranker
  is enabled without an explicit `rerank_top_n`, and forces `None` when disabled).
  `memstem search` gains `--rerank/--no-rerank`, `--mmr FLOAT`, and `--rerank-top-n`
  per-query overrides (forwarded to the daemon's `/search` too). All default to
  **off**, so existing vaults are unchanged until they opt in. This is the
  productionization of the validated self-hosted recall stack
  (Qwen3-Embedding-8B + query instruction + MMR + Gemma reranker).
- **Multimodal embeddings (opt-in): images in the same vector space as text.**
  The `Embedder` interface gains `embed_image()` / `embed_images()` and a
  `supports_images` flag; `OpenAIEmbedder` implements image embedding via the
  OpenAI vision (`messages` → `image_url`) shape, so a vLLM-served Qwen3-VL model
  can embed screenshots and PDF pages into the same space as text. Enable per
  vault with `embedding.supports_images: true`; text-only backends and the
  default are unchanged. Foundational piece of
  [ADR 0025](docs/decisions/0025-multimodal-embeddings.md) (image/PDF ingestion,
  storage model, and cross-modal ranking land in follow-ups).
- **Media helpers for multimodal ingestion** (`core/media.py`): detect local image
  references in a record body (markdown + `<img>`), resolve to data URLs, and render
  PDF pages to images. PDF rendering uses the optional `multimodal` extra
  (`pip install 'memstem[multimodal]'` → `pypdfium2` + `pillow`), lazily imported.
- **Embed worker embeds referenced images as media-chunks.** When the configured
  embedder is multimodal (`supports_images`), the worker now embeds a record's
  local, in-vault images alongside its text chunks (text first, then images) into
  the same vector space, so a text query can retrieve the parent record via its
  screenshots. No schema change and no retrieval change — image chunks surface
  through the existing memory-level vector-hit dedup. Text-only embedders are
  unaffected. (ADR 0025, decision A: media-chunk of the parent record.)
- **Query-only instruction prefix for instruction-tuned retrievers.** New
  `embedding.query_instruction` config + `Embedder.embed_query()`: search now
  embeds queries as `Instruct: {query_instruction}\nQuery: {q}` while documents
  stay raw — the asymmetry Qwen3-Embedding / Qwen3-VL were trained on. `None`
  (default) keeps current behavior for mxbai/ollama/etc. (ADR 0025.)

### Documentation

- README now documents the **reranker + MMR** recall pass (enable steps + CLI
  flags) and recommends **Qwen3-Embedding-8B** (4096-dim) as the self-hosted
  embedder when not using a cloud API, alongside the existing Ollama default —
  new "Search & reranking" section plus a self-hosted `embedding:` example. The
  embedding-model ladder is captured in `docs/recall-models.md`.

## [0.12.7] — 2026-06-05

### Fixed

- **OpenAI-compatible embedder caps inputs-per-request by endpoint.**
  `OpenAIEmbedder` split inputs into batches of 100 (OpenAI Inc.'s
  comfortable limit), but self-hosted OpenAI-compatible servers cap much
  lower — the self-hosted T4 (vLLM) rejects >32 with a `413`, so a large
  record chunked into 100+ pieces failed to embed entirely (~4% of the
  largest records, e.g. long accumulating logs). The per-request cap is
  now chosen by endpoint: **100 for OpenAI Inc. / Azure OpenAI, 32 for
  any other (self-hosted) host**, overridable via the new
  `embedding.max_request_inputs`. Real-OpenAI users are unaffected;
  self-hosted (T4) users now embed large records correctly.

## [0.12.6] — 2026-06-05

### Fixed

- **`needs_reembed` no longer scans `memories_vec`.** It now decides
  purely from the `memory_id`-indexed `embed_state` row (~5µs) instead of
  a `SELECT ... FROM memories_vec` scan (~30ms/call — the sqlite-vec
  virtual table has no index on its id column). `Pipeline.process` calls
  this on every ingested record, so the scan dominated both live
  ingestion and the startup reconcile. A non-NULL `embed_state.body_hash`
  is written only after the worker upserts the vector, so it is a
  faithful "has a vector" proxy — verified 4,463/4,463 records on the
  live vault (vector-present ⇔ embed_state-present, zero disagreements).
- **Reconcile skip keys on `body_hash_index` (normalized), not
  `embed_state`** — corrects the 0.12.5 signal. `body_hash_index` is
  written by `Pipeline.process` itself, so the skip converges after one
  reconcile regardless of embedder health; `embed_state.body_hash` is
  only written after the embed worker succeeds, so while the embedder is
  degraded the 0.12.5 skip never converged and every restart re-churned.
  The normalized hash also makes the match whitespace-insensitive.
- **Reconcile yields the event loop after every processed record** (not
  every 100), so the background catch-up no longer starves the HTTP/MCP
  server. Measured on a staging copy of the live vault: daemon
  `/health` responsive in **~5s** after restart and responsive
  throughout catch-up (was 7–9 min hard-unavailable before this series).

### Known limitation

- Records ingested before the Layer-1 dedup table existed, or that the
  noise filter now drops on re-ingest, have no `body_hash_index` entry
  and `Pipeline.process` won't (re)write one, so they are re-evaluated
  every reconcile (cheap now — no vec scan — but not skipped). Fully
  eliminating this needs an mtime-based incremental reconcile that skips
  source files untouched since the last run before parsing them; tracked
  as follow-up to ADR 0024.

## [0.12.5] — 2026-06-05

### Fixed

- **Reconcile skip now keys on `embed_state`, covering every record.**
  The 0.12.3/0.12.4 skip keyed on the Layer-1 dedup table
  (`body_hash_index`), which is incomplete — only ~81% of records on the
  maintainer's vault had an entry, so the other ~19% never matched and
  were reprocessed (each paying the ~30ms `memories_vec` scan via
  `Pipeline.process`), keeping the catch-up at a minute-plus. The skip
  now uses `Index.stored_body_hash`, reading `embed_state.body_hash` — a
  `memory_id`-indexed regular table populated for every record (~5µs/
  lookup, benchmarked). Combined with the `(source, ref)` record-map
  lookup, an unchanged record is recognized in ~10µs with no vector
  scan, so a normal restart's catch-up completes in well under a second
  of CPU. Completes the 0.12.1–0.12.4 startup-availability work.

## [0.12.4] — 2026-06-05

### Fixed

- **Startup reconcile skip no longer does a per-record vec scan.** The
  0.12.3 unchanged-skip still called `Index.needs_reembed` for every
  skipped record, which runs `SELECT ... FROM memories_vec` — ~30ms per
  call on a large vault (the sqlite-vec virtual table has no index on
  its id column), so the catch-up was still ~140s and the daemon stayed
  unresponsive for over two minutes after restart. The skip now relies
  only on the two sub-millisecond indexed lookups (record-map + body-hash
  map). Embed state is left to the embed worker, which drains the
  persistent queue independently (records needing vectors were already
  enqueued at original ingest; provider switches go through `memstem
  reindex`). Restart catch-up now completes in seconds and `/health`
  responds immediately.

## [0.12.3] — 2026-06-05

### Fixed

- **Startup reconcile is now incremental — skips unchanged records**
  (ADR 0024). The catch-up walk re-processed *every* source record on
  *every* restart, re-writing the markdown and re-upserting the index
  rows even when nothing changed — thousands of synchronous disk writes
  that kept the daemon I/O-bound (and the HTTP/MCP server starved) for
  minutes. The reconcile path now skips records whose `(source, ref)` is
  already stored with an identical normalized body, only re-processing
  new / changed / never-stored records (and enqueuing a re-embed when
  vectors are missing — a cheap metadata check, no rewrite). A normal
  restart finishes the catch-up in seconds. The live watcher path is
  unchanged; `memstem reindex` still always rewrites. Completes the
  0.12.1 / 0.12.2 startup-availability work.

## [0.12.2] — 2026-06-05

### Fixed

- **Startup reconcile now actually yields the event loop** — completes
  the 0.12.1 fix. Moving the reconcile to a background task wasn't
  enough: `Pipeline.process` is synchronous and the adapters stream
  records without awaiting, so the `async for` walk monopolized the
  single-threaded event loop and the HTTP/MCP server still never got a
  turn to bind until the whole catch-up finished (minutes, on a large
  vault). The reconcile loop now `await asyncio.sleep(0)` every 25
  records, and `_reconcile_all` yields once before it starts, so the
  server binds within milliseconds and stays responsive while the
  catch-up runs concurrently.

## [0.12.1] — 2026-06-05

### Fixed

- **Daemon no longer blocks the HTTP/MCP server on the startup
  reconcile.** `memstem daemon` ran the full per-adapter reconcile
  (re-scanning every source file to catch changes made while it was
  down) to completion *before* binding the HTTP server, so on a large
  vault the health / search / MCP endpoints were unreachable for
  minutes after every restart. The reconcile now runs as a background
  task alongside the watchers, embed workers, and HTTP server — the
  daemon binds and serves immediately and catches up concurrently.
  `Pipeline.process` is idempotent (exact-body dedup + `needs_reembed`),
  so overlap with the live watchers is harmless, and a reconcile
  failure is logged without taking the daemon down.

## [0.12.0] — 2026-06-05

### Added

- **`memstem connect-clients` now wires Codex CLI** alongside Claude
  Code and OpenClaw. New `register_codex_mcp_server` in
  `src/memstem/integration.py` is an idempotent text appender for
  `~/.codex/config.toml` — it replaces the contiguous
  `[mcp_servers.memstem]` (and optional `.env`) run, preserves other
  servers and unrelated keys, and no-ops on round-trips (no new TOML
  dependency). A `--codex` / `--no-codex` flag (default on) wires both
  `~/.codex/config.toml` (MCP entry with embedder env vars baked in,
  like the Claude Code path) and `~/.codex/AGENTS.md` (the same
  versioned `<!-- memstem:directive v1 -->` block via `apply_directive`);
  it skips silently when `~/.codex/` doesn't exist. 16 new tests cover
  create / preserve-others / no-op / update / env add-replace-remove /
  dry-run / backup / N-run drift.

### Fixed

- **OpenClaw WS / control-UI sessions no longer ingest near-empty.**
  The WS / control-UI path doesn't populate `prompt.submitted` with
  real user text (only empty heartbeat pulses), so the parser produced
  near-empty session records for any agent driven through the custom
  UI. The adapter now reconstructs the conversation from the richest
  `model.completed.messagesSnapshot` (user + assistant text blocks
  only; thinking / tool / encrypted blocks excluded), superseding the
  `prompt.submitted` reconstruction when richer.

### Documentation

- **Customer-facing secret-handling scope + responsibility note** —
  clarifies which secrets Memstem stores, where, and the operator's
  responsibilities for keys passed to embedders / hygiene LLM backends.

## [0.11.0] — 2026-05-22

### Added

- **In-daemon hygiene loop** (ADR 0023). `memstem daemon` now runs the
  four hygiene stages (`distill-sessions`, `dedup-judge`, `importance`,
  `project-records`) as a background `asyncio` task alongside the
  adapter watchers, embedder workers, and HTTP/MCP server. Each stage
  ticks on its own configurable interval and writes its
  `last_run` / `running_since` cursor to `hygiene_state`. The CLI
  hygiene commands now acquire the same per-stage lock before writing,
  so manual runs and the loop never compete. A new `hygiene` block on
  `GET /health` exposes per-stage `last_run` timestamps and any
  currently-running stages — useful for fleet monitoring.
- **New `HygieneConfig` fields** (all with safe defaults):
  `loop_enabled` (default `true`; set `false` on multi-tenant
  containers where the customer hasn't authorized LLM spend),
  `loop_poll_interval_seconds`, `distill_interval_seconds`,
  `dedup_interval_seconds`, `importance_interval_seconds`,
  `project_records_interval_seconds`, `distill_max_per_cycle`,
  `dedup_max_per_cycle`, `summarizer_provider` / `summarizer_model`,
  `judge_provider`, `stage_lock_max_age_seconds`. Existing vaults
  pick up the defaults automatically; no migration required.
- **New module `src/memstem/hygiene/state.py`** — lock + last-run
  helpers (`acquire_stage_lock`, `release_stage_lock`,
  `get_last_run`, `set_last_run`, `due_for_run`, `snapshot`) used by
  both the in-daemon loop and the CLI commands.
- **New module `src/memstem/hygiene/loop.py`** — the loop runner
  itself, with per-stage failure isolation so a sqlite error or LLM
  timeout in one stage cannot affect ingestion, embedding, or the
  other hygiene stages.
- **`OpenAIDedupJudge`** for the hygiene loop's dedup-judge stage —
  companion to the existing `OllamaDedupJudge` for setups that drive
  judging through an OpenAI-compatible chat-completions endpoint.
  Includes self-hosted endpoints (vLLM, TGI, LM Studio, LiteLLM) via
  the same `--base-url` override pattern the summarizer uses. Auth via
  `memstem.auth.get_secret` — env var first, secrets file second; the
  `api_key_env` field lets callers point at a dummy env var for
  self-hosted servers that ignore the value. Mocked-client tests
  cover happy path, fenced JSON, garbage / empty responses, malformed
  payloads, and the call-failure fallback.
- **`HygieneConfig` judge extensions**: `judge_provider` now accepts
  `"openai"` in addition to `"noop"` and `"ollama"`. New optional
  fields `judge_model`, `judge_base_url`, and `judge_api_key_env`
  parallel the existing `summarizer_*` set. Defaults preserve the
  pre-existing NoOp behavior — existing configs are unaffected.
- **`memstem hygiene dedup-judge --provider {noop,openai,ollama}`**
  CLI surface, with `--model`, `--base-url`, `--api-key-env`
  applying uniformly across providers. The legacy
  `--enable-llm` / `--ollama-url` / `--ollama-model` flags remain
  supported as deprecated aliases that map to `--provider ollama`.
- **Summarizer `base_url` + `api_key_env` plumbed through to the
  hygiene loop.** `HygieneConfig` gains `summarizer_base_url`
  (provider default when `None`) and `summarizer_api_key_env`
  (default `OPENAI_API_KEY`); `HygieneLoop` now passes both through
  when building the `OpenAISummarizer` / `OllamaSummarizer`. Lets the
  in-daemon loop point distillation + project-records at a self-hosted
  OpenAI-compatible endpoint (e.g. vLLM serving Gemma) without code
  changes, and keeps self-hosted dummy keys out of the canonical
  `OPENAI_API_KEY`.
- **Codex adapter** (`src/memstem/adapters/codex.py`). Watches
  `~/.codex/sessions/`, `~/.codex/skills/`, and `~/.codex/memories/`
  under a configurable `codex_home` and emits `type: session`,
  `type: skill`, and `type: memory` records. Sessions are parsed
  from Codex's JSONL rollouts; the `developer`-role permissions
  block and `<environment_context>` user-stub messages are dropped
  at parse time so the index doesn't fill with boilerplate. Function
  calls and outputs are summarized (`[function_call: <name>]`,
  `[function_call_output]`) rather than ingested verbatim. Project
  tag is derived from the session's `cwd` so Codex sessions group
  with Claude Code sessions for the same project. The vendor-shipped
  `~/.codex/skills/.system/` directory is hard-excluded. New
  `CodexAdapterConfig` block under `adapters.codex` in
  `_meta/config.yaml`; the adapter is enabled by default but no-ops
  silently on hosts without Codex installed. See ADR 0022 for the
  full design rationale.
- **Codex client templates** under `clients/codex/`
  (`AGENTS.md.example`, `config.toml.fragment`, `README.md`) for
  wiring Codex itself to retrieve from Memstem via the existing
  `memstem mcp` stdio server.

### Changed

- **Audit log + distillation provenance now distinguish OpenAI-Inc
  from OpenAI-compatible endpoints.** `OpenAIDedupJudge` and
  `OpenAISummarizer` compute their `name_prefix` from `base_url` at
  init time instead of hardcoding `"openai"`: `api.openai.com` and
  `*.openai.azure.com` stay `openai:<model>`; everything else (vLLM,
  Together, Groq, …) becomes `openai-compat:<model>`. So a self-hosted
  Gemma verdict reads as `openai-compat:gemma-4-e4b-it` rather than
  masquerading as a real OpenAI call. Non-breaking — cache lookups key
  off the literal name string, unchanged for the OpenAI-Inc case.

### Fixed

- **Daemon crash under unstable embedder providers**
  (`sqlite3.InterfaceError: bad parameter or other API misuse`). The
  embed worker took `Index._lock` for its reads, but several other
  call sites (`Pipeline._lookup_id_or_none`, `Pipeline._existing_path`,
  `Search._materialize`, the HTTP server's path lookup) ran
  `index.db.execute(...)` directly without taking the lock. With both
  the worker thread (`asyncio.to_thread`) and the asyncio thread
  hitting the shared `sqlite3.Connection`, native SQLite returned
  `SQLITE_MISUSE`. The race was effectively invisible under healthy
  network conditions (the worker spent >95% of its cycle inside
  embedder I/O), but every cluster of OpenAI 503s/timeouts shifted
  the worker into a tight SQL-bound spin and the collision rate
  spiked. Pipeline lookups now go through new public
  `Index.lookup_record_mapping` / existing `Index.get_path`, both
  lock-holding; HTTP server and `Search._materialize` use the same
  path. Defense in depth: `Index.get_path` coerces its argument to
  `str`.
- **`Index.query_vec` crash with multi-chunk memories under type
  filter** (`sqlite3.ProgrammingError: Incorrect number of bindings
  supplied`). The placeholder list was built from a deduplicating set
  comprehension over `memory_id`s, but the parameter list was the
  raw (non-deduped) list — when over-fetch returned duplicate
  memory_ids the two diverged. Visible in logs as
  `vec query failed; falling back to BM25: ... uses N ... M
  supplied`. Both lists now derive from one deduped sequence.
- **Embed worker no longer crashes on malformed vault frontmatter**.
  `EmbedWorker._read_for_embed` only caught `MemoryNotFoundError`;
  a file with empty or broken frontmatter raised
  `InvalidFrontmatterError` up to `run()` and was logged as an
  "embed worker crashed" stack on every tick until the file was
  fixed. The worker now treats this as a permanent failure for that
  record — marks it `failed=1` with a clear `last_error` so it
  surfaces in `memstem doctor` instead of hot-looping the same bad
  file.

## [0.10.0] — 2026-05-07

The "embed worker resilience" release. Two production bugs spotted on
Atlas's deployment after 0.9.1, plus the previously unreleased hygiene
verify + type-bias work. Both bug fixes are blocking for any user
running the daemon against OpenAI under real network conditions —
without them, every cluster of OpenAI hiccups burns through retry
budget and surfaces as worker crashes in stderr.

### Added

- **Operator verification report** (`memstem hygiene verify`). Single
  read-only command that summarizes post-cleanup, post-backfill state:
  total memories, type breakdown (with deprecated / valid_to subcounts
  per type), distillation coverage, undistilled-eligible session
  count, active dedup collision groups still detectable by
  cleanup-retro, noise drops / transients, open skill review tickets,
  and parser-validation skips encountered during the walk.
  `--json-out <path>` emits a machine-readable payload for CI /
  monitoring scrapers. Replaces ad-hoc SQLite inspection with one
  command. Wired through `memstem.hygiene.verify` so library callers
  can build their own dashboards.
- **Explicit per-type ranking policy** (`SearchConfig.type_bias`).
  The fused RRF score is now multiplied by a per-type weight:
  distillation 1.10, memory/skill/project/decision 1.05, daily/person
  1.0, session 0.85. The intent is to make default search clearly
  prefer curated/derived records over raw conversational sessions.
  Bounds are tight ([0.85, 1.10]) so the bias breaks ties without
  overriding relevance — a clearly-better-relevance session still
  wins. Operators tune via `search.type_bias` in `_meta/config.yaml`;
  an empty mapping recovers pre-0.10 behaviour. Per-call overrides
  available on the HTTP `/search` body, the daemon client, and the
  Python `Search.search` keyword argument.
- **`TransientEmbeddingError`** subclass of `EmbeddingError` to
  represent embedder failures that should be retried without burning
  through `retry_count`. Network-level httpx errors (`ReadError`,
  `ConnectError`, `RemoteProtocolError`, all `*Timeout` variants) and
  HTTP 5xx now classify as transient; 4xx and unrecognised httpx
  failures stay permanent. Existing `except EmbeddingError` handlers
  continue to catch transients as a fallback; specific handlers
  should catch `TransientEmbeddingError` first. Wired through all
  four shipped embedders (Ollama, OpenAI, Gemini, Voyage) via a
  shared `_classify_http_error` helper.

### Fixed

- **`record_embed_state` FK race handler now catches the violation
  regardless of exception class.** PR #78 (shipped in 0.9.1) was the
  intended fix for the embed-mid-delete race, but the catch was
  narrowed to `sqlite3.IntegrityError`. SQLite + Python 3.12 + sqlite
  3.45 surface the same FK violation as the parent
  `sqlite3.DatabaseError` in some transaction-state combinations
  (observed on Atlas's deployment), and the worker would crash through
  the original handler. The catch now matches by extended error code
  (`SQLITE_CONSTRAINT_FOREIGNKEY = 787`) with a message-string
  fallback for older bindings, via a new `_is_foreign_key_violation`
  helper. Other `DatabaseError` causes (corruption, schema mismatch)
  still propagate. Regression test exercises the actual
  `DatabaseError` shape via a connection proxy.
- **Embed worker no longer burns retry budget on transient embedder
  failures.** Pre-0.10, a 30-second OpenAI hiccup translated to one
  permanent failure per record in flight: each
  `peer closed connection without sending complete message body` or
  `read operation timed out` raised `EmbeddingError`, which bumped
  `retry_count` and eventually flipped `failed=1` even though the
  underlying problem was transient. The worker now branches on
  `TransientEmbeddingError`: it logs a warning, leaves the queue row
  alone (no `mark_embed_error`, no `last_error` write, no retry
  bump), and bumps a per-worker consecutive-transient streak.
  Successful ticks reset the streak; consecutive transient ticks
  drive exponential backoff (`idle_sleep` × `backoff_base ^
  (streak−1)`, capped at 60 s), so a multi-minute provider outage no
  longer means N-workers-times-M-records of wasted round trips per
  second. Permanent embedder errors keep their existing
  retry-and-fail semantics; the streak-driven backoff is reserved for
  transients so a single bad record doesn't slow the whole queue.
- **Skill review tickets no longer trip vault scans.** Files under
  `vault/skills/_review/` (and any directory whose name starts with
  underscore) are operator artifacts, not memory documents — they
  carry no frontmatter and have no schema. `Vault.walk` now skips
  them silently rather than emitting one Pydantic ValidationError
  WARNING per ticket. The `_meta/` skip rule generalizes naturally
  to `_review/`, `_drafts/`, etc.
- **Skill review ticket body no longer references unimplemented
  CLI.** The "Resolution options" section previously suggested
  `memstem skill-review apply <ticket>` / `dismiss <ticket>` —
  commands that aren't shipped yet. The ticket now describes the
  actual manual workflow (edit the skills in place, delete the
  ticket file) and notes that the dedicated CLI is roadmap, not
  current.

### Read-only dedupe audit (carried from prior unreleased work)

- **Read-only multi-class dedupe audit** (`scripts/dedupe_audit_report.py`).
  Walks the vault, classifies candidate duplicate groups into 8 classes
  with explicit confidence + risk scores, writes markdown + JSON
  reports to `<vault>/_meta/audits/`. Complements `cleanup-retro`'s
  single-class summary with a multi-class survey; default safe action
  per class is reported alongside `keep_all` for source-updated
  records. No mutation surface; tests pin vault + index byte-equality
  after a run.
- **Strict Phase-1 selector** (`scripts/dedupe_phase1_select.py`).
  Reads the audit JSON and emits a manifest of duplicate groups
  conservative enough for near-mechanical quarantine review.
  Inclusion rules: same type, same `provenance.source`, same
  `provenance.ref`, same body hash, no deprecated members, type ∉
  {skill, project, distillation}, no cross-type collisions, no
  coin-flip winner. Eliminates the false-positive pattern where
  same-bodied records live at different source paths.
- **Manifest-constrained applier** (`scripts/dedupe_phase1_apply.py`).
  Defaults to dry-run; `--apply` is the only mutation surface. The
  blast radius is exactly the loser IDs declared in the manifest —
  no broad-vault scan, no walk, no glob. Per-group defense-in-depth
  re-validates every Phase-1 rule against current vault state at
  apply time; aborts on body-hash drift, prior deprecation, schema
  mismatch, or id mismatch. Writes audit rows to `dedup_audit` with
  `judge='phase1-manifest'`.
- **Policy doc** (`docs/dedupe-audit.md`) — class taxonomy,
  confidence/risk matrix, Phase-1 inclusion rules, and the recommended
  phased cleanup workflow with snapshot + rollback procedures.

## [0.9.1] — 2026-05-01

Two cutover hotfixes from PR #96, found running 0.9.0 against the maintainer's
live vault. Both are blocking for any user pointing the new W8/W9
writers at OpenAI; both are silently corrupting if not for our
"empty-summary skips the candidate" failure mode.

### Fixed

- **OpenAI clients now send `max_completion_tokens` instead of
  `max_tokens`.** The GPT-5.x family rejects `max_tokens` outright
  with HTTP 400 (`unsupported_parameter`). Switching is universal:
  the older `gpt-4o-mini` family also accepts the new field, so
  there's no model→field branch and the change is forward-compatible
  with the next OpenAI rev. Affects `OpenAISummarizer`,
  `OpenAIReranker`, and `OpenAIExpander`.
- **Hygiene writers now enqueue new records for embedding.** The
  session-distillation and project-records appliers wrote to the
  vault and indexed in FTS5, but never called `index.enqueue_embed`.
  Result: vec retrieval couldn't see the new records, and BM25 alone
  had the long, noisy source transcripts outranking the focused
  summaries on raw term frequency — the very failure mode these
  writers exist to fix. Mirror the pipeline pattern: `enqueue_embed`
  after `upsert` in both `apply_distillations` and
  `apply_project_records`. Existing vaults that ran apply on 0.9.0
  rescue cleanly via `memstem reindex` (which re-enqueues every
  record; the daemon drains).

## [0.9.0] — 2026-05-01

The "derived records" release. Five PRs (#90–#94) ship Block 4 of
RECALL-PLAN.md: session distillation writer (W8, ADR 0020) and
project records (W9, ADR 0021). Direct fix for the recall failure
where natural-language queries like "the Northwind Logistics
walkthrough video" or "the project where we revised the aerial demo"
fail to surface project work that exists in the vault — the data
is there, the *shape* is wrong. Both new commands ship CLI-driven
and idempotent; the recommended workflow is one backfill pass per
command at cutover, then routine runs from cron / PM2 / `memstem
schedule`.

ADR 0019's "no skill authoring" rule stands unchanged — distillations
and project records are search-shape derivatives with mandatory
provenance back to the source, not skill-style standalone knowledge
claims. The boundary table in ADRs 0020/0021 spells out the
distinction.

Schema migration: 10 → 11 (`summarizer_cache` table — shared by
both writers; non-canonical, drop-and-rebuild safe).

### Added

- **Session distillation writer (ADR 0020 / W8).** `memstem hygiene
  distill-sessions [--apply] [--backfill] [--force]` walks the vault,
  applies a meaningfulness threshold (≥10 turns + ≥100 words),
  skips already-distilled sessions, and produces a 1-paragraph
  rollup with structured Key entities / Deliverables / Decisions /
  Status sections at `vault/distillations/<source>/<session_id>.md`.
  Each distillation links back to its source session via `links` and
  carries `provenance.ref = session-distillation:<id>`. Importance
  seed = 0.8 so the existing `alpha=0.2` multiplier surfaces
  distillations above raw transcripts on close ties without
  bulldozing skills/decisions. `--force` regenerates against the
  prompt template; the existing memory_id is preserved for in-place
  overwrite. NoOp summarizer is the safe default; opt into OpenAI
  (`gpt-5.4-mini`) or Ollama (`qwen2.5:7b`) explicitly via
  `--provider`.
- **Project records writer (ADR 0021 / W9).** `memstem hygiene
  project-records [--apply] [--force]` aggregates Claude Code
  sessions sharing a project tag (e.g.
  `home-user-northwind-quotes`) into a single `type: project`
  record at `vault/memories/projects/<slug>.md` — canonical project
  name extracted from the work itself, description, participants,
  deliverables, accumulated decisions, latest known state. Reuses
  the W8 summarizer abstraction with a separate prompt template;
  prefers session distillations over raw bodies when both exist.
  Threshold: ≥2 sessions per project tag. `manual: true` in the
  record's frontmatter preserves hand-curated bodies on re-run
  (only `links` and `updated` refresh); `--force` overrides.
  Importance seed = 0.85, just above session distillations (0.8),
  so a project record outranks any specific session for the same
  project on close ties.
- **Generic summarizer abstraction (PR #91).** New
  `core/summarizer.py` mirrors the rerank/HyDE/dedup-judge pattern:
  `Summarizer` ABC + `NoOpSummarizer` + `StubSummarizer` +
  `OllamaSummarizer` + `OpenAISummarizer`, lazy httpx, content-keyed
  cache. Default OpenAI model is `gpt-5.4-mini` because summary
  text IS the search target — quality matters more than for
  rerank/HyDE where the LLM output is a score or query rewrite.
- **Schema migration v11.** `summarizer_cache(content_hash,
  summarizer, output, ts)`. Shared by W8 and W9; cache-isolation
  via the `summarizer` column so swapping models doesn't serve
  stale outputs. Non-canonical, drop-and-rebuild safe.
- **Updated `docs/recall-models.md`** with session distillation +
  project records rows in the TL;DR, a "why `gpt-5.4-mini` not
  `gpt-4o-mini`" callout, per-feature upgrade ladder, refreshed
  cost expectations, and an Ollama-on-CPU operator note (summary
  generation is heavier than rerank/HyDE on local hardware).
- **New `docs/distillation-verification.md`** — operator playbook
  walking through the post-cutover flow: NoOp dry-run → real-provider
  dry-run → apply → manual quality spot-check → eval harness diff →
  routine maintenance.
- **Eval queries.** Four `project_*` queries in `eval/queries.yaml`
  exercise the recall failure mode that motivated W8/W9. They report
  baseline today and should land on shape-optimized records after
  the first apply pass — the lift is the gate for any default-on
  flip.
- **ADRs 0020 + 0021** documenting the design + the boundary against
  ADR 0019's "no skill authoring" rule.

### Changed

- **Default OpenAI summarization model is `gpt-5.4-mini`.** Same
  caveat as the W5/W6 defaults in 0.8.1: NoOp is the install-time
  default, the user opts into a real provider explicitly. The eval
  harness gates any future default-on flip.
- **OpenAI clients now send `max_completion_tokens` instead of
  `max_tokens`.** Affects `OpenAISummarizer`, `OpenAIReranker`, and
  `OpenAIExpander`. The GPT-5.x family rejects `max_tokens` outright
  with HTTP 400 (`unsupported_parameter`), and the newer field name
  is also accepted by the older `gpt-4o-mini` family — so the
  switch is universal and forward-compatible. Surfaced during the
  cutover smoke test on the maintainer's box: every summarizer call returned
  400 until the field was renamed. Test fixtures updated to assert
  the new field.

### Notes

- 1087 tests pass on Linux 3.11/3.12 (114 new in PRs #91–#93).
  Cross-platform CI matrix unchanged: macOS + Windows continue-on-
  error.
- The maintainer's Atlas vault should not see any of this until the upgrade pass
  documented in `docs/distillation-verification.md` runs explicitly.
- Cost at typical MemStem volumes for a one-shot backfill of ~356
  Claude Code sessions on `gpt-5.4-mini`: ~$5 one time, ~$3-4/month
  steady-state. NoOp + Ollama path is $0/month + the hardware you
  already have.

## [0.8.1] — 2026-04-30

The "recall quality + macOS unblocked" release. Five PRs (#84–#88)
ship the cross-encoder rerank and HyDE scaffolding from
RECALL-PLAN.md Block 2 plus a multi-provider chat-model story
(OpenAI alongside Ollama, with a recommended-models guide). One
follow-up PR (#89) closes the "macOS users hit a wall" gap that
showed up on the first day public — `install.sh` now detects
SQLite-extension-disabled Pythons up front and tells users exactly
how to fix it (Homebrew or pyenv) instead of letting them crash
with an `enable_load_extension` AttributeError later. ADR 0019
documents the architectural decision that MemStem does not author
skills — each AI's skill-generator stays in its own repo; MemStem
indexes the resulting `SKILL.md` files.

Schema migrations: 8 → 9 → 10 (rerank_cache table for ADR 0017,
hyde_cache table for ADR 0018; both are non-canonical, drop-and-
rebuild safe).

### Added

- **macOS install path with up-front detection.** `scripts/install.sh`
  now checks for SQLite extension-loading capability after the Python
  version check and bails with an actionable error if missing.
  macOS's system Python (`/usr/bin/python3`) ships with a SQLite
  built without `enable_load_extension`, which would otherwise crash
  Memstem at first index open with a confusing `AttributeError`.
  The error message names the detected Python and version, then
  walks the user through the fix — `brew install python@3.12` or
  `pyenv install 3.12.5` — and tells them to re-run the installer.
  New "macOS install" section in the README documents the same
  thing for users who prefer reading docs first. CI is unaffected
  (Linux gating + macOS continue-on-error). Closes the day-one
  install gap for the ~half of cloners on Mac.

### Changed

- **MemStem does not author skills (ADR 0019).** Removed
  auto-skill-extraction and reflective-synthesis from the roadmap.
  Each AI (Claude Code, Codex, Hermes, OpenClaw, …) generates skills
  its own way; MemStem ingests `SKILL.md` files from disk and
  indexes them, but doesn't author its own. Authoring would couple
  MemStem to a specific skill format and add a runtime LLM
  dependency to the daily hygiene loop — exactly the per-AI
  coupling the read-files-from-disk architecture was designed to
  avoid. Affects: `PLAN.md` (auto-skill bullet removed),
  `ARCHITECTURE.md` (hygiene-worker skill-extraction bullet
  removed), ADR 0008 (PR-G dropped, capability bullet annotated),
  `RECALL-PLAN.md` (W7 reflective-synthesis dropped from buckets,
  ordering, dependencies, deferred-list, and risks). New ADR 0019
  documents the decision and the boundary rule (mutating existing
  records is in scope; LLM-authoring new records is out).

### Fixed

- **Rerank API 400 errors on oversized memory bodies.** Two
  multi-megabyte ``Infrastructure — Extended Context`` memories in
  the maintainer's vault (1.7 MB and 1.5 MB bodies) blew past every chat
  model's context window, causing every rerank score on those
  candidates to fail with HTTP 400 from OpenAI (and silent context
  overflow with Ollama). Failed candidates returned 0.0 and fell
  to the bottom of the rerank order — silently corrupting the
  ranking. Fixed by truncating the document body in the rerank
  prompt to ``MAX_RERANK_BODY_CHARS = 4000`` (plenty for relevance
  judgment, fits in any provider's context). The truncated slice
  carries a ``[…document continues for N more chars]`` marker so
  the LLM knows it's looking at a head sample. Cache key still
  uses the full-body hash, so cache invalidation on body edits
  works correctly. Surfaced during the first end-to-end eval run
  (see ``docs/recall-eval-results.md``).

### Added

- **First end-to-end W5/W6 eval results** at
  ``docs/recall-eval-results.md``. Both features fail their default-on
  gates on the maintainer's vault as configured (W5 -12% aggregate MRR vs
  ≥15% required; W6 -10% on procedural class vs ≥20% required).
  Per-class breakdown surfaces asymmetric effects: W5 helps
  conceptual (+25%) but breaks historical (-44%); W6 helps factual
  (+6%) but breaks procedural (-10%) — the classic HyDE-on-domain-
  specific-corpus failure mode. R@3 and R@10 are largely unaffected.
  Eval gate working as designed; defaults stay off. Document
  includes follow-up tuning ideas for any future PR.
- **OpenAI provider for cross-encoder rerank and HyDE query
  expansion.** New `OpenAIReranker` (in `core/rerank.py`) and
  `OpenAIExpander` (in `core/hyde.py`) talk to
  `{base_url}/chat/completions` with the standard OpenAI shape.
  API key via the existing `memstem.auth` (env var or
  `~/.config/memstem/secrets.yaml`); the same Bearer-token pattern
  the existing `OpenAIEmbedder` uses. `base_url` is configurable
  for any OpenAI-compatible endpoint (Together, LM Studio, vLLM,
  …). Default model `gpt-4o-mini` for both. Cache rows are isolated
  per-judge so swapping providers doesn't serve stale scores from
  the other one. New `docs/recall-models.md` documents the
  recommended model for each feature plus an upgrade ladder
  (`gpt-4o-mini` → `gpt-4.1-mini` → `gpt-4o` → `gpt-4.1`) for
  results that don't meet the eval bar. Closes the
  no-OpenAI-option gap on the chat-model side; the existing
  Ollama variants stay default for local-only setups.
- **HyDE query expansion scaffolding (ADR 0018, RECALL-PLAN.md W6).**
  New `core/hyde.py` ships a `HydeExpander` ABC plus three
  implementations (`NoOpExpander` default-fallback, `StubExpander`
  for tests, `OllamaExpander` for production). When `Search.search`
  is called with `use_hyde=True`, the expander rewrites the query
  into a hypothetical-answer passage and that passage gets embedded
  as the vec query. BM25 still uses the original query — HyDE
  replaces semantic-space proximity, not lexical match. A
  `should_expand` gate filters out short queries, quoted strings,
  boolean operators, and identifier shapes (UUIDs, hex hashes, file
  paths) so HyDE doesn't burn LLM cycles on exact lookups. New
  SQLite migration v10 adds `hyde_cache(query_hash, judge,
  hypothesis, ts)` so repeat queries skip the LLM round trip;
  `judge` is part of the key so swapping models invalidates the
  right rows. Empty hypotheses (LLM failure) are NOT cached —
  caching failure would lock it in until manual cache clear. Prompt
  template at `prompts/hyde.txt` asks for a one-paragraph
  passage (~80-150 words) using the vocabulary the answer would
  use. Default-off; flipping the default to on is gated on the
  follow-up PR demonstrating ≥20% MRR lift on procedural-class
  queries with no factual-class regression (per ADR 0015).
  Default-off eval matches the prior baseline exactly.
- **Cross-encoder rerank scaffolding (ADR 0017, RECALL-PLAN.md W5).**
  New `core/rerank.py` ships a `Reranker` ABC plus three
  implementations (`NoOpReranker` default-fallback, `StubReranker`
  for tests, `OllamaReranker` for production). `Search.search` grows
  an optional `rerank_top_n` parameter that re-scores the top-N
  materialized candidates via the configured reranker, sorted by
  rerank score with RRF as the tiebreaker. The stage runs after RRF
  + importance and before MMR so MMR diversifies a precision-ordered
  pool. New SQLite migration v9 adds `rerank_cache` keyed on
  `(query_hash, memory_id, body_hash, judge)` so repeat scores against
  unchanged content skip the LLM round trip; `judge` is part of the
  key so swapping reranker variants doesn't serve stale scores.
  Prompt template at `prompts/rerank.txt` asks the LLM for an integer
  in [0, 100] (more reliable than float), normalized to [0, 1] and
  clamped. Default-off; flipping the default to on is gated on a
  follow-up PR with eval data showing ≥15% MRR lift (per ADR 0015).
  Default-off eval matches the previous baseline exactly: MRR 0.737,
  R@3 0.750, R@10 0.917, 11/12 found.

### Fixed

- **Embed worker no longer crashes when the parent memory is deleted
  mid-embed.** The race: the worker pops a `memory_id` off
  `embed_queue`, takes seconds to round-trip the embedder, and during
  that window the pipeline can delete the parent (path displacement
  during reconcile, or an explicit removal of the source file). When
  the worker came back and called `record_embed_state`, the FK on
  `embed_state.memory_id` rejected the INSERT with
  `sqlite3.IntegrityError: FOREIGN KEY constraint failed`, crashing
  the worker iteration. Surfaced on the busiest vault (Atlas, 1.3 GB
  index) during the v0.7 → v0.8 embedder migration; never observed
  on smaller vaults (a small hosted vault, 79 MB) where the race window almost
  never opens. `Index.record_embed_state` now treats the FK
  violation as a normal outcome — the cascade has already cleaned
  `embed_queue` / `embed_state`, so there's nothing to record — and
  also cleans any orphan `memories_vec` rows the worker may have
  written for the now-deleted parent (vec0 doesn't enforce FK and
  would otherwise leak orphans until the next reconcile pass that
  touches the same path). Worker advances cleanly. Logged at INFO,
  not WARNING — the race is expected, not an error.

## [0.8.0] — 2026-04-29

The "operability" release. Seven PRs merged off `main` (#68–#76) that
together close two operability gaps: the CLI hung on every shell
invocation against a populated index, and OpenClaw workspaces with
foundational system files beyond `MEMORY.md` / `CLAUDE.md` had no
clean way into the vault. ADR 0014 frames the CLI work as both a bug
fix and an architectural shift — the CLI is now a thin client over
the daemon when one is reachable, falling back to direct DB only when
no daemon is running. ADR 0013 frames the workspace work as a
per-workspace `extra_files` list with end-to-end CLI visibility (init
wizard discovery, doctor checks, daemon banner).

Schema migration: 7 → 8 (one-shot `embed_state` backfill marker, runs
microseconds on already-stamped vaults).

### Fixed

- **`Index.connect()` no longer scans the full vec0 table on every
  open** (ADR 0014). The legacy `embed_state` backfill ran on every
  connect and issued a SELECT that scaled `O(memories x chunks)` —
  on a 1+ GB index that was 35 seconds of CPU per CLI invocation,
  while the long-running daemon paid the cost only once at startup.
  The backfill is now gated on the pre-migration `schema_version`
  and runs at most once per install (when crossing v8); fresh
  installs hit it via the migration loop, legacy v3..v7 installs hit
  it on first open after upgrade, and v8+ opens skip it entirely.
  `_backfill_embed_state` keeps a defensive fast-path so calling it
  on an already-stamped vault is microseconds, not seconds. Schema
  version bumped 7 → 8.

### Added

- **`memstem search` delegates to the local daemon when reachable**
  (ADR 0014). When a `memstem daemon` is running on loopback and
  serving the same vault as the CLI is configured for, the CLI now
  routes search queries through `POST /search` instead of opening
  the SQLite index in the CLI process. The daemon reuses its hot
  connection, warm embedder, and cached pages, so search returns in
  tens of milliseconds regardless of vault size. With no daemon
  running (or `--no-daemon`), the CLI opens the index directly
  exactly as before — fallback is transparent. Results are
  identical between the two paths; only latency differs. New
  module: `src/memstem/client.py` (`DaemonClient`, `find_daemon`).
- **`memstem search --no-daemon`** flag for forcing the direct-DB
  path during debugging or when troubleshooting daemon
  configuration.
- **`memstem search -v`/`--verbose`** prints structured phase
  markers to stderr — `connect`, `daemon-probe`, `daemon-search`,
  `direct-search` — each with elapsed wall-clock time. Useful for
  diagnosing slow searches without reaching for `py-spy`. Without
  `-v`, any phase that exceeds 2 seconds prints a single warning to
  stderr (`[memstem] connect took 35.3s -- set --verbose for phase
  timings`), so future regressions of the embed_state-backfill
  shape become visible in-band. New module:
  `src/memstem/progress.py` (reusable `phase()` context manager).
- **`OpenClawLayout.extra_files`** — workspace-relative top-level files
  beyond `MEMORY.md` / `CLAUDE.md` that the OpenClaw adapter ingests
  with the workspace's `agent:<tag>` tag. Closes a coverage gap on
  agents like Atlas with foundational system files (`SOUL.md`,
  `USER.md`, `AGENTS.md`, `IDENTITY.md`, `TOOLS.md`, etc.) that
  previously needed to be added to `shared_files` (wrong tag) or stay
  unindexed. See ADR 0013.
- **`memstem doctor` and the daemon banner** now surface configured
  workspace `extra_files` — doctor checks each file exists; the daemon
  prints them in its startup listing for operator visibility.
- **`discover_workspace_extras()`** in `memstem.discovery` — scans a
  workspace's top-level `.md` files and returns a curated list
  suitable for `OpenClawLayout.extra_files`. Filters out files already
  handled (`MEMORY.md`, `CLAUDE.md`, `HARD-RULES.md`), dated snapshots
  (`*_FULL_*`, `INCIDENT-*`, `*-status-report-*`, `RECOVERY-*`), and
  oversize append-only logs (>50KB). The init wizard uses this to
  offer a one-prompt opt-in for each workspace's system files.
- **Once-per-machine star nudge.** After a successful `memstem init` or
  `memstem doctor`, the CLI prints a single line asking the user to star
  the repo on GitHub if memstem helps them. The same line appears at
  the end of `install.sh`. Suppressed when stdout is not a TTY (so
  scripts and CI stay clean), when `MEMSTEM_NO_NUDGE` is set in the
  env, or when `~/.config/memstem/.star-shown` already exists.
- **README badges** — stars (Shields), CI status, MIT license; star
  history chart in a new "Why star this repo" section.
- **ADR 0014: CLI daemon delegation + one-shot migration discipline**
  — locks two architectural decisions for the v0.7.x stabilization:
  (1) backfills are part of the migration step that introduces them,
  not on every connect, and (2) the CLI delegates read paths to the
  daemon when one is reachable. Lands as three sequential PRs.

## [0.7.0] — 2026-04-28

The "memory quality" release. Six PRs merged off `main` (#61–#66) that
together close the v0.x retrieval-quality loop end-to-end: importance
boosts on top of RRF, a bounded retrieval feedback log that powers
deterministic hygiene bumps, a distillation candidate report, a
near-duplicate candidate report, and an LLM-judge + audit-log
scaffold that lets a future PR write resolutions back to the vault
without surprising anyone today. None of this is destructive on
its own — every new sweep ships either dry-run or read-only by
default.

Stages shipped:

1. **Importance-aware ranking (ADR 0008 Tier 1, PR-A, #61).**
   Search applies `final = rrf * (1 + alpha * importance)` on top of
   RRF, with `alpha = search.importance_weight` (default `0.2`) and
   un-annotated memories defaulting to `importance = 0.5` so they
   aren't penalized. Tunable per-call, per-vault, and per-request.
2. **Retrieval feedback logging (ADR 0008 Tier 1, PR-B, #62).**
   Search and `memstem_get` write per-hit exposure to a bounded
   `query_log` table (schema v5). Bounded at
   `hygiene.query_log_max_rows` (default 100k); every entry point is
   wrapped in `try/except` so a corrupt log can never silently mute
   search. Default-on; disable with `hygiene.query_log_enabled = false`.
3. **Deterministic hygiene importance bumps (ADR 0008 Tier 1, PR-C,
   #63).** New `memstem hygiene importance` subcommand consumes the
   `query_log` and proposes conservative bumps (`0.05` per get,
   `0.01 / rank` per search hit, half-weighted at 30+ days, capped at
   `0.1` per sweep and `1.0` overall). Default is `--dry-run`; the
   cursor in `hygiene_state` (schema v6) only advances on `--apply`,
   so re-running is idempotent.
4. **Distillation candidate report (ADR 0008 Tier 2, PR-D first slice,
   #64).** New `memstem hygiene distill` subcommand lists clusters
   that *could* be distilled — topic-tag clusters and same-agent
   ISO-week daily-log clusters, both above `--min-cluster-size`
   (default 5). Read-only; the LLM distiller that turns a cluster
   into a `type=distillation` memory is a later PR behind an
   explicit flag.
5. **Near-duplicate candidate report (ADR 0012 Layer 2, #65).**
   New `memstem hygiene dedup-candidates` subcommand reports memory
   pairs whose first-chunk embeddings are above a cosine threshold
   (default `0.85`, ADR 0012). Read-only; no auto-merge. Skill-side
   pairs are flagged so the operator can route them through human
   review.
6. **LLM-judge scaffolding + audit log (ADR 0012 Layer 3, #66).**
   New `memstem hygiene dedup-judge` subcommand judges each candidate
   pair and writes one row per result to a `dedup_audit` table
   (schema v7) with `applied = 0`. Default judge is `NoOpJudge`
   (verdict `UNRELATED` for every pair) — opt into the real Ollama
   judge with `--enable-llm`. **No vault frontmatter is written from
   this PR.** A future resolution PR will read `applied = 0` rows and
   write `deprecated_by` / `valid_to` / `supersedes` / `links` for
   safe verdicts.

### Added — bounded preview mode for `dedup-candidates`

- **`memstem hygiene dedup-candidates --max-memories N`** caps the
  outer loop at the first N indexed memory ids (sorted by id), so
  the sweep finishes in O(M·N) instead of O(N²) and is bounded by a
  smoke-test timeout. The default behavior is unchanged: omitting
  the flag still runs a full scan. Same flag is plumbed through
  `dedup-judge` for consistency. The function-level
  `find_dedup_candidate_pairs(..., max_memories=...)` parameter is
  the supported way to call this from Python.
- **Why:** the function issues one `query_vec` per indexed memory,
  and `query_vec` is a vec0 k-NN MATCH that scans all of
  `memories_vec`. On a ~1k-memory vault that's ~30s; on the maintainer's
  production vault that exceeded a 45-second smoke timeout even with
  `--neighbors 1 --limit 1`. `--limit` only caps the *report*, not
  the work; the new flag caps the *work*.
- **Small efficiency win:** the per-memory metadata fetch is now
  one bulk query instead of N. Negligible on small vaults, a
  measurable win at production scale.
- 3 new tests in `TestMaxMemories` (cap bounds the outer loop,
  `max_memories=0` returns empty, `max_memories=None` matches the
  default full scan).

### Added — operational smoke test

- **`scripts/smoke_0_7_0.sh`** — read-only / dry-run production
  smoke test. Defaults: takes a `VAULT=/path/to/vault` env var,
  runs each new-in-0.7.0 sweep in its safest mode, never invokes
  the live Ollama judge, never applies importance bumps, and
  bounds `dedup-candidates` to a small `--max-memories` so it
  always returns inside the timeout. The only writes it can cause
  are the unavoidable `query_log` rows from a single search, which
  the hygiene config can disable per-vault if even that is too
  much. See `docs/operations.md` for the full procedure.

### Docs — `docs/operations.md`

- New "0.7.0 production smoke test" section with the six-step
  ladder (health, HTTP search, query_log / importance dry-run,
  distill, dedup-candidates bounded, dedup-judge warning), what
  each step asserts, and the explicit warning that
  `dedup-judge` writes to `dedup_audit` even with `NoOpJudge` —
  rows are always inserted; only the verdict differs.

### Added — LLM-judge scaffolding + audit log (ADR 0012 Layer 3)

- **New `memstem hygiene dedup-judge` subcommand** runs each candidate
  pair (from `dedup-candidates`) through a judge and writes an
  audit row to the new `dedup_audit` table (schema migration v7).
  **No vault mutations.** The future resolution PR will read
  `applied = 0` rows and apply safe verdicts to vault frontmatter
  (`deprecated_by` / `valid_to` / `supersedes` / `links`); until
  then this is purely an inventory + opinion step.
- **Default judge is `NoOpJudge`** — every pair gets verdict
  `UNRELATED` recorded with `judge = "noop"`. The operator opts
  into the real Ollama judge with `--enable-llm`. This means the
  default CLI run is safe in CI, on cron, and for users who don't
  want to spend LLM cycles.
- **`OllamaDedupJudge`** ships behind `--enable-llm`. It loads the
  prompt from `src/memstem/prompts/dedup_judge.txt` (ADR 0012's
  canonical text), calls `/api/generate` on the configured Ollama
  model, and parses strict-or-fenced JSON. Malformed responses
  fall back to `UNRELATED` with the raw text in the rationale —
  the audit log surfaces what went wrong; the sweep never crashes.
- **Tests use stub judges only.** `StubJudge` accepts canned
  verdicts; `OllamaDedupJudge` is exercised via a fake HTTP client
  passed to its constructor. **No real LLM is ever invoked from
  any test.**
- 28 new tests in `tests/test_hygiene_dedup_judge.py` covering the
  `Verdict` enum, `NoOpJudge`, `StubJudge`, `judge_pairs`
  orchestration (including the safe default), audit-log writes
  (one-row-per-result, multi-result batch, empty list, swallow on
  failure, `applied = 0` contract), `OllamaDedupJudge` with mocked
  HTTP for well-formed JSON / fenced JSON / garbage / empty / call
  errors / unknown verdict strings, the `_parse_response` helper
  with parametrized fixtures, the prompt-template-on-disk regression
  guard, and three CLI smoke tests including a "default does not
  mutate vault frontmatter" check.

### Added — near-duplicate candidate report (ADR 0012 Layer 2)

- **New `memstem hygiene dedup-candidates` subcommand** scans the
  vector index for memory pairs whose first chunk embeddings are
  cosine-similar above a threshold (default `0.85`, per ADR 0012)
  and prints them as an audit report. Read-only — does not delete,
  merge, mark, or write anything. The LLM-as-judge that turns
  candidates into definitive verdicts is Layer 3 / a future PR.
- **Pair canonicalization** so a→b and b→a collapse into one entry
  (`a_id < b_id` lexicographically); each pair appears exactly once
  with its true cosine computed from raw embeddings.
- **Skill safety flag** marks pairs where either side is a `skill`
  record so the operator can be extra-careful — ADR 0012 routes
  skill-vs-anything candidates through human review.
- 17 new tests in `tests/test_hygiene_dedup_candidates.py` covering
  empty state, near-identical vectors clustering, unrelated vectors
  filtered, threshold tightening/loosening, self-pair exclusion, the
  a/b canonicalization, the skill flag, sort-by-cosine-descending,
  the `--limit` truncation, the read-only contract, dataclass
  immutability, the documented default cosine threshold, and three
  CLI smoke tests.

### Added — distillation candidate report (ADR 0008 Tier 2, PR-D first slice)

- **New `memstem hygiene distill` subcommand** lists clusters of
  memories that *could* be summarized into a digest record. Read-only
  in this slice — no LLM calls, no vault mutation, no distillation
  records created. The LLM-driven distiller that consumes this
  report is a later PR behind an explicit config flag.
- **Two clustering strategies** ship in this slice:
  1. **Topic clusters** — memories sharing a tag of the form
     `topic:*` are grouped. `agent:*` tags are deliberately excluded
     (they'd produce one giant cluster per agent).
  2. **Daily-week clusters** — `type=daily` records from the same
     `agent:<x>` workspace within the same ISO calendar week.
- **Threshold:** `--min-cluster-size` (default 5, per ADR 0008 Tier 2).
- **Idempotent re-runs:** clusters whose every member is already
  linked from an existing `type=distillation` memory are filtered
  out so the report stays fresh.
- **`MemoryType.DISTILLATION` enum value** added so future PRs can
  validate distillation records without a schema change.
- 19 new tests in `tests/test_hygiene_distillation.py` covering empty
  vault, single-topic clustering above/below threshold, the no-cluster
  rule for `agent:*` tags, multi-topic vaults, daily-week clustering
  including the cross-week split case and the cross-agent split,
  the "already distilled" filter (full coverage skips, partial
  coverage keeps), the `skip_already_distilled=False` override, the
  read-only contract on the vault, candidate shape parity, ordering
  by size, and the CLI subcommand's banners and `--min-cluster-size`
  flag.

### Added — deterministic hygiene importance bumps (ADR 0008 Tier 1, PR-C)

- **New `memstem hygiene importance` subcommand** consumes the
  `query_log` written by PR-B and proposes conservative `importance`
  bumps for memories the user actually retrieved. Default is
  `--dry-run` (prints proposed changes; doesn't mutate); pass
  `--apply` to persist.
- **Per-row formula:** each `memstem_get` open contributes `0.05`,
  each search hit at rank `r` contributes `0.01 / r`, weighted at
  half for exposures older than 30 days. Per-record cap of `0.1`
  per sweep, final cap at `1.0`. Importance never decreases here —
  decay is a separate concern.
- **Skip rules:** records whose `valid_to` is in the past, whose
  `deprecated_by` is set, or that are already at `importance == 1.0`
  are not bumped. Phased-out content shouldn't earn weight.
- **Idempotence:** the cursor in the new `hygiene_state` table
  (schema migration v6) advances only on `--apply`, so dry-runs
  re-show the same proposals and reruns of `--apply` are no-ops
  until new log rows arrive.
- 21 new tests in `tests/test_hygiene_importance.py` covering the
  formula, the per-run and absolute caps, the skip rules, the
  unset-importance default, the recency penalty, the cursor
  advancement, the empty-plan-still-advances rule, and the CLI
  subcommand's dry-run vs apply behavior.

### Added — retrieval feedback logging (ADR 0008 Tier 1, PR-B)

- **Search now records per-hit exposure into a bounded `query_log`
  table** in `_meta/index.db` (schema migration v5). Each row carries
  `ts`, `kind` (`search` | `get`), `query`, `client` (`cli` | `mcp` |
  `http`), `memory_id`, `rank`, and `score`. The hygiene worker (next
  PR) reads this table to bump `importance` on memories the user
  actually retrieved.
- **Logging is opt-in per call site:** `Search.search(log_client=...)`
  enables it; the v0.6.x callers that don't pass `log_client` write
  nothing, so test fixtures and one-off internal calls are
  blast-radius-zero. The CLI / MCP / HTTP servers all opt in
  automatically when `hygiene.query_log_enabled = True` (default).
- **Logging never breaks search.** Every entry point is wrapped in
  `try/except` that downgrades errors to one warning and continues —
  a corrupt log table or schema-version drift will not silently mute
  `memstem_search`.
- **Boundedness:** the table caps at `hygiene.query_log_max_rows`
  (default 100k). When exceeded, the oldest rows are FIFO-pruned by
  `id` to ~90% of the cap, giving headroom for subsequent writes.
- 21 new tests in `tests/test_retrieval_log.py` covering the schema
  migration, per-hit row writes, get-row writes, FIFO pruning, the
  `max_rows=0` "never prune" sentinel, the swallow-all-failures
  contract, the score-after-importance contract, and the
  default-off behavior for un-instrumented callers.

### Added — importance-aware ranking (ADR 0008 Tier 1, PR-A)

- **Search now applies a small importance boost on top of RRF.** The
  formula is `final = rrf * (1 + alpha * importance)`, where `alpha`
  is the new `search.importance_weight` config knob (default `0.2`,
  per ADR 0008). Records without an explicit `importance` field are
  treated as a neutral `0.5` so un-annotated memories aren't penalized.
- **Why:** before this, every record competed on raw retrieval
  relevance only. A skill the user pinned at `importance=1.0` ranked
  the same as a one-off session note. With `alpha=0.2` the boost is a
  tiebreaker — close ranks can be flipped, but a strong relevance gap
  still wins. Tunable per-call (Search API), per-vault
  (`_meta/config.yaml`), or per-request (HTTP `POST /search`).
- **What it doesn't do:** it doesn't surface records that don't match
  the query at all (importance is a re-ranker, not a forcing
  function). It doesn't override the `valid_to` expiration filter
  (ADR 0011 PR-B). And `alpha=0.0` cleanly disables the feature,
  preserving the v0.1 RRF-only ordering.
- 11 new tests in `tests/test_search.py::TestImportanceRanking` and
  `TestSearchConfigImportance` cover the close-tie boost, the
  rank-gap dominance threshold, the unset-importance default, the
  `alpha=0` short-circuit, the multiplicative formula, and the
  config round-trip.

## [0.6.2] — 2026-04-28

### Fixed — installer now persists standard provider API env vars

- `scripts/install.sh` now falls back from `MEMSTEM_OPENAI_KEY`,
  `MEMSTEM_GEMINI_KEY`, and `MEMSTEM_VOYAGE_KEY` to the standard
  `OPENAI_API_KEY`, `GEMINI_API_KEY`, and `VOYAGE_API_KEY` names before
  calling `memstem auth set`. This prevents installs from working only
  in the original shell or MCP-specific environment while plain shell,
  cron, PM2, and systemd invocations report `embedder unavailable`.
- `memstem connect-clients` no longer warns about a missing shell env var
  when a provider key is already present in Memstem's persistent secret
  store.

## [0.6.1] — 2026-04-28

### Fixed — `memstem mcp` cold-start exceeded MCP client connection timeout

- **`memstem mcp` now resolves vault/index/embedder lazily**, on the first
  tool call instead of at server start. The MCP handshake (`initialize` +
  `tools/list`) used to wait for the SQLite + `sqlite-vec` index open,
  embedder initialisation, and vault scan before answering — for a vault
  with ~1k memories and a 250 MB+ index that can take ~32 s, just past
  OpenClaw's bundle-mcp `connectionTimeoutMs` default of 30 s. The
  symptom was `bundle-mcp: failed to start server "memstem" (memstem
  mcp): Error: MCP server connection timed out after 30000ms` repeating
  in the host gateway's logs and zero MemStem MCP tools available to
  the agent.
- **What changed:** `build_server()` accepts a new `resources=` kwarg
  pointing at a `_Resources` holder. The CLI's `mcp` command constructs
  a lazy holder (`_Resources.lazy(...)`) so the heavy work — index
  open, embedder bring-up, search composition — fires on the first
  `memstem_search` (or any tool) call. Subsequent calls reuse the
  cached resources. The eager `build_server(vault, index, embedder)`
  signature is unchanged; existing tests and the daemon's in-process
  embed continue to work without modification.
- **Trade-off:** the first tool call after spawning a fresh MCP
  subprocess pays the load cost (~30 s on the maintainer's vault), where it used
  to be paid up-front. After that, queries are fast and the
  subprocess stays warm until `cfg.mcp.idle_timeout_seconds` elapses.
  Net effect: the connection timeout class of failure goes away
  entirely, with no change to steady-state query latency.
- **Thread-safety:** `_Resources` uses double-checked locking so that
  two FastMCP worker threads racing on the very first tool call
  initialise each resource exactly once, not twice.

### Removed — Obsidian plugin scaffold

- **`clients/obsidian/`** (TypeScript scaffold) and **ADR 0010** are
  removed. The v0.6.0 scaffold only proved the integration loop
  end-to-end (status-bar daemon indicator); it didn't ship the
  promised search modal, sidebar pane, "New memory" command, or
  frontmatter scaffolding. Releasing it as-is would have been a brand
  promise the code didn't keep — the manifest claimed "Hybrid keyword +
  semantic search" but only delivered a connection-status pixel.
- **The HTTP API stays.** `GET /health`, `GET /version`, `POST /search`,
  `GET /memory/{id_or_path}` continue to be co-hosted in `memstem
  daemon`; they're useful infrastructure for any first-party client
  (CLI tools, future editor extensions). The `memstem-search` skill
  (PR #42) uses `POST /search` as one of its priority levels and
  continues to work.
- An Obsidian plugin will return as a dedicated future release with a
  feature set that matches the manifest copy.

### Added — embedder selection at install time

- **`memstem init` now accepts `--provider <name>`** to write a config
  pre-populated with sensible defaults for the chosen backend
  (model, dimensions, `api_key_env`). Known providers: `ollama`
  (default), `openai` (`text-embedding-3-large` @ 3072 dims),
  `gemini` (`gemini-embedding-2-preview` @ 768 dims), `voyage`
  (`voyage-3` @ 1024 dims).
- **`scripts/install.sh` now accepts `--embedder <name>` and
  `--openai-key` / `--gemini-key` / `--voyage-key`** so a single
  `curl … | bash` invocation can land MemStem with a cloud embedder
  configured and authenticated. Picking a non-Ollama embedder
  implies `--no-ollama` and `--no-model`. Keys are also pickable up
  from `MEMSTEM_OPENAI_KEY` / `MEMSTEM_GEMINI_KEY` /
  `MEMSTEM_VOYAGE_KEY` env vars (cleaner for unattended installs
  that want to keep keys off the command line). After install, the
  key is stored via `memstem auth set` so every subsequent `memstem`
  invocation on the box picks it up.
- 17 new tests — `tests/test_embeddings.py::TestForProviderFactory`
  (7 covering the factory), `tests/test_cli.py::TestInit` (5 covering
  the new `--provider` flag), `tests/test_install_sh.py::TestEmbedderValidation`
  (5 covering install.sh's embedder-name validation).

## [0.6.0] — 2026-04-28

Twelve PRs that together make the v0.x line ready for a public flip:
the **quality pipeline** (ADRs 0011 + 0012) — write-time noise filter,
exact-body dedup, TTL tagging, boot-echo hash filter — keeps the vault
from being polluted by the firehose of low-signal AI-session memories.
The **operational layer** — idle-timeout self-exit, Index locking with
WAL, OpenAI/Voyage batch chunking — kept the live daemon stable through
a Gemini → OpenAI embedder migration of ~1,085 records. The
**developer-facing layer** — first-party HTTP API for first-party
clients, `memstem-search` skill for Claude Code/OpenClaw, `memstem
auth` for persistent API keys, and a 15-second e2e smoke test —
removes the friction that was blocking external use.

### Added — `memstem auth` for persistent embedder API keys (#54, closes #41)

- **New command group `memstem auth set/show/remove`** persists API keys
  to `~/.config/memstem/secrets.yaml` (mode 0600, gitignore-irrelevant
  because it lives outside any vault). When the corresponding env var is
  not exported in the current shell, the embedder factory falls back to
  this file — so cron jobs, PM2 ecosystems, systemd units, and headless
  servers all work without each one needing its own export.
- **Resolution order:** the explicitly configured `embedding.api_key_env`
  wins; if unset, the provider's default (`OPENAI_API_KEY`,
  `GEMINI_API_KEY`, `VOYAGE_API_KEY`); if still empty, the secrets file.
- **Why this matters:** previously, `memstem search` from a regular shell
  silently degraded to lexical-only when the env var was missing — same
  vault, same config, but worse results, with no obvious signal. The MCP
  server worked fine because Claude Code passed the key via its own env
  block. Issue #41 has the full reproduction; tactical CLI now lets users
  set the key once per machine instead of per-shell.
- **Test override:** `MEMSTEM_SECRETS_FILE` env var redirects the file
  path (used by the test suite for hermetic isolation; the global pytest
  fixture in `tests/conftest.py` points every test at a tmp path).
- 49 new tests — `tests/test_auth.py` (32 covering the module),
  `tests/test_cli.py::TestAuth` (12 covering the CLI), and
  `tests/test_embeddings.py::TestSecretsFileFallback` (5 covering the
  embedder fallback path).

### Added — end-to-end smoke test for the installed binary (#53)

- **`scripts/e2e-smoke.sh`** exercises the full happy path against a
  throwaway vault using the installed `memstem` binary: init, doctor,
  reindex, search, MCP stdio handshake (`initialize` + `tools/list` +
  `memstem_search` `tools/call`), and `connect-clients --dry-run`.
  Runs in ~15s, no network, no API keys.
- Pairs with `pytest` (component-level): this is the integration layer
  that catches binary-vs-source drift, schema regressions, and broken
  end-to-end wiring that unit tests miss.
- Designed to run before tagging a release, flipping the repo public,
  or accepting a meaningful PR. Suitable to wire into CI as a separate
  `e2e` job after `lint` / `test` pass.

### Added — idle-timeout self-exit for `memstem mcp` (#50, closes #40)

- **`memstem mcp` subprocesses now exit themselves after `idle_timeout`
  seconds with no tool calls** (default 1800 = 30 min, configurable via
  `mcp.idle_timeout_seconds` in `_meta/config.yaml`; `0` disables).
  Activity is tracked monotonically; a daemon thread polls every
  `timeout/10` seconds (clamped to 5–60s) and sends SIGTERM when idle
  exceeds the threshold. Claude Code transparently respawns on the
  next request — users never see the interruption.
- **Why it matters:** without this, every Claude Code session left an
  orphan `memstem mcp` behind; on a dev box that meant 5–13 stale
  processes by end of day, each holding its own SQLite connection.
  Lock contention between them was the primary trigger for the
  `database is locked` cascade fixed in #48 and #52.

### Added — boot-echo hash filter (#47)

- **A second-pass hash filter compares the SHA-256 of each session's
  first 1024 bytes against a curated set** of "I am Claude / I'm an AI
  assistant" boot-echo openings. Sessions whose head hashes into the
  set are dropped at the noise filter stage. The walker that builds
  the set lives in `core/extraction.py::build_boot_echo_hashes`, with
  skip-dirs and a max-depth cap (the speedup in #49 brought this from
  ~3.6s to ~20ms on the live vault).
- Implements ADR 0011 PR-C. With #44 (write-time noise filter) and
  #46 (TTL tagging), this completes the noise-filter trio.

### Added — TTL tagging for transient memory kinds (#46)

- **Memories whose `type` is in the transient set** (`session`, `daily`,
  `boot_echo`, …) now get a default `valid_to` set to
  `created + ttl_days` so the hygiene worker can age them out without
  needing a per-record decision. TTL values are configured per-kind in
  `hygiene.ttl_days` in `_meta/config.yaml`.
- Implements ADR 0011 PR-B. This unlocks the v0.2 hygiene worker
  (Phase 2) by giving it deterministic decay rules.

### Added — exact-body hash dedup, Layer 1 (#45)

- **The pipeline now suppresses any incoming record whose body has a
  hash collision** with an existing vault memory. Hashing is over a
  *normalized* body — whitespace runs collapsed, lowercased, stripped —
  so trivial formatting differences don't bypass the check. SHA-256
  hashes are stored in a `body_hash_index` table; an incoming write
  that hashes to an existing row increments a `seen_count` counter
  instead of creating a duplicate.
- Implements ADR 0012 Layer 1. ADR 0012's mem0 audit reference: one
  hallucinated fact re-entered the mem0 memory 808 times via the
  recall feedback loop. A single SHA-256 check collapses all 808 to
  one row with `seen_count = 808`. Layers 2 (embedding similarity) and
  3 (LLM-as-judge) ship in later PRs.

### Added — write-time noise filter (#44)

- **A heuristic noise filter runs in the pipeline before write-time**
  and drops session chunks whose content is below a length+entropy
  threshold or matches one of the boot-echo / system-message regex
  families. Keep / drop decisions are logged at INFO so a vault owner
  can audit what's being filtered.
- Implements ADR 0011 PR-A. Without this, the firehose of AI-session
  ingestion was producing several hundred low-signal memories per day,
  drowning the high-signal ones in search.

### Added — Claude Code / OpenClaw search skill

- **First-party `memstem-search` skill** under `clients/skills/memstem-search/`.
  A single `SKILL.md` with frontmatter compatible with both Claude Code's skill
  loader and OpenClaw's bundled-skill format (`metadata.clawdbot` and
  `metadata.openclaw` namespaces side by side). Installed by symlink or copy
  into the consumer's skill directory.
- **Why a skill in addition to the MCP:** Claude Code does not pre-load MCP
  tool schemas; they appear as deferred tools and must be loaded via
  `ToolSearch` before they can be called. Agents miss this step and skip
  MemStem even when configured. A skill is pre-listed in the session-start
  available-skills block, so the agent sees `memstem-search` immediately
  with no schema-loading dance.
- **Skill owns the full priority ladder.** The procedure tries
  MCP → HTTP `/search` (the daemon shipped above) → `memstem` CLI →
  grep, in order. Callers do not need to remember the order; invoking
  the skill is enough.
- Distribution to consumers stays manual in this PR (symlink/copy from
  `clients/skills/memstem-search/` into `~/.claude/skills/`,
  `<project>/.claude/skills/`, or `~/<openclaw-workspace>/skills/`).
  Automated install via `memstem connect-clients` lands in a follow-up.

### Added — local HTTP API for first-party clients

- **`memstem daemon` now co-hosts a local HTTP server** on
  `127.0.0.1:7821` (configurable via `http.port` in
  `_meta/config.yaml`). The server reuses the daemon's live `Vault`,
  `Index`, and `Embedder` instances — no per-query subprocess, no
  duplicate state. Endpoints mirror the MCP tool list one-to-one:
  `GET /health`, `GET /version`, `POST /search`, `GET /memory/{id_or_path}`.
  Loopback-only by design; v0.1 has no auth surface.
- **New deps:** `fastapi>=0.110.0`, `uvicorn>=0.30.0`. Imported lazily
  inside the daemon path so the CLI's other commands don't pay for
  them.
- 14 new tests cover the HTTP server (health/version/search/memory,
  type filtering, request-level RRF overrides, 404 handling).

### Fixed — `_backfill_embed_state` race on concurrent index opens

- **`Index._migrate()` no longer crashes with
  `IntegrityError: UNIQUE constraint failed: embed_state.memory_id`**
  when two connections (e.g. an MCP child and a CLI invocation) open
  the same vault simultaneously. Both SELECTs would return the same
  un-stamped rows; both would try to INSERT; the loser used to crash.
  Switched the helper's INSERT to `INSERT OR IGNORE` so the duplicate
  is silently skipped — the `NOT EXISTS` guard in the SELECT narrows
  the window but cannot close it.
- 2 new regression tests: a deterministic test that drives the
  helper's INSERT statement with a stale-view payload and verifies it
  doesn't raise, plus a source-level guard that asserts the SQL
  literally contains `INSERT OR IGNORE` so a future refactor cannot
  silently reintroduce the race.

### Fixed — serialize Index reads through lock + WAL/busy_timeout (#52)

- **`EmbedWorker._read_for_embed` now goes through `Index.get_path()`
  instead of `self.index.db.execute(...)`** — the unprotected direct
  call was racing the shared connection state under load and
  intermittently raising `sqlite3.InterfaceError: bad parameter or
  other API misuse`, which manifested as a "worker N crashed" cycle
  in the daemon.
- **The Index connection now opens with `journal_mode = WAL` and
  `busy_timeout = 5000`** so a CLI invocation (`memstem reindex`,
  `memstem embed`) opening its own connection no longer fails with
  `database is locked` while the daemon is writing.

### Fixed — chunk-batch OpenAI/Voyage requests + surface API errors (#51)

- **OpenAI `embed_batch` paginates inputs at `MAX_BATCH_SIZE = 100`**
  (Voyage at 128) so a single large record chunked at 2048 chars no
  longer hits the per-request token cap. Without this, the live
  Gemini → OpenAI migration hit `400 Bad Request` on the first
  ~1.5 MB record (≈ 750 chunks ≈ 380k tokens).
- **`httpx.HTTPStatusError` now surfaces the response body** for
  OpenAI/Voyage so oversized-batch and validation failures are
  diagnosable from the daemon log instead of just the bare status
  line.

### Fixed — speed up boot-echo walk with skip-dirs + max-depth pruning (#49)

- **The boot-echo discovery walk now skips `__pycache__`, `.git`,
  `node_modules`, `.venv`, etc., and prunes at `max_depth = 8`**.
  On a vault with the live Atlas + Claude Code corpus the walk dropped
  from ~3.6s to ~20ms — about 180× faster — which kept the noise
  filter from being the long pole on daemon boot.

### Fixed — hold Index lock around pipeline-side write transactions (#48)

- **The `Pipeline.process()` write path now acquires the same
  `Index._lock` the Index methods use**, so a concurrent embed worker
  doesn't see a half-committed write or trip
  `database table is locked` mid-transaction. Surfaced together
  with #50 during the orphan-MCP cascade investigation.

### Docs — ADR 0011 + 0012, the quality pipeline (#43)

- **ADR 0011 — write-time noise filter and fact extraction.** Lays
  out the three-stage pipeline (heuristic filter, TTL tagging,
  boot-echo hash filter) implemented in #44, #46, and #47.
- **ADR 0012 — LLM-judge dedup, Layers 1–3.** Specifies exact-body
  hash dedup (Layer 1, #45), near-duplicate detection via embedding
  cosine (Layer 2, future), and LLM-as-judge for the remainder
  (Layer 3, future). Layer 1 ships now; 2 and 3 land in v0.7+.

## [0.5.0] — 2026-04-27

Four PRs shipped together that together close the loop on multi-agent
ingestion safety, OpenClaw transcript coverage, and configurable
ranking. The headline win: the daemon now ingests OpenClaw session
trajectories as full searchable transcripts (PR #36), so a search for
an exact phrase from yesterday's chat actually lands on the chat.
Combined with opt-in workspace discovery (PR #32), the per-workspace
layout schema (PR #33), and the search-config wiring fix (PR #35),
the v0.5.0 vault is a meaningfully better retrieval target than
v0.4.0 was — measured against a 12-query eval, top-5 went from 10/12
under the prior multi-agent install to 12/12 under the scoped + full-
transcript install.

### Changed — OpenClaw discovery is now opt-in

- **`memstem init` no longer auto-includes every OpenClaw workspace it
  finds.** On a multi-agent host (Atlas + Orion + Lyra + …) the
  installer used to silently index all of them, mixing every agent's
  memory into one vault. The wizard now defaults each discovered agent
  to "no" — the user opts in explicitly, agent by agent. Shared files
  (`HARD-RULES.md`) follow the same opt-in model since they belong to a
  workspace.
- **`memstem init -y` (non-interactive) writes a Claude-Code-only config.**
  Previously `-y` meant "auto-include every discovered agent with
  content" — convenient but wrong on multi-agent installs. Now `-y`
  produces a conservative config; OpenClaw workspaces must be added by
  re-running `memstem init` interactively or by hand-editing
  `_meta/config.yaml`.
- **Existing installs are unaffected on disk** but should review their
  `agent_workspaces` list. To prune the index after removing entries
  from `config.yaml`, delete the corresponding directories under
  `<vault>/memories/openclaw/<tag>/` and `<vault>/daily/<tag>/` and
  re-run `memstem reindex`.

### Added — OpenClaw session trajectory ingestion

- **`*.trajectory.jsonl` files under a workspace's configured
  `session_dirs` are now ingested as `type:session` records.** Lets
  Memstem search the full transcript of every OpenClaw session, not
  just the distilled `[TECHNICAL]/[DECISION]/[RULE]` bullets that the
  upstream memory writer extracts. Search for an exact phrase from
  yesterday's chat now lands you on the exact session.
- New `OpenClawLayout.session_dirs` field — list of workspace-relative
  directories. Empty by default (opt-in). Set
  `["agents/main/sessions"]` for OpenClaw's standard layout.
- New `_parse_trajectory_file()` parses the OpenClaw event-log format,
  pulling `prompt.submitted.data.prompt` (user turns) and
  `model.completed.data.assistantTexts` (assistant turns) into a
  chronological transcript. Tool calls, context-compilation events,
  and trace artifacts are intentionally skipped — they're operational
  metadata that adds noise to a search index.
- Trajectory records carry `session_id`, `workspace_dir`, `agent_id`,
  `turn_count`, `created`, `updated` in metadata, with the agent tag
  applied by the workspace adapter (`agent:<tag>`).
- Watch loop also handles trajectory paths — incremental updates as
  the agent appends events get reflected in the index.
- 14 new tests covering parser correctness (turns, operational events,
  empty/malformed lines, metadata extraction), classification (in/out
  of session_dirs, suffix matching, default-empty), and end-to-end
  reconcile (default skip vs. opt-in include).

### Added — per-workspace layout overrides for OpenClaw

- **`OpenClawWorkspace` now accepts a `layout` field** specifying which
  paths inside the workspace get ingested. Lets toolkit users with
  non-canonical OpenClaw layouts (memories under `notes/` instead of
  `memory/`, skills disabled, custom `MEMORY.md` filename) point the
  adapter at their actual paths instead of forking the adapter or
  symlinking files.
- New `OpenClawLayout` model with five configurable fields, all with
  defaults that preserve current behavior:
  - `memory_md` — top-level core file (default `MEMORY.md`; `None` to skip).
  - `claude_md` — operational rules file (default `CLAUDE.md`; `None` to skip).
  - `memory_dirs` — list of directories whose `*.md` descendants are
    ingested (default `["memory"]`; empty list = no recursive ingestion).
  - `skills_dirs` — list of directories whose `**/SKILL.md` descendants
    are ingested (default `["skills"]`; empty list = no skills).
  - `session_dirs` — list of directories whose `*.trajectory.jsonl`
    descendants are ingested as session records (default `[]`; opt-in).
- Both reconcile (`_iter_workspace_files`) and watch
  (`_classify_workspace_path`) honor the layout, so live file events
  flow into the index using the same path conventions configured for
  reconcile.
- Existing configs are unchanged: omitting `layout` falls back to the
  canonical defaults via Pydantic's `default_factory`. 6 new tests cover
  the override paths (custom memory dir, skip MEMORY.md, skip skills,
  multiple memory dirs, default unchanged, watch classifier).

### Fixed — search config knobs are now actually read

- **`SearchConfig.rrf_k`, `bm25_weight`, and `vector_weight` were dead
  config.** The values lived in `_meta/config.yaml` but neither the CLI
  (`memstem search`) nor the MCP server read them — both call sites used
  the function defaults. So changing those values in config did nothing.
  Found while investigating ranking quality on a 12-query retrieval
  test: vault cleanup alone moved top-5 from 6/12 to 8/12, but tuning
  the (unused) weights showed no further improvement until the wiring
  was fixed.
- `Search.search()` now accepts `rrf_k`, `bm25_weight`, `vector_weight`
  parameters; the CLI threads `cfg.search.*` through, and the MCP
  server's `build_server()` accepts a `search_config: SearchConfig`
  kwarg that the daemon passes from the loaded config.
- `rrf_combine()` applies the weights as
  `score += weight / (k + rank)` per source. Default weights stay
  `1.0/1.0` so existing installs see no behavior change. Set
  `bm25_weight: 0` to make search vec-only, or vice versa. 5 new tests
  cover weight scaling, zero-weight short-circuit, and weighted
  overlap.

## [0.4.0] — 2026-04-26

Two related cutover fixes shipped together: the post-restart re-embed
storm (PR #30) and the MCP-spawned-child-has-no-API-key silent
BM25-only fallback (PR #31). Plus the `__init__.py` version string
catches up with `pyproject.toml` after drifting since 0.1.0. CI matrix
also updated to `actions/checkout@v6`, `actions/setup-python@v6`, and
`codecov/codecov-action@v6` via three dependabot bumps.

### Fixed — skip re-embed when content unchanged (PR #30, schema v3)

- **Pipeline no longer re-enqueues a record whose body and embedder
  signature haven't changed.** Earlier versions enqueued every record
  on every emit — so a `pm2 restart memstem` re-embedded all ~765
  records via the reconcile pass, even when no body had changed.
  Wasteful in time and (for API providers) in rate-limit quota.
  Schema v3 adds an `embed_state` table tracking the body hash +
  embedder signature each memory was last successfully embedded
  with; the pipeline checks this via the new `Index.needs_reembed`
  helper before enqueueing and skips when hash + signature both
  match. The worker writes a fresh `embed_state` row after every
  successful vector upsert. Net result: post-restart reconcile is a
  no-op for unchanged records.
- **Re-upserting a memory no longer cascade-deletes its child rows.**
  `Index.upsert` was using `INSERT OR REPLACE INTO memories`, which
  SQLite implements as DELETE-then-INSERT and so triggered
  `ON DELETE CASCADE` on `embed_state` and `embed_queue`. The
  practical effect was that the worker's hard-won "embedded" record
  evaporated on the next reconcile. Switched to `INSERT ... ON
  CONFLICT(id) DO UPDATE` so the row stays in place and child
  references survive.
- **Schema migration v3** is automatic on first connect; legacy
  databases get an `embed_state` row backfilled for every memory
  that already has vectors, with `embed_signature = NULL`. NULL is
  treated as "compatible with any signature" by `needs_reembed` so
  the upgrade doesn't trigger a global re-embed — the first time a
  body actually changes (or a user runs `memstem reindex`), the
  legacy NULL gets stamped with the real signature.
- 23 new tests covering the embed-state helpers, the pipeline skip
  path (unchanged body, changed body, signature change, no vectors
  yet), the worker's stamp-on-success behavior, and the v3 backfill
  (populates for vectorized memories, skips empty ones, doesn't
  clobber existing rows).

### Fixed — connect-clients propagates embedder API key into MCP env (PR #31)

- **The MCP entries written by `connect-clients` now include the
  embedder's API key.** Earlier versions wrote `"env": {}` for Claude
  Code and no `env` block at all for OpenClaw, so when those clients
  spawned `memstem mcp` as a subprocess, the child got no API key —
  the parent shell's env doesn't propagate to MCP children. The
  result was a silent fallback to BM25-only search: vectors were in
  the index, but every `memstem_search` result came back with
  `vec_rank: null` because `_maybe_embedder()` caught the
  `EmbeddingError` and built `Search(embedder=None)`.
- New `mcp_env_from_embedding(api_key_env)` helper in
  `integration.py` reads the configured `embedding.api_key_env` and
  resolves it against the install-time shell, returning a dict
  suitable for the MCP entry's `env` block. Empty for local
  providers (Ollama) and for missing/blank env vars.
- `register_mcp_server` and `register_openclaw_mcp_server` now accept
  an `env: dict[str, str] | None` kwarg that merges into the written
  entry's env block. Defensive-copy semantics — never mutates the
  module-level `DEFAULT_*_ENTRY` constants.
- `memstem connect-clients` resolves the API key once up front and
  threads it into both registration paths. Prints a one-line warning
  if the configured `api_key_env` is set in config but missing from
  the install shell, telling the user to export it and re-run.
- 13 new tests covering the helper (set/missing/blank/None/os.environ
  fallback), the Claude Code register path (env merges, default
  preserved when env=None, no mutation of constants, custom-entry
  + env compose), and the OpenClaw register path (env adds an
  otherwise-absent block, empty/None env preserves no-block default,
  no mutation).

### Fixed — version string mismatch

- `src/memstem/__init__.py` had been pinned to `__version__ = "0.1.0"`
  since the original 0.1.0 release in PR #22, while `pyproject.toml`
  was bumped to 0.2.0 (cdc4088) and 0.3.0 (000384b) without the
  matching `__init__.py` change. Now both files agree on `0.4.0`.
  Future release commits should bump both in the same diff.

### Changed — CI dependencies (dependabot PRs #1, #2, #3)

- `actions/setup-python` 5 → 6
- `codecov/codecov-action` 4 → 6
- `actions/checkout` 4 → 6

## [0.3.0] — 2026-04-26

### Added

- **`connect-clients` now registers Memstem MCP in each OpenClaw
  agent's `openclaw.json`.** Earlier versions only patched the
  agent's CLAUDE.md with the "use Memstem MCP first" directive — but
  if the agent's openclaw.json didn't have a `mcp.servers.memstem`
  entry, the directive was unhonorable: the agent looked for the
  MCP, didn't find it, and fell back to grep or CLI. Same shape of
  bug as the v0.2.0 Claude Code MCP-location fix, now closed for
  OpenClaw too.
- New `register_openclaw_mcp_server` helper in `integration.py` —
  reads/writes the agent's `mcp.servers.<name>` block while
  preserving every other key in the (large) `openclaw.json`. Same
  Change return type, same `.bak`, same dry-run semantics as
  `register_mcp_server`. Direct JSON edit (rather than shelling out
  to `openclaw mcp set`) keeps `integration.py` filesystem-only.
- New `openclaw_config_for_workspace` resolver — mirror of
  `claude_md_targets_for_openclaw` for the agent's OpenClaw config.
  Accepts a workspace dir, a CLAUDE.md path, or the openclaw.json
  itself.
- New `DEFAULT_OPENCLAW_MCP_SERVER_ENTRY` constant (`{command, args}`
  shape — OpenClaw's `mcp.servers` doesn't use Claude Code's `type`
  discriminator).
- 16 new tests covering the registration helper (entry shapes,
  preservation of other servers, idempotency, .bak, dry-run, missing
  files, malformed JSON, custom-entry override) and the workspace
  resolver (workspace dir / direct file / sibling lookup / missing
  cases).

## [0.2.0] — 2026-04-26

Cumulative release covering PRs #23–#29 plus the MCP location fix.
Shipped features: complete installer toolkit (`install.sh` +
`memstem doctor`), four pluggable embedder backends (Ollama / OpenAI /
Gemini / Voyage) with an always-on embed queue, Gemini default
`gemini-embedding-2-preview` with Matryoshka dimensions, thread-safe
SQLite Index, batch-size-aware Gemini calls, and the cutover
`connect-clients` registration moved to the location current Claude
Code releases actually read.

### Fixed — connect-clients MCP location

- **`connect-clients` was registering Memstem in a config file Claude
  Code no longer reads.** Earlier versions wrote the
  `mcpServers.memstem` entry to `~/.claude/settings.json`, but current
  Claude Code releases discover MCP servers from `~/.claude.json`
  (the file `claude mcp add` manages). The settings.json block was
  silently inert, so no Claude session — interactive or
  relay-spawned — actually picked up the Memstem MCP server. Sessions
  fell back to the `memstem` CLI via `Bash`, which works but skips
  the direct MCP path.
- `register_mcp_server` now writes the new entry shape (`type`,
  `command`, `args`, `env`) and `connect-clients` defaults to
  `~/.claude.json`. A new `remove_legacy_mcp_server` step cleans up
  the stale entry from `~/.claude/settings.json` automatically (with
  a `.bak`); `--legacy-settings PATH` overrides the location for
  testing.
- Six new tests covering the cleanup helper (file missing, entry
  absent, entry present alongside others, lone entry that empties
  the `mcpServers` key, dry-run, invalid JSON).

### Fixed (PR #29)

- **Gemini batch size limit.** `batchEmbedContents` caps requests at
  100 items per call; records with long bodies (~250KB daily logs)
  chunk into 100+ pieces and were hitting `400 Bad Request` on the
  live cutover. `GeminiEmbedder.embed_batch` now splits oversize
  inputs into sub-batches of `MAX_BATCH_SIZE` (=100) and
  concatenates results — same outward contract, multiple HTTP calls
  under the hood.
- **400 errors include the response body.** Gemini's error
  messages live in the JSON body and explain *why* (input too large,
  bad model, etc.). The bare HTTP status line was hiding them.
  `EmbeddingError` now surfaces the first 500 chars of the body.
- Two new tests covering the batch split (250 chunks → 3 calls of
  100/100/50) and the surfaced-error format.

### Fixed (PR #28)

- **Concurrent SQLite access from the embed worker.** `Index.connect()`
  opens with `check_same_thread=False` so the worker can run sync
  SQLite calls under `asyncio.to_thread`, but Python's `sqlite3`
  module isn't actually thread-safe on a single connection
  (concurrent commits race; the sqlite-vec extension keeps thread-
  local state). Added a `threading.RLock` around every Index read
  and write path. Workers can still run concurrently — the lock is
  cheap and only held during the SQLite call, not the embedder
  HTTP call.
- Two new pounding tests in `TestThreadSafety` confirm 16-way
  concurrent upserts + queue ops complete without `cannot commit -
  no transaction is active` or `bad parameter or other API misuse`
  errors. Without the lock, those errors hit within ~10 ops.

### Changed (PR #27)

- `GeminiEmbedder` default model is now `gemini-embedding-2-preview`
  (current best-quality Gemini embedding: ~20% recall improvement on
  heterogeneous corpora vs `gemini-embedding-001`, 8k context
  window, multimodal-capable). Google retired `text-embedding-004`
  (the previous default shipped in PR #26); the same API key works
  for the new model. Users who want maximum stability over absolute
  quality can pin `model: gemini-embedding-001` in
  `_meta/config.yaml` — that's the production-stable predecessor.
- `GeminiEmbedder` sends `outputDimensionality` for models that
  support Matryoshka representation (`gemini-embedding-001`,
  `gemini-embedding-2`, `gemini-embedding-2-preview`). This lets
  users keep an existing 768-dim Ollama schema and switch to Gemini
  without rebuilding the index — Gemini's native 3072d gets
  truncated server-side to whatever `dimensions` is configured.
- Gemini response width is validated against config; mismatches
  raise a clear `EmbeddingError` rather than silently corrupting
  the index.

### Added (PR #26)

- **Pluggable embedder backends** via a formal `Embedder` ABC and an
  `embed_for(EmbeddingConfig)` factory. Four implementations ship:
  `OllamaEmbedder` (default, local), `OpenAIEmbedder` (with
  `base_url` knob for OpenAI-compatible providers like Together,
  Mistral, Groq, vLLM, LM Studio), `GeminiEmbedder`
  (`text-embedding-004` — same 768d as Ollama, no reindex on switch),
  and `VoyageEmbedder` (Anthropic's recommended partner). API keys
  live in env vars named by `EmbeddingConfig.api_key_env`; nothing
  secret lands in the vault.
- **Always-on embed queue.** New `embed_queue` SQLite table (schema
  v2). The pipeline writes records synchronously and enqueues each
  one for embedding. `EmbedWorker` drains the queue with retry +
  backoff; failed records land in `failed=1` after `max_retries`
  (default 5) and surface in `memstem doctor`. The daemon runs the
  worker continuously alongside reconcile + watch; one-shot drains
  via `memstem embed`.
- **`memstem embed` CLI command** for manual queue drains.
  `--retry-failed` resets records that hit max retries.
- `EmbeddingConfig.workers` (default 2) and `batch_size` (default 8)
  tune queue throughput; CPU Ollama at 1, API providers at 4+.
- ADR 0009 documents the rationale and the architecture.

### Changed (PR #26)

- `pipeline.process` no longer embeds inline; ingest latency is now
  bounded by disk + SQLite, not by the embedder. The previous
  inline-embed path is gone.
- `memstem doctor` reports `Embed queue: N pending, M failed` so
  operators can see whether the queue is keeping up.
- `memstem doctor`'s embedder check now works for every provider
  (was Ollama-only).
- `memstem migrate --no-embed` and `install.sh --migrate-no-embed`
  are kept as no-op aliases for back-compat with PR #23/#24
  invocations — embedding is always deferred now.
- Schema migration tracker no longer accumulates extra rows on each
  migration; `schema_version` keeps exactly one row at the latest
  applied version.
- `Index.connect()` opens the SQLite connection with
  `check_same_thread=False` so the embed worker can run sync SQLite
  calls under `asyncio.to_thread`. Writes are still serialized by
  SQLite's single-writer lock.

### Fixed (PR #25)

- **Path collisions across agents.** Daily logs and skills with the
  same title/date from different agents collapsed into one record on
  disk. On the maintainer's box, 326 daily files reduced to 80, and ~130
  OpenClaw records were silently lost during the first cutover.
  Pipeline now extracts `agent:<tag>` from record tags and produces
  agent-scoped paths: `daily/<agent>/<date>.md`, `skills/<agent>/<slug>.md`,
  `memories/<source>/<agent>/<id>.md`. Records without an agent tag
  keep the legacy paths, so MCP-driven upserts and the FlipClaw
  migration's tag-less ingest path are unchanged.
- **Orphan rows in the index when paths rotate.** `Index.upsert` now
  detects when another row already holds the target `path` under a
  different id and cleans up that row's tags/links/FTS/vec entries
  before inserting the new one. Previously these orphans accumulated
  in the FTS5 table and surfaced as "hit X missing from memories
  table" warnings during search.

### Added

- `memstem migrate` is now a top-level CLI command (was previously
  only reachable via `scripts/migrate-from-flipclaw.py`). Same flags:
  `--apply`, `--days`, `--vault`, `--openclaw`, `--claude-root`,
  plus new `--no-embed` and `--progress-every`. The script wrapper
  still works unchanged.
- `memstem migrate --no-embed` skips vector embedding during the bulk
  import. Records still land in vault + FTS5; run `memstem reindex`
  later to backfill vectors. This is the practical answer for
  CPU-only Ollama where bulk embedding queues up tens of seconds
  per chunk and saturates the runner.
- `memstem migrate --progress-every N` prints a heartbeat every N
  records during `--apply` (default 25, 0 to silence).
- `install.sh --migrate` runs `memstem migrate --apply` after init so
  a fresh box ends up with history imported.
- `install.sh --migrate-days N` overrides the Claude Code session
  lookback window (default 30). Smaller values cut the embed load on
  fresh installs — older sessions can land via the daemon's watch
  loop over time.
- `install.sh --migrate-no-embed` passes `--no-embed` through to
  `memstem migrate`. The recommended pattern for a fresh install on
  CPU-only Ollama: `--migrate --migrate-no-embed --start-daemon`,
  then run `memstem reindex` overnight to backfill vectors.
- `install.sh --start-daemon` starts `memstem daemon` under PM2 (no-op
  with a warning if PM2 isn't installed). Combined with
  `--connect-clients`, the installer is a single-shot cutover.
- Ollama service health check in `install.sh`: after install, polls
  `http://localhost:11434/api/tags` until the daemon responds (up to
  30s). On macOS, attempts `brew services start ollama` first.
- `install.sh --connect-clients` now prints a dry-run diff before
  applying, so the operator sees what's about to change.
- Smoke tests for `install.sh` (`tests/test_install_sh.py`): `bash -n`
  syntax check, `--help` flag-coverage check, unknown-flag rejection.

### Changed

- Default `OllamaEmbedder` timeout bumped from 30s → 120s. The 30s
  default was too tight under bulk-ingest load: a fresh `migrate
  --apply` queues many large chunks against a CPU-only runner, and
  individual embed calls were timing out before they ever reached
  the head of the queue. 120s is generous in steady state and
  recoverable in bulk.

### Fixed

- `install.sh --yes` now propagates `-y` to `memstem init`, so an
  unattended install no longer hangs at the setup wizard's per-agent
  prompts.

## [0.1.0] - 2026-04-XX

First tagged release. Phase 1 v0.1 — running on the maintainer's server,
ingesting from Claude Code + multi-agent OpenClaw, exposing MCP
search, with FlipClaw retired. Tag date is filled in at release
time after the maintainer validates the cutover.

### Added

- Initial repo scaffold (README, ARCHITECTURE, ROADMAP)
- Architecture Decision Records (ADRs 0001-0008)
- Source skeleton for `memstem` package (core, adapters, hygiene, servers)
- Frontmatter specification and MCP API specification
- CI workflow, issue/PR templates, contributing guide
- MIT license, security policy
- `memstem.core.frontmatter`: typed `Frontmatter` model, `parse`, `serialize`,
  and `validate` helpers conforming to `docs/frontmatter-spec.md`
- `memstem.core.storage`: `Vault` class with `read`, `write`, `walk`, `delete`;
  typed `Memory` model wrapping frontmatter + body + vault-relative path
- `memstem.core.embeddings`: `OllamaEmbedder` HTTP client (uses `/api/embed`)
  with single + batch methods, paragraph-aware `chunk_text` helper, and a
  `requires_ollama` pytest marker registered for integration tests
- `memstem.core.index`: SQLite + FTS5 + sqlite-vec hybrid index with
  versioned migrations, `upsert` / `upsert_vectors` / `delete`, and
  `query_fts` / `query_vec` returning typed `FtsHit` / `VecHit` records;
  cascading deletes for tags/links/vectors and a wikilink extractor
- `memstem.core.search`: `Search` orchestrator for hybrid retrieval —
  Reciprocal Rank Fusion over BM25 + vector hits, materializing typed
  `Result` records (memory + score + per-source ranks) from the vault.
  Sanitizes FTS5-special characters from natural-language queries; falls
  back to BM25-only if the embedder errors so the daemon never goes mute
- `memstem.adapters.openclaw`: `OpenClawAdapter` reads OpenClaw
  markdown files (memory, daily logs, skills) into normalized
  `MemoryRecord` objects. Reconcile walks paths once; watch streams
  records via `watchdog` inotify. Classifies files by name (`SKILL.md`,
  `YYYY-MM-DD.md`, else memory) and falls back to filename/H1 for titles
  when frontmatter is absent
- `memstem.adapters.claude_code`: `ClaudeCodeAdapter` reads Claude Code
  session JSONL files into one `MemoryRecord` per session (type=session).
  Body is the concatenated user/assistant transcript with tool blocks
  summarized (`[tool_use: Bash]`, `[tool_result]`) so it stays readable.
  Title falls back from `ai-title` → first user prompt → session UUID.
  Re-emits the full session on file change; pipeline upserts by `ref`
- `memstem.servers.mcp_server`: `build_server(vault, index, embedder=None)`
  factory returning a `FastMCP` instance with five tools matching the
  spec in `docs/mcp-api.md`: `memstem_search`, `memstem_get`,
  `memstem_list_skills`, `memstem_get_skill`, `memstem_upsert`. Auto-
  generates vault paths on upsert when none is supplied (memories /
  skills / sessions / daily layouts)
- `memstem.core.pipeline`: `Pipeline` converts adapter-emitted
  `MemoryRecord` objects into canonical `Memory` writes — stable id per
  `(source, ref)`, vault write, index upsert, embed-and-store chunks
- CLI commands (`memstem init|daemon|search|reindex|mcp`) wired up via
  Typer. `init` scaffolds a vault and `_meta/config.yaml`; `daemon`
  runs OpenClaw + Claude Code adapters into the pipeline (reconcile +
  watch); `search` and `reindex` operate on the local vault; `mcp`
  serves the FastMCP tools on stdio for Claude Code et al.
- `memstem.migrate` + `scripts/migrate-from-flipclaw.py`: one-shot
  migration that walks `~/ari/memory/`, `~/ari/skills/`, and recent
  Claude Code sessions, tags every record with `flipclaw-migration`,
  and runs them through the standard pipeline. Default is dry-run
  (counts + sample preview); `--apply` writes
- Multi-agent OpenClaw support: `OpenClawWorkspace(path, tag)`,
  `OpenClawAdapterConfig(agent_workspaces, shared_files)`,
  `ClaudeCodeAdapterConfig(project_roots, extra_files)`, all wired
  through `Config.adapters`. The adapter walks per-agent
  `MEMORY.md` / `CLAUDE.md` / `memory/*.md` / `skills/*/SKILL.md`,
  tagging records with `agent:<tag>` (plus `core` for MEMORY.md and
  `instructions` for CLAUDE.md). Shared files (e.g. HARD-RULES.md)
  emit with a `shared` tag instead. Legacy paths-only mode preserved
  for back-compat
- `scripts/install.sh`: one-line installer for an unattended install
  (`curl ... | bash -s -- --yes`). Verifies Python 3.11+, installs
  pipx and memstem, optionally installs Ollama and pulls
  `nomic-embed-text`, scaffolds the vault, runs `memstem doctor` to
  confirm. `--no-ollama`, `--no-model`, `--vault`, `--from-git`,
  `--connect-clients`, `--remove-flipclaw` knobs
- `memstem doctor`: CLI command that verifies Python version, vault +
  config existence, index health, embedder reachability, and every
  configured adapter target (OpenClaw workspaces / shared files,
  Claude Code roots / extras). Exits non-zero if any check fails
- `memstem.discovery`: auto-discovery helpers for OpenClaw agent
  workspaces (`~/*/openclaw.json`), shared rules files (`HARD-RULES.md`),
  Claude Code session roots (`~/.claude/projects`), and per-user
  Claude Code instructions (`~/.claude/CLAUDE.md`). Each candidate
  carries a content count so the installer can highlight non-empty
  agents
- `memstem init` setup wizard: defaults to interactive per-candidate
  prompts; `-y` / `--non-interactive` auto-includes every candidate
  with content. `--home <path>` lets tests and headless installs scope
  the discovery to a sandbox
- `ClaudeCodeAdapter` accepts `extra_files`. Each is read as a
  markdown instructions file and emitted as a record with the
  `instructions` tag (type=memory). Reconcile yields them alongside
  session JSONLs; watch picks up changes via the parent dir
- `memstem.integration`: idempotent wiring of Memstem into client
  config. `register_mcp_server` adds a `mcpServers.memstem` block to a
  Claude Code `settings.json` (preserving other servers).
  `apply_directive` inserts or updates a versioned
  `<!-- memstem:directive v1 -->` block in a CLAUDE.md, leaving
  surrounding content untouched. `remove_flipclaw_hook` strips the
  legacy `claude-code-bridge.py` SessionEnd hook. Each edit writes a
  `.bak` and supports `dry_run` to preview a unified diff
- `memstem connect-clients` CLI command wraps the above. Defaults patch
  `~/.claude/settings.json`, `~/.claude/CLAUDE.md`, and the CLAUDE.md
  in every workspace from the vault config. `--openclaw <path>` is
  repeatable; `--remove-flipclaw` disables the legacy bridge;
  `--dry-run` previews; `--settings` and `--claude-md` override paths
  for tests and non-default installs
- ADR 0007: remote-machine ingestion is out of scope until Phase 3+;
  documented sync-and-watch as the recommended workaround
- ADR 0008: tiered-memory design (importance scoring, distillations,
  hygiene worker) for v0.2. Status proposed; no code lands until the maintainer
  reviews

### Changed

- `Adapter.watch` and `Adapter.reconcile` are declared without `async`
  in the ABC so subclass async generators type-check cleanly
- CI test matrix runs Linux at full strictness; macOS and Windows are
  marked experimental for visibility-only
