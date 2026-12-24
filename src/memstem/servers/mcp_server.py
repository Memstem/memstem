"""MCP server exposing Memstem search, get, list_skills, get_skill, upsert.

With ``read_only=True`` (``memstem mcp --read-only``) ``memstem_upsert`` is not
registered and nothing a tool does writes to the vault or the index.

Built on `MCPServer` from the official `mcp` Python SDK (v2; the class
FastMCP was renamed in SDK 2.0, decorator API unchanged). Tools match the
contract in `docs/mcp-api.md`. The server is a pure factory — the daemon
(or test harness) constructs `Vault`, `Index`, and an optional embedder
and passes them to `build_server()`, either as already-initialized
objects or as factory callables that build them on first tool use.

Lazy resource initialization keeps the MCP handshake (``initialize`` +
``tools/list``) fast even when the underlying index is large. MCP clients
typically apply a connection timeout (OpenClaw's bundle-mcp defaults to
30s) that fires during the handshake; opening a multi-hundred-MB SQLite
+ ``sqlite-vec`` index synchronously at server start can blow past it.
With lazy init, the handshake completes in milliseconds and the load
cost lands on the first ``memstem_search`` (or other tool) call instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import memstem
from memstem.config import HygieneConfig, SearchConfig
from memstem.core.dedup import normalized_body_hash, record_body_hash
from memstem.core.embeddings import Embedder
from memstem.core.frontmatter import Frontmatter, MemoryType, coerce
from memstem.core.index import Index
from memstem.core.jev_shadow import JevShadow
from memstem.core.recency import policy_from_config
from memstem.core.rerank import Reranker, build_reranker, effective_rerank_top_n
from memstem.core.retrieval_log import log_get
from memstem.core.search import Result, Search
from memstem.core.snippets import SnippetMode, make_snippet
from memstem.core.storage import Memory, MemoryNotFoundError, Vault
from memstem.servers.request_limits import clamp_limit

logger = logging.getLogger(__name__)

# MCP sends both structuredContent and a JSON-escaped text rendering. A
# 2 MiB pretty-printed result leaves room for both copies, escaping, list
# wrappers and the envelope under Codex's 8 MiB stdio line limit.
_MAX_RESULT_BYTES = 2 * 1024 * 1024
_MAX_PAGE_CHARS = 256 * 1024


class _Resources:
    """Holds the heavy resources (vault, index, embedder, search) for the MCP server.

    Construct with :meth:`eager` when you already have initialized objects
    (test harness, daemon embed) or with :meth:`lazy` when you want to
    defer the load until the first tool call (the production CLI path).

    Access is thread-safe: a lock guards each lazy initialization so
    concurrent tool calls during the first-call window don't double-init.
    Initialization is one-shot — once a property has been resolved, it's
    cached for the lifetime of the holder.
    """

    __slots__ = (
        "_active",
        "_build_embedder",
        "_build_index",
        "_build_reranker",
        "_build_shadow",
        "_build_vault",
        "_embedder",
        "_embedder_resolved",
        "_index",
        "_last_used",
        "_lock",
        "_owned",
        "_reranker",
        "_reranker_resolved",
        "_search",
        "_vault",
        "_watching",
        "idle_timeout_seconds",
        "read_only",
        "semantic_timeout",
    )

    def __init__(
        self,
        *,
        build_vault: Callable[[], Vault],
        build_index: Callable[[], Index],
        build_embedder: Callable[[], Embedder | None],
        build_reranker: Callable[[], Reranker | None] = lambda: None,
        build_shadow: Callable[[], JevShadow | None] = lambda: None,
    ) -> None:
        self._build_vault = build_vault
        # A shadow owns a worker that outlives the SQLite connection.
        self._build_shadow = cache(build_shadow)
        self._owned = True
        self._active = 0
        self._last_used = 0.0
        self._watching = False
        self.idle_timeout_seconds = 0
        self._build_index = build_index
        self._build_embedder = build_embedder
        self._build_reranker = build_reranker
        self._vault: Vault | None = None
        self._index: Index | None = None
        self._embedder: Embedder | None = None
        self._embedder_resolved = False
        self._reranker: Reranker | None = None
        self._reranker_resolved = False
        self._search: Search | None = None
        # ADR 0048; set by build_server from SearchConfig before first search.
        self.semantic_timeout: float | None = None
        # Set by build_server(read_only=...) before first search; keeps the
        # Search from writing (query log, Jev shadow ledger, rerank cache).
        self.read_only = False
        # Use an RLock because `search` composes the cached vault/index/embedder
        # via their properties while holding the same guard. A plain Lock would
        # self-deadlock on first `res.search` access in lazy mode.
        self._lock = threading.RLock()

    @classmethod
    def eager(
        cls,
        vault: Vault,
        index: Index,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
    ) -> _Resources:
        """Wrap already-initialized resources. Used by tests and any caller
        that constructs the heavy objects itself.
        """
        instance = cls(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=lambda: embedder,
            build_reranker=lambda: reranker,
        )
        # Pre-resolve so callers that own the index lifecycle externally
        # (test fixtures, daemon embed) don't see surprise factory invocations.
        instance._owned = False
        instance._vault = vault
        instance._index = index
        instance._embedder = embedder
        instance._embedder_resolved = True
        instance._reranker = reranker
        instance._reranker_resolved = True
        return instance

    @classmethod
    def lazy(
        cls,
        *,
        build_vault: Callable[[], Vault],
        build_index: Callable[[], Index],
        build_embedder: Callable[[], Embedder | None],
        build_reranker: Callable[[], Reranker | None] = lambda: None,
        build_shadow: Callable[[], JevShadow | None] = lambda: None,
    ) -> _Resources:
        """Defer construction until first access. The CLI's ``mcp`` command
        uses this so the MCP handshake is fast even with a multi-hundred-MB
        on-disk index.
        """
        return cls(
            build_vault=build_vault,
            build_index=build_index,
            build_embedder=build_embedder,
            build_reranker=build_reranker,
            build_shadow=build_shadow,
        )

    @property
    def vault(self) -> Vault:
        if self._vault is None:
            with self._lock:
                if self._vault is None:
                    self._vault = self._build_vault()
        return self._vault

    @property
    def index(self) -> Index:
        if self._index is None:
            with self._lock:
                if self._index is None:
                    self._index = self._build_index()
        return self._index

    @property
    def embedder(self) -> Embedder | None:
        if not self._embedder_resolved:
            with self._lock:
                if not self._embedder_resolved:
                    self._embedder = self._build_embedder()
                    self._embedder_resolved = True
        return self._embedder

    @property
    def reranker(self) -> Reranker | None:
        if not self._reranker_resolved:
            with self._lock:
                if not self._reranker_resolved:
                    self._reranker = self._build_reranker()
                    self._reranker_resolved = True
        return self._reranker

    @property
    def search(self) -> Search:
        if self._search is None:
            with self._lock:
                if self._search is None:
                    self._search = Search(
                        vault=self.vault,
                        index=self.index,
                        embedder=self.embedder,
                        reranker=self.reranker,
                        shadow=None if self.read_only else self._build_shadow(),
                        semantic_timeout=self.semantic_timeout,
                        read_only=self.read_only,
                    )
        return self._search

    @contextmanager
    def in_use(self) -> Iterator[None]:
        """Lease the index for actual work, including cancelled requests' workers."""
        with self._lock:
            self._active += 1
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1
                self._last_used = time.monotonic()
                if (
                    not self._active
                    and self._owned
                    and self._index is not None
                    and self.idle_timeout_seconds > 0
                    and not self._watching
                ):
                    self._watching = True
                    threading.Thread(
                        target=self._reclaim, name="mcp-idle-watcher", daemon=True
                    ).start()

    def _reclaim(self) -> None:
        """One sleeper per busy period. An active call rearms it on completion."""
        while True:
            with self._lock:
                if self._active or self._index is None or not self.idle_timeout_seconds:
                    self._watching = False
                    return
                remaining = self._last_used + self.idle_timeout_seconds - time.monotonic()
                if remaining <= 0:
                    self._watching = False
                    self.close_index()
                    return
            time.sleep(min(remaining, 60.0))

    def close_index(self) -> None:
        """Detach Search too, since it holds a reference to the old Index."""
        with self._lock:
            if self._owned and not self._active and self._index is not None:
                index, self._index = self._index, None
                self._search = None
                index.close()
                logger.debug("Released MCP index")

    @property
    def index_initialized(self) -> bool:
        """True iff the index factory has been invoked. Lets callers (e.g.
        the CLI) close the index only when it was actually opened."""
        return self._index is not None


