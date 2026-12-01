"""OpenClaw / Ari filesystem adapter.

Reads markdown files belonging to one or more OpenClaw agent workspaces.
By convention each workspace has the layout:

    ~/<agent>/
      MEMORY.md             # always-loaded core
      CLAUDE.md             # per-agent operational rules
      memory/*.md           # daily logs + structured topics
      skills/<slug>/SKILL.md

`OpenClawWorkspace(path, tag)` configures one workspace; records emitted
from it get an `agent:<tag>` tag so cross-agent searches can filter or
group cleanly. `shared_files` cover agent-agnostic content like
HARD-RULES.md and get a `shared` tag instead.

Constructed with no workspaces, the adapter falls back to legacy "walk
every markdown file under each path you pass to reconcile/watch" mode —
this preserves the v0.1 behavior and keeps existing callers working.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from collections.abc import AsyncGenerator, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from memstem.adapters.base import Adapter, MemoryRecord
from memstem.adapters.openclaw_sqlite import (
    SessionSignature,
    database_fingerprint,
    discover_databases,
    read_database,
)
from memstem.adapters.plugin_skills import iter_plugin_skills
from memstem.adapters.trajectory import merge_transcripts
from memstem.adapters.watching import (
    WATCH_EVENT_FILTER,
    WatchSet,
    WatchTarget,
    iter_target_files,
    real_location,
)
from memstem.config import OpenClawWorkspace
from memstem.core.frontmatter import load_post
from memstem.core.skipped import SKIPPED

logger = logging.getLogger(__name__)

DAILY_FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
TRAJECTORY_SUFFIX = ".trajectory.jsonl"
#: What the watch handler accepts; used to queue files that were written
#: before a late watch was attached.
_WATCHED_FILE_GLOBS = ("*.md", f"*{TRAJECTORY_SUFFIX}")
H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def _classify_type(path: Path) -> str:
    if path.name == "SKILL.md":
        return "skill"
    if DAILY_FILENAME_RE.match(path.name):
        return "daily"
    return "memory"


def _extract_h1(body: str) -> str | None:
    match = H1_RE.search(body)
    return match.group(1).strip() if match else None


def _file_mtime_iso(path: Path) -> str:
    ts = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    return ts.isoformat()


def _file_to_record(path: Path, source_name: str) -> MemoryRecord | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("could not read %s: %s", path, exc)
        SKIPPED.record(path, exc, source=source_name, kind="unreadable")
        return None

    try:
        post, recovered = load_post(text)
    except Exception as exc:
        logger.warning("frontmatter parse failed for %s: %s", path, exc)
        SKIPPED.record(path, exc, source=source_name)
        return None
    if recovered:
        logger.info("frontmatter read leniently for %s (not valid YAML: %s)", path, recovered)
    SKIPPED.clear(path)

    meta = dict(post.metadata)
    body = post.content
    record_type = _classify_type(path)

    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        skill_name = meta.get("name") if record_type == "skill" else None
        fallback = (
            skill_name.strip()
            if isinstance(skill_name, str) and skill_name.strip()
            else path.parent.name
            if record_type == "skill"
            else path.stem
        )
        title = _extract_h1(body) or fallback

    raw_tags = meta.get("tags", [])
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []

    mtime_iso = _file_mtime_iso(path)
    created = meta.get("created") or mtime_iso
    updated = meta.get("updated") or mtime_iso

    metadata: dict[str, Any] = {
        "type": record_type,
        "created": str(created),
        "updated": str(updated),
        "raw_frontmatter": meta,
    }
    # ADR 0033: the filename date owns the daily slot, not mtime. `created`
    # above degrades to the file's mtime in UTC, which rolls into the next
    # day for any evening edit west of Greenwich.
    if record_type == "daily":
        metadata["daily_date"] = path.stem

    return MemoryRecord(
        source=source_name,
        ref=str(path),
        title=title.strip() if isinstance(title, str) else None,
        body=body,
        tags=tags,
        metadata=metadata,
    )


def _format_turn(role: str, text: str) -> str:
    if not text.strip():
        return ""
    return f"**{role.title()}:** {text}"


def _text_from_content(content: Any) -> str:
    """Flatten a message ``content`` (string or block list) to plain text.

    Only ``text`` blocks carry conversational content. ``thinking``,
    ``tool_use``, ``tool_result`` and encrypted reasoning blocks are
    operational and excluded.
    """
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            t = block.get("text")
            if isinstance(t, str) and t.strip():
                parts.append(t.strip())
    return "\n\n".join(parts).strip()


def _turns_from_snapshot(snapshot: list[Any]) -> list[str]:
    """Reconstruct user/assistant text turns from a ``messagesSnapshot``.

    The OpenClaw WS / control-UI path records conversation state here
    rather than in ``prompt.submitted.data.prompt`` (which on that path
    carries only empty heartbeat pulses). Tool results, compaction
    summaries and synthetic/empty turns are skipped.
    """
    turns: list[str] = []
    for msg in snapshot:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _text_from_content(msg.get("content"))
        if not text:
            continue
        turn = _format_turn(role, text)
        if turn and (not turns or turns[-1] != turn):
            turns.append(turn)
    return turns


def _parse_trajectory_file(path: Path) -> dict[str, Any] | None:
    """Parse an OpenClaw `*.trajectory.jsonl` into a transcript summary.

    Trajectory format is one JSON event per line. Two event types carry
    semantic conversation content:

    - ``prompt.submitted``: ``data.prompt`` is the user turn.
    - ``model.completed``: ``data.assistantTexts`` is a list of strings
      (the assistant's text responses), and ``data.messagesSnapshot``
      is the canonical conversation message list.

    The WS / control-UI path does not populate ``prompt.submitted``
    with real user text (only empty heartbeat pulses), so when a
    richer ``messagesSnapshot`` is present it is the authoritative
    source and supersedes the ``prompt.submitted`` reconstruction.

    Other events (tool calls, context compilation, session boundary
    markers) are skipped — they're operational metadata that adds
    nothing to a search index.
    """
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("could not read %s: %s", path, exc)
        return None

    return _parse_trajectory_lines(text.splitlines(), path.name.removesuffix(TRAJECTORY_SUFFIX))


def _parse_trajectory_lines(
    lines: Iterable[str], fallback_id: str, *, preserve_history: bool = False
) -> dict[str, Any]:
    """Shared event parser; native rolling windows also retain disjoint snapshots."""
    snapshot_history = ""
    turns: list[str] = []
    best_snapshot: list[Any] | None = None
    title: str | None = None
    session_id: str | None = None
    first_timestamp: str | None = None
    last_timestamp: str | None = None
    workspace_dir: str | None = None
    agent_id: str | None = None

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry: dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            if preserve_history:
                logger.warning("malformed OpenClaw trajectory event in session %s", fallback_id)
            continue
        if not isinstance(entry, dict):
            if preserve_history:
                logger.warning("non-object OpenClaw trajectory event in session %s", fallback_id)
            continue

        ts = entry.get("ts")
        if isinstance(ts, str):
            if first_timestamp is None:
                first_timestamp = ts
            last_timestamp = ts

        # Capture session metadata from the first session.started event.
        if session_id is None:
            sid = entry.get("sessionId") or entry.get("traceId")
            if isinstance(sid, str):
                session_id = sid
        if workspace_dir is None:
            wd = entry.get("workspaceDir")
            if isinstance(wd, str):
                workspace_dir = wd
        if agent_id is None:
            data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
            aid = data.get("agentId") if isinstance(data, dict) else None
            if isinstance(aid, str):
                agent_id = aid

        event_type = entry.get("type")
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}

        if event_type == "prompt.submitted":
            prompt = data.get("prompt") if isinstance(data, dict) else None
            if isinstance(prompt, str):
                turn = _format_turn("user", prompt)
                if turn:
                    turns.append(turn)
        elif event_type == "model.completed":
            assistant_texts = data.get("assistantTexts") if isinstance(data, dict) else None
            if isinstance(assistant_texts, list):
                joined = "\n\n".join(t for t in assistant_texts if isinstance(t, str) and t.strip())
                turn = _format_turn("assistant", joined)
                if turn:
                    turns.append(turn)
            snapshot = data.get("messagesSnapshot") if isinstance(data, dict) else None
            if preserve_history and isinstance(snapshot, list):
                snapshot_history = merge_transcripts(
                    snapshot_history,
                    "\n\n".join(
                        t
                        for t in _turns_from_snapshot(snapshot)
                        if t
                        not in ("**Assistant:** [Truncated]", "**User:** [OpenClaw heartbeat poll]")
                    ),
                )
            if isinstance(snapshot, list) and (
                best_snapshot is None or len(snapshot) > len(best_snapshot)
            ):
                best_snapshot = snapshot

    # messagesSnapshot is the canonical conversation. On the WS / control-UI
    # path prompt.submitted carries only empty heartbeats, so the snapshot
    # recovers the real turns the prompt.submitted pass missed.
    if best_snapshot is not None:
        snapshot_turns = _turns_from_snapshot(best_snapshot)
        if len(snapshot_turns) > len(turns):
            turns = snapshot_turns

    if not session_id:
        # Trajectory filenames are `<id>.trajectory.jsonl`; strip both suffixes.
        session_id = fallback_id

    if title is None and turns:
        for turn in turns:
            if turn.startswith("**User:**"):
                title = turn[len("**User:** ") :].splitlines()[0][:80].strip()
                break
    if not title:
        title = f"session {session_id[:8]}"

    return {
        "session_id": session_id,
        "title": title,
        "body": (
            merge_transcripts(snapshot_history, "\n\n".join(turns))
            if preserve_history
            else "\n\n".join(turns)
        ),
        "first_timestamp": first_timestamp,
        "last_timestamp": last_timestamp,
        "turn_count": len(turns),
        "workspace_dir": workspace_dir,
        "agent_id": agent_id,
    }


def _trajectory_to_record(
    path: Path,
    source_name: str = "openclaw",
    max_bytes: int = 0,
) -> MemoryRecord | None:
    if max_bytes:
        try:
            size = path.stat().st_size
        except OSError:
            return None
        if size > max_bytes:
            logger.warning(
                "skipping oversized trajectory %s (%d bytes > layout.max_trajectory_bytes %d);"
                " truncate/archive the file or raise the cap to ingest it",
                path,
                size,
                max_bytes,
            )
            return None
    parsed = _parse_trajectory_file(path)
    if parsed is None:
        return None
    body = parsed["body"]
    if not isinstance(body, str) or not body.strip():
        return None

    mtime = _file_mtime_iso(path)
    metadata: dict[str, Any] = {
        "type": "session",
        "session_id": parsed["session_id"],
        "created": parsed["first_timestamp"] or mtime,
        "updated": parsed["last_timestamp"] or mtime,
        "turn_count": parsed["turn_count"],
    }
    if parsed["workspace_dir"]:
        metadata["workspace_dir"] = parsed["workspace_dir"]
    if parsed["agent_id"]:
        metadata["agent_id"] = parsed["agent_id"]

    return MemoryRecord(
        source=source_name,
        ref=str(path),
        title=str(parsed["title"]),
        body=body,
        tags=[],
        metadata=metadata,
    )


def _iter_markdown_files(root: Path) -> Iterator[Path]:
    if not root.exists():
        return
    if root.is_file():
        if root.suffix == ".md":
            yield root
        return
    for path in sorted(root.rglob("*.md")):
        if path.is_file():
            yield path


def _iter_workspace_files(ws: OpenClawWorkspace) -> Iterator[tuple[Path, list[str]]]:
    """Yield `(file, extra_tags)` for the conventional locations in a workspace.

    Honors the workspace's ``layout`` overrides — e.g. an agent that keeps
    memories under ``notes/`` instead of ``memory/`` will iterate through
    ``notes/**/*.md``. Top-level ``MEMORY.md``/``CLAUDE.md`` paths are also
    layout-configurable; setting either to ``None`` skips that file entirely.

    Session trajectory JSONLs (``*.trajectory.jsonl``) under
    ``layout.session_dirs`` are NOT yielded here — the caller routes them
    through ``_trajectory_to_record`` instead of the markdown reader.

    extra_tags annotate the role of top-level files beyond the agent tag:
    `core` for MEMORY.md, `instructions` for CLAUDE.md.
    """
    base = ws.path
    if not base.is_dir():
        return

    layout = ws.layout

    if layout.memory_md is not None:
        memory_md = base / layout.memory_md
        if memory_md.is_file():
            yield (memory_md, ["core"])

    if layout.claude_md is not None:
        claude_md = base / layout.claude_md
        if claude_md.is_file():
            yield (claude_md, ["instructions"])

    for rel_path in layout.extra_files:
        extra = base / rel_path
        if extra.is_file():
            yield (extra, [])

    for rel_dir in layout.memory_dirs:
        memory_dir = base / rel_dir
        if memory_dir.is_dir():
            for f in sorted(memory_dir.rglob("*.md")):
                if f.is_file():
                    yield (f, [])

    for rel_dir in layout.skills_dirs:
        skills_dir = base / rel_dir
        if skills_dir.is_dir():
            for f in sorted(skills_dir.rglob("SKILL.md")):
                if f.is_file():
                    yield (f, [])


def _iter_workspace_trajectories(ws: OpenClawWorkspace) -> Iterator[Path]:
    """Yield ``*.trajectory.jsonl`` files from the workspace's session_dirs.

    Empty session_dirs (the default) yields nothing — trajectory ingestion
    is opt-in.
    """
    base = ws.path
    if not base.is_dir():
        return
    for rel_dir in ws.layout.session_dirs:
        session_dir = base / rel_dir
        if not session_dir.is_dir():
            continue
        for f in sorted(session_dir.rglob(f"*{TRAJECTORY_SUFFIX}")):
            if f.is_file():
                yield f


def _classify_workspace_path(path: Path, ws: OpenClawWorkspace) -> tuple[bool, list[str]]:
    """Return `(is_interesting, extra_tags)` for a path inside a workspace.

    Used by the watch loop to decide whether to emit a record on file change
    and to figure out the right role tags for top-level files. Mirrors the
    layout overrides used by ``_iter_workspace_files``.

    Trajectory JSONLs are matched here too but routed via the trajectory
    classifier — see ``_classify_trajectory_path``.
    """
    base = ws.path.resolve()
    try:
        path = path.resolve()
        path.relative_to(base)
    except (ValueError, OSError):
        return (False, [])

    layout = ws.layout

    if layout.memory_md is not None and path == (base / layout.memory_md).resolve():
        return (True, ["core"])
    if layout.claude_md is not None and path == (base / layout.claude_md).resolve():
        return (True, ["instructions"])

    for rel_path in layout.extra_files:
        try:
            if path == (base / rel_path).resolve():
                return (True, [])
        except OSError:
            continue

    if path.suffix == ".md":
        for rel_dir in layout.memory_dirs:
            memory_root = (base / rel_dir).resolve()
            if memory_root in path.parents:
                return (True, [])

    if path.name == "SKILL.md":
        for rel_dir in layout.skills_dirs:
            skills_root = (base / rel_dir).resolve()
            if skills_root in path.parents:
                return (True, [])

    return (False, [])


def _classify_trajectory_path(path: Path, ws: OpenClawWorkspace) -> bool:
    """Return True if `path` is a trajectory JSONL inside one of the
    workspace's `session_dirs`.

    Separate from `_classify_workspace_path` because trajectories use a
    different reader (``_trajectory_to_record``) instead of the markdown
    reader.
    """
    if not path.name.endswith(TRAJECTORY_SUFFIX):
        return False
    base = ws.path.resolve()
    try:
        path = path.resolve()
        path.relative_to(base)
    except (ValueError, OSError):
        return False
    for rel_dir in ws.layout.session_dirs:
        session_root = (base / rel_dir).resolve()
        if session_root in path.parents:
            return True
    return False


def _daily_scope_for(path: Path, ws: OpenClawWorkspace) -> str | None:
    """Sub-directory of a dated file, relative to the memory dir holding it.

    `YYYY-MM-DD.md` is not unique within a workspace — Ari alone keeps dated
    files in `memory/`, `memory/dreaming/{rem,light,deep}/` and
    `memory/voice-reviews/`. Without this the pipeline collapses them all
    into one `daily/<agent>/<date>.md` slot (ADR 0033). Returns None for a
    file sitting directly in a memory dir, so the main journal keeps its
    established path.
    """
    base = ws.path.resolve()
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for rel_dir in ws.layout.memory_dirs:
        try:
            memory_root = (base / rel_dir).resolve()
            relative = resolved.parent.relative_to(memory_root)
        except (ValueError, OSError):
            continue
        scope = relative.as_posix()
        return None if scope == "." else scope
    return None


def _apply_daily_scope(record: MemoryRecord, path: Path, ws: OpenClawWorkspace) -> MemoryRecord:
    """Stamp `daily_scope` on a daily record so its vault path is namespaced."""
    if record.metadata.get("type") != "daily":
        return record
    scope = _daily_scope_for(path, ws)
    if not scope:
        return record
    return record.model_copy(update={"metadata": {**record.metadata, "daily_scope": scope}})


def _apply_workspace_tags(record: MemoryRecord, ws_tag: str, extra_tags: list[str]) -> MemoryRecord:
    new_tags = [*record.tags, f"agent:{ws_tag}", *extra_tags]
    return record.model_copy(update={"tags": new_tags})


def _apply_shared_tag(record: MemoryRecord) -> MemoryRecord:
    return record.model_copy(update={"tags": [*record.tags, "shared"]})


class _EventHandler(FileSystemEventHandler):
    """Coalesces rapid-fire file events via per-path debounce timers.

    Active sessions and growing daily logs often save 20-50 times before
    quiescing; without debouncing, each save triggers a full re-read,
    re-chunk, and re-embed of the whole file. The debounce window collapses
    those bursts into one enqueue per file once writes settle.

    Override the default 30-second window via the
    ``MEMSTEM_WATCH_DEBOUNCE_SECONDS`` environment variable, read at
    instance construction. Setting it to 0 restores the previous
    fire-on-every-event behaviour (useful in tests).
    """

    DEFAULT_DEBOUNCE_SECONDS = 30.0

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[Path],
    ) -> None:
        super().__init__()
        self._loop = loop
        self._queue = queue
        self._pending: dict[Path, asyncio.TimerHandle] = {}
        self._debounce_seconds = float(
            os.environ.get(
                "MEMSTEM_WATCH_DEBOUNCE_SECONDS",
                str(self.DEFAULT_DEBOUNCE_SECONDS),
            )
        )

    def _enqueue(self, src: str) -> None:
        path = Path(src)
        # Markdown for memory/skill/instructions; *.trajectory.jsonl for
        # session trajectories (filtered further by _classify_*_path).
        if path.suffix != ".md" and not path.name.endswith(TRAJECTORY_SUFFIX):
            return
        if self._debounce_seconds <= 0:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, path)
            return
        self._loop.call_soon_threadsafe(self._schedule, path)

    def _schedule(self, path: Path) -> None:
        prior = self._pending.get(path)
        if prior is not None:
            prior.cancel()
        self._pending[path] = self._loop.call_later(self._debounce_seconds, self._fire, path)

    def _fire(self, path: Path) -> None:
        self._pending.pop(path, None)
        self._queue.put_nowait(path)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(str(event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(str(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and getattr(event, "dest_path", None):
            self._enqueue(str(event.dest_path))


class OpenClawAdapter(Adapter):
    """Reads OpenClaw markdown files into normalized `MemoryRecord` objects.

    Two modes:
    - **Workspace mode** (preferred): pass `workspaces=[...]` and optional
      `shared_files=[...]` to the constructor. Reconcile and watch then
      walk per-agent conventional layouts and tag accordingly.
    - **Legacy mode**: no constructor args; reconcile and watch use the
      `paths` argument as before, walking every markdown file. Kept for
      callers and tests that pre-date workspace mode.
    """

    name = "openclaw"

    def __init__(
        self,
        workspaces: list[OpenClawWorkspace] | None = None,
        shared_files: list[Path] | None = None,
    ) -> None:
        self.workspaces = list(workspaces) if workspaces else []
        self.shared_files = list(shared_files) if shared_files else []
        self._poll_fingerprints: dict[tuple[str, Path], object] = {}
        self._session_signatures: dict[tuple[str, Path], dict[str, SessionSignature]] = {}

    @property
    def _has_workspace_config(self) -> bool:
        return bool(self.workspaces or self.shared_files)

    def source_roots(self) -> list[Path]:
        """Each configured workspace dir is a root (ADR 0026); shared files
        are guarded by their containing directory."""
        roots = [Path(ws.path) for ws in self.workspaces]
        roots += [Path(f).parent for f in self.shared_files]
        for ws in self.workspaces:
            roots += [
                (ws.path / p).expanduser().resolve()
                for p in (*ws.layout.plugin_skill_roots, *ws.layout.plugin_skill_allowed_roots)
            ]
        return roots

    async def reconcile(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        if self._has_workspace_config:
            async for record in self._reconcile_workspaces():
                yield record
            return
        for root in paths:
            for path in _iter_markdown_files(root):
                legacy_record = _file_to_record(path, self.name)
                if legacy_record is not None:
                    yield legacy_record

    async def _reconcile_workspaces(self) -> AsyncGenerator[MemoryRecord, None]:
        seen: set[Path] = set()
        for ws in self.workspaces:
            files = list(_iter_workspace_files(ws))
            files.extend((p, []) for p in iter_plugin_skills(ws))
            for path, extra_tags in files:
                if path.name == "SKILL.md":
                    path = path.resolve()
                    if path in seen:
                        continue
                    seen.add(path)
                # Reading + frontmatter-parsing a file is blocking; offload
                # like _poll_external already does, so a big reconcile pass
                # doesn't stall /search on one file's read (issue #142).
                ws_record = await asyncio.to_thread(_file_to_record, path, self.name)
                if ws_record is None:
                    continue
                ws_record = _apply_daily_scope(ws_record, path, ws)
                yield _apply_workspace_tags(ws_record, ws.tag, extra_tags)
            for traj_path in _iter_workspace_trajectories(ws):
                traj_record = await asyncio.to_thread(
                    _trajectory_to_record, traj_path, self.name, ws.layout.max_trajectory_bytes
                )
                if traj_record is None:
                    continue
                yield _apply_workspace_tags(traj_record, ws.tag, [])
        async for native_record in self._poll_external(force=True):
            yield native_record
        for shared in self.shared_files:
            if not shared.is_file():
                continue
            shared_record = await asyncio.to_thread(_file_to_record, shared, self.name)
            if shared_record is None:
                continue
            yield _apply_shared_tag(shared_record)

    async def _poll_external(self, *, force: bool = False) -> AsyncGenerator[MemoryRecord, None]:
        for ws in self.workspaces:
            for db in await asyncio.to_thread(discover_databases, ws):
                key = (ws.tag, db)
                try:
                    fingerprint = database_fingerprint(db)
                    if not force and self._poll_fingerprints.get(key) == fingerprint:
                        continue
                    # Forced (reconcile) passes replay every session; live polls
                    # emit only sessions whose signature moved since the last pass.
                    known = None if force else self._session_signatures.get(key)
                    current: dict[str, SessionSignature] = {}
                    records = await asyncio.to_thread(
                        read_database, db, ws, known=known, signatures_out=current
                    )
                    for record in records:
                        yield record
                    self._session_signatures[key] = current
                    self._poll_fingerprints[key] = fingerprint
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("OpenClaw SQLite read failed for %s: %s", db, exc)
            if force:
                continue  # full reconcile already walked plugin files
            for path in await asyncio.to_thread(list, iter_plugin_skills(ws)):
                key = (ws.tag, path)
                try:
                    stat = path.stat()
                    skill_fingerprint = (
                        stat.st_ino,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    )
                    if self._poll_fingerprints.get(key) == skill_fingerprint:
                        continue
                    skill_record = await asyncio.to_thread(_file_to_record, path, self.name)
                    if skill_record is not None:
                        yield _apply_workspace_tags(skill_record, ws.tag, [])
                        self._poll_fingerprints[key] = skill_fingerprint
                except OSError as exc:
                    logger.warning("plugin skill read failed for %s: %s", path, exc)

    async def watch(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        queue: asyncio.Queue[Path] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        observer = Observer()
        handler = _EventHandler(loop=loop, queue=queue)

        watch_set = WatchSet(observer, handler)
        if self._has_workspace_config:
            watch_set.sync(self._watch_targets())
        else:
            # Legacy mode: the caller named the paths, so watch them as given.
            for root in paths:
                if root.exists():
                    observer.schedule(
                        handler, str(root), recursive=True, event_filter=WATCH_EVENT_FILTER
                    )
        observer.start()
        self._observer = observer  # registered for watcher_alive() / health
        try:
            interval = min(
                (ws.layout.trajectory_poll_seconds for ws in self.workspaces), default=30
            )
            deadline = loop.time()
            first_pass = True
            while True:
                if loop.time() >= deadline:
                    if self._has_workspace_config and not first_pass:
                        # A configured directory that appeared (or was
                        # replaced) since the last pass gets its watch now;
                        # files written before the watch existed produced no
                        # event, so they are queued by hand.
                        for path in await asyncio.to_thread(self._attach_new_watches, watch_set):
                            queue.put_nowait(path)
                    first_pass = False
                    async for record in self._poll_external():
                        yield record
                    deadline = loop.time() + interval
                try:
                    changed = await asyncio.wait_for(
                        queue.get(), timeout=max(0.001, deadline - loop.time())
                    )
                except TimeoutError:
                    continue
                if not changed.is_file():
                    continue
                async for record in self._records_for_changed_path(changed, paths):
                    yield record
        finally:
            self._observer = None
            observer.stop()
            observer.join()
            watch_set.close()

    def _attach_new_watches(self, watch_set: WatchSet) -> list[Path]:
        """Bring the watches in step with the plan; return files to read.

        Runs in a worker thread: attaching a recursive watch walks the
        directory, which must not hold up the event loop the HTTP and MCP
        servers share.
        """
        late: list[Path] = []
        for target in watch_set.sync(self._watch_targets()):
            logger.info("openclaw: now watching %s", target.path)
            late.extend(iter_target_files(target, _WATCHED_FILE_GLOBS))
        return late

    def _watch_targets(self) -> list[WatchTarget]:
        """The directories this adapter ingests from, and nothing above them.

        A workspace is usually much larger than what is read from it:
        source checkouts, ``node_modules``, runtime state. Watching the
        workspace root recursively puts a kernel watch on every one of
        those directories (ADR 0059), so the plan is built from the layout
        instead:

        * the directory holding each top-level file (``MEMORY.md``,
          ``CLAUDE.md``, ``extra_files``, shared files), not recursive;
        * each ``memory_dirs`` / ``skills_dirs`` / ``session_dirs`` entry,
          recursive.

        Directories that do not exist yet stay in the plan; ``WatchSet``
        attaches them when they appear.

        Symlinks are followed when the plan is built. A write through a
        link is reported where the file really is, and a recursive watch
        does not descend into a linked directory, so each entry is watched
        at its real location inside the workspace. That is also where the
        old whole-workspace watch saw those events, so record refs do not
        change. An entry that leads outside the workspace gets no watch:
        the path classifiers reject such files anyway.
        """
        targets: list[WatchTarget] = []
        for ws in self.workspaces:
            base = ws.path
            layout = ws.layout
            top_level = [layout.memory_md, layout.claude_md, *layout.extra_files]
            for rel_path in top_level:
                if rel_path is None:
                    continue
                listed_in = real_location(base, (base / rel_path).parent)
                stored_at = real_location(base, base / rel_path)
                for directory in (listed_in, stored_at.parent if stored_at else None):
                    if directory is not None:
                        targets.append(WatchTarget(path=directory, recursive=False))
            for rel_dir in (*layout.memory_dirs, *layout.skills_dirs, *layout.session_dirs):
                directory = real_location(base, base / rel_dir)
                if directory is not None:
                    targets.append(WatchTarget(path=directory, recursive=True))
        for shared in self.shared_files:
            targets.append(WatchTarget(path=shared.parent, recursive=False))
            stored_at = real_location(shared.parent, shared)
            if stored_at is not None:
                targets.append(WatchTarget(path=stored_at.parent, recursive=False))
        return targets

    async def _records_for_changed_path(
        self, changed: Path, fallback_paths: list[Path]
    ) -> AsyncGenerator[MemoryRecord, None]:
        # Every branch below reads + parses one file, which is blocking I/O;
        # offloaded to a worker thread for the same reason as
        # _reconcile_workspaces above.
        if not self._has_workspace_config:
            record = await asyncio.to_thread(_file_to_record, changed, self.name)
            if record is not None:
                yield record
            return

        for ws in self.workspaces:
            interesting, extra_tags = _classify_workspace_path(changed, ws)
            if interesting:
                record = await asyncio.to_thread(
                    _file_to_record,
                    changed.resolve() if changed.name == "SKILL.md" else changed,
                    self.name,
                )
                if record is not None:
                    record = _apply_daily_scope(record, changed, ws)
                    yield _apply_workspace_tags(record, ws.tag, extra_tags)
                return
            if _classify_trajectory_path(changed, ws):
                traj_record = await asyncio.to_thread(
                    _trajectory_to_record, changed, self.name, ws.layout.max_trajectory_bytes
                )
                if traj_record is not None:
                    yield _apply_workspace_tags(traj_record, ws.tag, [])
                return

        for shared in self.shared_files:
            try:
                if changed.resolve() == shared.resolve():
                    record = await asyncio.to_thread(_file_to_record, changed, self.name)
                    if record is not None:
                        yield _apply_shared_tag(record)
                    return
            except OSError:
                continue


__all__ = ["OpenClawAdapter"]
