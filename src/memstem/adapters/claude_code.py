"""Claude Code session + instructions adapter.

Two ingestion paths:

1. **Session JSONLs** under `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` —
   each file is one conversation, folded into one `MemoryRecord` per
   session (type=session) with the chronological transcript.

   `<encoded-cwd>` names the directory the CLI was *launched* from, which
   is not necessarily what the session worked on. The project tag is
   derived from the per-entry `cwd` instead — see `_derive_project_dir`
   and ADR 0034.

2. **Instructions files** (e.g. `~/.claude/CLAUDE.md`, project-level
   CLAUDE.md, etc.) — passed in as `extra_files` to the constructor.
   Each becomes a single record tagged `instructions` so a search for
   "what does the global CLAUDE.md say about X" actually finds it.

3. **User skills** under `~/.claude/skills/<name>/SKILL.md` (ADR 0051) —
   one `type: skill` record each, tagged `agent:claude-code` so the vault
   path (`skills/claude-code/<slug>.md`) cannot collide with a Codex or
   OpenClaw skill of the same name. Only that one level is read, as Claude
   Code loads it (vendor skills synced into `skills/synced/…` are not the
   user's). Hidden folders and anything reached through a symlink are
   skipped: a symlinked skill is a copy of one kept
   elsewhere (usually an OpenClaw workspace) and is indexed from there. A
   skill whose `SKILL.md` is byte-identical to the Codex user skill of the
   same folder name is also skipped, because a tool that installs one skill
   for both clients (Pocket Code does) would otherwise index it twice.

For v0.1 the policy is "re-emit the full file on every change." The
consuming pipeline upserts by `ref`, so re-emits idempotently replace
the prior record. A future version can track per-line offsets to emit
incrementally for sessions — see PLAN step 5.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from memstem.adapters.base import Adapter, MemoryRecord
from memstem.adapters.codex import _markdown_to_record
from memstem.adapters.watching import WATCH_EVENT_FILTER
from memstem.core.frontmatter import load_post
from memstem.core.skipped import SKIPPED

logger = logging.getLogger(__name__)

H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def _extract_text(content: Any) -> str:
    """Pull plain text out of a Claude message content payload.

    Content is either a bare string or a list of typed blocks (`text`,
    `tool_use`, `tool_result`, etc.). Tool blocks are summarized so the
    transcript stays readable but doesn't pull in raw tool I/O blobs.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text", "")
            if isinstance(text, str) and text:
                parts.append(text)
        elif block_type == "tool_use":
            name = block.get("name", "tool")
            parts.append(f"[tool_use: {name}]")
        elif block_type == "tool_result":
            parts.append("[tool_result]")
    return "\n".join(parts)


def _format_turn(role: str, text: str) -> str:
    if not text.strip():
        return ""
    return f"**{role.title()}:** {text}"


def _file_mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()


def _extract_h1(body: str) -> str | None:
    match = H1_RE.search(body)
    return match.group(1).strip() if match else None


def _encode_cwd(cwd: str) -> str:
    """Encode an absolute path the way Claude Code names its session dirs."""
    return cwd.replace("/", "-")


def is_subagent_transcript(path: Path | str) -> bool:
    """True for a subagent / workflow-agent transcript (ADR 0046).

    Claude Code writes each subagent's transcript under
    ``<session>/subagents/`` (workflow agents under
    ``<session>/subagents/workflows/<wf>/``). Their entries carry the
    *parent's* ``sessionId``, so ingesting them mapped every subagent onto
    the parent's ``sessions/<id>.md`` and each re-emit displaced the other
    record — deleting its vectors and overwriting its markdown. The parent
    transcript already holds each subagent's final report, so they are
    skipped. The older workflow layout (``<encoded-cwd>/wf_<id>/``) too.
    """
    return any(part == "subagents" or part.startswith("wf_") for part in Path(path).parts)


def _bucket_dir(path: Path) -> str:
    """Return the encoded-launch-cwd directory for a session file.

    Claude Code lays sessions out as ``<root>/<encoded-cwd>/<uuid>.jsonl``,
    where ``<encoded-cwd>`` is the launch directory with ``/`` replaced by
    ``-`` — hence the leading dash. Subagent and workflow transcripts nest
    a level deeper (``<encoded-cwd>/subagents/agent-*.jsonl``,
    ``<encoded-cwd>/wf_<id>/...``), so walk up to the nearest
    dash-prefixed ancestor instead of trusting the immediate parent.
    """
    for parent in path.parents:
        if parent.name.startswith("-"):
            return parent.name
    return path.parent.name


PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "go.mod", "Cargo.toml")


def _is_project_root(path: str) -> bool:
    """True if `path` looks like the root of a single project."""
    try:
        return any(os.path.exists(os.path.join(path, marker)) for marker in PROJECT_MARKERS)
    except OSError:  # pragma: no cover - defensive
        return False


def _is_within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _derive_project_dir(bucket: str, cwd_counts: dict[str, int], cwd_last: dict[str, int]) -> str:
    """Pick the encoded project directory a session actually worked in.

    The launch directory is a poor project signal: an agent told to
    ``cd`` into a project still records the launch cwd on most entries,
    so every such session lands in one bucket (see ADR 0034). Entries
    carry a per-entry ``cwd``, so prefer directories the session moved
    into over the one it started in.

    Candidates are the recorded cwds that differ from the launch
    directory, ranked by entry count and broken by most-recent use.
    With no candidates — the session never left where it started, which
    is also the subagent/workflow case — fall back to the launch
    directory, preserving the previous behaviour.

    One exception keeps the common layout intact: when the launch
    directory is *itself* a project root, everything beneath it belongs
    to that project, so navigating into ``src/`` must not split the
    session off into its own tag. Directories under such a launch
    directory are therefore not candidates. A launch directory that is a
    plain hub — a home directory holding many projects — carries no
    marker, so its descendants stay eligible.
    """
    launch = next((cwd for cwd in cwd_counts if _encode_cwd(cwd) == bucket), None)
    launch_owns_subtree = launch is not None and _is_project_root(launch)

    candidates = {
        cwd: n
        for cwd, n in cwd_counts.items()
        if _encode_cwd(cwd) != bucket
        and not (launch_owns_subtree and launch is not None and _is_within(cwd, launch))
    }
    if not candidates:
        return bucket
    best = max(candidates, key=lambda cwd: (candidates[cwd], cwd_last[cwd]))
    return _encode_cwd(best)


def _instructions_record(path: Path, source_name: str = "claude-code") -> MemoryRecord | None:
    """Read a markdown instructions file as an `instructions`-tagged record."""
    if not path.is_file():
        return None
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

    body = post.content
    meta = dict(post.metadata)
    title_raw = meta.get("title")
    if isinstance(title_raw, str) and title_raw.strip():
        title = title_raw.strip()
    else:
        title = _extract_h1(body) or path.stem

    mtime = _file_mtime_iso(path)
    return MemoryRecord(
        source=source_name,
        ref=str(path),
        title=title,
        body=body,
        tags=["instructions"],
        metadata={
            "type": "memory",
            "created": str(meta.get("created") or mtime),
            "updated": mtime,
        },
    )


def _parse_session_file(path: Path) -> dict[str, Any] | None:
    """Parse a session JSONL into a summary dict, or None if unreadable."""
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("could not read %s: %s", path, exc)
        return None

    turns: list[str] = []
    title: str | None = None
    session_id: str | None = None
    first_timestamp: str | None = None
    last_timestamp: str | None = None
    sidechain: bool | None = None
    cwd_counts: dict[str, int] = {}
    cwd_last: dict[str, int] = {}

    for index, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            entry: dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        cwd = entry.get("cwd")
        if isinstance(cwd, str) and cwd:
            cwd_counts[cwd] = cwd_counts.get(cwd, 0) + 1
            cwd_last[cwd] = index

        ts = entry.get("timestamp")
        if isinstance(ts, str):
            if first_timestamp is None:
                first_timestamp = ts
            last_timestamp = ts
        sid = entry.get("sessionId")
        if isinstance(sid, str) and session_id is None:
            session_id = sid
        if sidechain is None and isinstance(entry.get("isSidechain"), bool):
            sidechain = entry["isSidechain"]

        entry_type = entry.get("type")
        if entry_type == "ai-title":
            candidate = entry.get("title") or entry.get("text")
            if isinstance(candidate, str) and candidate.strip():
                title = candidate.strip()
        elif entry_type in ("user", "assistant"):
            msg = entry.get("message")
            if not isinstance(msg, dict):
                continue
            text_payload = _extract_text(msg.get("content", ""))
            turn = _format_turn(entry_type, text_payload)
            if turn:
                turns.append(turn)

    if not session_id:
        session_id = path.stem
    if title is None and turns:
        for turn in turns:
            if turn.startswith("**User:**"):
                title = turn[len("**User:** ") :].splitlines()[0][:80].strip()
                break
    if not title:
        title = f"session {session_id[:8]}"

    return {
        "session_id": session_id,
        "sidechain": bool(sidechain),
        "title": title,
        "body": "\n\n".join(turns),
        "first_timestamp": first_timestamp,
        "last_timestamp": last_timestamp,
        "turn_count": len(turns),
        "cwd_counts": cwd_counts,
        "cwd_last": cwd_last,
    }