def _check_size(value: object, hint: str) -> None:
    if len(json.dumps(value, ensure_ascii=False, indent=2).encode()) > _MAX_RESULT_BYTES:
        raise ToolError(f"MCP result too large. {hint}")


def _serialize_memory(memory: Memory, cursor: str | None, max_chars: int) -> dict[str, Any]:
    """Page by Unicode code point, without retaining a per-client snapshot."""
    if max_chars < 1:
        raise ToolError("max_chars must be positive")
    size = min(max_chars, _MAX_PAGE_CHARS)
    body = memory.body
    result: dict[str, Any] = {
        "id": str(memory.id),
        "type": memory.type.value,
        "title": memory.frontmatter.title,
        "path": str(memory.path),
        "frontmatter": memory.frontmatter.model_dump(mode="json", exclude_none=True),
    }
    start = 0
    if cursor is not None or len(body) > size:
        # An id can outlive many edits. Don't splice newer text onto an old page.
        digest = hashlib.sha256(memory.id.bytes)
        digest.update(body.encode())
        revision = digest.hexdigest()
        if cursor is not None:
            version, _, pos = cursor.partition(":")
            if version != revision or not pos.isascii() or not pos.isdecimal() or len(pos) > 16:
                raise ToolError("Invalid cursor or memory changed. Restart without a cursor.")
            start = int(pos)
            if not 0 < start < len(body):
                raise ToolError("Cursor outside memory body. Restart without a cursor.")
        end = start + size
        result["total_chars"] = len(body)
        result["next_cursor"] = f"{revision}:{end}" if end < len(body) else None

    result["body"] = body[start : start + size]
    _check_size(result, "Try a smaller max_chars or reduce oversized metadata.")
    return result


