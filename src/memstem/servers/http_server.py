"""Local HTTP API exposing Memstem search and read endpoints.

Co-hosted in `memstem daemon` so first-party clients (CLI tools, future
editor extensions, internal automation) can call into the same `Search`
/ `Vault` / `Index` instances the watch loop and embed worker already
use, without spawning a `memstem search` subprocess per query.

Loopback-only by design — the design assumption is that anything able
to reach `127.0.0.1:7821` already has filesystem access to the vault.
Binding to a non-loopback address is allowed by config; for that case
an optional bearer token can be required on every endpoint except
`/health` (set the env var named by ``HttpServerConfig.auth_token_env``,
default ``MEMSTEM_HTTP_TOKEN``); with a token set, `/health` without it
reports status and counts only, no paths or error text. Non-loopback
binds without a token are still allowed but explicitly logged as a
footgun on startup.

Endpoint shapes mirror the MCP tool list one-to-one so the two surfaces
stay in lockstep:

| HTTP                        | MCP tool             |
|-----------------------------|----------------------|
| `GET  /health`              | (server-only)        |
| `GET  /version`             | (server-only)        |
| `POST /search`              | `memstem_search`     |
| `GET  /memory/{id_or_path}` | `memstem_get`        |

Future endpoints (`POST /upsert`, `GET /skills`, websocket for live
ingestion events) are deliberately deferred until a client feature
needs them — adding to a stable surface is easy; removing isn't.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets as _secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import memstem
from memstem.adapters.base import Adapter
from memstem.config import HttpServerConfig, HygieneConfig, SearchConfig
from memstem.core.embeddings import Embedder
from memstem.core.index import Index
from memstem.core.jev_shadow import build_jev_shadow
from memstem.core.recency import policy_from_config
from memstem.core.rerank import build_reranker, effective_rerank_top_n
from memstem.core.retrieval_log import log_get
from memstem.core.search import Result, Search
from memstem.core.skipped import SKIPPED
from memstem.core.snippets import SnippetMode, SnippetSource, make_snippet
from memstem.core.storage import Memory, MemoryNotFoundError, Vault
from memstem.servers.request_limits import clamp_limit, clamp_rerank_top_n

logger = logging.getLogger(__name__)

# What /health reports when a diagnostic read fails; the detail is logged.
_HEALTH_ERROR = "unreadable; see the daemon log"


class SearchRequest(BaseModel):
    """Body of `POST /search`. All fields except ``query`` are optional;
    omitted fields fall back to ``SearchConfig`` defaults."""

    query: str
    limit: int = 10
    types: list[str] | None = None
    rrf_k: int | None = None
    bm25_weight: float | None = None
    vector_weight: float | None = None
    importance_weight: float | None = None
    type_bias: dict[str, float] | None = None
    mmr_lambda: float | None = None
    rerank_top_n: int | None = None


class SearchHit(BaseModel):
    """One search result, mirrors the MCP `_serialize_result` shape."""

    id: str
    title: str | None
    type: str
    snippet: str
    snippet_source: SnippetSource = "start"
    """ADR 0061: ``match`` (the passage has query words), ``semantic`` (closest
    passage in meaning) or ``start`` (the opening text)."""
    score: float
    path: str
    bm25_rank: int | None
    vec_rank: int | None
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    embedder_degraded: bool = False
    """ADR 0032: ``True`` when the embedder failed for this call and the
    results are keyword-only (BM25 fallback) — expect reduced semantic
    recall. Additive with a default so older clients are unaffected;
    per-hit (rather than a response envelope) to keep the list-of-hits
    payload shape backward compatible."""


class MemoryDetail(BaseModel):
    """Full memory body, mirrors the MCP `_serialize_memory` shape."""

    id: str
    type: str
    title: str | None
    body: str
    path: str
    frontmatter: dict[str, Any] = Field(default_factory=dict)


def _serialize_result(
    result: Result, *, query: str, snippet_mode: SnippetMode, embedder_degraded: bool = False
) -> SearchHit:
    memory = result.memory
    snippet = make_snippet(query, memory.body, result.chunk_index, snippet_mode)
    return SearchHit(
        id=str(memory.id),
        title=memory.frontmatter.title,
        type=memory.type.value,
        snippet=snippet.text,
        snippet_source=snippet.source,
        score=result.score,
        path=str(memory.path),
        bm25_rank=result.bm25_rank,
        vec_rank=result.vec_rank,
        frontmatter=memory.frontmatter.model_dump(mode="json", exclude_none=True),
        embedder_degraded=embedder_degraded,
    )


def _serialize_memory(memory: Memory) -> MemoryDetail:
    return MemoryDetail(
        id=str(memory.id),
        type=memory.type.value,
        title=memory.frontmatter.title,
        body=memory.body,
        path=str(memory.path),
        frontmatter=memory.frontmatter.model_dump(mode="json", exclude_none=True),
    )


def build_app(
    vault: Vault,
    index: Index,
    embedder: Embedder | None = None,
    *,
    search_config: SearchConfig | None = None,
    hygiene_config: HygieneConfig | None = None,
    adapters: Sequence[Adapter] | None = None,
    auth_token: str | None = None,
) -> FastAPI:
    """Construct the FastAPI app bound to the given vault/index/embedder.

    ``search_config`` defaults to ``SearchConfig()``; supply the loaded
    config so the daemon's RRF tuning is the same on both the MCP and
    HTTP surfaces.

    ``hygiene_config`` defaults to ``HygieneConfig()``; threading the
    loaded config keeps the ADR 0008 query-log enabled/disabled state
    consistent with the daemon-side hygiene worker.

    ``adapters`` lets ``/health`` report per-adapter watcher-thread
    liveness (B4). Omit it (standalone server, tests) and the
    ``watchers`` block is empty — never degraded.

    ``auth_token``, when non-empty, requires ``Authorization: Bearer
    <token>`` on every endpoint except ``/health`` (kept open so
    monitoring keeps working when auth is turned on; without the token it
    reports status, codes, counts and version only — no paths, no error
    text, never vault content). ``None``/empty disables auth — the
    loopback default.
    """
    app = FastAPI(
        title="Memstem",
        version=memstem.__version__,
        description="Local HTTP API over Memstem's vault + index.",
    )

    # CORS for renderer-based clients on loopback (browser tabs, future
    # Electron-style extensions). Loopback-only deployment makes this safe;
    # cross-origin restrictions still apply to anything off the loopback.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost", "http://127.0.0.1"],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    def _authorized(request: Request) -> bool:
        """True when no token is configured or the caller presented it."""
        if not auth_token:
            return True
        supplied = request.headers.get("authorization", "")
        expected = f"Bearer {auth_token}"
        # bytes, not str: compare_digest raises on non-ASCII str input,
        # and a malformed header must yield 401, not 500.
        return _secrets.compare_digest(supplied.encode(), expected.encode())

    if auth_token:

        @app.middleware("http")
        async def _bearer_auth(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if request.url.path != "/health" and not _authorized(request):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
            return await call_next(request)

    sc = search_config or SearchConfig()
    hc = hygiene_config or HygieneConfig()
    # Build the configured reranker (ADR 0017) once at app construction so
    # every /search call reuses its HTTP client + cache. None when disabled,
    # which Search turns into the NoOp passthrough.
    reranker = build_reranker(
        enabled=sc.reranker.enabled,
        provider=sc.reranker.provider,
        model=sc.reranker.model,
        base_url=sc.reranker.base_url,
        api_key_env=sc.reranker.api_key_env,
    )
    search = Search(
        vault=vault,
        index=index,
        embedder=embedder,
        reranker=reranker,
        shadow=build_jev_shadow(sc.jev_shadow, vault.root),
        semantic_timeout=sc.semantic_timeout_seconds,
    )
    default_rerank_top_n = effective_rerank_top_n(
        sc.rerank_top_n, reranker_enabled=sc.reranker.enabled
    )
    log_client = "http" if hc.query_log_enabled else None

    @app.get("/health")
    def health(request: Request, detail: bool = True) -> dict[str, Any]:
        """Health probe: version, embed-queue state, watcher liveness, hygiene.

        ``status`` is computed, not hardcoded: it reports ``"degraded"`` when
        embeddings are failing (``embed_queue.failed > 0``), a watcher thread
        has died, or a state read errors, and ``"ok"`` otherwise. Previously
        this returned a literal ``"ok"`` and an ``embedder`` flag that only
        meant "an embedder was configured at startup" — so the daemon stayed
        green for months while every embed silently failed. ``embed_queue``
        exposes the ``{pending, failed, total}`` the embed worker tracks so
        the failure is visible to monitoring.

        The ``watchers`` block reports each adapter's watchdog observer
        thread (B4): ``true`` healthy, ``false`` dead (problem
        ``watcher_dead:<name>`` — file events are silently dropped; the
        periodic reconcile still catches the records up, on a delay),
        ``null`` not running (startup, or nothing to watch).

        The ``hygiene`` block reports last-run timestamps per stage and any
        stages currently mid-cycle; ``loop_enabled`` reflects the config flag.

        ``skipped_files`` lists source files the adapters could not ingest
        (frontmatter that does not parse, unreadable files) since this
        process started: ``{count, files: [{path, source, kind, reason,
        since, last_seen}, ...]}`` (first 20). Informational — it never
        degrades ``status``.

        ``/health`` answers without the bearer token so monitoring keeps
        working when auth is on. When a token is configured and the caller
        has not presented it, the response carries status, codes and counts
        only: no ``vault`` path, ``skipped_files`` is ``{count}`` without the
        per-file paths and error text, and an accelerated sqlite-vec build is
        reported as ``"accelerated"`` instead of its path. A caller with the
        token, or any caller when no token is configured, gets everything.
        """
        full = _authorized(request)
        # Discovery needs identity, not diagnostics behind the writer lock.
        # Keep the default full health response for monitoring and old clients.
        if not detail:
            identity: dict[str, Any] = {
                "version": memstem.__version__,
                "embedder": embedder is not None,
            }
            if full:
                identity["vault"] = str(vault.root)
            return identity

        from memstem.hygiene.state import snapshot as hygiene_snapshot

        problems: list[str] = []

        watchers_block: dict[str, bool | None] = {}
        for adapter in adapters or ():
            alive = adapter.watcher_alive()
            watchers_block[adapter.name] = alive
            if alive is False:
                problems.append(f"watcher_dead:{adapter.name}")

        hygiene_block: dict[str, Any] = {"loop_enabled": hc.loop_enabled}
        try:
            hygiene_block.update(hygiene_snapshot(index.db, lock=index.lock))
        except Exception:
            # A state read shouldn't fail, but if it does, don't 500 — report it.
            # /health answers without the bearer token, so
            # the exception text (paths, SQL) goes to the daemon log only.
            logger.warning("health: hygiene state unreadable", exc_info=True)
            hygiene_block["error"] = _HEALTH_ERROR
            problems.append("hygiene_state_unreadable")

        embed_block: dict[str, Any] = {"configured": embedder is not None}
        try:
            stats = index.queue_stats()
            embed_block.update(stats)
            if stats.get("failed", 0) > 0:
                problems.append("embed_failures")
        except Exception:
            logger.warning("health: embed queue unreadable", exc_info=True)
            embed_block["error"] = _HEALTH_ERROR
            problems.append("embed_queue_unreadable")

        # Source files the adapters could not ingest (bad frontmatter,
        # unreadable). Informational: one broken file must not flip the
        # daemon to "degraded" (monitors treat that as the daemon being
        # down) — but it must be visible, which it was not before 0.24.0.
        # The per-file entries hold full paths and up to 300 characters of
        # parser/OS error text, so they are for authorized callers only.
        skipped_block: dict[str, Any] = {"count": SKIPPED.count()}
        if full:
            skipped_block["files"] = SKIPPED.snapshot(limit=20)

        vec_info = index.sqlite_vec_info
        if vec_info is not None and not full and vec_info.get("extension") != "bundled":
            vec_info = {**vec_info, "extension": "accelerated"}

        body: dict[str, Any] = {
            "status": "degraded" if problems else "ok",
            "problems": problems,
            "version": memstem.__version__,
        }
        if full:
            body["vault"] = str(vault.root)
        body.update(
            {
                "embedder": embedder is not None,
                "embed_queue": embed_block,
                "watchers": watchers_block,
                "hygiene": hygiene_block,
                "skipped_files": skipped_block,
                "sqlite_vec": vec_info,
                "update": _update_block(),
            }
        )
        return body

    def _update_block() -> dict[str, Any] | None:
        """ADR 0050: last cached update check (informational; never degrades status)."""
        try:
            from dataclasses import asdict

            from memstem.update_check import read_cached

            cached = read_cached()
        except Exception:
            return None
        return asdict(cached) if cached is not None else None

    @app.get("/version")
    async def version() -> dict[str, str]:
        return {"version": memstem.__version__}

    @app.post("/search", response_model=list[SearchHit])
    async def do_search(req: SearchRequest) -> list[SearchHit]:
        """Hybrid keyword + semantic search across memories and skills.

        Each hit carries ``embedder_degraded`` (ADR 0032): ``true`` means the
        embedder was unreachable for this call and the results are
        keyword-only (BM25 fallback).
        """

        # The search runs blocking embedder/reranker HTTP calls (up to
        # the embedder's ~120s timeout) and synchronous SQLite reads. Run it in
        # a worker thread so a slow or hung backend can't freeze the daemon's
        # event loop (ingestion, hygiene, /health all share it). Index.lock
        # keeps the shared connection safe across threads.
        def _run() -> list[SearchHit]:
            outcome = search.search_with_status(
                query=req.query,
                limit=clamp_limit(req.limit),
                types=req.types,
                rrf_k=req.rrf_k if req.rrf_k is not None else sc.rrf_k,
                bm25_weight=(req.bm25_weight if req.bm25_weight is not None else sc.bm25_weight),
                vector_weight=(
                    req.vector_weight if req.vector_weight is not None else sc.vector_weight
                ),
                importance_weight=(
                    req.importance_weight
                    if req.importance_weight is not None
                    else sc.importance_weight
                ),
                type_bias=(req.type_bias if req.type_bias is not None else sc.type_bias),
                recency=policy_from_config(sc.recency),
                mmr_lambda=(req.mmr_lambda if req.mmr_lambda is not None else sc.mmr_lambda),
                mmr_scope="all" if req.mmr_lambda is not None else sc.mmr_scope,
                rerank_top_n=(
                    # Request-supplied values are clamped; the operator-
                    # configured default is trusted as-is.
                    clamp_rerank_top_n(req.rerank_top_n)
                    if req.rerank_top_n is not None
                    else default_rerank_top_n
                ),
                log_client=log_client,
                shadow_client="http",
                log_max_rows=hc.query_log_max_rows,
            )
            return [
                _serialize_result(
                    r,
                    query=req.query,
                    snippet_mode=sc.snippet_mode,
                    embedder_degraded=outcome.degraded,
                )
                for r in outcome.results
            ]

        return await asyncio.to_thread(_run)

    @app.get("/memory/{id_or_path:path}", response_model=MemoryDetail)
    async def get_memory(id_or_path: str) -> MemoryDetail:
        """Retrieve a single memory by vault-relative path or by id."""

        # Synchronous file read + a logged DB write; offload off the event loop
        # like /search so a slow disk can't stall the daemon. log_get holds
        # Index.lock for the shared connection (now running in a worker thread).
        def _run() -> MemoryDetail:
            try:
                memory = vault.read(id_or_path)
                if log_client is not None:
                    log_get(
                        index.db,
                        memory_id=str(memory.id),
                        client=f"{log_client}:get",
                        max_rows=hc.query_log_max_rows,
                        lock=index.lock,
                    )
                return _serialize_memory(memory)
            except MemoryNotFoundError:
                pass
            # Route through `Index.get_path` so the read holds the Index lock —
            # a bare `index.db.execute(...)` here races the embed worker on the
            # shared connection (`InterfaceError: bad parameter or other API
            # misuse`).
            path = index.get_path(id_or_path)
            if path is None:
                raise HTTPException(status_code=404, detail=f"no memory for {id_or_path!r}")
            memory = vault.read(path)
            if log_client is not None:
                log_get(
                    index.db,
                    memory_id=str(memory.id),
                    client=f"{log_client}:get",
                    max_rows=hc.query_log_max_rows,
                    lock=index.lock,
                )
            return _serialize_memory(memory)

        return await asyncio.to_thread(_run)

    return app


async def serve(
    config: HttpServerConfig,
    vault: Vault,
    index: Index,
    embedder: Embedder | None = None,
    *,
    search_config: SearchConfig | None = None,
    hygiene_config: HygieneConfig | None = None,
    adapters: Sequence[Adapter] | None = None,
) -> None:
    """Run the HTTP server forever. Cancel-safe.

    Designed to be one of the tasks in `asyncio.gather(...)` inside
    `_run_daemon` — when the daemon is cancelled, uvicorn exits via the
    `should_exit` flag set by its lifespan handlers.
    """
    if not config.enabled:
        logger.info("http server disabled in config; skipping")
        return

    # Bearer auth is opt-in via environment: setting the env var named by
    # `auth_token_env` (default MEMSTEM_HTTP_TOKEN) turns it on — no config
    # edit needed, and the token never lands in config.yaml inside the vault.
    auth_token = os.environ.get(config.auth_token_env, "") if config.auth_token_env else ""

    if config.host not in ("127.0.0.1", "localhost", "::1"):
        if auth_token:
            logger.info(
                "http server bound to non-loopback address %s with bearer auth "
                "enabled (token from $%s; /health stays open for monitoring)",
                config.host,
                config.auth_token_env,
            )
        else:
            logger.warning(
                "http server bound to non-loopback address %s with NO auth — anyone "
                "reachable can read your vault. Set $%s to require a bearer token.",
                config.host,
                config.auth_token_env,
            )

    # uvicorn is imported lazily so users running `memstem search` (which
    # never starts the server) don't pay the import cost.
    import uvicorn

    app = build_app(
        vault,
        index,
        embedder,
        search_config=search_config,
        hygiene_config=hygiene_config,
        adapters=adapters,
        auth_token=auth_token or None,
    )
    server_config = uvicorn.Config(
        app=app,
        host=config.host,
        port=config.port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(server_config)
    logger.info("http server listening on %s:%s", config.host, config.port)
    try:
        await server.serve()
    except asyncio.CancelledError:
        server.should_exit = True
        raise


__all__ = ["MemoryDetail", "SearchHit", "SearchRequest", "build_app", "serve"]