def _session_to_record(path: Path, source_name: str = "claude-code") -> MemoryRecord | None:
    if is_subagent_transcript(path):
        return None
    parsed = _parse_session_file(path)
    if parsed is None or parsed["sidechain"]:
        return None
    body = parsed["body"]
    if not isinstance(body, str) or not body.strip():
        return None

    project_dir = _derive_project_dir(
        _bucket_dir(path),
        parsed["cwd_counts"],
        parsed["cwd_last"],
    )
    tags = [project_dir.lstrip("-")] if project_dir.startswith("-") else []

    return MemoryRecord(
        source=source_name,
        ref=str(path),
        title=str(parsed["title"]),
        body=body,
        tags=tags,
        metadata={
            "type": "session",
            "session_id": parsed["session_id"],
            "created": parsed["first_timestamp"] or _file_mtime_iso(path),
            "updated": parsed["last_timestamp"] or _file_mtime_iso(path),
            "turn_count": parsed["turn_count"],
            "project": project_dir,
        },
    )


def _iter_jsonl_files(root: Path) -> Iterator[Path]:
    if not root.exists():
        return
    if root.is_file():
        if root.suffix == ".jsonl":
            yield root
        return
    for path in sorted(root.rglob("*.jsonl")):
        if path.is_file() and not is_subagent_transcript(path.relative_to(root)):
            yield path


SKILL_AGENT_TAG = "agent:claude-code"


def _is_plain_skill_path(skill_md: Path, skills_root: Path) -> bool:
    """True for exactly ``<root>/<name>/SKILL.md``, with no hidden folder or symlink.

    One level deep, as Claude Code itself loads user skills: deeper copies
    such as ``skills/synced/<id>/<name>/SKILL.md`` (vendor skills synced from
    the Claude apps, often several copies of each) are not the user's own.
    A symlinked folder or ``SKILL.md`` is a copy of a skill kept elsewhere.
    """
    try:
        rel = skill_md.relative_to(skills_root)
    except ValueError:
        return False
    if len(rel.parts) != 2 or rel.parts[1] != "SKILL.md" or rel.parts[0].startswith("."):
        return False
    node = skills_root
    for part in rel.parts:
        node = node / part
        if node.is_symlink():
            return False
    return True


def _iter_skill_files(root: Path) -> Iterator[Path]:
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/SKILL.md")):
        if path.is_file() and _is_plain_skill_path(path, root):
            yield path


def _duplicates_codex_skill(skill_md: Path, skills_root: Path, codex_roots: list[Path]) -> bool:
    """True when the Codex adapter indexes an identical copy of this skill.

    Only a plain (non-symlinked) Codex copy counts: the Codex adapter skips
    symlinked skills, and on some installs ``~/.codex/skills/<name>`` is a
    symlink *to* this very Claude Code skill, so skipping here too would
    leave the skill indexed nowhere.
    """
    try:
        rel = skill_md.relative_to(skills_root)
        mine = skill_md.read_bytes()
    except (ValueError, OSError):
        return False
    for root in codex_roots:
        other = root / rel
        try:
            if other.is_file() and _is_plain_skill_path(other, root) and other.read_bytes() == mine:
                return True
        except OSError:
            continue
    return False


def _skill_record(
    path: Path, skills_root: Path, codex_roots: list[Path], source_name: str = "claude-code"
) -> MemoryRecord | None:
    if _duplicates_codex_skill(path, skills_root, codex_roots):
        logger.debug("skipping %s: identical to the Codex skill of the same name", path)
        return None
    return _markdown_to_record(path, "skill", source_name, extra_tags=[SKILL_AGENT_TAG])