TOOLS_REVISION = 1
"""Raise by one whenever a tool's name, description or parameters change. Some
clients hold back a tool whose definition differs from the one they reviewed,
and the package version does not move between releases. A test enforces this."""


def server_version() -> str:
    """The version sent in the MCP handshake, such as ``0.33.3+tools.1``."""
    version = memstem.__version__
    return f"{version}{'.' if '+' in version else '+'}tools.{TOOLS_REVISION}"


def _serialize_result(
    result: Result, *, query: str, snippet_mode: SnippetMode, embedder_degraded: bool = False
) -> dict[str, Any]:
    snippet = make_snippet(query, result.memory.body, result.chunk_index, snippet_mode)
    return {
        "id": str(result.memory.id),
        "title": result.memory.frontmatter.title,
        "type": result.memory.type.value,
        "snippet": snippet.text,
        "snippet_source": snippet.source,
        "score": result.score,
        "path": str(result.memory.path),
        "frontmatter": result.memory.frontmatter.model_dump(mode="json", exclude_none=True),
        "bm25_rank": result.bm25_rank,
        "vec_rank": result.vec_rank,
        # ADR 0032: True when the embedder failed for this call and the
        # results are keyword-only (BM25 fallback). Per-hit (rather than a
        # top-level envelope) to keep the list-of-hits payload shape
        # backward compatible.
        "embedder_degraded": embedder_degraded,
    }


