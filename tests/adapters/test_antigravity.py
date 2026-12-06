"""Antigravity capture: transcript parsing, filtering, read-only access and the poll loop."""

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from memstem.adapters.antigravity import (
    AntigravityAdapter,
    read_conversation,
    read_summaries,
    user_text,
)
from memstem.cli import _build_antigravity_adapter
from memstem.config import Config
from memstem.core.index import Index
from memstem.core.pipeline import Pipeline
from memstem.core.storage import Vault

CID = "3de2ffe1-b054-405e-bca6-2a5f6a8a122f"
SUB = "11111111-2222-4333-8444-555555555555"
PROBE = "22222222-3333-4444-8555-666666666666"


def user(i: int, text: str, at: str = "2026-11-24T18:28:28Z") -> dict[str, Any]:
    return {
        "step_index": i,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": at,
        "content": (
            f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
            "The current local time is: 2026-11-24T18:28:28Z.\n</ADDITIONAL_METADATA>\n"
            "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection`.\n"
            "</USER_SETTINGS_CHANGE>"
        ),
    }


def reply(
    i: int, text: str, model: str | None = "gemini-4-neon-high", **extra: Any
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_index": i,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-11-24T18:29:00Z",
        "content": text,
        "thinking": "private reasoning about the request",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls /secret-dir"}}],
        **extra,
    }
    if model is not None:
        step["model"] = model
    return step


def write(
    root: Path,
    cid: str,
    steps: list[dict[str, Any]],
    name: str = "transcript_full.jsonl",
    tail: str = "",
) -> Path:
    logs = root / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    path.write_text("".join(json.dumps(s) + "\n" for s in steps) + tail)
    return path


def summaries(root: Path, rows: list[tuple[str, str, str, str]]) -> None:
    db = sqlite3.connect(root / "conversation_summaries.db")
    db.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, "
        "title TEXT, workspace_uris TEXT, parent_conversation_id TEXT, step_count INTEGER)"
    )
    db.executemany("INSERT OR REPLACE INTO conversation_summaries VALUES (?,?,?,?,0)", rows)
    db.commit()
    db.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "antigravity-cli"
    r.mkdir()
    return r


STEPS = [
    user(0, "Should I dry brine or wet brine a 17 pound turkey before smoking it?"),
    reply(1, "", tool_calls=[{"name": "read_file"}]),  # tool-only step: nothing visible
    {
        "step_index": 2,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "created_at": "2026-11-24T18:28:39Z",
        "content": "raw tool output 12345",
    },
    {
        "step_index": 3,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-11-24T18:29:22Z",
        "content": "<SYSTEM_MESSAGE>do not show</SYSTEM_MESSAGE>",
    },
    reply(4, "Go with the dry brine today and skip the wet brine."),
    reply(5, "A cancelled draft answer.", status="CANCELED"),
    user(6, "Okay, dry brine it is.", at="2026-11-24T19:14:25Z"),
    reply(7, "Salt it tonight and air dry it uncovered.", model="claude-sonnet-5-5"),
]


def test_transcript_keeps_people_and_visible_replies_only(root: Path) -> None:
    summaries(
        root, [(CID, "Thanksgiving Turkey Brining Advice", '["file:///home/u/projects/x"]', "")]
    )
    path = write(root, CID, STEPS)
    (r,) = AntigravityAdapter(root=root).read_all()
    assert r.source == "antigravity" and r.ref == str(path)
    assert r.title == "Thanksgiving Turkey Brining Advice"
    assert r.body.startswith(
        "**User:** Should I dry brine or wet brine a 17 pound turkey before smoking it?"
    )
    assert "**Assistant:** [gemini-4-neon-high] Go with the dry brine today" in r.body
    assert "**Assistant:** [claude-sonnet-5-5] Salt it tonight" in r.body
    for hidden in [
        "ADDITIONAL_METADATA",
        "Model Selection",
        "private reasoning",
        "/secret-dir",
        "raw tool output",
        "do not show",
        "cancelled draft",
    ]:
        assert hidden not in r.body
    assert r.tags == [
        "agent:antigravity",
        "home-u-projects-x",
        "model:gemini-4-neon-high",
        "model:claude-sonnet-5-5",
    ]
    meta = r.metadata
    assert meta["type"] == "session" and meta["session_id"] == f"antigravity-{CID}"
    assert meta["created"].startswith("2026-11-24T18:28:28") and meta["updated"].startswith(
        "2026-11-24T18:29:00"
    )
    assert meta["antigravity"]["workspaces"] == ["/home/u/projects/x"]


