"""Hybrid keyword + semantic search via Reciprocal Rank Fusion.

The two signals come from `Index.query_fts` (BM25) and `Index.query_vec`
(L2 distance over chunk embeddings). RRF blends them by inverse rank, which
sidesteps the score-normalization problem inherent to combining BM25 and
distance scores directly.

For each candidate memory, the materialized `Result` carries the per-source
rank so callers can debug ranking decisions.

The final score is optionally boosted by ``importance`` (ADR 0008 Tier 1):
``final = rrf * (1 + alpha * importance)`` where ``alpha`` is the
``importance_weight`` config knob. With ``alpha = 0.0`` the RRF order is
preserved exactly (v0.1 behavior); with the default ``alpha = 0.2`` an
importance of ``1.0`` raises a record's score by 20% — enough to break
close ties without overwhelming relevance.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from memstem.core.embeddings import Embedder
from memstem.core.hyde import HydeExpander, NoOpExpander
from memstem.core.index import FtsHit, Index, VecHit
from memstem.core.jev_shadow import JevShadow
from memstem.core.mmr import mmr_rerank
from memstem.core.recency import RecencyPolicy, as_utc, policy_for_query, recency_multiplier
from memstem.core.rerank import (
    DEFAULT_RERANK_TOP_N,
    NoOpReranker,
    RerankCandidate,
    Reranker,
)
from memstem.core.retrieval_log import (
    DEFAULT_MAX_ROWS as DEFAULT_QUERY_LOG_MAX_ROWS,
)
from memstem.core.retrieval_log import (
    LoggedHit,
    log_search_results,
)
from memstem.core.storage import Memory, MemoryNotFoundError, Vault

logger = logging.getLogger(__name__)

SEMANTIC_WORKERS = 4
"""Threads available to deadline-bounded semantic legs (ADR 0048). A leg
that overruns is interrupted, so workers free up quickly; a leg still queued
when its deadline passes is skipped rather than run late."""

DEFAULT_RRF_K = 60
DEFAULT_IMPORTANCE_WEIGHT = 0.2
"""ADR 0008 alpha. ``final = rrf * (1 + alpha * importance)``."""
DEFAULT_IMPORTANCE = 0.5
"""Per ADR 0008: a record without an explicit ``importance`` is treated as
neutral (0.5) rather than 0.0. This keeps un-scored records on a level
playing field with explicitly-mid-importance records, and prevents the
boost from making un-scored records *worse* than they would have been
without a boost at all."""
DEFAULT_TYPE_BIAS_NEUTRAL = 1.0
"""Multiplier returned for any record type not present in the configured
``type_bias`` mapping — leaves the score untouched. Picked separately
from :data:`DEFAULT_IMPORTANCE` because the two layers compose: a record
with no importance and an unlisted type gets exactly the unboosted RRF
score back."""
OVERFETCH_MULTIPLIER = 5
MmrScope = Literal["all", "jev"]
_FTS_SPECIAL_RE = re.compile(r"[^\w\s]", re.UNICODE)


@dataclass(frozen=True, slots=True)
class FusedHit:
    """A memory id with its blended RRF score and per-source ranks."""

    memory_id: str
    score: float
    bm25_rank: int | None = None
    vec_rank: int | None = None
    chunk_index: int | None = None
    """Best-matching embedded chunk; ``None`` for a keyword-only hit."""


@dataclass(frozen=True, slots=True)
class Result:
    """A materialized search hit: the canonical Memory + ranking metadata."""

    memory: Memory
    score: float
    bm25_rank: int | None
    vec_rank: int | None
    chunk_index: int | None = None
    """Best-matching embedded chunk, used for the preview (ADR 0061)."""


@dataclass(frozen=True, slots=True)
class SearchOutcome:
    """Search results plus retrieval-quality metadata (ADR 0032).

    ``degraded`` is ``True`` when an embedder was *configured* but the vec
    query failed (auth failure, connection error, timeout, open circuit
    breaker), forcing keyword-only (BM25) retrieval for this call. Callers
    that surface results to agents or humans should propagate the flag so
    "results are keyword-only because the embedder is unreachable" is
    visible instead of silent.

    A vault with no embedder configured is **not** degraded — BM25-only is
    its normal operating mode, and flagging it would be permanent noise.

    ``degraded_reason`` carries ``"ExcType: message"`` from the failed vec
    query for diagnostics (also logged as the existing ``vec query failed;
    falling back to BM25`` warning).
    """

    results: list[Result]
    degraded: bool = False
    degraded_reason: str | None = None


def _updated(result: Result) -> datetime:
    return as_utc(result.memory.frontmatter.updated) or datetime.min.replace(tzinfo=UTC)


def drop_identical(results: list[Result]) -> list[Result]:
    """Keep one hit per identical text, at the best position (ADR 0063).

    Hits are identical when type, title and body all match; the most recently
    updated record stands in for its copies. Records that share a source but
    differ in text are all kept: they are dated versions, not copies.
    """
    best: dict[tuple[str, str | None, str], Result] = {}
    for r in results:
        key = (r.memory.type.value, r.memory.frontmatter.title, r.memory.body)
        kept = best.get(key)
        if kept is None:
            best[key] = r
        elif _updated(r) > _updated(kept):
            best[key] = replace(kept, memory=r.memory)
    return list(best.values())


def _sanitize_fts_query(query: str) -> str:
    """Strip FTS5-special characters so natural-language queries don't blow up.

    A query like "what's-new?" otherwise raises a syntax error from FTS5.
    Anything left after stripping is matched as an unquoted token list.
    """
    cleaned = _FTS_SPECIAL_RE.sub(" ", query).strip()
    return cleaned


def rrf_combine(
    bm25_hits: list[FtsHit],
    vec_hits: list[VecHit],
    k: int = DEFAULT_RRF_K,
    bm25_weight: float = 1.0,
    vector_weight: float = 1.0,
) -> list[FusedHit]:
    """Reciprocal Rank Fusion of BM25 and vector hits.

    Score for each memory = sum(weight / (k + rank)) across both lists.
    Vector hits at the chunk level are de-duplicated to one rank per memory,
    taking the best (first-seen) occurrence.

    The weights let callers bias toward one signal — set ``bm25_weight=0``
    for vec-only fusion, ``vector_weight=0`` for BM25-only — without having
    to short-circuit the call.
    """
    fused: dict[str, FusedHit] = {}

    for rank, fts_hit in enumerate(bm25_hits, start=1):
        contribution = bm25_weight / (k + rank)
        existing = fused.get(fts_hit.memory_id)
        if existing is None:
            fused[fts_hit.memory_id] = FusedHit(
                memory_id=fts_hit.memory_id,
                score=contribution,
                bm25_rank=rank,
                vec_rank=None,
            )
        else:
            fused[fts_hit.memory_id] = FusedHit(
                memory_id=existing.memory_id,
                score=existing.score + contribution,
                bm25_rank=rank,
                vec_rank=existing.vec_rank,
            )

    seen_for_vec: set[str] = set()
    vec_rank = 0
    for vec_hit in vec_hits:
        if vec_hit.memory_id in seen_for_vec:
            continue
        seen_for_vec.add(vec_hit.memory_id)
        vec_rank += 1
        contribution = vector_weight / (k + vec_rank)
        existing = fused.get(vec_hit.memory_id)
        if existing is None:
            fused[vec_hit.memory_id] = FusedHit(
                memory_id=vec_hit.memory_id,
                score=contribution,
                bm25_rank=None,
                vec_rank=vec_rank,
                chunk_index=vec_hit.chunk_index,
            )
        else:
            fused[vec_hit.memory_id] = FusedHit(
                memory_id=existing.memory_id,
                score=existing.score + contribution,
                bm25_rank=existing.bm25_rank,
                vec_rank=vec_rank,
                chunk_index=vec_hit.chunk_index,
            )

    return sorted(fused.values(), key=lambda h: h.score, reverse=True)


class _SemanticLegAbandonedError(Exception):
    """The serving search stopped waiting; the leg must not start new work."""


class _SemanticLeg:
    """Deadline + interrupt handle for one search's semantic leg (ADR 0048).

    ``attach``/``detach`` bracket the vector scan on the leg's own borrowed
    reader. ``abandon`` interrupts that reader only while the scan is running
    (both under one lock), so an interrupt can never land on a connection
    that has already gone back to the pool and is serving another search.
    The shared locked connection (``db=None`` fallback) is never interrupted:
    ingest writes run on it.
    """

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._abandoned = False

    def check(self) -> None:
        with self._lock:
            if self._abandoned or time.monotonic() >= self.deadline:
                raise _SemanticLegAbandonedError()

    def attach(self, conn: sqlite3.Connection | None) -> None:
        with self._lock:
            if self._abandoned:
                raise _SemanticLegAbandonedError()
            self._conn = conn

    def detach(self) -> None:
        with self._lock:
            self._conn = None

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            if self._conn is not None:
                self._conn.interrupt()


class Search:
    """Hybrid search orchestrator over a `Vault` + `Index` (+ optional embedder)."""

    def __init__(
        self,
        vault: Vault,
        index: Index,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
        hyde: HydeExpander | None = None,
        shadow: JevShadow | None = None,
        semantic_timeout: float | None = None,
        read_only: bool = False,
    ) -> None:
        self.vault = vault
        self.index = index
        self.embedder = embedder
        # NoOp default keeps the search path branch-free: callers that
        # set ``rerank_top_n`` without configuring a reranker get a
        # silent passthrough (every score 1.0, stable sort preserves
        # the input order). ADR 0017.
        self.reranker = reranker if reranker is not None else NoOpReranker()
        # NoOp default for HyDE: returns the query unchanged so
        # ``use_hyde=True`` without a configured expander is a no-op
        # rather than a crash. ADR 0018.
        self.hyde = hyde if hyde is not None else NoOpExpander()
        # Shadow-mode Jev reranking (ADR 0044): scores a wider pool in the
        # background after results are served; never alters them.
        self.shadow = None if read_only else shadow
        # Read-only serving (``memstem mcp --read-only``): search must not write
        # anything. Disables the query log, the Jev shadow ledger and the
        # rerank / HyDE caches regardless of what the caller passes.
        self.read_only = read_only
        # ADR 0048: wall-clock cap on the semantic leg (query embed + vector
        # scan). ``None`` keeps the original inline, unbounded behavior.
        self.semantic_timeout = semantic_timeout
        self._semantic_pool: ThreadPoolExecutor | None = None
        self._semantic_pool_lock = threading.Lock()

    def query_bm25(
        self,
        query: str,
        limit: int = 10,
        types: list[str] | None = None,
        db: sqlite3.Connection | None = None,
    ) -> list[FtsHit]:
        sanitized = _sanitize_fts_query(query)
        if not sanitized:
            return []
        try:
            return self.index.query_fts(sanitized, limit=limit, types=types, db=db)
        except Exception as exc:
            logger.warning("FTS query failed for %r: %s", query, exc)
            return []

    def query_vec(
        self,
        query_embedding: list[float],
        limit: int = 10,
        types: list[str] | None = None,
        db: sqlite3.Connection | None = None,
    ) -> list[VecHit]:
        return self.index.query_vec(query_embedding, limit=limit, types=types, db=db)

    def search(
        self,
        query: str,
        limit: int = 10,
        types: list[str] | None = None,
        rrf_k: int = DEFAULT_RRF_K,
        bm25_weight: float = 1.0,
        vector_weight: float = 1.0,
        importance_weight: float = DEFAULT_IMPORTANCE_WEIGHT,
        type_bias: dict[str, float] | None = None,
        recency: RecencyPolicy | None = None,
        include_expired: bool = False,
        include_deprecated: bool = False,
        include_deleted: bool = False,
        mmr_lambda: float | None = None,
        mmr_scope: MmrScope = "all",
        rerank_top_n: int | None = None,
        use_hyde: bool = False,
        log_client: str | None = None,
        log_max_rows: int = DEFAULT_QUERY_LOG_MAX_ROWS,
    ) -> list[Result]:
        """Run hybrid search and materialize the top `limit` results from the vault.

        BM25 always runs. Vector search runs only when an embedder is configured;
        on embedder failure we log and fall back to BM25-only so the daemon
        never goes mute. Callers that need to *see* that fallback (ADR 0032)
        should use :meth:`search_with_status`, which returns the same results
        wrapped in a :class:`SearchOutcome` with the ``degraded`` flag; this
        method keeps the historical list-only shape.

        ``rrf_k``, ``bm25_weight``, and ``vector_weight`` control the fusion —
        the CLI and MCP server thread the configured ``SearchConfig`` values
        through here so users can tune ranking from ``_meta/config.yaml``.

        ``importance_weight`` (ADR 0008 Tier 1 alpha) post-multiplies each
        hit's RRF score by ``(1 + alpha * importance)``. ``0.0`` disables
        the boost entirely (RRF order is final). The default ``0.2`` lets
        importance act as a tiebreaker without overwhelming relevance.
        Records without an explicit ``importance`` get the neutral default
        (``0.5``) so un-scored records don't lose ranking just because no
        one annotated them.

        ``type_bias`` (ranking policy) further multiplies each hit's score
        by a per-type weight. Curated/derived records (``distillation``,
        ``memory``, ``skill``, ``project``) are boosted slightly above
        neutral; raw ``session`` records are slightly demoted, so
        identical-relevance hits prefer the rolled-up form. ``None``
        falls through to ``DEFAULT_TYPE_BIAS_NEUTRAL`` for every type
        (no policy applied — pre-0.10 behaviour). Pass an empty dict
        ``{}`` for the same effect when you want the parameter to be
        explicit at the call site.

        ``recency`` (ADR 0054) multiplies each hit's score by
        ``1 + weight * 2 ** (-age / half_life)``, age measured now from the
        record's content date. ``None`` (the default) leaves scores alone.
        The policy is dropped for a query that names an earlier time when
        ``skip_historical_queries`` is set. See :mod:`memstem.core.recency`.

        ``log_client`` (ADR 0008 Tier 1 query log) tags retrieval-log rows
        with the call site (``"cli"``, ``"mcp"``, ``"http"``). Pass
        ``None`` to disable logging for this call — useful for tests and
        for internal calls where you don't want to credit anything to
        importance. Logging failures are warned and swallowed; they
        never break search.

        Records whose ``valid_to`` has elapsed are filtered out by default
        (ADR 0011 PR-B). Pass ``include_expired=True`` to surface them
        anyway — useful for audit or debugging "where did that transient
        record go?" questions.

        Records carrying a ``deprecated_by`` pointer (ADR 0012 — the W3
        retro pass and future Layer 3 resolutions both set this) are
        also filtered by default. Pass ``include_deprecated=True`` to
        surface them.

        Records carrying a ``deleted_at`` tombstone (ADR 0026 — set by the
        source-deletion sweep when an authored source file was deleted
        locally) are also filtered by default. Pass ``include_deleted=True``
        to surface them for audit or recovery.

        ``mmr_lambda`` enables Maximal Marginal Relevance diversification
        (ADR 0016) on the materialized top-K. ``None`` (the default)
        disables MMR — RRF + importance ordering is final. A float in
        ``[0, 1]`` activates the diversifier: ``0.7`` is the literature
        default; ``1.0`` reduces to identity; ``0.0`` is pure novelty.
        MMR adds one cosine computation per ``(picked, candidate)`` pair
        — bounded by ``limit`` — so the overhead is negligible for
        typical top-10 queries.

        ``mmr_scope`` (ADR 0063) says which searches ``mmr_lambda`` applies to.
        ``"all"`` (the default) is every search. ``"jev"`` is only the
        searches a serving Jev reranker reorders; any other search, including
        one where Jev fails, keeps relevance order with identical texts shown
        once.

        ``rerank_top_n`` enables cross-encoder reranking (ADR 0017).
        ``None`` (the default) skips rerank entirely. An integer N
        re-scores the top-N materialized candidates via
        :attr:`reranker` and re-sorts by the new score before MMR /
        truncation. Rerank ties break on the original RRF score so
        ordering is deterministic. The rerank stage runs *before* MMR
        so MMR diversifies the precision-ordered pool rather than
        the importance-ordered one.

        ``use_hyde`` enables HyDE query expansion (ADR 0018). When
        ``False`` (the default), the original query embedding feeds
        vec retrieval. When ``True``, the configured :attr:`hyde`
        expander rewrites the query into a hypothetical-answer passage
        (subject to its ``should_expand`` gate); that passage is
        embedded as the vec query. BM25 always uses the original
        query — HyDE replaces semantic-space proximity, not lexical
        match. With no embedder configured, HyDE is silently skipped.
        """
        return self.search_with_status(
            query,
            limit=limit,
            types=types,
            rrf_k=rrf_k,
            bm25_weight=bm25_weight,
            vector_weight=vector_weight,
            importance_weight=importance_weight,
            type_bias=type_bias,
            recency=recency,
            include_expired=include_expired,
            include_deprecated=include_deprecated,
            include_deleted=include_deleted,
            mmr_lambda=mmr_lambda,
            mmr_scope=mmr_scope,
            rerank_top_n=rerank_top_n,
            use_hyde=use_hyde,
            log_client=log_client,
            log_max_rows=log_max_rows,
        ).results

    def search_with_status(
        self,
        query: str,
        limit: int = 10,
        types: list[str] | None = None,
        rrf_k: int = DEFAULT_RRF_K,
        bm25_weight: float = 1.0,
        vector_weight: float = 1.0,
        importance_weight: float = DEFAULT_IMPORTANCE_WEIGHT,
        type_bias: dict[str, float] | None = None,
        recency: RecencyPolicy | None = None,
        include_expired: bool = False,
        include_deprecated: bool = False,
        include_deleted: bool = False,
        mmr_lambda: float | None = None,
        mmr_scope: MmrScope = "all",
        rerank_top_n: int | None = None,
        use_hyde: bool = False,
        log_client: str | None = None,
        log_max_rows: int = DEFAULT_QUERY_LOG_MAX_ROWS,
        shadow_client: str | None = None,
    ) -> SearchOutcome:
        """Like :meth:`search`, but returns a :class:`SearchOutcome` (ADR 0032).

        Identical parameters, retrieval, and ranking. The outcome wraps the
        result list together with the ``degraded`` flag so callers can
        surface "the embedder failed and this call fell back to keyword-only
        BM25" instead of hiding it in a log line. See :meth:`search` for the
        full parameter documentation.

        Concurrency (ADR 0035): index *reads* run on a borrowed read-only
        connection so they never queue behind bulk ingest holding
        ``Index.lock``; WAL gives the reader a consistent snapshot. Cache
        and log *writes* (HyDE, rerank, query log) stay on the shared
        locked connection. The in-flight counter around the whole call is
        the signal bulk ingest uses to yield.

        ``shadow_client`` (ADR 0044) names the caller ("http"/"mcp") when a
        :attr:`shadow` is configured: the served hits plus the next-best
        candidates this same search already materialized (pre-MMR, RRF
        order) are queued for Jev scoring. No second search runs, and the
        served outcome is returned unchanged either way.
        """
        if self.read_only:
            log_client = None
            shadow_client = None
        wants_shadow = (
            self.shadow is not None
            and shadow_client is not None
            and self.shadow.wants(query, limit, types)
        )
        serving = self.shadow is not None and wants_shadow and self.shadow.settings.serve
        by_relevance = mmr_lambda is not None and mmr_scope == "jev"
        pool: list[Result] | None = [] if wants_shadow else None
        outcome = self._search_once(
            query,
            limit=limit,
            types=types,
            rrf_k=rrf_k,
            bm25_weight=bm25_weight,
            vector_weight=vector_weight,
            importance_weight=importance_weight,
            type_bias=type_bias,
            recency=recency,
            include_expired=include_expired,
            include_deprecated=include_deprecated,
            include_deleted=include_deleted,
            mmr_lambda=mmr_lambda,
            rerank_top_n=rerank_top_n,
            use_hyde=use_hyde,
            log_client=log_client,
            log_max_rows=log_max_rows,
            pool_out=pool,
            relevance_order=by_relevance and not serving,
        )
        if self.shadow is not None and shadow_client is not None and pool is not None:
            if self.shadow.settings.serve:
                # ADR 0047: inline rerank; None (any failure) keeps the normal order.
                reordered = self.shadow.serve(
                    client=shadow_client,
                    query=query,
                    limit=limit,
                    served=outcome.results,
                    candidates=pool,
                    degraded=outcome.degraded,
                )
                if reordered is not None:
                    outcome = replace(outcome, results=reordered)
                elif by_relevance:
                    # ADR 0063: Jev failed, so there is nothing to diversify for.
                    outcome = replace(outcome, results=drop_identical(pool)[:limit])
                return outcome
            try:
                self.shadow.submit(
                    client=shadow_client,
                    query=query,
                    limit=limit,
                    served=outcome.results,
                    candidates=pool,
                    degraded=outcome.degraded,
                    busy=lambda: self.index.searches_in_flight,
                )
            except Exception as exc:  # shadow must never affect served results
                logger.warning("jev shadow: submit raised %s: %s", type(exc).__name__, exc)
        return outcome

    def _search_once(
        self,
        query: str,
        *,
        limit: int,
        types: list[str] | None,
        rrf_k: int,
        bm25_weight: float,
        vector_weight: float,
        importance_weight: float,
        type_bias: dict[str, float] | None,
        recency: RecencyPolicy | None,
        include_expired: bool,
        include_deprecated: bool,
        include_deleted: bool,
        mmr_lambda: float | None,
        rerank_top_n: int | None,
        use_hyde: bool,
        log_client: str | None,
        log_max_rows: int,
        pool_out: list[Result] | None = None,
        relevance_order: bool = False,
    ) -> SearchOutcome:
        self.index.search_started()
        try:
            with self.index.reader() as rdb:
                return self._retrieve_and_rank(
                    query,
                    limit=limit,
                    types=types,
                    rrf_k=rrf_k,
                    bm25_weight=bm25_weight,
                    vector_weight=vector_weight,
                    importance_weight=importance_weight,
                    type_bias=type_bias,
                    recency=recency,
                    include_expired=include_expired,
                    include_deprecated=include_deprecated,
                    include_deleted=include_deleted,
                    mmr_lambda=mmr_lambda,
                    rerank_top_n=rerank_top_n,
                    use_hyde=use_hyde,
                    log_client=log_client,
                    log_max_rows=log_max_rows,
                    rdb=rdb,
                    pool_out=pool_out,
                    relevance_order=relevance_order,
                )
        finally:
            self.index.search_finished()

    def _retrieve_and_rank(
        self,
        query: str,
        *,
        limit: int,
        types: list[str] | None,
        rrf_k: int,
        bm25_weight: float,
        vector_weight: float,
        importance_weight: float,
        type_bias: dict[str, float] | None,
        recency: RecencyPolicy | None,
        include_expired: bool,
        include_deprecated: bool,
        include_deleted: bool,
        mmr_lambda: float | None,
        rerank_top_n: int | None,
        use_hyde: bool,
        log_client: str | None,
        log_max_rows: int,
        rdb: sqlite3.Connection | None,
        pool_out: list[Result] | None = None,
        relevance_order: bool = False,
    ) -> SearchOutcome:
        """The retrieval pipeline behind :meth:`search_with_status`.

        ``rdb`` is the borrowed read-only connection (or ``None`` to use
        the shared locked connection — the pre-ADR-0035 behavior).
        """
        vec: list[VecHit] = []
        query_embedding: list[float] | None = None
        degraded = False
        degraded_reason: str | None = None
        if self.embedder is not None and self.semantic_timeout is not None:
            # ADR 0048: run the semantic leg beside BM25 under a deadline;
            # on overrun serve keyword-only results instead of hanging.
            leg = _SemanticLeg(time.monotonic() + self.semantic_timeout)
            future = self._semantic_executor().submit(
                self._run_semantic_leg, leg, query, use_hyde, limit * OVERFETCH_MULTIPLIER, types
            )
            bm25 = self.query_bm25(query, limit=limit * OVERFETCH_MULTIPLIER, types=types, db=rdb)
            try:
                query_embedding, vec = future.result(
                    timeout=max(0.0, leg.deadline - time.monotonic())
                )
            except (FutureTimeoutError, _SemanticLegAbandonedError):
                leg.abandon()
                query_embedding, vec = None, []
                degraded = True
                degraded_reason = (
                    f"semantic search exceeded {self.semantic_timeout:g}s; keyword-only results"
                )
                logger.warning("search: %s", degraded_reason)
            except Exception as exc:
                logger.warning("vec query failed; falling back to BM25: %s", exc)
                query_embedding, vec = None, []
                degraded = True
                degraded_reason = f"{type(exc).__name__}: {exc}"
        else:
            bm25 = self.query_bm25(query, limit=limit * OVERFETCH_MULTIPLIER, types=types, db=rdb)
        if self.embedder is not None and self.semantic_timeout is None:
            embed_input = self._maybe_expand_for_hyde(query, use_hyde=use_hyde)
            try:
                # embed_query applies the query-only instruction prefix for
                # instruction-tuned retrievers (ADR 0025); a no-op for models
                # without query_instruction set.
                query_embedding = self.embedder.embed_query(embed_input)
                vec = self.query_vec(
                    query_embedding,
                    limit=limit * OVERFETCH_MULTIPLIER,
                    types=types,
                    db=rdb,
                )
            except Exception as exc:
                logger.warning("vec query failed; falling back to BM25: %s", exc)
                query_embedding = None
                degraded = True
                degraded_reason = f"{type(exc).__name__}: {exc}"

        fused = rrf_combine(
            bm25,
            vec,
            k=rrf_k,
            bm25_weight=bm25_weight,
            vector_weight=vector_weight,
        )
        # Materialize a wider pool when MMR or rerank wants more
        # candidates than the final ``limit``. The pool size is the
        # max of all enabled stages so each stage gets the breadth it
        # asked for. ADR 0016 (MMR) defaults to OVERFETCH_MULTIPLIER *
        # limit; ADR 0017 (rerank) sizes by ``rerank_top_n``.
        materialize_limit = limit
        if relevance_order or (mmr_lambda is not None and query_embedding is not None):
            materialize_limit = max(materialize_limit, limit * OVERFETCH_MULTIPLIER)
        if rerank_top_n is not None and rerank_top_n > 0:
            materialize_limit = max(materialize_limit, rerank_top_n)
        results = self._materialize(
            fused,
            limit=materialize_limit,
            importance_weight=importance_weight,
            type_bias=type_bias,
            # ADR 0054: a query that names an earlier time gets no recency edge.
            recency=policy_for_query(recency, query),
            include_expired=include_expired,
            include_deprecated=include_deprecated,
            include_deleted=include_deleted,
            db=rdb,
        )
        if rerank_top_n is not None and rerank_top_n > 0 and results:
            results = self._apply_rerank(query, results, top_n=rerank_top_n)
        if pool_out is not None:
            # ADR 0044: the shadow reranker's candidate pool is what this
            # search already materialized, before MMR diversifies/truncates.
            pool_out.extend(results)
        if relevance_order:
            results = drop_identical(results)[:limit]
        elif mmr_lambda is not None and query_embedding is not None:
            results = mmr_rerank(
                results,
                query_embedding,
                lambda r: self._first_chunk_embedding(str(r.memory.id), db=rdb),
                lambda_=mmr_lambda,
                k=limit,
            )
        else:
            results = results[:limit]
        if log_client is not None and results:
            self._log_results(
                query=query, results=results, client=log_client, max_rows=log_max_rows
            )
        return SearchOutcome(
            results=results,
            degraded=degraded,
            degraded_reason=degraded_reason,
        )

    def _semantic_executor(self) -> ThreadPoolExecutor:
        with self._semantic_pool_lock:
            if self._semantic_pool is None:
                self._semantic_pool = ThreadPoolExecutor(
                    max_workers=SEMANTIC_WORKERS, thread_name_prefix="memstem-semantic"
                )
            return self._semantic_pool

    def _run_semantic_leg(
        self,
        leg: _SemanticLeg,
        query: str,
        use_hyde: bool,
        fetch_limit: int,
        types: list[str] | None,
    ) -> tuple[list[float], list[VecHit]]:
        """Query embed + vector scan on a reader of its own (ADR 0048).

        The caller's reader keeps serving BM25 and materialization, so an
        overrunning scan never blocks them. The scan's connection is
        registered with ``leg`` so an abandoned leg can interrupt it.
        """
        assert self.embedder is not None
        leg.check()
        embedding = self.embedder.embed_query(self._maybe_expand_for_hyde(query, use_hyde=use_hyde))
        leg.check()
        with self.index.reader() as vdb:
            leg.attach(vdb)
            try:
                hits = self.query_vec(embedding, limit=fetch_limit, types=types, db=vdb)
            finally:
                leg.detach()
        return embedding, hits

    def _first_chunk_embedding(
        self, memory_id: str, db: sqlite3.Connection | None = None
    ) -> list[float] | None:
        """Return the first chunk's embedding for ``memory_id``.

        Used by MMR to compute pairwise similarity between candidates.
        Returns ``None`` when the memory has no vectors (e.g. embedder
        failed at ingest or the worker hasn't drained yet) — MMR handles
        this case by appending such candidates after the diversified pool.

        The lookup goes through the vec0 PRIMARY KEY (``chunk_id``, built
        as ``f"{memory_id}:{chunk_index}"`` by ``Index.upsert_vectors``) — a
        point query. Filtering on the ``memory_id``/``chunk_index``
        metadata columns instead forces vec0 into a full table scan
        (~0.4s per call on a 68k-chunk 4096-dim index; over N MMR
        candidates it was the bulk of a measured ~10s daemon search).
        """
        if db is not None:
            row = db.execute(
                """
                SELECT embedding FROM memories_vec
                WHERE chunk_id = ?
                """,
                (f"{memory_id}:0",),
            ).fetchone()
        else:
            with self.index._lock:
                row = self.index.db.execute(
                    """
                    SELECT embedding FROM memories_vec
                    WHERE chunk_id = ?
                    """,
                    (f"{memory_id}:0",),
                ).fetchone()
        if row is None:
            return None
        blob = row[0]
        if not isinstance(blob, bytes | bytearray):
            return None
        n_floats = len(blob) // 4
        if n_floats == 0:
            return None
        return list(struct.unpack(f"{n_floats}f", blob))

    def _maybe_expand_for_hyde(self, query: str, *, use_hyde: bool) -> str:
        """Return the string to feed the embedder for vec retrieval.

        Per ADR 0018: HyDE expands the query into a hypothetical
        passage and embeds the passage in place of the query. The
        original query is preserved for BM25.

        Skips expansion when:
        - ``use_hyde`` is False (default) — the bypass path.
        - The expander's ``should_expand`` gate rejects the query.
        - The expander returns the empty string (LLM unreachable);
          falling back keeps search alive.
        """
        if not use_hyde:
            return query
        if not self.hyde.should_expand(query):
            return query
        hypothesis = (
            self.hyde.expand_cached(query)
            if self.read_only
            else self.hyde.expand_cached(query, db=self.index.db, lock=self.index.lock)
        )
        if not hypothesis:
            return query
        return hypothesis

    def _apply_rerank(
        self,
        query: str,
        results: list[Result],
        top_n: int,
    ) -> list[Result]:
        """Re-score the top-N materialized results via the configured reranker.

        Per ADR 0017: the rerank stage runs after RRF + importance and
        before MMR. Only the first ``top_n`` results are re-scored;
        anything past ``top_n`` keeps its original RRF order. The
        re-scored slice is sorted by ``(rerank_score, original_score)``
        descending so RRF acts as the tiebreaker.

        On any reranker failure, the candidates retain their input
        order — :meth:`Reranker.score_candidates` already swallows
        per-call exceptions and returns ``0.0`` for that slot, so the
        fallback degrades gracefully rather than crashing the search.
        """
        head = results[:top_n]
        tail = results[top_n:]
        candidates = [RerankCandidate.from_memory(r.memory) for r in head]
        # The lock is passed INTO score_candidates so it guards only the cache
        # DB ops, not the per-candidate LLM calls — holding it across N reranker
        # round-trips would stall the embed workers and other searches.
        if self.read_only:
            # No cache table writes: score uncached.
            scores = self.reranker.score_candidates(query, candidates)
        else:
            scores = self.reranker.score_candidates(
                query, candidates, db=self.index.db, lock=self.index.lock
            )
        # Pair (rerank_score, original RRF score) for stable composite
        # ordering. Higher rerank wins; ties break on RRF (which itself
        # already encodes importance boost) so two ``1.0`` reranks
        # don't shuffle randomly.
        ordered = sorted(
            zip(scores, head, strict=True),
            key=lambda pair: (pair[0], pair[1].score),
            reverse=True,
        )
        return [r for _, r in ordered] + tail

    def _log_results(
        self,
        *,
        query: str,
        results: list[Result],
        client: str,
        max_rows: int,
    ) -> None:
        """Append one row per surfaced result to the query log.

        Wrapped here (rather than at every call site) so failures stay
        local to the search path's catch — :func:`log_search_results`
        already absorbs ``sqlite3.Error``, but a programming error inside
        this wrapper would otherwise propagate.
        """
        try:
            hits = [
                LoggedHit(memory_id=str(r.memory.id), rank=i + 1, score=r.score)
                for i, r in enumerate(results)
            ]
            log_search_results(
                self.index.db,
                query=query,
                hits=hits,
                client=client,
                max_rows=max_rows,
                lock=self.index.lock,
            )
        except Exception as exc:
            logger.warning("query_log: unexpected error during search logging: %s", exc)

    def _materialize(
        self,
        hits: list[FusedHit],
        limit: int,
        importance_weight: float = DEFAULT_IMPORTANCE_WEIGHT,
        type_bias: dict[str, float] | None = None,
        recency: RecencyPolicy | None = None,
        include_expired: bool = False,
        include_deprecated: bool = False,
        include_deleted: bool = False,
        db: sqlite3.Connection | None = None,
    ) -> list[Result]:
        """Read each fused hit's `Memory` from the vault, optionally re-score, sort, truncate.

        When the importance boost is off AND no type bias or recency
        policy is configured, RRF order is already final and the loop short-circuits as soon as
        ``limit`` results accumulate. When either re-scoring stage is
        active, results may re-order, so we materialize a wider pool
        (capped at ``limit * OVERFETCH_MULTIPLIER``) before sorting by
        the final score. The materialization cost is bounded; the cost
        is one extra ``Memory.read()`` per pool entry that wouldn't have
        been read in the short-circuit path.
        """
        now = datetime.now(tz=UTC)
        boost_active = importance_weight != 0.0
        bias_active = bool(type_bias)
        rescore_active = boost_active or bias_active or recency is not None
        pool_target = max(limit * OVERFETCH_MULTIPLIER, limit) if rescore_active else limit

        pool: list[Result] = []
        for hit in hits:
            if len(pool) >= pool_target:
                break
            # Route through `Index.get_path` so the read holds
            # `Index._lock`. Bare `index.db.execute(...)` here used
            # to race the embed worker's locked calls in the daemon
            # process and trip `InterfaceError: bad parameter or other
            # API misuse` on the worker thread.
            path = self.index.get_path(hit.memory_id, db=db)
            if path is None:
                logger.warning("hit %s missing from memories table", hit.memory_id)
                continue
            try:
                memory = self.vault.read(path)
            except MemoryNotFoundError:
                logger.warning(
                    "hit %s references missing vault file %s",
                    hit.memory_id,
                    path,
                )
                continue
            if not include_expired and self._is_expired(memory, now):
                continue
            if not include_deprecated and memory.frontmatter.deprecated_by is not None:
                continue
            if not include_deleted and memory.frontmatter.deleted_at is not None:
                continue
            score = self._apply_importance(hit.score, memory, importance_weight)
            score = self._apply_type_bias(score, memory, type_bias)
            if recency is not None:
                score *= recency_multiplier(memory, now, recency)
            pool.append(
                Result(
                    memory=memory,
                    score=score,
                    bm25_rank=hit.bm25_rank,
                    vec_rank=hit.vec_rank,
                    chunk_index=hit.chunk_index,
                )
            )

        if rescore_active:
            pool.sort(key=lambda r: r.score, reverse=True)
        return pool[:limit]

    @staticmethod
    def _apply_importance(
        rrf_score: float,
        memory: Memory,
        importance_weight: float,
    ) -> float:
        """Apply ADR 0008's importance multiplier to an RRF score.

        Returns ``rrf_score`` unchanged when ``importance_weight == 0``.
        Otherwise: ``rrf_score * (1 + importance_weight * effective_importance)``,
        where ``effective_importance`` is the frontmatter value or
        :data:`DEFAULT_IMPORTANCE` if unset.
        """
        if importance_weight == 0.0:
            return rrf_score
        importance = memory.frontmatter.importance
        if importance is None:
            importance = DEFAULT_IMPORTANCE
        return rrf_score * (1.0 + importance_weight * importance)

    @staticmethod
    def _apply_type_bias(
        score: float,
        memory: Memory,
        type_bias: dict[str, float] | None,
    ) -> float:
        """Apply the per-type ranking multiplier configured in
        :class:`~memstem.config.SearchConfig.type_bias`.

        Types not present in the mapping fall through to
        :data:`DEFAULT_TYPE_BIAS_NEUTRAL` (``1.0``) so adding a new
        :class:`~memstem.core.frontmatter.MemoryType` never silently
        zeroes its score. Returns ``score`` unchanged when the mapping
        is empty or ``None``.
        """
        if not type_bias:
            return score
        weight = type_bias.get(memory.type.value, DEFAULT_TYPE_BIAS_NEUTRAL)
        return score * weight

    @staticmethod
    def _is_expired(memory: Memory, now: datetime) -> bool:
        valid_to = memory.frontmatter.valid_to
        return valid_to is not None and valid_to <= now


__all__ = [
    "DEFAULT_IMPORTANCE",
    "DEFAULT_IMPORTANCE_WEIGHT",
    "DEFAULT_RERANK_TOP_N",
    "DEFAULT_RRF_K",
    "DEFAULT_TYPE_BIAS_NEUTRAL",
    "FusedHit",
    "Result",
    "Search",
    "SearchOutcome",
    "rrf_combine",
]
