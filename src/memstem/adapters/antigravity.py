"""Read-only Antigravity CLI conversations (ADR 0060).

Google's Antigravity CLI (``agy``) keeps each conversation in
``~/.gemini/antigravity-cli``: the authoritative store is a per-conversation
SQLite file whose steps are opaque protobuf blobs, but ``agy`` also writes a
plain JSONL transcript of every step to
``brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl``
(``transcript.jsonl`` is the same steps with long fields truncated). Titles,
workspaces and the parent of a subagent conversation live in
``conversation_summaries.db``.

This adapter reads only those files, never writes under the Antigravity
directory, and never starts ``agy``. It keeps what the person typed (the
``<USER_REQUEST>`` block of each user step) and the model's visible replies,
with the model that actually answered. Reasoning, tool calls, tool output and
system messages are dropped, as for OpenCode (ADR 0055).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from memstem.adapters.base import Adapter, MemoryRecord
from memstem.adapters.codex import _slugify_cwd

logger = logging.getLogger(__name__)

SOURCE = "antigravity"
TRANSCRIPT_DIR = Path(".system_generated/logs")
TRANSCRIPTS = ("transcript_full.jsonl", "transcript.jsonl")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_BLOCK = re.compile(r"<([A-Z_]+)>.*?</\1>", re.S)


@dataclass(frozen=True)
class Summary:
    """One row of ``conversation_summaries.db`` (only the fields we use)."""

    title: str
    workspaces: tuple[str, ...]
    parent: str


def _workspace_paths(raw: Any) -> tuple[str, ...]:
    """``'["file:///home/u/proj"]'`` -> ``("/home/u/proj",)``; anything odd -> ``()``."""
    try:
        uris = json.loads(raw) if isinstance(raw, str) and raw else []
    except ValueError:
        return ()
    out: list[str] = []
    for uri in uris if isinstance(uris, list) else []:
        if isinstance(uri, str) and uri.startswith("file://"):
            path = unquote(urlparse(uri).path)
            if path:
                out.append(path)
    return tuple(out)


def read_summaries(root: Path) -> dict[str, Summary]:
    """Titles, workspaces and parents by conversation id. Missing or unreadable -> ``{}``.

    Opened with ``mode=ro`` (never ``immutable=1``) so committed WAL content is
    seen while ``agy`` is running; ``query_only`` guards against any write.
    """
    path = root / "conversation_summaries.db"
    if not path.is_file():
        return {}
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        db.execute("PRAGMA query_only = ON")
        rows = db.execute(
            "SELECT conversation_id, title, workspace_uris, parent_conversation_id "
            "FROM conversation_summaries"
        ).fetchall()
    finally:
        db.close()
    out: dict[str, Summary] = {}
    for cid, title, workspaces, parent in rows:
        if isinstance(cid, str) and cid:
            out[cid] = Summary(
                title=title if isinstance(title, str) else "",
                workspaces=_workspace_paths(workspaces),
                parent=parent if isinstance(parent, str) else "",
            )
    return out


def transcript_path(conversation_dir: Path) -> Path | None:
    """The fullest transcript ``agy`` wrote for a conversation, if any."""
    for name in TRANSCRIPTS:
        candidate = conversation_dir / TRANSCRIPT_DIR / name
        if candidate.is_file():
            return candidate
    return None


def user_text(content: str) -> str:
    """What the person typed: the ``<USER_REQUEST>`` block, without agy's metadata blocks."""
    found = _REQUEST.search(content)
    if found:
        return found.group(1).strip()
    return _BLOCK.sub("", content).strip()


def _when(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC).isoformat()
    except ValueError:
        return None