def test_falls_back_to_short_transcript_and_first_line_title(root: Path) -> None:
    write(root, CID, [*STEPS[:1], reply(1, "Answer.")], name="transcript.jsonl")
    (r,) = AntigravityAdapter(root=root).read_all()  # no summaries database at all
    assert (r.title or "").startswith("Should I dry brine")
    assert r.ref.endswith("transcript.jsonl")
    assert r.tags == ["agent:antigravity", "model:gemini-4-neon-high"]


def test_user_text_drops_agy_metadata_blocks() -> None:
    assert user_text("<USER_REQUEST>\n hello \n</USER_REQUEST><PLAN>x</PLAN>") == "hello"
    assert user_text("<ADDITIONAL_METADATA>t</ADDITIONAL_METADATA>bare text") == "bare text"


def test_unknown_model_is_not_guessed(root: Path) -> None:
    write(root, CID, [STEPS[0], reply(1, "An answer with no model recorded.", model=None)])
    (r,) = AntigravityAdapter(root=root).read_all()
    assert "**Assistant:** [model unknown] An answer" in r.body
    assert not any(t.startswith("model:") for t in r.tags)


def test_empty_subagent_probe_and_oversize_are_skipped(root: Path, tmp_path: Path) -> None:
    summaries(
        root,
        [
            (CID, "Real", '["file:///home/u"]', ""),
            (SUB, "Subagent", '["file:///home/u"]', CID),
            (PROBE, "Probe", '["file:///home/u/pocket/data/agy-probe"]', ""),
        ],
    )
    write(root, CID, STEPS)
    write(root, SUB, STEPS)
    write(root, PROBE, STEPS)
    (root / "brain" / "44444444-5555-4666-8777-888888888888" / "scratch").mkdir(parents=True)
    (root / "brain" / "not-a-conversation").mkdir()
    write(root, "55555555-6666-4777-8888-999999999999", [reply(0, "No user ever typed.")])
    excluded = [Path("/home/u/pocket/data")]

    def ids(a: AntigravityAdapter) -> list[str]:
        return [r.metadata["antigravity"]["conversation_id"] for r in a.read_all()]

    assert ids(AntigravityAdapter(root=root, excluded_directories=excluded)) == [CID]
    assert sorted(ids(AntigravityAdapter(root=root, include_subagents=True))) == sorted(
        [CID, SUB, PROBE]
    )
    assert AntigravityAdapter(root=root, max_transcript_bytes=10).read_all() == []
    assert AntigravityAdapter(root=tmp_path / "missing").read_all() == []


def test_partial_last_line_waits_but_corrupt_line_is_skipped_without_blocking(root: Path) -> None:
    write(root, CID, STEPS, tail='{"step_index": 8, "type": "USER_IN')
    (r,) = AntigravityAdapter(root=root).read_all()
    assert "Salt it tonight" in r.body
    bad = write(root, SUB, STEPS[:1])
    bad.write_text("not json\n" + bad.read_text())
    with pytest.raises(ValueError):
        read_conversation(SUB, bad, None)
    assert [
        x.metadata["antigravity"]["conversation_id"]
        for x in AntigravityAdapter(root=root).read_all()
    ] == [CID]


def test_source_is_never_written(root: Path) -> None:
    summaries(root, [(CID, "Title", '["file:///home/u"]', "")])
    write(root, CID, STEPS)
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    os.chmod(root / "conversation_summaries.db", 0o444)
    AntigravityAdapter(root=root).read_all()
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    assert before == after
    assert read_summaries(root)[CID].title == "Title"