class _EventHandler(FileSystemEventHandler):
    """Coalesces rapid-fire file events via per-path debounce timers."""

    DEFAULT_DEBOUNCE_SECONDS = 30.0

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[Path],
        suffixes: tuple[str, ...] = (".jsonl",),
    ) -> None:
        super().__init__()
        self._loop = loop
        self._queue = queue
        self._suffixes = suffixes
        self._pending: dict[Path, asyncio.TimerHandle] = {}
        self._debounce_seconds = float(
            os.environ.get(
                "MEMSTEM_CLAUDE_CODE_WATCH_DEBOUNCE_SECONDS",
                str(self.DEFAULT_DEBOUNCE_SECONDS),
            )
        )

    def _enqueue(self, src: str) -> None:
        path = Path(src)
        if path.suffix not in self._suffixes or is_subagent_transcript(path):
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
        dest = getattr(event, "dest_path", None)
        if not event.is_directory and dest:
            self._enqueue(str(dest))


class ClaudeCodeAdapter(Adapter):
    """Reads Claude Code session JSONLs and instructions files."""

    name = "claude-code"

    def __init__(
        self,
        extra_files: list[Path] | None = None,
        *,
        skills_root: Path | None = None,
        codex_skills_roots: list[Path] | None = None,
    ) -> None:
        # Resolve once up front so equality checks during watch are reliable.
        self.extra_files = [Path(p).expanduser().resolve() for p in (extra_files or [])]
        # Not resolved: resolving would follow a symlinked root and make every
        # skill under it look like a plain path (ADR 0051 skips symlinks).
        self.skills_root = Path(skills_root).expanduser().absolute() if skills_root else None
        self.codex_skills_roots = [
            Path(p).expanduser().resolve() for p in (codex_skills_roots or [])
        ]

    async def reconcile(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        for root in paths:
            for path in _iter_jsonl_files(root):
                # A transcript can be many MB; parsing it is blocking file
                # I/O + CPU (json.loads per line). Run it in a worker thread
                # so a long reconcile doesn't pin the loop and stall
                # /search for the duration of one file's parse (issue #142
                # follow-up — the per-record pipeline write was already
                # offloaded, but this read+parse still ran inline).
                record = await asyncio.to_thread(_session_to_record, path, self.name)
                if record is not None:
                    yield record
        for extra in self.extra_files:
            instr = await asyncio.to_thread(_instructions_record, extra, self.name)
            if instr is not None:
                yield instr
        if self.skills_root is not None:
            for skill in _iter_skill_files(self.skills_root):
                rec = await asyncio.to_thread(
                    _skill_record, skill, self.skills_root, self.codex_skills_roots, self.name
                )
                if rec is not None:
                    yield rec

    async def watch(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        queue: asyncio.Queue[Path] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        observer = Observer()
        handler = _EventHandler(loop=loop, queue=queue, suffixes=(".jsonl", ".md"))

        for root in paths:
            if root.exists():
                observer.schedule(
                    handler, str(root), recursive=True, event_filter=WATCH_EVENT_FILTER
                )
        # Watch the parent dir of each extras file so we can pick up its changes.
        watched_parents: set[Path] = set()
        for extra in self.extra_files:
            if extra.parent.exists() and extra.parent not in watched_parents:
                observer.schedule(
                    handler, str(extra.parent), recursive=False, event_filter=WATCH_EVENT_FILTER
                )
                watched_parents.add(extra.parent)
        if self.skills_root is not None and self.skills_root.is_dir():
            observer.schedule(
                handler, str(self.skills_root), recursive=True, event_filter=WATCH_EVENT_FILTER
            )

        observer.start()
        self._observer = observer  # registered for watcher_alive() / health
        try:
            while True:
                changed = await queue.get()
                if not changed.is_file():
                    continue
                if (
                    self.skills_root is not None
                    and changed.name == "SKILL.md"
                    and _is_plain_skill_path(changed, self.skills_root)
                ):
                    rec = await asyncio.to_thread(
                        _skill_record, changed, self.skills_root, self.codex_skills_roots, self.name
                    )
                    if rec is not None:
                        yield rec
                    continue
                resolved = changed.resolve()

                if resolved.suffix == ".jsonl":
                    # Off the loop for the same reason as reconcile() above.
                    record = await asyncio.to_thread(_session_to_record, resolved, self.name)
                    if record is not None:
                        yield record
                    continue

                if resolved in self.extra_files:
                    instr = await asyncio.to_thread(_instructions_record, resolved, self.name)
                    if instr is not None:
                        yield instr
        finally:
            self._observer = None
            observer.stop()
            observer.join()


__all__ = ["ClaudeCodeAdapter"]
