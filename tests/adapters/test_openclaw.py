"""Tests for the OpenClaw filesystem adapter."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

import memstem.adapters.openclaw as openclaw_adapter
from memstem.adapters.base import MemoryRecord
from memstem.adapters.openclaw import (
    OpenClawAdapter,
    _classify_trajectory_path,
    _classify_type,
    _classify_workspace_path,
    _extract_h1,
    _file_to_record,
    _parse_trajectory_file,
    _trajectory_to_record,
)
from memstem.config import OpenClawLayout, OpenClawWorkspace


def _write(file: Path, content: str) -> Path:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    return file


async def _drain(stream: AsyncIterator[MemoryRecord]) -> list[MemoryRecord]:
    return [r async for r in stream]


class TestClassifyType:
    def test_skill_files(self, tmp_path: Path) -> None:
        assert _classify_type(tmp_path / "skills/email/SKILL.md") == "skill"

    def test_daily_files(self, tmp_path: Path) -> None:
        assert _classify_type(tmp_path / "memory/2026-04-25.md") == "daily"

    def test_memory_default(self, tmp_path: Path) -> None:
        assert _classify_type(tmp_path / "memory/people.md") == "memory"
        assert _classify_type(tmp_path / "MEMORY.md") == "memory"

    def test_almost_daily_filenames_dont_match(self, tmp_path: Path) -> None:
        # Has trailing junk → not a date.
        assert _classify_type(tmp_path / "2026-04-25-deploy.md") == "memory"


class TestExtractH1:
    def test_finds_first_h1(self) -> None:
        body = "# Title\n\nbody text"
        assert _extract_h1(body) == "Title"

    def test_returns_none_when_missing(self) -> None:
        assert _extract_h1("just body, no heading") is None

    def test_ignores_h2(self) -> None:
        body = "## Section\n\nbody"
        assert _extract_h1(body) is None

    def test_returns_first_when_multiple(self) -> None:
        body = "# First\n\nstuff\n\n# Second\n"
        assert _extract_h1(body) == "First"


class TestFileToRecord:
    def test_plain_markdown_uses_h1_as_title(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "people.md", "# People\n\nJordan runs Acme.\n")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.title == "People"
        assert record.body == "# People\n\nJordan runs Acme."
        assert record.metadata["type"] == "memory"
        assert record.source == "openclaw"
        assert record.ref == str(path)

    def test_falls_back_to_stem_when_no_h1(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "no-heading.md", "just some content")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.title == "no-heading"

    def test_uses_frontmatter_title_when_present(self, tmp_path: Path) -> None:
        path = _write(
            tmp_path / "with-fm.md",
            "---\ntitle: Frontmatter Title\ntags: [a, b]\n---\n\n# Body H1\n\nbody",
        )
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.title == "Frontmatter Title"
        assert record.tags == ["a", "b"]

    def test_skill_file_classified(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "skills/x/SKILL.md", "# X Skill\n")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.metadata["type"] == "skill"

    def test_daily_file_classified(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "memory/2026-04-25.md", "# 2026-04-25\n\nlog")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.metadata["type"] == "daily"

    def test_daily_record_carries_filename_date(self, tmp_path: Path) -> None:
        """ADR 0033 — the slot date must not depend on mtime."""
        path = _write(tmp_path / "memory/2026-04-25.md", "# 2026-04-25\n\nlog")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert record.metadata["daily_date"] == "2026-04-25"

    def test_non_daily_record_has_no_daily_date(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "memory/people.md", "# People")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert "daily_date" not in record.metadata

    def test_unreadable_file_returns_none(self, tmp_path: Path) -> None:
        # Path doesn't exist
        record = _file_to_record(tmp_path / "missing.md", "openclaw")
        assert record is None

    def test_metadata_records_mtime(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "ts.md", "body")
        record = _file_to_record(path, "openclaw")
        assert record is not None
        assert "T" in record.metadata["created"]
        assert "T" in record.metadata["updated"]


class TestReconcile:
    async def test_yields_all_markdown_files(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory/a.md", "# A")
        _write(tmp_path / "memory/b.md", "# B")
        _write(tmp_path / "skills/s1/SKILL.md", "# S1")
        _write(tmp_path / "memory/notes.txt", "ignored, wrong suffix")

        records = await _drain(OpenClawAdapter().reconcile([tmp_path]))
        titles = sorted(r.title or "" for r in records)
        assert titles == ["A", "B", "S1"]

    async def test_classifies_each_record(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory/people.md", "# People")
        _write(tmp_path / "memory/2026-04-25.md", "# Daily")
        _write(tmp_path / "skills/email/SKILL.md", "# Email Skill")

        records = await _drain(OpenClawAdapter().reconcile([tmp_path]))
        types = sorted(r.metadata["type"] for r in records)
        assert types == ["daily", "memory", "skill"]

    async def test_skips_missing_paths(self, tmp_path: Path) -> None:
        records = await _drain(OpenClawAdapter().reconcile([tmp_path / "nope"]))
        assert records == []

    async def test_handles_explicit_file_path(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "single.md", "# Single")
        records = await _drain(OpenClawAdapter().reconcile([path]))
        assert len(records) == 1
        assert records[0].title == "Single"


class TestWatch:
    async def test_picks_up_new_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Disable the debounce window so the test doesn't have to wait for it.
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        adapter = OpenClawAdapter()
        watcher = adapter.watch([tmp_path])

        async def grab_first() -> MemoryRecord:
            return await watcher.__anext__()

        task = asyncio.create_task(grab_first())
        # Give watchdog a beat to register the inotify watch before writing.
        await asyncio.sleep(0.1)
        _write(tmp_path / "new.md", "# Watched\n\nbody")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.title == "Watched"
        assert record.source == "openclaw"


class TestDailyScope:
    """ADR 0033 — dated files outside the memory root get their own namespace."""

    async def test_reconcile_scopes_dated_subdirectory_files(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "atlas"
        _write(ws_root / "memory/2026-04-15.md", "# 2026-04-15\n\nthe real journal")
        _write(ws_root / "memory/dreaming/rem/2026-04-15.md", "# 2026-04-15\n\nrem artifact")
        _write(ws_root / "memory/voice-reviews/2026-04-15.md", "# 2026-04-15\n\ncall review")
        ws = OpenClawWorkspace(path=ws_root, tag="atlas")

        records = await _drain(OpenClawAdapter(workspaces=[ws]).reconcile([]))
        scopes = {r.ref: r.metadata.get("daily_scope") for r in records}

        assert scopes[str(ws_root / "memory/2026-04-15.md")] is None
        assert scopes[str(ws_root / "memory/dreaming/rem/2026-04-15.md")] == "dreaming/rem"
        assert scopes[str(ws_root / "memory/voice-reviews/2026-04-15.md")] == "voice-reviews"

    async def test_non_daily_files_get_no_scope(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "atlas"
        _write(ws_root / "memory/dreaming/rem/notes.md", "# Notes")
        ws = OpenClawWorkspace(path=ws_root, tag="atlas")

        records = await _drain(OpenClawAdapter(workspaces=[ws]).reconcile([]))
        assert len(records) == 1
        assert "daily_scope" not in records[0].metadata


class TestClassifyWorkspacePath:
    def test_memory_md(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas").mkdir()
        interesting, extra = _classify_workspace_path(tmp_path / "atlas" / "MEMORY.md", ws)
        assert interesting is True
        assert extra == ["core"]

    def test_claude_md(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas").mkdir()
        interesting, extra = _classify_workspace_path(tmp_path / "atlas" / "CLAUDE.md", ws)
        assert interesting is True
        assert extra == ["instructions"]

    def test_memory_subdir_file(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas" / "memory").mkdir(parents=True)
        interesting, extra = _classify_workspace_path(
            tmp_path / "atlas" / "memory" / "people.md", ws
        )
        assert interesting is True
        assert extra == []

    def test_skill_md(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas" / "skills" / "deploy").mkdir(parents=True)
        interesting, extra = _classify_workspace_path(
            tmp_path / "atlas" / "skills" / "deploy" / "SKILL.md", ws
        )
        assert interesting is True
        assert extra == []

    def test_random_file_in_workspace_ignored(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas").mkdir()
        interesting, _ = _classify_workspace_path(tmp_path / "atlas" / "openclaw.json", ws)
        assert interesting is False

    def test_extra_files_recognized(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "atlas",
            tag="atlas",
            layout=OpenClawLayout(extra_files=["SOUL.md", "USER.md"]),
        )
        (tmp_path / "atlas").mkdir()
        interesting, extra = _classify_workspace_path(tmp_path / "atlas" / "SOUL.md", ws)
        assert interesting is True
        assert extra == []
        interesting, extra = _classify_workspace_path(tmp_path / "atlas" / "USER.md", ws)
        assert interesting is True
        assert extra == []

    def test_extra_files_path_not_listed_ignored(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "atlas",
            tag="atlas",
            layout=OpenClawLayout(extra_files=["SOUL.md"]),
        )
        (tmp_path / "atlas").mkdir()
        # AGENTS.md isn't listed → should not be picked up as a top-level extra.
        interesting, _ = _classify_workspace_path(tmp_path / "atlas" / "AGENTS.md", ws)
        assert interesting is False

    def test_path_outside_workspace(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        (tmp_path / "atlas").mkdir()
        interesting, _ = _classify_workspace_path(tmp_path / "elsewhere.md", ws)
        assert interesting is False


class TestWorkspaceMode:
    def _seed_workspace(self, root: Path, agent: str) -> Path:
        ws_root = root / agent
        _write(ws_root / "MEMORY.md", "# Core for " + agent)
        _write(ws_root / "CLAUDE.md", "# How " + agent + " operates")
        _write(ws_root / "memory" / "people.md", "# People\n\nJordan")
        _write(ws_root / "memory" / "2026-04-25.md", "# Daily 2026-04-25\n\nlog")
        _write(ws_root / "skills" / "deploy" / "SKILL.md", "# Deploy skill")
        return ws_root

    async def test_emits_records_per_workspace_with_agent_tag(self, tmp_path: Path) -> None:
        atlas_root = self._seed_workspace(tmp_path, "atlas")
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))
        # 5 files: MEMORY.md, CLAUDE.md, 2 memory/, 1 skill
        assert len(records) == 5
        for r in records:
            assert "agent:atlas" in r.tags

    async def test_memory_md_gets_core_tag(self, tmp_path: Path) -> None:
        atlas_root = self._seed_workspace(tmp_path, "atlas")
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))
        memory_md = next(r for r in records if r.ref.endswith("MEMORY.md"))
        assert "core" in memory_md.tags
        assert "agent:atlas" in memory_md.tags

    async def test_claude_md_gets_instructions_tag(self, tmp_path: Path) -> None:
        atlas_root = self._seed_workspace(tmp_path, "atlas")
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))
        claude_md = next(r for r in records if r.ref.endswith("CLAUDE.md"))
        assert "instructions" in claude_md.tags

    async def test_multi_agent_records_tagged_distinctly(self, tmp_path: Path) -> None:
        self._seed_workspace(tmp_path, "atlas")
        self._seed_workspace(tmp_path, "vega")
        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas"),
                OpenClawWorkspace(path=tmp_path / "vega", tag="vega"),
            ]
        )
        records = await _drain(adapter.reconcile([]))
        atlas_only = [r for r in records if "agent:atlas" in r.tags]
        vega_only = [r for r in records if "agent:vega" in r.tags]
        assert len(atlas_only) == 5
        assert len(vega_only) == 5
        # No record should carry both agent tags.
        for r in records:
            agent_tags = [t for t in r.tags if t.startswith("agent:")]
            assert len(agent_tags) == 1

    async def test_shared_files_get_shared_tag(self, tmp_path: Path) -> None:
        rules = _write(tmp_path / "HARD-RULES.md", "# Hard Rules\n\ncontent")
        adapter = OpenClawAdapter(shared_files=[rules])
        records = await _drain(adapter.reconcile([]))
        assert len(records) == 1
        assert "shared" in records[0].tags
        assert not any(t.startswith("agent:") for t in records[0].tags)

    async def test_missing_shared_file_silently_skipped(self, tmp_path: Path) -> None:
        adapter = OpenClawAdapter(shared_files=[tmp_path / "missing.md"])
        records = await _drain(adapter.reconcile([]))
        assert records == []

    async def test_missing_workspace_silently_skipped(self, tmp_path: Path) -> None:
        adapter = OpenClawAdapter(
            workspaces=[OpenClawWorkspace(path=tmp_path / "nonexistent", tag="ghost")]
        )
        records = await _drain(adapter.reconcile([]))
        assert records == []

    async def test_legacy_mode_still_works(self, tmp_path: Path) -> None:
        # No workspace config → reconcile should walk the path argument.
        _write(tmp_path / "memory" / "a.md", "# A")
        records = await _drain(OpenClawAdapter().reconcile([tmp_path]))
        assert len(records) == 1
        assert "agent:" not in " ".join(records[0].tags or [""])


class TestWorkspaceLayout:
    """Per-workspace layout overrides for non-canonical OpenClaw setups."""

    async def test_custom_memory_dir(self, tmp_path: Path) -> None:
        # Workspace keeps memories under `notes/`, not `memory/`.
        ws_root = tmp_path / "custom"
        _write(ws_root / "MEMORY.md", "# core")
        _write(ws_root / "notes" / "fact.md", "# Fact")
        # Decoy under the default memory/ dir — should NOT be picked up.
        _write(ws_root / "memory" / "should-be-skipped.md", "# decoy")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="custom",
                    layout=OpenClawLayout(memory_dirs=["notes"]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        refs = {r.ref for r in records}
        assert str(ws_root / "notes" / "fact.md") in refs
        assert str(ws_root / "memory" / "should-be-skipped.md") not in refs

    async def test_skip_memory_md(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "custom"
        _write(ws_root / "MEMORY.md", "# would normally be ingested")
        _write(ws_root / "memory" / "ok.md", "# ok")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="custom",
                    layout=OpenClawLayout(memory_md=None),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        refs = {r.ref for r in records}
        assert str(ws_root / "MEMORY.md") not in refs
        assert str(ws_root / "memory" / "ok.md") in refs

    async def test_skip_skills(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "custom"
        _write(ws_root / "MEMORY.md", "# core")
        _write(ws_root / "skills" / "deploy" / "SKILL.md", "# skill")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="custom",
                    layout=OpenClawLayout(skills_dirs=[]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        assert all(not r.ref.endswith("SKILL.md") for r in records)

    async def test_multiple_memory_dirs(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "custom"
        _write(ws_root / "memory" / "a.md", "# A")
        _write(ws_root / "notes" / "b.md", "# B")
        _write(ws_root / "logs" / "c.md", "# C")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="custom",
                    layout=OpenClawLayout(memory_dirs=["memory", "notes", "logs"]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        refs = {r.ref for r in records}
        assert str(ws_root / "memory" / "a.md") in refs
        assert str(ws_root / "notes" / "b.md") in refs
        assert str(ws_root / "logs" / "c.md") in refs

    async def test_default_layout_unchanged(self, tmp_path: Path) -> None:
        # Constructing OpenClawWorkspace without `layout=` should preserve
        # the canonical behavior — important for backwards compat.
        ws_root = tmp_path / "atlas"
        _write(ws_root / "MEMORY.md", "# core")
        _write(ws_root / "CLAUDE.md", "# rules")
        _write(ws_root / "memory" / "people.md", "# people")
        _write(ws_root / "skills" / "x" / "SKILL.md", "# skill")

        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=ws_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))
        assert len(records) == 4

    async def test_extra_files_ingested_with_agent_tag(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "atlas"
        _write(ws_root / "MEMORY.md", "# core")
        _write(ws_root / "SOUL.md", "# Soul\n\nIdentity content")
        _write(ws_root / "USER.md", "# User\n\nOperator profile")
        # Decoy top-level file not listed in extra_files.
        _write(ws_root / "AGENTS.md", "# Agents\n\nshould not be ingested")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="atlas",
                    layout=OpenClawLayout(extra_files=["SOUL.md", "USER.md"]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        refs = {r.ref for r in records}
        assert str(ws_root / "SOUL.md") in refs
        assert str(ws_root / "USER.md") in refs
        assert str(ws_root / "AGENTS.md") not in refs
        # Tagged with the workspace's agent tag, not `shared`.
        soul = next(r for r in records if r.ref.endswith("SOUL.md"))
        assert "agent:atlas" in soul.tags
        assert "shared" not in soul.tags

    async def test_extra_files_missing_silently_skipped(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "atlas"
        _write(ws_root / "MEMORY.md", "# core")

        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="atlas",
                    layout=OpenClawLayout(extra_files=["NONEXISTENT.md"]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        # MEMORY.md present, NONEXISTENT.md not — no crash, just one record.
        assert len(records) == 1
        assert records[0].ref.endswith("MEMORY.md")

    def test_classify_path_honors_custom_memory_dir(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "x",
            tag="x",
            layout=OpenClawLayout(memory_dirs=["notes"]),
        )
        (tmp_path / "x" / "notes").mkdir(parents=True)
        notes_file = tmp_path / "x" / "notes" / "a.md"
        notes_file.write_text("# A")
        decoy = tmp_path / "x" / "memory" / "b.md"
        decoy.parent.mkdir(parents=True)
        decoy.write_text("# B")

        is_int, _ = _classify_workspace_path(notes_file, ws)
        assert is_int is True
        is_int, _ = _classify_workspace_path(decoy, ws)
        assert is_int is False


class TestTrajectoryParser:
    """Parse OpenClaw `*.trajectory.jsonl` files into session records."""

    @staticmethod
    def _write_trajectory(path: Path, events: list[dict[str, Any]]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        return path

    def test_parses_user_and_assistant_turns(self, tmp_path: Path) -> None:
        traj = self._write_trajectory(
            tmp_path / "abc123.trajectory.jsonl",
            [
                {
                    "type": "session.started",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "sessionId": "abc123",
                    "workspaceDir": "/home/user/atlas",
                    "data": {"agentId": "main"},
                },
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:01.000Z",
                    "data": {"prompt": "Hello, can you help?"},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:02.000Z",
                    "data": {"assistantTexts": ["Sure — what do you need?"]},
                },
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:05.000Z",
                    "data": {"prompt": "Test the parser."},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:06.000Z",
                    "data": {"assistantTexts": ["Done."]},
                },
                {"type": "session.ended", "ts": "2026-04-26T23:00:07.000Z", "data": {}},
            ],
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert parsed["session_id"] == "abc123"
        assert parsed["turn_count"] == 4
        assert "**User:** Hello, can you help?" in parsed["body"]
        assert "**Assistant:** Sure — what do you need?" in parsed["body"]
        assert "**User:** Test the parser." in parsed["body"]
        assert "**Assistant:** Done." in parsed["body"]
        assert parsed["title"] == "Hello, can you help?"
        assert parsed["first_timestamp"] == "2026-04-26T23:00:00.000Z"
        assert parsed["last_timestamp"] == "2026-04-26T23:00:07.000Z"
        assert parsed["workspace_dir"] == "/home/user/atlas"
        assert parsed["agent_id"] == "main"

    def test_ws_path_recovers_turns_from_messages_snapshot(self, tmp_path: Path) -> None:
        # WS / control-UI path: prompt.submitted carries only empty heartbeat
        # pulses; the real conversation lives in model.completed.messagesSnapshot.
        traj = self._write_trajectory(
            tmp_path / "ws.trajectory.jsonl",
            [
                {
                    "type": "session.started",
                    "ts": "2026-05-16T10:00:00.000Z",
                    "sessionId": "ws01",
                    "data": {"agentId": "main"},
                },
                {
                    "type": "prompt.submitted",
                    "ts": "2026-05-16T10:13:00.000Z",
                    "source": "runtime",
                    "data": {"prompt": ""},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-05-16T10:43:00.000Z",
                    "data": {
                        "assistantTexts": [],
                        "messagesSnapshot": [
                            {
                                "role": "user",
                                "content": [{"type": "text", "text": "Build me a NinjaUp report."}],
                            },
                            {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "secret reasoning"},
                                    {"type": "text", "text": "Done — report created."},
                                ],
                            },
                            {"role": "toolResult", "content": [{"type": "text", "text": "noise"}]},
                        ],
                    },
                },
            ],
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert "**User:** Build me a NinjaUp report." in parsed["body"]
        assert "**Assistant:** Done — report created." in parsed["body"]
        assert "secret reasoning" not in parsed["body"]
        assert "noise" not in parsed["body"]
        assert parsed["title"] == "Build me a NinjaUp report."
        assert parsed["turn_count"] == 2

    def test_skips_operational_events(self, tmp_path: Path) -> None:
        # context.compiled, trace.artifacts, openclaw, etc. should not contribute turns.
        traj = self._write_trajectory(
            tmp_path / "x.trajectory.jsonl",
            [
                {
                    "type": "context.compiled",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "data": {"systemPrompt": "long system prompt content"},
                },
                {
                    "type": "trace.artifacts",
                    "ts": "2026-04-26T23:00:00.001Z",
                    "data": {"items": ["a", "b", "c"]},
                },
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:01.000Z",
                    "data": {"prompt": "real user turn"},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:02.000Z",
                    "data": {"assistantTexts": ["real assistant turn"]},
                },
            ],
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert parsed["turn_count"] == 2

    def test_empty_assistant_texts_skipped(self, tmp_path: Path) -> None:
        traj = self._write_trajectory(
            tmp_path / "x.trajectory.jsonl",
            [
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "data": {"prompt": "hi"},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:01.000Z",
                    "data": {"assistantTexts": []},
                },
            ],
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert parsed["turn_count"] == 1

    def test_session_id_falls_back_to_filename(self, tmp_path: Path) -> None:
        # No sessionId/traceId in any event → derive from filename stem.
        traj = self._write_trajectory(
            tmp_path / "deadbeef.trajectory.jsonl",
            [
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "data": {"prompt": "hi"},
                },
            ],
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert parsed["session_id"] == "deadbeef"

    def test_malformed_lines_skipped(self, tmp_path: Path) -> None:
        traj = tmp_path / "x.trajectory.jsonl"
        traj.write_text(
            "not json\n"
            '{"type":"prompt.submitted","ts":"2026-04-26T23:00:00.000Z","data":{"prompt":"hi"}}\n'
            "{ bad json\n"
            '{"type":"model.completed","ts":"2026-04-26T23:00:01.000Z","data":{"assistantTexts":["ok"]}}\n',
            encoding="utf-8",
        )
        parsed = _parse_trajectory_file(traj)
        assert parsed is not None
        assert parsed["turn_count"] == 2

    def test_record_carries_session_metadata(self, tmp_path: Path) -> None:
        traj = self._write_trajectory(
            tmp_path / "abc.trajectory.jsonl",
            [
                {
                    "type": "session.started",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "sessionId": "abc-session",
                    "workspaceDir": "/x",
                    "data": {"agentId": "main"},
                },
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:01.000Z",
                    "data": {"prompt": "first prompt"},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:02.000Z",
                    "data": {"assistantTexts": ["resp"]},
                },
            ],
        )
        record = _trajectory_to_record(traj)
        assert record is not None
        assert record.metadata["type"] == "session"
        assert record.metadata["session_id"] == "abc-session"
        assert record.metadata["turn_count"] == 2
        assert record.metadata["workspace_dir"] == "/x"
        assert record.metadata["agent_id"] == "main"
        assert record.title == "first prompt"

    def test_empty_trajectory_returns_none(self, tmp_path: Path) -> None:
        traj = tmp_path / "x.trajectory.jsonl"
        traj.write_text("", encoding="utf-8")
        record = _trajectory_to_record(traj)
        assert record is None

    def test_only_operational_events_returns_none(self, tmp_path: Path) -> None:
        # No prompt.submitted or model.completed → no turns → no record.
        traj = self._write_trajectory(
            tmp_path / "x.trajectory.jsonl",
            [
                {"type": "session.started", "ts": "2026-04-26T23:00:00.000Z"},
                {"type": "session.ended", "ts": "2026-04-26T23:00:01.000Z"},
            ],
        )
        record = _trajectory_to_record(traj)
        assert record is None


class TestTrajectoryClassification:
    def test_classifies_trajectory_inside_session_dir(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "atlas",
            tag="atlas",
            layout=OpenClawLayout(session_dirs=["agents/main/sessions"]),
        )
        traj = tmp_path / "atlas" / "agents" / "main" / "sessions" / "x.trajectory.jsonl"
        traj.parent.mkdir(parents=True)
        traj.write_text("")
        assert _classify_trajectory_path(traj, ws) is True

    def test_rejects_md_file(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "atlas",
            tag="atlas",
            layout=OpenClawLayout(session_dirs=["agents/main/sessions"]),
        )
        md = tmp_path / "atlas" / "agents" / "main" / "sessions" / "note.md"
        md.parent.mkdir(parents=True)
        md.write_text("# note")
        assert _classify_trajectory_path(md, ws) is False

    def test_rejects_trajectory_outside_session_dirs(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(
            path=tmp_path / "atlas",
            tag="atlas",
            layout=OpenClawLayout(session_dirs=["agents/main/sessions"]),
        )
        # Trajectory file but in a different directory than configured.
        traj = tmp_path / "atlas" / "elsewhere" / "x.trajectory.jsonl"
        traj.parent.mkdir(parents=True)
        traj.write_text("")
        assert _classify_trajectory_path(traj, ws) is False

    def test_default_session_dirs_empty_means_no_match(self, tmp_path: Path) -> None:
        ws = OpenClawWorkspace(path=tmp_path / "atlas", tag="atlas")
        traj = tmp_path / "atlas" / "agents" / "main" / "sessions" / "x.trajectory.jsonl"
        traj.parent.mkdir(parents=True)
        traj.write_text("")
        # With default empty session_dirs, the trajectory is invisible.
        assert _classify_trajectory_path(traj, ws) is False


class TestWorkspaceTrajectoryReconcile:
    @staticmethod
    def _write_trajectory(path: Path, events: list[dict[str, Any]]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        return path

    async def test_emits_trajectory_records_with_agent_tag(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "atlas"
        _write(ws_root / "MEMORY.md", "# core")
        self._write_trajectory(
            ws_root / "agents" / "main" / "sessions" / "abc.trajectory.jsonl",
            [
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "data": {"prompt": "hello"},
                },
                {
                    "type": "model.completed",
                    "ts": "2026-04-26T23:00:01.000Z",
                    "data": {"assistantTexts": ["hi"]},
                },
            ],
        )
        adapter = OpenClawAdapter(
            workspaces=[
                OpenClawWorkspace(
                    path=ws_root,
                    tag="atlas",
                    layout=OpenClawLayout(session_dirs=["agents/main/sessions"]),
                )
            ]
        )
        records = await _drain(adapter.reconcile([]))
        # 1 MEMORY.md + 1 trajectory
        assert len(records) == 2
        traj_record = next(r for r in records if r.metadata.get("type") == "session")
        assert "agent:atlas" in traj_record.tags
        assert "**User:** hello" in traj_record.body
        assert "**Assistant:** hi" in traj_record.body

    async def test_default_layout_skips_trajectories(self, tmp_path: Path) -> None:
        # Without session_dirs configured, trajectory files are not ingested
        # — even if they exist on disk.
        ws_root = tmp_path / "atlas"
        _write(ws_root / "MEMORY.md", "# core")
        self._write_trajectory(
            ws_root / "agents" / "main" / "sessions" / "abc.trajectory.jsonl",
            [
                {
                    "type": "prompt.submitted",
                    "ts": "2026-04-26T23:00:00.000Z",
                    "data": {"prompt": "hello"},
                },
            ],
        )
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=ws_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))
        assert len(records) == 1
        assert records[0].metadata.get("type") != "session"


class TestWorkspaceWatch:
    async def test_picks_up_memory_md_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        atlas_root = tmp_path / "atlas"
        atlas_root.mkdir()
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        watcher = adapter.watch([])

        async def grab_first() -> MemoryRecord:
            return await watcher.__anext__()

        task = asyncio.create_task(grab_first())
        await asyncio.sleep(0.1)
        _write(atlas_root / "MEMORY.md", "# Core\n\nbody")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert "agent:atlas" in record.tags
        assert "core" in record.tags

    async def test_ignores_unrelated_files_in_workspace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        atlas_root = tmp_path / "atlas"
        atlas_root.mkdir()
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        watcher = adapter.watch([])

        async def grab_first() -> MemoryRecord:
            return await watcher.__anext__()

        task = asyncio.create_task(grab_first())
        await asyncio.sleep(0.1)
        # Write an unrelated file first, then a real one. Only the real one should arrive.
        _write(atlas_root / "notes.txt", "irrelevant")  # not .md
        _write(atlas_root / "openclaw.json", "{}")
        await asyncio.sleep(0.1)
        _write(atlas_root / "MEMORY.md", "# Core")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        # The first record we receive should be MEMORY.md.
        assert record.ref.endswith("MEMORY.md")


class TestWatchScope:
    """ADR 0059 — watch the directories that are ingested, not the workspace."""

    @staticmethod
    def _workspace(root: Path, **layout: Any) -> OpenClawWorkspace:
        return OpenClawWorkspace(path=root, tag="atlas", layout=OpenClawLayout(**layout))

    def test_plan_never_watches_the_workspace_recursively(self, tmp_path: Path) -> None:
        from memstem.adapters.watching import WatchTarget, collapse_targets

        ws_root = tmp_path / "atlas"
        ws = self._workspace(
            ws_root,
            session_dirs=["agents/main/sessions"],
            extra_files=["SOUL.md", "docs/RULES.md"],
        )
        shared = tmp_path / "shared" / "HARD-RULES.md"
        adapter = OpenClawAdapter(workspaces=[ws], shared_files=[shared])

        plan = collapse_targets(adapter._watch_targets())
        assert WatchTarget(ws_root, recursive=True) not in plan
        assert set(plan) == {
            WatchTarget(ws_root, recursive=False),
            WatchTarget(ws_root / "docs", recursive=False),
            WatchTarget(ws_root / "memory", recursive=True),
            WatchTarget(ws_root / "skills", recursive=True),
            WatchTarget(ws_root / "agents/main/sessions", recursive=True),
            WatchTarget(tmp_path / "shared", recursive=False),
        }

    def test_plan_for_a_skills_only_workspace(self, tmp_path: Path) -> None:
        from memstem.adapters.watching import WatchTarget, collapse_targets

        ws_root = tmp_path / "feed"
        ws = self._workspace(
            ws_root,
            memory_md=None,
            claude_md=None,
            memory_dirs=["projects"],
            skills_dirs=["skills"],
        )
        plan = collapse_targets(OpenClawAdapter(workspaces=[ws])._watch_targets())
        assert set(plan) == {
            WatchTarget(ws_root / "projects", recursive=True),
            WatchTarget(ws_root / "skills", recursive=True),
        }

    async def test_unrelated_trees_get_no_watch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        (ws_root / "memory").mkdir(parents=True)
        (ws_root / "projects/app/node_modules/pkg").mkdir(parents=True)
        adapter = OpenClawAdapter(workspaces=[self._workspace(ws_root)])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        try:
            watched = {(w.path, w.is_recursive) for w in adapter._observer._watches}
            assert watched == {(str(ws_root), False), (str(ws_root / "memory"), True)}
            _write(ws_root / "memory/topic.md", "# Topic")
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.title == "Topic"

    async def test_picks_up_a_skill_in_a_new_subdirectory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        (ws_root / "skills").mkdir(parents=True)
        adapter = OpenClawAdapter(workspaces=[self._workspace(ws_root)])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        (ws_root / "skills/email").mkdir()
        await asyncio.sleep(0.3)  # let the recursive watch reach the new directory
        _write(ws_root / "skills/email/SKILL.md", "# Email Skill")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.ref.endswith("skills/email/SKILL.md")
        assert record.metadata["type"] == "skill"

    async def test_picks_up_a_file_moved_into_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Editors and sync tools write a temporary file and rename it; the
        # event filter must keep move events.
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        (ws_root / "memory").mkdir(parents=True)
        adapter = OpenClawAdapter(workspaces=[self._workspace(ws_root)])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        staged = _write(ws_root / "memory/.topic.tmp", "# Renamed\n\nbody")
        staged.rename(ws_root / "memory/topic.md")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.title == "Renamed"

    async def test_directory_created_after_start_is_watched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A feed whose skills directory does not exist yet: the file written
        # together with the directory is read on the next pass, and later
        # files arrive as ordinary events.
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "feed"
        ws_root.mkdir()
        ws = self._workspace(
            ws_root, memory_md=None, claude_md=None, memory_dirs=[], trajectory_poll_seconds=0.2
        )
        adapter = OpenClawAdapter(workspaces=[ws])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.3)
        _write(ws_root / "skills/first/SKILL.md", "# First Skill")
        try:
            first = await asyncio.wait_for(task, timeout=5.0)
            assert first.ref.endswith("skills/first/SKILL.md")
            assert (str(ws_root / "skills"), True) in {
                (w.path, w.is_recursive) for w in adapter._observer._watches
            }
            (ws_root / "skills/second").mkdir()
            await asyncio.sleep(0.3)
            _write(ws_root / "skills/second/SKILL.md", "# Second Skill")
            second = await asyncio.wait_for(watcher.__anext__(), timeout=5.0)
        finally:
            await watcher.aclose()
        assert second.ref.endswith("skills/second/SKILL.md")

    def test_plan_follows_links_inside_the_workspace(self, tmp_path: Path) -> None:
        from memstem.adapters.watching import WatchTarget, collapse_targets

        ws_root = tmp_path / "atlas"
        (ws_root / "data/memory").mkdir(parents=True)
        (ws_root / "notes").mkdir()
        (ws_root / "memory").symlink_to("data/memory")
        _write(ws_root / "notes/MEMORY.md", "# Core")
        (ws_root / "MEMORY.md").symlink_to("notes/MEMORY.md")
        (tmp_path / "elsewhere").mkdir()
        (ws_root / "skills").symlink_to(tmp_path / "elsewhere")

        plan = collapse_targets(
            OpenClawAdapter(workspaces=[self._workspace(ws_root)])._watch_targets()
        )
        assert set(plan) == {
            WatchTarget(ws_root, recursive=False),  # MEMORY.md (the link) and CLAUDE.md
            WatchTarget(ws_root / "notes", recursive=False),  # where MEMORY.md is stored
            WatchTarget(ws_root / "data/memory", recursive=True),
            # skills leads outside the workspace: files there are never
            # accepted by the path classifier, so it gets no watch.
        }

    async def test_top_level_file_behind_a_link_is_ingested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A write through a link is reported in the directory that holds
        # the real file, not in the one that holds the link.
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        _write(ws_root / "notes/MEMORY.md", "# Core\n\nv1")
        (ws_root / "MEMORY.md").symlink_to("notes/MEMORY.md")
        adapter = OpenClawAdapter(workspaces=[self._workspace(ws_root)])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        (ws_root / "MEMORY.md").write_text("# Core\n\nv2")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert "core" in record.tags
        assert "v2" in record.body

    async def test_file_directly_inside_a_linked_directory_is_ingested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # watchdog 7.0 does not follow a link given as the watch path, so
        # the watch has to be put on the real directory.
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        (ws_root / "data/memory").mkdir(parents=True)
        (ws_root / "memory").symlink_to("data/memory")
        adapter = OpenClawAdapter(workspaces=[self._workspace(ws_root)])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        _write(ws_root / "memory/topic.md", "# Linked Topic")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.title == "Linked Topic"
        assert record.ref == str(ws_root / "data/memory/topic.md")

    async def test_directory_replaced_while_running_is_watched_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``rm -r memory && mkdir memory`` (a restore, a re-clone): the old
        # watch died with the old directory, and the new directory usually
        # gets the same inode number.
        import shutil

        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        ws_root = tmp_path / "atlas"
        (ws_root / "memory").mkdir(parents=True)
        ws = self._workspace(
            ws_root, memory_md=None, claude_md=None, skills_dirs=[], trajectory_poll_seconds=0.2
        )
        adapter = OpenClawAdapter(workspaces=[ws])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.3)
        shutil.rmtree(ws_root / "memory")
        (ws_root / "memory").mkdir()
        await asyncio.sleep(0.6)  # at least one poll tick
        _write(ws_root / "memory/topic.md", "# After Restore")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert record.title == "After Restore"

    async def test_shared_file_is_watched_without_its_siblings_subtrees(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        shared_dir = tmp_path / "shared"
        (shared_dir / "big/tree").mkdir(parents=True)
        shared = shared_dir / "HARD-RULES.md"
        adapter = OpenClawAdapter(shared_files=[shared])
        watcher = adapter.watch([])
        task = asyncio.create_task(watcher.__anext__())
        await asyncio.sleep(0.2)
        try:
            watched = {(w.path, w.is_recursive) for w in adapter._observer._watches}
            assert watched == {(str(shared_dir), False)}
            _write(shared, "# Hard Rules")
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()
        assert "shared" in record.tags


class TestTrajectorySizeCap:
    """Oversized trajectory files are skipped, not parsed (ADR 0035)."""

    @staticmethod
    def _write_small_trajectory(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        events = [
            {
                "type": "session.started",
                "ts": "2026-04-26T23:00:00.000Z",
                "sessionId": "cap123",
                "workspaceDir": "/home/user/atlas",
                "data": {"agentId": "main"},
            },
            {
                "type": "prompt.submitted",
                "ts": "2026-04-26T23:00:01.000Z",
                "data": {"prompt": "hello"},
            },
            {
                "type": "model.completed",
                "ts": "2026-04-26T23:00:02.000Z",
                "data": {"assistantTexts": ["hi there"]},
            },
        ]
        with path.open("w", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        return path

    def test_oversized_file_skipped_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        traj = self._write_small_trajectory(tmp_path / "cap123.trajectory.jsonl")
        with caplog.at_level("WARNING"):
            record = _trajectory_to_record(traj, max_bytes=10)
        assert record is None
        assert any("oversized trajectory" in m for m in caplog.messages)

    def test_under_cap_and_uncapped_files_ingest(self, tmp_path: Path) -> None:
        traj = self._write_small_trajectory(tmp_path / "cap123.trajectory.jsonl")
        assert _trajectory_to_record(traj, max_bytes=1024 * 1024) is not None
        assert _trajectory_to_record(traj, max_bytes=0) is not None

    def test_layout_default_cap_is_64mib(self) -> None:
        from memstem.config import OpenClawLayout

        assert OpenClawLayout().max_trajectory_bytes == 64 * 1024 * 1024


class TestParsesOffEventLoop:
    """Reading + frontmatter-parsing a file is blocking; a big workspace
    scan running it inline on the event loop would stall the daemon's
    HTTP/MCP server the same way claude_code's transcript parse did (see
    that adapter's TestParsesOffEventLoop). reconcile() and watch() now
    run each file's read in a worker thread via ``asyncio.to_thread``.
    """

    async def test_reconcile_file_to_record_runs_in_worker_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop_thread = threading.current_thread()
        seen: list[threading.Thread] = []
        original = openclaw_adapter._file_to_record

        def spy(path: Path, source_name: str) -> MemoryRecord | None:
            seen.append(threading.current_thread())
            return original(path, source_name)

        monkeypatch.setattr(openclaw_adapter, "_file_to_record", spy)

        atlas_root = tmp_path / "atlas"
        _write(atlas_root / "MEMORY.md", "# Core")
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        records = await _drain(adapter.reconcile([]))

        assert len(records) == 1
        assert seen and all(t is not loop_thread for t in seen)

    async def test_watch_file_to_record_runs_in_worker_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_WATCH_DEBOUNCE_SECONDS", "0")
        loop_thread = threading.current_thread()
        seen: list[threading.Thread] = []
        original = openclaw_adapter._file_to_record

        def spy(path: Path, source_name: str) -> MemoryRecord | None:
            seen.append(threading.current_thread())
            return original(path, source_name)

        monkeypatch.setattr(openclaw_adapter, "_file_to_record", spy)

        atlas_root = tmp_path / "atlas"
        atlas_root.mkdir()
        adapter = OpenClawAdapter(workspaces=[OpenClawWorkspace(path=atlas_root, tag="atlas")])
        watcher = adapter.watch([])

        async def grab_first() -> MemoryRecord:
            return await watcher.__anext__()

        task = asyncio.create_task(grab_first())
        await asyncio.sleep(0.1)
        _write(atlas_root / "MEMORY.md", "# Core\n\nbody")
        try:
            record = await asyncio.wait_for(task, timeout=5.0)
        finally:
            await watcher.aclose()

        assert record.ref.endswith("MEMORY.md")
        assert seen and all(t is not loop_thread for t in seen)