def test_cache_rereads_only_changed_transcripts(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memstem.adapters.antigravity as mod

    path = write(root, CID, STEPS)
    adapter = AntigravityAdapter(root=root)
    calls: list[str] = []
    real = mod.read_conversation

    def counting(cid: str, p: Path, s: Any) -> Any:
        calls.append(cid)
        return real(cid, p, s)

    monkeypatch.setattr(mod, "read_conversation", counting)
    first = adapter.read_all()
    assert adapter.read_all() == first and calls == [CID]
    path.write_text(
        path.read_text() + json.dumps(user(9, "One more question about the gravy.")) + "\n"
    )
    (updated,) = adapter.read_all()
    assert calls == [CID, CID] and "gravy" in updated.body
    summaries(root, [(CID, "Renamed", '["file:///home/u"]', "")])  # a new title also re-reads
    assert adapter.read_all()[0].title == "Renamed" and len(calls) == 3


def test_pipeline_idempotent_update_and_provenance(root: Path, tmp_path: Path) -> None:
    summaries(root, [(CID, "Turkey", '["file:///home/u"]', "")])
    path = write(root, CID, STEPS)
    adapter = AntigravityAdapter(root=root)
    vault = Vault(tmp_path / "vault")
    index = Index(tmp_path / "index.db", dimensions=768)
    index.connect()
    try:
        pipeline = Pipeline(vault, index)
        first = pipeline.process(adapter.read_all()[0])
        assert first is not None
        assert first.path == Path(f"sessions/antigravity-{CID}.md")
        prov = first.frontmatter.provenance
        assert prov is not None and prov.model_dump()["antigravity"]["conversation_id"] == CID
        same = pipeline.process(adapter.read_all()[0])
        assert same is not None and same.id == first.id
        path.write_text(
            path.read_text()
            + json.dumps(user(9, "Remind me which smoker temperature we settled on for the bird."))
            + "\n"
            + json.dumps(reply(10, "We settled on 275 degrees until the breast reads 160."))
            + "\n"
        )
        updated = pipeline.process(adapter.read_all()[0])
        assert updated is not None and updated.id == first.id and updated.path == first.path
        assert "275 degrees" in vault.read(updated.path).body
        assert len(list((tmp_path / "vault" / "sessions").glob("*.md"))) == 1
    finally:
        index.close()


async def test_watch_polls_and_stops_cleanly(root: Path) -> None:
    adapter = AntigravityAdapter(root=root, poll_seconds=0.01)
    assert [r async for r in adapter.reconcile([])] == []
    write(root, CID, STEPS)
    watch = adapter.watch([])
    r = await asyncio.wait_for(anext(watch), 1)
    assert r.source == "antigravity" and adapter.watcher_alive() is True
    again = await asyncio.wait_for(anext(watch), 1)  # no cursor: every poll yields again
    assert again.ref == r.ref
    await watch.aclose()
    assert adapter.watcher_alive() is None


async def test_unreadable_summaries_marks_unhealthy_then_recovers(root: Path) -> None:
    write(root, CID, STEPS)
    (root / "conversation_summaries.db").write_text("this is not sqlite")
    adapter = AntigravityAdapter(root=root)
    assert [r async for r in adapter.reconcile([])] == []
    assert adapter._healthy is False
    (root / "conversation_summaries.db").unlink()
    assert len([r async for r in adapter.reconcile([])]) == 1 and adapter._healthy


def test_opt_in_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(vault_path=tmp_path / "vault")
    assert _build_antigravity_adapter(cfg) is None
    cfg.adapters.antigravity.enabled = True
    monkeypatch.setenv("HOME", str(tmp_path))
    adapter = _build_antigravity_adapter(cfg)
    assert adapter is not None and adapter.root == tmp_path / ".gemini/antigravity-cli"
    cfg.adapters.antigravity.root = tmp_path / "elsewhere"
    built = _build_antigravity_adapter(cfg)
    assert built is not None and built.root == tmp_path / "elsewhere"


def test_model_and_agent_tags_are_not_project_names() -> None:
    from memstem.hygiene.project_records import _is_project_tag

    assert not _is_project_tag("model:gemini-4-neon-high")
    assert not _is_project_tag("agent:antigravity")