def _auto_path(fm: Frontmatter) -> Path:
    """Compute a vault-relative path from frontmatter type + id."""
    if fm.type is MemoryType.SKILL:
        slug = (fm.title or str(fm.id))[:64].lower().replace(" ", "-")
        return Path(f"skills/{slug}.md")
    if fm.type is MemoryType.DAILY:
        return Path(f"daily/{fm.created.date().isoformat()}.md")
    if fm.type is MemoryType.SESSION:
        return Path(f"sessions/{fm.id}.md")
    return Path(f"memories/{fm.id}.md")


def build_server(
    vault: Vault | None = None,
    index: Index | None = None,
    embedder: Embedder | None = None,
    *,
    resources: _Resources | None = None,
    name: str = "memstem",
    search_config: SearchConfig | None = None,
    hygiene_config: HygieneConfig | None = None,
    idle_timeout_seconds: int = 0,
    read_only: bool = False,
) -> MCPServer:
    """Construct an MCPServer bound to the given resources.

    Two construction paths:

    - **Eager (backward-compatible):** pass ``vault`` and ``index`` (and
      optionally ``embedder``). Resources are already loaded; tool calls
      use them directly. This is what test fixtures and the daemon's
      in-process embed do.
    - **Lazy:** pass ``resources`` constructed via
      :meth:`_Resources.lazy`, leaving ``vault`` and ``index`` ``None``.
      Tool calls resolve resources on first access; the MCP handshake
      does not touch them. Used by the ``memstem mcp`` CLI command so
      OpenClaw's 30-second connection timeout doesn't fire while the
      server is still opening a large index.

    ``search_config`` lets the caller thread the user's configured RRF
    + importance parameters (``rrf_k``, ``bm25_weight``, ``vector_weight``,
    ``importance_weight``) through to every ``memstem_search`` call.
    Defaults to ``SearchConfig()`` when omitted.

    ``idle_timeout_seconds`` releases the lazy SQLite index between calls.
    Zero keeps it open. Eager resources always belong to their caller.

    ``read_only`` serves only the read tools: ``memstem_upsert`` is not
    registered (not merely refused), and the read tools stop their own
    bookkeeping writes — no query-log rows, no Jev shadow ledger, no
    rerank cache. The caller is responsible for opening the index
    read-only as well (``Index.connect_readonly``); the ``memstem mcp``
    command does both.
    """
    sc = search_config or SearchConfig()
    hc = hygiene_config or HygieneConfig()
    if resources is not None:
        if vault is not None or index is not None or embedder is not None:
            raise ValueError(
                "build_server: pass either resources= or (vault, index, embedder), not both"
            )
        # Lazy path: the caller (CLI `mcp` command) already wired the
        # reranker builder into the resources from config.
        res = resources
    else:
        if vault is None or index is None:
            raise ValueError("build_server: provide vault and index, or resources= for lazy init")
        # Eager path: build the configured reranker (ADR 0017) here so it
        # rides along on the Search this resource set constructs.
        reranker = build_reranker(
            enabled=sc.reranker.enabled,
            provider=sc.reranker.provider,
            model=sc.reranker.model,
            base_url=sc.reranker.base_url,
            api_key_env=sc.reranker.api_key_env,
        )
        res = _Resources.eager(vault, index, embedder, reranker)
    res.semantic_timeout = sc.semantic_timeout_seconds
    res.read_only = read_only

    mcp = MCPServer(name, version=server_version())
    default_rerank_top_n = effective_rerank_top_n(
        sc.rerank_top_n, reranker_enabled=sc.reranker.enabled
    )
    # The query log feeds the hygiene importance bump, which rewrites memory
    # frontmatter, so a read-only server must not feed it either.
    log_client = "mcp" if hc.query_log_enabled and not read_only else None
    res.idle_timeout_seconds = idle_timeout_seconds

    @mcp.tool()
    async def memstem_search(
        query: str,
        limit: int = 10,
        types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid keyword + semantic search across memories and skills.

        ``snippet`` is the passage that matched; ``snippet_source`` says why it
        was chosen: ``match`` (has query words), ``semantic`` (closest in
        meaning) or ``start`` (opening text). Use memstem_get for the rest.

        Each hit carries ``embedder_degraded`` (ADR 0032): ``true`` means
        the embedder was unreachable for this call and the results are
        keyword-only (BM25 fallback) — expect reduced semantic recall.
        """

        # search runs blocking embedder/reranker HTTP calls and synchronous
        # SQLite reads. Run it in a worker thread (as the HTTP /search
        # handler already does) so it never executes on the event-loop
        # thread: a slow backend can't freeze the loop, and a background
        # reconcile can't starve it (issue #142). Index._lock keeps the shared
        # connection safe across threads.
        @res.in_use()
        def _run() -> list[dict[str, Any]]:
            outcome = res.search.search_with_status(
                query=query,
                limit=clamp_limit(limit),
                types=types,
                rrf_k=sc.rrf_k,
                bm25_weight=sc.bm25_weight,
                vector_weight=sc.vector_weight,
                importance_weight=sc.importance_weight,
                type_bias=sc.type_bias,
                recency=policy_from_config(sc.recency),
                mmr_lambda=sc.mmr_lambda,
                mmr_scope=sc.mmr_scope,
                rerank_top_n=default_rerank_top_n,
                log_client=log_client,
                shadow_client=None if read_only else "mcp",
                log_max_rows=hc.query_log_max_rows,
            )
            hits = [
                _serialize_result(
                    r,
                    query=query,
                    snippet_mode=sc.snippet_mode,
                    embedder_degraded=outcome.degraded,
                )
                for r in outcome.results
            ]
            _check_size(hits, "Try a smaller search limit.")
            return hits

        return await asyncio.to_thread(_run)

    @mcp.tool()
    async def memstem_get(
        id_or_path: str, cursor: str | None = None, max_chars: int = _MAX_PAGE_CHARS
    ) -> dict[str, Any]:
        """Retrieve a memory by vault-relative path or id.

        Repeat with cursor=next_cursor until absent or null, concatenating
        body pages. max_chars caps each page (default and maximum 262144).
        """
        with res.in_use():
            # Try path first (most common); fall back to id lookup via the index.
            # Read-only serving is for other people's agents: keep it to indexed
            # memories by refusing paths into underscore-prefixed vault internals
            # (_meta/config, _review/ tickets), the same rule upsert applies.
            try:
                if read_only and any(part.startswith("_") for part in Path(id_or_path).parts):
                    raise MemoryNotFoundError(id_or_path)
                memory = res.vault.read(id_or_path)
            except MemoryNotFoundError:
                row = res.index.db.execute(
                    "SELECT path FROM memories WHERE id = ?", (id_or_path,)
                ).fetchone()
                if row is None:
                    raise ToolError(f"no memory found for {id_or_path!r}") from None
                memory = res.vault.read(row["path"])

            result = _serialize_memory(memory, cursor, max_chars)
            # Count a paged read once for the hygiene importance signal.
            if log_client is not None and cursor is None:
                log_get(
                    res.index.db,
                    memory_id=str(memory.id),
                    client=f"{log_client}:get",
                    max_rows=hc.query_log_max_rows,
                )
            return result

    @mcp.tool()
    async def memstem_list_skills(
        scope: str | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        """List available skills, optionally filtered by scope.

        Skills tombstoned by the ADR 0026 source-liveness sweep
        (``deleted_at`` set) are excluded unless ``include_deleted`` is
        true, matching search's default-visibility contract.
        """
        with res.in_use():
            query = "SELECT id, path FROM memories WHERE type = ?"
            if not include_deleted:
                query += " AND deleted_at IS NULL"
            rows = res.index.db.execute(query, ("skill",)).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    memory = res.vault.read(row["path"])
                except MemoryNotFoundError:
                    continue
                fm = memory.frontmatter
                if scope is not None and fm.scope != scope:
                    continue
                out.append(
                    {
                        "id": str(memory.id),
                        "title": fm.title,
                        "scope": fm.scope,
                        "prerequisites": list(fm.prerequisites),
                    }
                )
            _check_size(out, "Filter skills by scope.")
            return out

    @mcp.tool()
    async def memstem_get_skill(
        name: str,
        include_deleted: bool = False,
        cursor: str | None = None,
        max_chars: int = _MAX_PAGE_CHARS,
    ) -> dict[str, Any]:
        """Retrieve a skill by exact title match.

        Repeat with cursor=next_cursor until absent or null, concatenating
        body pages. max_chars caps each page (default and maximum 262144).

        Tombstoned skills (ADR 0026 ``deleted_at``) are treated as absent
        unless ``include_deleted`` is true; their content stays reachable
        via ``memstem_get`` by id/path, mirroring search semantics.
        """
        with res.in_use():
            query = "SELECT path FROM memories WHERE type = ? AND title = ?"
            if not include_deleted:
                query += " AND deleted_at IS NULL"
            rows = res.index.db.execute(query, ("skill", name)).fetchall()
            if not rows:
                raise ToolError(f"no skill named {name!r}")
            return _serialize_memory(res.vault.read(rows[0]["path"]), cursor, max_chars)

    if read_only:
        # The only tool that writes. Not registering it (rather than refusing
        # at call time) keeps it out of tools/list, so a client cannot even
        # attempt it.
        return mcp

    @mcp.tool()
    async def memstem_upsert(
        frontmatter: dict[str, Any],
        body: str,
        path: str | None = None,
    ) -> dict[str, Any]:
        """Add or update a memory.

        Normalizes `frontmatter` rather than rejecting it: missing `type`,
        `created`, `updated`, `id`, or `source` are filled in, and an
        unrecognized `type` is kept as a tag and stored as a `memory`. The save
        always lands — the agent is never required to produce perfect metadata.
        If `path` is omitted, a vault-relative path is generated from type + id.
        Underscore-prefixed path components (`_meta/...`) are reserved for
        vault internals and rejected; omit `path` instead.
        """
        with res.in_use():
            fm = coerce(frontmatter)
            # The metadata-normalization promise above does not extend to `path`:
            # `_meta/` holds the index DB and daemon config, so an explicit path
            # into an underscore-prefixed directory is refused outright rather
            # than coerced. (Traversal outside the vault is separately blocked by
            # Vault._resolve.) The content is never lost — retrying without
            # `path` always lands at an auto-generated location.
            if path is not None and any(part.startswith("_") for part in Path(path).parts):
                raise ToolError(
                    f"path {path!r} touches an underscore-prefixed directory, which is "
                    "reserved for vault internals (e.g. _meta). Omit `path` to store at "
                    "an auto-generated location."
                )
            target_path = Path(path) if path else _auto_path(fm)
            memory = Memory(frontmatter=fm, body=body, path=target_path)
            res.vault.write(memory)
            res.index.upsert(memory)
            # Index.upsert writes FTS rows but no vector and doesn't touch the embed
            # queue, so without this an MCP-saved memory was keyword-findable but
            # never semantically searchable until a manual `memstem reindex`. Record
            # the body hash (Layer-1 dedup) and enqueue the embed — the daemon shares
            # this index DB and its worker drains the queue. Enqueue is unconditional
            # (the worker's vector upsert is idempotent and MCP upserts are rare), so
            # we don't need the daemon's embedding-signature here.
            mid = str(fm.id)
            with res.index.lock, res.index.db:
                record_body_hash(res.index.db, normalized_body_hash(body), mid)
            res.index.enqueue_embed(mid)
            return {
                "id": str(fm.id),
                "path": str(target_path),
                "created": fm.created.isoformat(),
            }

    return mcp


__all__ = ["build_server"]
