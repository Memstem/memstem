"""Record → Memory ingestion pipeline.

Adapters emit `MemoryRecord` objects describing what they saw on disk.
The pipeline turns each record into a canonical `Memory`: writes the
markdown file, upserts the index, and (if an embedder is configured)
chunks the body, embeds each chunk, and stores the vectors.

Identity is stable per `(source, ref)`. We store the mapping from a
record's source ref to its assigned memory id in a small SQLite table
so that re-emits of the same record (which adapters do on file change)
update the same Memory instead of creating duplicates.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from memstem.adapters.base import MemoryRecord
from memstem.adapters.trajectory import merge_transcripts
from memstem.core.dedup import (
    increment_seen_count,
    normalized_body_hash,
    record_body_hash,
)
from memstem.core.extraction import NoiseAction, noise_filter
from memstem.core.frontmatter import Frontmatter, MemoryType, coerce
from memstem.core.importance_seed import compute_seed
from memstem.core.index import Index, body_hash
from memstem.core.storage import Memory, MemoryNotFoundError, Vault

logger = logging.getLogger(__name__)


def _ensure_record_map(db: sqlite3.Connection) -> None:
    """Idempotently create the `record_map` table for source-ref → id lookup."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS record_map (
            source TEXT NOT NULL,
            ref TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            PRIMARY KEY (source, ref)
        )
        """
    )


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


_AUTHORED_TYPES = frozenset({MemoryType.MEMORY, MemoryType.SKILL, MemoryType.DAILY})


def _noise_expiry_kind(fm: Frontmatter) -> str | None:
    """The noise-filter kind that set ``fm.valid_to`` (ADR 0058), or ``None``."""
    if fm.provenance is None:
        return None
    kind = fm.provenance.model_dump().get("noise_expiry")
    return kind if isinstance(kind, str) and kind else None


def _is_authored_type(record: MemoryRecord) -> bool:
    """True if the record's resolved type is an authored, user-deletable file
    type (memory/skill/daily) — ADR 0026. Keeps a session/derived body-hash
    collision from attaching its ref to an authored memory in the dedup path."""
    try:
        return coerce(record.metadata or {}).type in _AUTHORED_TYPES
    except Exception:  # coercion never raises in practice; default permissive
        return True


def _is_session_type(record: MemoryRecord) -> bool:
    """True if the record resolves to a ``session`` (ADR 0053 retirement scope)."""
    try:
        return coerce(record.metadata or {}).type == MemoryType.SESSION
    except Exception:
        return False


def _agent_tag(record: MemoryRecord) -> str | None:
    """Extract `agent:<tag>` from record tags, returning the tag or None.

    Used to disambiguate paths for skills and daily logs, which would
    otherwise collide across agents (every agent has a 2026-04-26 daily
    log; many agents share skill names like "deploy" or "voice-sms").
    """
    for tag in record.tags:
        if tag.startswith("agent:"):
            stripped = tag[len("agent:") :].strip()
            if stripped:
                return stripped
    return None


_DAILY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _daily_date(fm: Frontmatter, record: MemoryRecord) -> str:
    """Date component of a daily log's vault path (ADR 0033).

    The source *filename* is authoritative — `fm.created` falls back to the
    file's mtime in UTC, so an agent in a western timezone appending to
    `2026-02-01.md` in the evening stamps `2026-02-02` and silently
    overwrites the next day's log. Adapters that classify a record as daily
    supply the filename date; anything else keeps the legacy derivation.
    """
    supplied = record.metadata.get("daily_date")
    if isinstance(supplied, str) and _DAILY_DATE_RE.match(supplied):
        return supplied
    return fm.created.date().isoformat()


def _daily_scope(record: MemoryRecord) -> str | None:
    """Sub-namespace for a daily log, or None for the agent's main journal.

    `YYYY-MM-DD.md` is not unique inside a workspace — dated files also live
    under `memory/dreaming/rem/`, `memory/voice-reviews/`, and friends. The
    adapter reports the source's directory relative to the memory dir it was
    found under; we validate it here so a malformed adapter can't escape
    `daily/`.
    """
    scope = record.metadata.get("daily_scope")
    if not isinstance(scope, str) or not scope.strip():
        return None
    segments = [seg for seg in scope.split("/") if seg]
    if not segments:
        return None
    for seg in segments:
        if seg in (".", "..") or seg.startswith("_") or "\\" in seg or ":" in seg:
            return None
    return "/".join(segments)


def _path_for_memory(fm: Frontmatter, record: MemoryRecord) -> Path:
    agent = _agent_tag(record)
    if fm.type is MemoryType.SKILL:
        slug_source = fm.title or str(fm.id)
        slug = slug_source.lower().replace(" ", "-")[:64]
        if agent:
            return Path(f"skills/{agent}/{slug}.md")
        return Path(f"skills/{slug}.md")
    if fm.type is MemoryType.SESSION:
        session_id = record.metadata.get("session_id") or str(fm.id)
        return Path(f"sessions/{session_id}.md")
    if fm.type is MemoryType.DAILY:
        parts = ["daily"]
        if agent:
            parts.append(agent)
        scope = _daily_scope(record)
        if scope:
            parts.append(scope)
        parts.append(f"{_daily_date(fm, record)}.md")
        return Path("/".join(parts))
    if agent:
        return Path(f"memories/{record.source}/{agent}/{fm.id}.md")
    return Path(f"memories/{record.source}/{fm.id}.md")


class Pipeline:
    """Convert adapter `MemoryRecord` objects into canonical `Memory` writes."""

    def __init__(
        self,
        vault: Vault,
        index: Index,
        embedding_signature: str = "",
        boot_echo_hashes: frozenset[str] | None = None,
        openclaw_scheduled_session_ttl_days: int | None = None,
    ) -> None:
        self.vault = vault
        self.index = index
        self.embedding_signature = embedding_signature
        self.boot_echo_hashes = boot_echo_hashes
        self.openclaw_scheduled_session_ttl_days = openclaw_scheduled_session_ttl_days
        _ensure_record_map(self.index.db)

    def process(self, record: MemoryRecord) -> Memory | None:
        """Persist one record as a canonical Memory; idempotent for re-emits.

        Returns ``None`` if the record was filtered out as noise (ADR
        0011) or detected as an exact-body duplicate (ADR 0012, Layer
        1). Callers that already discarded the result keep working
        unchanged; callers that use the result must accept ``None``.

        The pipeline is fast-path only: it writes the markdown file, the
        memories/tags/links/FTS5 rows, and (if needed) enqueues the
        record for embedding. The actual vector embedding happens
        asynchronously in :class:`memstem.core.embed_worker.EmbedWorker`.
        This keeps ingestion latency bounded by disk I/O and SQLite —
        not by an embedder that may be CPU-bound or rate-limited.

        Re-emits with unchanged body and matching embedder signature
        skip the enqueue: the existing vectors are still valid and
        re-embedding would just burn rate-limit quota. Body or signature
        changes (or the absence of vectors) still enqueue.
        """
        session_existing = self._openclaw_session(record)
        if session_existing is not None:
            meta = dict(record.metadata)
            old = session_existing.frontmatter
            for key, prior, choose in (
                ("created", old.created, min),
                ("updated", old.updated, max),
            ):
                incoming = _parse_iso(meta.get(key)) or prior
                meta[key] = choose(prior, incoming).isoformat()
            record = record.model_copy(
                update={
                    "body": merge_transcripts(session_existing.body, record.body),
                    "title": old.title or record.title,
                    "metadata": meta,
                }
            )

        decision = noise_filter(
            record,
            boot_echo_hashes=self.boot_echo_hashes,
            openclaw_scheduled_session_ttl_days=self.openclaw_scheduled_session_ttl_days,
        )
        if decision.action is NoiseAction.DROP:
            logger.info(
                "noise filter dropped record (source=%s, ref=%s, kind=%s): %s",
                record.source,
                record.ref,
                decision.kind,
                decision.reason,
            )
            if session_existing is None and _is_session_type(record):
                stale_id = self._lookup_id_or_none(record.source, record.ref)
                if stale_id is not None:
                    self._retire_superseded_session(record, str(stale_id))
            return None

        # TAG_TRANSIENT: persist the record but stamp `valid_to` so the
        # search layer auto-expires it after the documented TTL.
        transient_valid_to: datetime | None = None
        if decision.action is NoiseAction.TAG_TRANSIENT:
            ttl_days = decision.ttl_days if decision.ttl_days is not None else 28
            transient_valid_to = decision.expires_at or (
                datetime.now(tz=UTC) + timedelta(days=ttl_days)
            )
            logger.info(
                "noise filter tagged transient (source=%s, ref=%s, kind=%s, valid_to=%s): %s",
                record.source,
                record.ref,
                decision.kind,
                transient_valid_to.isoformat(),
                decision.reason,
            )

        # ADR 0012, Layer 1: exact-body dedup. The hash check catches the
        # recall feedback loop (mem0's 808-copy failure mode) for free.
        # We check BEFORE assigning a fresh memory_id so a duplicate reuses
        # the canonical id instead of minting a competing one.
        body_dedup_hash = normalized_body_hash(record.body)
        existing_id_for_ref = (
            session_existing.id
            if session_existing is not None
            else self._lookup_id_or_none(record.source, record.ref)
        )
        # Locked Index method, not a bare find_existing_memory_for_hash(index.db, ...):
        # this runs on the asyncio thread while embed workers share the connection.
        existing_id_for_hash = self.index.find_memory_id_for_body_hash(body_dedup_hash)
        is_cross_record_duplicate = existing_id_for_hash is not None and (
            existing_id_for_ref is None or existing_id_for_hash != str(existing_id_for_ref)
        )
        if is_cross_record_duplicate:
            assert existing_id_for_hash is not None  # narrowed by is_cross_record_duplicate
            with self.index._lock, self.index.db:
                increment_seen_count(self.index.db, body_dedup_hash)
            # ADR 0026: record THIS (source, ref) → the canonical id so every
            # source contributing identical content is tracked — otherwise the
            # source-deletion sweep can't see this duplicate's source and would
            # tombstone the memory when the canonical source is deleted even
            # though this identical source still exists. Gated twice for safety:
            #   - only when the ref is NEW (existing_id_for_ref is None): never
            #     repoint a ref that already maps to another memory, which would
            #     orphan that memory (leave it with zero record_map rows).
            #   - only when this record's type is authored (not session/derived):
            #     a body-hash collision between a session and an authored memory
            #     must not attach a session ref to the authored memory's id, or
            #     rotating that .jsonl would look like a dead authored source.
            if existing_id_for_ref is None and _is_authored_type(record):
                self._record_mapping(record.source, record.ref, UUID(existing_id_for_hash))
            elif (
                existing_id_for_ref is not None
                and session_existing is None
                and _is_session_type(record)
            ):
                self._retire_superseded_session(record, str(existing_id_for_ref))
            logger.info(
                "dedup: skipped exact body duplicate (source=%s, ref=%s, points_to=%s)",
                record.source,
                record.ref,
                existing_id_for_hash,
            )
            return None

        memory_id = existing_id_for_ref or uuid4()
        # On a re-ingest, read the existing memory once so we can both reuse its
        # path AND preserve hygiene/lifecycle-written frontmatter the adapter
        # can't know about (importance bumps, deprecated_by tombstones, expiry).
        existing = self._existing_memory(memory_id) if existing_id_for_ref is not None else None
        existing_fm = existing.frontmatter if existing is not None else None
        fm = self._build_frontmatter(
            record,
            memory_id,
            valid_to=transient_valid_to,
            existing_fm=existing_fm,
            noise_expiry_kind=decision.kind if transient_valid_to is not None else None,
        )
        path = (existing.path if existing is not None else None) or _path_for_memory(fm, record)
        memory = Memory(frontmatter=fm, body=record.body, path=path)

        self.vault.write(memory)
        self.index.upsert(memory)
        self._record_mapping(record.source, record.ref, memory_id)
        with self.index._lock, self.index.db:
            record_body_hash(self.index.db, body_dedup_hash, str(memory_id))
        already_expired = fm.valid_to is not None and fm.valid_to <= datetime.now(tz=UTC)
        # ADR 0058: a lifted expiry re-embeds even if the body is unchanged —
        # the expired-vectors pass may have stripped its chunks while keeping
        # embed_state, so needs_reembed alone would leave it keyword-only.
        expiry_lifted = (
            existing_fm is not None and existing_fm.valid_to is not None and fm.valid_to is None
        )
        if not already_expired and (
            expiry_lifted
            or self.index.needs_reembed(
                str(memory_id), body_hash(record.body), self.embedding_signature
            )
        ):
            self.index.enqueue_embed(str(memory_id))
        return memory

    def _retire_superseded_session(self, record: MemoryRecord, stale_id: str) -> None:
        """Remove a session whose source no longer yields its own record (ADR 0053).

        The source's previous version is stored under ``stale_id``; its new
        content is either byte-identical to a memory already held (ADR 0012
        keeps only that one) or noise the filter drops (ADR 0011). Without this
        the stale version (e.g. a transcript still carrying Codex's injected
        context) stayed searchable forever. The ref's
        mapping is dropped; the memory goes only when no other ref keeps it,
        and its vault file only when the file still names this memory.
        """
        self.index.delete_record_mapping(record.source, record.ref)
        if self.index.count_record_mappings(stale_id) > 0:
            return
        rel_path = self.index.get_path(stale_id)
        if rel_path is not None:
            try:
                memory = self.vault.read(rel_path)
                if str(memory.id) == stale_id:
                    self.vault.delete(rel_path)
            except MemoryNotFoundError:
                pass
        self.index.delete(stale_id)
        logger.info(
            "retired superseded session %s (source=%s, ref=%s)",
            stale_id,
            record.source,
            record.ref,
        )

    def _openclaw_session(self, record: MemoryRecord) -> Memory | None:
        """Share the canonical session slot across SQLite, bridge and archives.

        Read Markdown rather than relying on record_map so a reindex or changed
        source path cannot mint a new identity or discard accumulated history.
        """
        if record.source != "openclaw" or record.metadata.get("type") != "session":
            return None
        sid = record.metadata.get("session_id")
        if (
            not isinstance(sid, str)
            or not sid
            or sid.startswith(".")
            or any(c in sid for c in ("/", "\\", ":"))
        ):
            raise ValueError("OpenClaw session_id must be a safe filename")
        try:
            existing = self.vault.read(Path(f"sessions/{sid}.md"))
        except MemoryNotFoundError:
            return None
        if existing.frontmatter.source != "openclaw" or existing.type != MemoryType.SESSION:
            raise ValueError(f"OpenClaw session identity collides with another source: {sid}")
        return existing

    def _lookup_id_or_none(self, source: str, ref: str) -> UUID | None:
        # Goes through `Index.lookup_record_mapping` so the read holds
        # `Index._lock`. A bare `self.index.db.execute(...)` here used
        # to race the embed worker's locked calls (same shared
        # sqlite3.Connection across threads) and crashed the daemon
        # with `InterfaceError: bad parameter or other API misuse`.
        memory_id = self.index.lookup_record_mapping(source, ref)
        return UUID(memory_id) if memory_id is not None else None

    def _lookup_or_assign_id(self, source: str, ref: str) -> UUID:
        return self._lookup_id_or_none(source, ref) or uuid4()

    def _existing_memory(self, memory_id: UUID) -> Memory | None:
        # Route through the lock-holding `Index.get_path` (not a bare
        # `index.db.execute`) to avoid the embed-worker connection race.
        path = self.index.get_path(str(memory_id))
        if path is None:
            return None
        # Confirm the on-disk file still exists; fall back to None if not.
        try:
            return self.vault.read(path)
        except MemoryNotFoundError:
            return None

    def _existing_path(self, memory_id: UUID) -> Path | None:
        existing = self._existing_memory(memory_id)
        return existing.path if existing is not None else None

    def _build_frontmatter(
        self,
        record: MemoryRecord,
        memory_id: UUID,
        valid_to: datetime | None = None,
        existing_fm: Frontmatter | None = None,
        noise_expiry_kind: str | None = None,
    ) -> Frontmatter:
        meta = dict(record.metadata)
        type_str = meta.get("type", "memory")
        created = _parse_iso(meta.get("created")) or datetime.now(tz=UTC)
        updated = _parse_iso(meta.get("updated")) or datetime.now(tz=UTC)
        provenance = {
            "source": record.source,
            "ref": record.ref,
            "ingested_at": datetime.now(tz=UTC).isoformat(),
        }
        if record.source in ("opencode", "antigravity") and record.source in meta:
            provenance[record.source] = meta[record.source]
        if "trajectory_sqlite" in meta:
            provenance["trajectory_sqlite"] = meta["trajectory_sqlite"]
        elif existing_fm is not None and existing_fm.provenance is not None:
            prior = existing_fm.provenance.model_dump().get("trajectory_sqlite")
            if prior is not None:
                provenance["trajectory_sqlite"] = prior
        payload: dict[str, Any] = {
            "id": str(memory_id),
            "type": type_str,
            "created": created.isoformat(),
            "updated": updated.isoformat(),
            "source": record.source,
            "title": record.title,
            "tags": list(record.tags),
            "provenance": provenance,
        }
        # Skill-typed records need scope+verification; default to permissive.
        if type_str == "skill":
            raw_fm = (
                meta.get("raw_frontmatter") if isinstance(meta.get("raw_frontmatter"), dict) else {}
            )
            assert isinstance(raw_fm, dict)
            payload.setdefault("scope", str(raw_fm.get("scope") or "universal"))
            payload.setdefault("verification", str(raw_fm.get("verification") or "verify by hand"))
        # ADR 0008 Tier 1 PR-A: seed `importance` from cheap heuristics at
        # ingest. Precedence: an explicit value on the record wins; otherwise
        # an importance the hygiene loop already wrote to the vault file is
        # preserved (re-ingest must not reset a retrieval bump); only a record
        # we've never seen falls back to the heuristic seed.
        if "importance" in meta:
            payload["importance"] = meta["importance"]
        elif existing_fm is not None and existing_fm.importance is not None:
            payload["importance"] = existing_fm.importance
        else:
            payload["importance"] = compute_seed(
                memory_type=type_str,
                body_length=len(record.body),
                created=created,
            )
        # Preserve lifecycle frontmatter that hygiene/cleanup owns and adapters
        # never emit, so a re-ingest doesn't resurrect a deprecated record or
        # drop an expiry. A fresh transient tag (valid_to arg) still wins.
        # ADR 0058: an expiry the noise filter set is stamped with its kind in
        # provenance and is lifted once the filter no longer tags the record
        # (e.g. the deadline was edited out, or the rule changed); an expiry
        # set any other way (cleanup-retro, by hand) is preserved as before.
        if valid_to is not None:
            payload["valid_to"] = valid_to.isoformat()
            if noise_expiry_kind is not None:
                provenance["noise_expiry"] = noise_expiry_kind
        elif (
            existing_fm is not None
            and existing_fm.valid_to is not None
            and not _noise_expiry_kind(existing_fm)
        ):
            payload["valid_to"] = existing_fm.valid_to.isoformat()
        if existing_fm is not None:
            if existing_fm.deprecated_by is not None:
                payload["deprecated_by"] = str(existing_fm.deprecated_by)
            if existing_fm.valid_from is not None:
                payload["valid_from"] = existing_fm.valid_from.isoformat()
        # coerce(), not validate(): an adapter that emits an unrecognized type
        # (or other odd metadata) still ingests — content is never dropped.
        return coerce(payload)

    def _record_mapping(self, source: str, ref: str, memory_id: UUID) -> None:
        with self.index._lock, self.index.db:
            self.index.db.execute(
                """
                INSERT OR REPLACE INTO record_map(source, ref, memory_id)
                VALUES (?, ?, ?)
                """,
                (source, ref, str(memory_id)),
            )


__all__ = ["Pipeline"]
