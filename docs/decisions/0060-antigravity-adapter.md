# ADR 0060: Antigravity CLI conversation ingestion

Status: proposed. Date: 2026-12-06.

Google's Antigravity CLI (`agy`) is the one agent on the reference host whose
conversations never reached MemStem. Claude Code, Codex, OpenClaw and OpenCode
all had adapters; `~/.gemini/antigravity-cli` had none. The gap surfaced only when
159 conversations were deleted from agy's store and MemStem had no copy.

## Where the data is

- `conversations/<id>.db`: SQLite, but each step is an opaque protobuf blob with
  no published schema. Parsing it would tie MemStem to agy internals.
- `brain/<id>/.system_generated/logs/transcript_full.jsonl`: one JSON object per
  step (`type`, `source`, `status`, `created_at`, `content`, `model`, …), written
  by agy as it goes. `transcript.jsonl` holds the same steps with long fields
  truncated. Every conversation with at least one step has one. The conversations
  without one on the reference host (106 of 255) all had zero steps.
- `conversation_summaries.db`: title, `workspace_uris` (JSON list of `file://`
  URIs) and `parent_conversation_id` for subagent conversations. WAL mode.

## Decision

Add an opt-in `antigravity` adapter that reads the JSONL transcripts plus the
summaries database, never the protobuf store.

- **Read-only.** The summaries database is opened `mode=ro` with
  `query_only` (never `immutable=1`, so committed WAL content is seen while agy
  runs). Transcripts are plain reads. The adapter never writes under the agy
  directory and never starts `agy`.
- **What is kept.** User steps (`USER_INPUT` from `USER_EXPLICIT`) contribute
  only the `<USER_REQUEST>` block; agy's `<ADDITIONAL_METADATA>`,
  `<USER_SETTINGS_CHANGE>` and `<PLAN>` blocks are dropped. `PLANNER_RESPONSE`
  steps with status `DONE` and visible `content` are kept with the `model` that
  produced them (`[model unknown]` when absent, never guessed). Thinking, tool
  calls, tool output (`GENERIC`), system messages, checkpoints, errors and
  cancelled drafts are dropped, matching OpenCode (ADR 0055).
- **Filtering.** Subagent conversations (with a parent) are skipped unless
  `include_subagents`. Conversations whose workspace is under one of
  `excluded_directories` (probes, test rigs) are skipped. A transcript over
  `max_transcript_bytes` (32 MiB default) is skipped with a warning.
- **Identity.** `source=antigravity`, `ref` = the transcript path,
  `session_id=antigravity-<conversation uuid>` (stable filename), title from the
  summaries row or the first line the person typed. Tags: `agent:antigravity`,
  the workspace slug, `model:<model>` for each model that answered. Provenance
  carries conversation id, title, workspaces and models.
- **Polling, no cursor.** Every `poll_seconds` (60 default) the adapter yields
  every record and the daemon's `skip_unchanged` drain decides what to write, so
  a failed write is retried next poll (as for OpenCode). Parsed records are cached
  by transcript `(mtime_ns, size)` and summary row, so an unchanged transcript is
  not re-read: a poll of ~250 conversations is a directory scan plus stats
  (measured: 0.86 s cold, 0.03 s cached on the reference host). An unterminated
  final line is treated as agy mid-write and picked up next poll; a corrupt
  complete line skips that conversation only and is retried.
- **Deletion.** Records are `type: session`, so the source-deletion sweep
  (ADR 0026) tombstones nothing: a conversation deleted in agy stays searchable.

Configuration is opt-in per vault (`adapters.antigravity.enabled`), for the same
reason as OpenCode: another vault on the same host must not silently import
private conversations.

## Consequences

- If a future agy release stops writing `transcript_full.jsonl`, the adapter
  captures nothing new and logs nothing. A host-level check that each agent in
  use has fresh records in the vault is the right guard; it is outside this repo.
- No MCP setup for agy is part of this change. agy does not load MCP servers from
  its config when started over ACP, so recall from inside Antigravity is separate.
