# Antigravity CLI conversations

MemStem can index the conversations of Google's Antigravity CLI (`agy`),
including the Antigravity sessions Pocket Code runs. Each conversation becomes
one `type: session` record: what the person typed and the model's visible
replies, labelled with the model that answered. Thinking, tool calls and tool
output are not kept. See [ADR 0060](decisions/0060-antigravity-adapter.md).

## Turn it on

In `~/memstem-vault/_meta/config.yaml`:

```yaml
adapters:
  antigravity:
    enabled: true
    # root: ~/.gemini/antigravity-cli      # the default
    poll_seconds: 60
    excluded_directories:                  # workspaces to skip (probes, test rigs)
    - /home/you/projects/pocket-claude/data
    # include_subagents: false             # subagent conversations are skipped by default
```

Restart the daemon. The first pass reads every existing conversation; after
that, a changed conversation is picked up within `poll_seconds`.

## What it reads

Only these, read-only; it never starts `agy` and never writes in its folder:

- `brain/<id>/.system_generated/logs/transcript_full.jsonl` (or `transcript.jsonl`)
- `conversation_summaries.db` (titles, workspace, parent conversation)

A conversation deleted in Antigravity stays in MemStem.

## Check it

```bash
memstem search "a phrase from an Antigravity conversation"
```

Records have `source: antigravity` and the tag `agent:antigravity`.