def read_conversation(
    conversation_id: str,
    path: Path,
    summary: Summary | None,
) -> MemoryRecord | None:
    """One transcript -> one session record, or ``None`` when nobody typed anything.

    Raises ``ValueError`` when a complete line is not a JSON object; a partial
    final line (``agy`` mid-write) is ignored and picked up on the next poll.
    """
    turns: list[str] = []
    models: list[str] = []
    first_user = ""
    created: str | None = None
    updated: str | None = None
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        lines = fh.read().split("\n")
    complete, tail = lines[:-1], lines[-1]
    for n, line in enumerate([*complete, tail]):
        if not line.strip():
            continue
        try:
            step = json.loads(line)
        except ValueError:
            if n == len(complete):  # unterminated last line: still being written
                break
            raise
        if not isinstance(step, dict):
            raise ValueError("Antigravity step is not an object")
        when = _when(step.get("created_at"))
        created = created or when
        updated = when or updated
        kind, status, content = step.get("type"), step.get("status"), step.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if kind == "USER_INPUT" and step.get("source") == "USER_EXPLICIT":
            text = user_text(content)
            if text:
                turns.append(f"**User:** {text}")
                first_user = first_user or text
        elif kind == "PLANNER_RESPONSE" and status == "DONE":
            model = step.get("model")
            label = "**Assistant:**"
            if isinstance(model, str) and model:
                label += f" [{model}]"
                if model not in models:
                    models.append(model)
            else:
                label += " [model unknown]"
            turns.append(f"{label} {content.strip()}")
    if not first_user:
        return None
    workspaces = summary.workspaces if summary else ()
    cwd = workspaces[0] if workspaces else ""
    title = (summary.title if summary and summary.title else "") or first_user.splitlines()[0]
    tags = ["agent:antigravity", _slugify_cwd(cwd), *(f"model:{m}" for m in models)]
    return MemoryRecord(
        source=SOURCE,
        ref=str(path),
        title=title[:160],
        body="\n\n".join(turns),
        tags=[t for t in tags if t],
        metadata={
            "type": "session",
            "session_id": f"antigravity-{conversation_id}",
            **({"created": created} if created else {}),
            **({"updated": updated} if updated else {}),
            SOURCE: {
                "conversation_id": conversation_id,
                "title": summary.title if summary else "",
                "workspaces": list(workspaces),
                "models": models,
            },
        },
    )


class AntigravityAdapter(Adapter):
    """Polls ``agy``'s transcripts. Opt-in per vault (ADR 0060)."""

    name = SOURCE

    def __init__(
        self,
        *,
        root: Path,
        poll_seconds: float = 60,
        excluded_directories: list[Path] | None = None,
        include_subagents: bool = False,
        max_transcript_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        self.root = root.expanduser().resolve()
        self.poll_seconds = poll_seconds
        self.excluded_directories = [p.expanduser().resolve() for p in (excluded_directories or [])]
        self.include_subagents = include_subagents
        self.max_transcript_bytes = max_transcript_bytes
        # Parsed records keyed by transcript path and (mtime_ns, size, summary): an unchanged
        # transcript is not re-read every poll. This is a read cache, not a cursor: every poll
        # still yields every record, and the daemon's skip_unchanged drain decides what to
        # write, so a failed write is retried on the next poll exactly as for OpenCode.
        self._cache: dict[Path, tuple[tuple[int, int, Summary | None], MemoryRecord | None]] = {}
        self._watching = False
        self._healthy = True

    def source_roots(self) -> list[Path]:
        return [self.root / "brain"]

    def watcher_alive(self) -> bool | None:
        return self._healthy if self._watching else None

    def _excluded(self, summary: Summary | None) -> bool:
        for workspace in summary.workspaces if summary else ():
            path = Path(workspace).expanduser().resolve()
            if any(path.is_relative_to(p) for p in self.excluded_directories):
                return True
        return False

    def read_all(self) -> list[MemoryRecord]:
        """Every capturable conversation, oldest transcript first. Never writes to the source."""
        brain = self.root / "brain"
        if not brain.is_dir():
            return []
        summaries = read_summaries(self.root)
        found: list[tuple[int, MemoryRecord]] = []
        seen: set[Path] = set()
        for conversation_dir in brain.iterdir():
            cid = conversation_dir.name
            if not _UUID.match(cid) or not conversation_dir.is_dir():
                continue
            summary = summaries.get(cid)
            if summary and summary.parent and not self.include_subagents:
                continue
            if self._excluded(summary):
                continue
            path = transcript_path(conversation_dir)
            if path is None:
                continue
            seen.add(path)
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size > self.max_transcript_bytes:
                logger.warning("Antigravity conversation %s exceeds byte limit; skipped", cid)
                continue
            key = (st.st_mtime_ns, st.st_size, summary)
            cached = self._cache.get(path)
            if cached is not None and cached[0] == key:
                record = cached[1]
            else:
                try:
                    record = read_conversation(cid, path, summary)
                except (OSError, ValueError, TypeError):
                    logger.warning("Unreadable Antigravity conversation %s; will retry", cid)
                    continue
                self._cache[path] = (key, record)
            if record is not None:
                found.append((st.st_mtime_ns, record))
        for gone in set(self._cache) - seen:
            del self._cache[gone]
        return [r for _, r in sorted(found, key=lambda item: item[0])]

    async def reconcile(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        try:
            records = await asyncio.to_thread(self.read_all)
            self._healthy = True
        except (OSError, sqlite3.Error):
            self._healthy = False
            logger.exception("Cannot read Antigravity conversations in %s; will retry", self.root)
            return
        for record in records:
            yield record

    async def watch(self, paths: list[Path]) -> AsyncGenerator[MemoryRecord, None]:
        self._watching = True
        try:
            while True:
                async for record in self.reconcile(paths):
                    yield record
                await asyncio.sleep(self.poll_seconds)
        finally:
            self._watching = False
