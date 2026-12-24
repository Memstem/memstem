"""Configuration loading and defaults."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

PROVIDER_PROFILES: dict[str, dict[str, object]] = {
    "ollama": {
        "model": "nomic-embed-text",
        "dimensions": 768,
        "api_key_env": None,
    },
    "openai": {
        "model": "text-embedding-3-large",
        "dimensions": 3072,
        "api_key_env": "OPENAI_API_KEY",
    },
    "gemini": {
        "model": "gemini-embedding-2-preview",
        "dimensions": 768,
        "api_key_env": "GEMINI_API_KEY",
    },
    "voyage": {
        "model": "voyage-3",
        "dimensions": 1024,
        "api_key_env": "VOYAGE_API_KEY",
    },
}
"""Known-good defaults for each shipped provider. Used by
``EmbeddingConfig.for_provider()`` to populate a fresh config without
the caller having to remember the right model + dimensions + env var
combination. Override any field via the constructor as usual."""


class EmbeddingConfig(BaseModel):
    """Embedding model configuration.

    Memstem ships four backends; pick one via ``provider`` and supply
    only that one's fields. API keys live in environment variables
    named by ``api_key_env`` (never written to the vault):

    - ``ollama`` (default) — local. Requires no API key. ``base_url``
      defaults to ``http://localhost:11434``.
    - ``openai`` — OpenAI or any OpenAI-compatible endpoint (Together,
      Mistral, Groq, vLLM, LM Studio, ...). Set ``base_url`` to the
      provider's URL when not using OpenAI directly.
    - ``gemini`` — Google's Generative Language API.
    - ``voyage`` — Voyage AI (Anthropic's embedding partner).

    Use :meth:`for_provider` to build a config with sensible per-provider
    defaults (model, dimensions, ``api_key_env``).
    """

    provider: str = "ollama"
    model: str = "nomic-embed-text"
    base_url: str | None = None
    """Override the provider's default base URL. Defaults to ``http://localhost:11434``
    for ollama; provider-specific defaults for openai/gemini/voyage."""

    dimensions: int = Field(default=768, ge=1)

    api_key_env: str | None = None
    """Name of the environment variable holding the API key. Defaults
    to ``OPENAI_API_KEY`` / ``GEMINI_API_KEY`` / ``VOYAGE_API_KEY``
    depending on provider; ignored for ollama."""

    workers: int = Field(default=2, ge=1)
    """Concurrent embedding workers draining the queue. CPU-bound Ollama
    is happiest at 1; API providers tolerate higher values (4 is a
    sensible cap to avoid hitting per-account rate limits)."""

    batch_size: int = Field(default=8, ge=1)
    """How many records the worker pulls from the queue per iteration.
    Each record's chunks are batched in a single API call when the
    backend supports it."""

    timeout: float = Field(default=120.0, gt=0)
    """Per-request timeout (seconds) for BACKGROUND document embedding.
    Generous by default because bulk ingest can queue many requests and a
    slow-but-working backend should not fail records. See ADR 0030."""

    query_timeout: float = Field(default=5.0, gt=0)
    """Per-request timeout (seconds) for INTERACTIVE search-query embedding.
    Short on purpose: when the embedder is briefly unreachable a search must
    degrade to BM25 in seconds, not hang for ``timeout`` seconds. See ADR 0030."""

    circuit_breaker_failures: int = Field(default=4, ge=0)
    """Consecutive transient embed failures before the circuit opens. ``0``
    disables the breaker. While open, embed calls fail fast (search falls back
    to BM25 instantly and workers back off) instead of hammering a struggling
    endpoint — the amplifier behind the 2026-07 embed-storm incident. See ADR 0030."""

    circuit_breaker_cooldown_s: float = Field(default=30.0, ge=0)
    """Seconds the embed circuit stays open after tripping, before it lets a
    single trial request through to test recovery. See ADR 0030."""

    max_request_inputs: int | None = Field(default=None, ge=1)
    """Max inputs per embedding request (openai provider only). ``None``
    auto-picks by endpoint: 100 for OpenAI Inc., 32 for self-hosted
    OpenAI-compatible servers (vLLM/TGI/LM Studio), which cap lower — our
    T4 vLLM box rejects >32. Set explicitly to override for a server that
    allows more."""

    supports_images: bool = False
    """Whether the embedder can embed images into the same vector space as
    text. Only multimodal backends (e.g. Qwen3-VL served via vLLM) support
    this; leave False for text-only models. See ADR 0025."""

    query_instruction: str | None = None
    """Instruction prefix applied to *queries only* for instruction-tuned
    retrievers (Qwen3-Embedding / Qwen3-VL): queries are embedded as
    ``Instruct: {query_instruction}\\nQuery: {q}`` while documents stay raw.
    ``None`` (default) = no prefix, correct for non-instruction models
    (mxbai/ollama/etc.). See ADR 0025."""

    @classmethod
    def for_provider(cls, provider: str) -> EmbeddingConfig:
        """Build a config pre-populated with sensible defaults for ``provider``.

        Raises :class:`ValueError` if the provider isn't in
        :data:`PROVIDER_PROFILES`. Use this when scripted setup needs
        a working config without remembering each provider's right
        model + dimensions + env var combination.
        """
        provider_lc = provider.lower()
        if provider_lc not in PROVIDER_PROFILES:
            known = ", ".join(sorted(PROVIDER_PROFILES))
            raise ValueError(f"unknown embedder provider {provider!r}. Known: {known}")
        profile = PROVIDER_PROFILES[provider_lc]
        return cls(provider=provider_lc, **profile)  # type: ignore[arg-type]


DEFAULT_TYPE_BIAS: dict[str, float] = {
    "distillation": 1.10,
    "memory": 1.05,
    "skill": 1.05,
    "project": 1.05,
    "decision": 1.05,
    "person": 1.0,
    "daily": 1.0,
    "session": 0.85,
}
"""Default per-type ranking multiplier applied after RRF + importance.

The intent is to make default search clearly prefer **curated and derived**
records (distillations, extracted memories, skills, project records) over
**raw** records (conversational sessions). Values are intentionally bounded
in ``[0.85, 1.10]`` — small enough that a clearly-better raw match still
wins on relevance, large enough to break ties in favour of derived content.

Operators tune this via ``search.type_bias`` in ``_meta/config.yaml``;
unspecified types fall back to ``1.0`` (neutral). Setting every type to
``1.0`` recovers the pre-bias behaviour exactly."""


class RerankerConfig(BaseModel):
    """LLM-as-judge reranker backend (ADR 0017).

    Disabled by default — leaving ``enabled=False`` keeps the search
    path on the NoOp reranker (a passthrough). Enable it and set
    :attr:`~SearchConfig.rerank_top_n` to re-score the top-N candidates
    with a cross-encoder-style LLM judge for a precision lift.

    ``provider`` selects the backend:

    - ``openai`` (default) — any OpenAI-compatible ``/chat/completions``
      endpoint. This covers OpenAI itself *and* self-hosted vLLM/LM Studio
      servers (e.g. a self-hosted Gemma box at
      ``http://localhost:8000/v1`` serving ``gemma-4-e4b-it``). Set
      ``base_url`` to the server and ``model`` to the served name.
    - ``ollama`` — a local Ollama model via ``/api/generate``.
    """

    enabled: bool = False
    provider: str = "openai"
    model: str = "gpt-4o-mini"
    base_url: str | None = None
    """Override the provider's default endpoint. ``None`` uses the
    provider default (OpenAI's API for ``openai``, localhost:11434 for
    ``ollama``). Point this at a self-hosted OpenAI-compatible server to
    keep reranking in-VPC."""
    api_key_env: str = "OPENAI_API_KEY"
    """Env var (or ``memstem auth``/secrets.yaml entry) holding the API
    key for the ``openai`` provider. Self-hosted endpoints ignore the
    value but still require one to be present."""


class JevShadowConfig(BaseModel):
    """Shadow-mode Jev reranking (ADR 0044).

    When enabled, each HTTP/MCP search is re-scored by Jev in a background
    thread *after* its results are returned, and the would-be order is
    logged to ``_meta/jev-shadow.db``. Served results never change. The
    defaults reproduce the 2026-09-26 offline pilot (ADR 0043).
    """

    enabled: bool = False
    serve: bool = False
    """ADR 0047: when true, the Jev call runs *inside* the search and its
    order is what the caller receives (top ``limit`` of the pool). Any
    failure, timeout, filter or budget stop returns the normal order
    unchanged. Every run is still logged to the ledger with ``mode``
    ``served``; ``enabled`` must also be true."""
    prefer_recent: bool = False
    """ADR 0054: tell Jev that a document contradicted by a more recently
    updated one in the pool is stale (unless the query asks about an earlier
    time), and send each document's content date (a distillation's source
    session date) instead of its file date. Ledger rows carry
    ``variant = 'prefer-recent'`` so reports can split the two prompts."""
    model: str = "typesafe/jev-1.13"
    endpoint: str = "https://openrouter.ai/api/alpha/decisions"
    api_key_env: str = "OPENROUTER_API_KEY"
    """Env var holding the OpenRouter key; falls back to
    ``secrets.yaml[openrouter]`` (``memstem auth``) for MCP processes that
    don't inherit the daemon's environment."""
    pool_size: int = Field(default=20, ge=5, le=40)
    """Wider search re-run in the background; served hits it missed are
    appended, so Jev sees the same pool shape as the pilot."""
    excerpt_chars: int = Field(default=1600, ge=100)
    request_byte_limit: int = Field(default=30_000, ge=1_000)
    timeout_seconds: float = Field(default=3.0, gt=0)
    """Was 2.0 during the shadow trial; 4 of 348 runs hit it (ADR 0047)."""
    daily_budget_usd: float = Field(default=0.50, ge=0)
    """Hard cap on Jev spend per UTC day across all processes."""
    sample_rate: float = Field(default=1.0, ge=0, le=1)
    min_limit: int = Field(default=3, ge=1)
    """Skip searches asking for fewer hits (liveness probes, lookups)."""
    skip_types: list[str] = Field(default_factory=lambda: ["__watchdog__"])
    skip_sensitive_queries: bool = True
    """Don't send candidates for credential-retrieval queries off-host."""


class RecencyConfig(BaseModel):
    """Query-time recency weighting (ADR 0054). Off by default.

    Each hit's score is multiplied by ``1 + weight * 2 ** (-age / half_life)``
    where age is measured at search time from the record's content date.
    Nothing is written to the vault, so disabling it restores the previous
    ranking exactly.
    """

    enabled: bool = False
    weight: float = Field(default=0.10, ge=0.0, le=1.0)
    """Boost for a record updated today; halves every ``half_life_days``."""
    half_life_days: float = Field(default=30.0, gt=0)
    timeless_types: list[str] = Field(default_factory=lambda: ["skill", "decision", "person"])
    """Types that never go stale; they score as if updated today. Pinned
    records are treated the same way."""
    skip_historical_queries: bool = True
    """Turn the factor off for a search whose query names an earlier time
    ("back in June", "originally", "2025")."""


class SearchConfig(BaseModel):
    """Hybrid search configuration."""

    rrf_k: int = Field(default=60, ge=1)
    bm25_weight: float = 1.0
    vector_weight: float = 1.0
    default_limit: int = Field(default=10, ge=1)
    importance_weight: float = 0.2
    """ADR 0008 Tier 1 alpha. ``final = rrf * (1 + alpha * importance)``.

    ``0.0`` disables the boost entirely (RRF order is final, matching v0.1
    behavior). ``0.2`` is the default — importance acts as a tiebreaker
    rather than a forcing function. Crank it higher (e.g. ``0.5``) to make
    pinned/curated memories outrank conversational noise more aggressively;
    drop it (``0.05``) to keep raw retrieval relevance dominant. The
    documented bound is ``0.0`` to ``1.0``; values outside cause a noisy
    boost without a clear meaning."""

    type_bias: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_TYPE_BIAS))
    """Per-type multiplier applied after the importance boost.

    The full final score is::

        final = rrf * (1 + importance_weight * importance) * type_bias[type]

    Unlisted types default to ``1.0`` (neutral). This is the policy knob
    that makes "prefer distillations and curated memories over raw
    sessions" explicit and tunable. To disable it entirely, set every
    type to ``1.0`` (or supply an empty mapping)."""

    recency: RecencyConfig = Field(default_factory=RecencyConfig)
    """Query-time recency multiplier applied after ``type_bias`` (ADR 0054)."""

    mmr_lambda: float | None = None
    """Maximal Marginal Relevance diversification (ADR 0016) applied in
    the daemon / MCP / CLI search path. ``None`` (default) disables MMR —
    the RRF + importance order is final. A float in ``[0, 1]`` activates
    the diversifier: ``0.7`` is the literature default, ``0.5`` trades a
    little relevance for more topic spread (the value validated on the maintainer's
    corpus), ``1.0`` reduces to identity. See :meth:`Search.search`."""

    mmr_scope: Literal["all", "jev"] = "all"
    """Which searches ``mmr_lambda`` applies to (ADR 0063). ``all`` (default) is
    every search. ``jev`` is only those a serving Jev reranker reorders; others,
    such as read-only MCP connections, keep relevance order with identical texts
    shown once. A per-query ``mmr_lambda`` or ``--mmr`` always applies."""

    rerank_top_n: int | None = Field(default=None, ge=1)
    """Cross-encoder rerank pool size (ADR 0017) applied in the daemon /
    MCP / CLI search path. ``None`` (default) skips rerank entirely. An
    integer N re-scores the top-N materialized candidates via the
    configured :class:`RerankerConfig` reranker before MMR / truncation.
    Only takes effect when ``reranker.enabled`` is also ``True``; if the
    reranker is enabled but this is left ``None`` the daemon falls back to
    ``DEFAULT_RERANK_TOP_N`` so enabling the reranker "just works"."""

    reranker: RerankerConfig = Field(default_factory=RerankerConfig)
    """Reranker backend (ADR 0017). Only consulted when
    ``reranker.enabled`` is ``True``; otherwise the search path stays on
    the NoOp passthrough regardless of ``rerank_top_n``."""

    snippet_mode: Literal["match", "start"] = "match"
    """What a search hit's ``snippet`` shows (ADR 0061). ``match`` (default) is
    the passage that matched; ``start`` is the record's opening text, the only
    behavior before ADR 0061. Restart the daemon and MCP clients to apply."""

    jev_shadow: JevShadowConfig = Field(default_factory=JevShadowConfig)
    """Shadow-mode Jev reranking (ADR 0044). Never changes served results."""

    semantic_timeout_seconds: float | None = Field(default=15.0, gt=0)
    """Wall-clock cap on the semantic leg of a daemon / MCP search — query
    embedding plus the vector scan (ADR 0048). When it is exceeded the search
    returns its keyword (BM25) results flagged ``degraded`` instead of
    hanging, and the overrunning scan is interrupted. A cold page cache can
    otherwise stall the brute-force vec0 scan for minutes. ``null`` restores
    the unbounded behavior."""


class HygieneConfig(BaseModel):
    """Hygiene worker configuration."""

    decay_half_life_days: int = Field(default=90, ge=1)
    """Unused: ADR 0008's write-time decay was never built. Search-time
    recency (``search.recency``, ADR 0054) replaces it."""
    skill_extraction_enabled: bool = True
    query_log_enabled: bool = True
    """ADR 0008 Tier 1 query log (search/get exposure log).

    Records every search-result exposure and every ``memstem_get`` open
    into the bounded ``query_log`` table inside ``_meta/index.db``. The
    hygiene worker reads this log to bump ``importance`` on records the
    user actually retrieved. Set to ``False`` to disable logging
    entirely — useful for shared-host setups where the query text is
    sensitive."""

    query_log_max_rows: int = Field(default=100_000, ge=0)
    """Row cap for the ``query_log`` table. When exceeded, the oldest
    rows are pruned by id to keep the table bounded between hygiene
    sweeps. 100k is roughly 30 days at 100 queries/day with 30 hits
    each. Lower this on storage-constrained hosts; raise it for vaults
    that run hygiene infrequently."""

    # ADR 0023 — in-daemon hygiene loop ----------------------------------

    loop_enabled: bool = True
    """Master switch for the in-daemon hygiene loop (ADR 0023). When
    ``True``, the daemon spawns a background task that runs
    ``distill-sessions``, ``importance``, and ``project-records`` on the
    configured intervals. The CLI hygiene commands continue to work
    either way. Set to ``False`` on multi-tenant containers where the
    operator hasn't authorized LLM spend."""

    loop_poll_interval_seconds: int = Field(default=60, ge=1)
    """How often the loop wakes to check stage timers."""

    distill_interval_seconds: int = Field(default=6 * 3600, ge=0)
    """Cadence for the ``distill-sessions`` stage."""

    importance_interval_seconds: int = Field(default=3600, ge=0)
    """Cadence for the ``importance`` stage."""

    project_records_interval_seconds: int = Field(default=24 * 3600, ge=0)
    """Cadence for the ``project-records`` stage."""

    distill_max_per_cycle: int = Field(default=50, ge=0)
    """Cap on distillations applied per cycle. Prevents a cold vault
    from running thousands of LLM calls on the first tick."""

    distill_recency_days: int = Field(default=30, ge=0)
    """Recency window for the distill-sessions candidate scan: only
    sessions updated within the last N days are considered (matches the
    CLI's ``--recency-days``). ``0`` disables the window entirely —
    every session in the vault is a candidate, which combined with the
    ADR 0038 self-backfill rule re-summarizes the whole history after a
    cap raise. Widen it deliberately (e.g. for a historical backfill),
    then rely on ``distill_max_per_cycle`` to pace the drain."""

    summarizer_provider: str = "openai"
    """Provider used by the loop for distillation + project-records.
    ``"openai"`` (default), ``"ollama"``, or ``"noop"`` to record the
    cycle without calling an LLM."""

    summarizer_model: str | None = None
    """Optional model override. ``None`` uses provider-default
    (``gpt-5.4-mini`` for OpenAI, ``qwen2.5:7b`` for Ollama)."""

    summarizer_base_url: str | None = None
    """Optional ``base_url`` override for the OpenAI-compatible
    summarizer. Useful for self-hosted models (vLLM, TGI, LM Studio,
    LiteLLM) that speak the OpenAI API shape. ``None`` uses the
    provider default (``https://api.openai.com/v1`` for OpenAI,
    ``http://localhost:11434`` for Ollama). Ignored when
    ``summarizer_provider`` is ``noop``."""

    summarizer_max_input_chars: int = Field(default=32000, ge=1000)
    """Cap on session-transcript chars fed to the distill summarizer
    (ADR 0038). Default matches the fleet's self-hosted 16k-token
    Gemma. Raise it ONLY on a host whose summarizer primary route
    reaches a large-context model (e.g. the 128k-token cloud route,
    ~400k chars) — on a 16k-context host an oversized prompt gets a
    400, and the sidecar does not fail over on 4xx. Raising the cap
    is self-backfilling: summaries generated from a harder-truncated
    read become refresh candidates (see ``source_read_chars``)."""

    distill_concurrency: int = Field(default=1, ge=1, le=16)
    """Concurrent summarizer calls during the distill plan phase.
    Default 1 (serial — unchanged behavior). At a raised ADR 0038 cap a
    single call takes minutes, so a serial 50-candidate cycle is
    wall-clock-bound on the backend; a small pool (4 is a good cloud
    default) cuts cycle time proportionally. Safe because the
    summarizer-cache I/O is serialized by ``Index.lock``; keep it
    modest to respect backend rate limits (429s skip-and-retry)."""

    summarizer_timeout_seconds: float = Field(default=120.0, ge=1.0)
    """HTTP timeout for one summarizer call. The 120s default is ample
    for 32k-char prompts; a raised ADR 0038 cap can push single prompts
    to ~100k tokens, where prefill alone can exceed it on a per-token
    cloud route (observed 2026-08-25: a 662KB session deterministically
    timed out at 120s and re-skipped every cycle). Raise alongside
    ``summarizer_max_input_chars``."""

    summarizer_api_key_env: str = "OPENAI_API_KEY"
    """Env var name to read the summarizer API key from. Self-hosted
    OpenAI-compatible servers usually ignore the key value but require
    *some* value, so callers can point this at a different env var
    (e.g. ``MEMSTEM_GEMMA_KEY`` set to a dummy string) to avoid
    polluting the canonical ``OPENAI_API_KEY``."""

    stage_lock_max_age_seconds: int = Field(default=3600, ge=1)
    """A ``running_since:<stage>`` lock older than this is treated as
    crashed and cleared on the next acquire attempt. Keeps the loop
    self-healing across daemon crashes mid-cycle."""

    # ADR 0036 — vec table compaction -------------------------------------

    vec_compact_interval_seconds: int = Field(default=12 * 3600, ge=0)
    """Cadence for the ``vec_compact`` stage's threshold CHECK (the
    occupancy/min-dead gates below decide whether a rebuild actually
    runs). Twice daily since 0.24 (was daily): the check is one count
    query, so a shorter cadence is free when nothing is due, and it halves
    how long a heavy day can leave a vault past the gate before the
    lock-free rebuild (ADR 0040) picks it up. vec0 preallocates full chunks and frees one only when every
    slot in it is dead, so a mass delete that leaves scattered
    survivors (large sources re-chunked, bulk purges, slice rebuilds)
    pins the table — and every KNN scan — at its peak size. A short cadence
    (ADR 0039 made it daily from weekly) keeps scans near the live size on
    high-churn vaults: a week of ADR 0037 re-summaries once grew a
    147k-row table to 60% dead, and every query paid for it."""

    vec_compact_max_occupancy: float = Field(default=0.8, ge=0.0, le=1.0)
    """Only compact when ``live_rows / allocated_slots`` falls below
    this — i.e. when more than 20% of slots are dead (ADR 0039; was
    0.6). At or above it, the scan overhead isn't worth the rebuild.
    With compaction no longer blocking search, running it at a lower
    dead fraction is cheap and keeps every KNN scan small."""

    vec_compact_min_dead_slots: int = Field(default=1_024, ge=0)
    """Only compact when at least this many slots are dead — one full
    vec0 chunk (16 MB at 4096-dim float32). Below a chunk's worth of
    dead slots a rebuild can reclaim at most one chunk, so it is not
    worth even a lock-free pass. The occupancy gate above is the real
    threshold; this floor only keeps single-chunk vaults quiet.

    Was 25,000 (~400 MB of dead scan) through 0.22.0 — sized against a
    185k-vector vault where that is one day of churn, and never
    re-derived for small vaults: a 31k-vector vault sat at 41% dead
    and the stage skipped every cycle because it could not reach the
    floor (ADR 0041). With compaction lock-free (ADR 0040) a small
    rebuild costs seconds of slightly slower search, not a freeze."""


class HttpServerConfig(BaseModel):
    """Local HTTP server configuration.

    The daemon co-hosts a small HTTP API on loopback so first-party clients
    (CLI tools, editor extensions, future first-party UIs) can call into
    the same `Search` / `Vault` / `Index` instances the watch loop uses,
    without spawning a per-query subprocess.

    Loopback-only by design. For non-loopback binds (e.g. a container
    daemon reachable across a Docker network) an optional bearer token
    can be required: set the environment variable named by
    ``auth_token_env`` and every endpoint except ``/health`` demands
    ``Authorization: Bearer <token>``. ``/health`` still answers without
    the token, but then reports status and counts only (no paths, no error
    text); with the token it reports full detail. The CLI sends the token
    when the same environment variable is set in its shell. Unset (the
    default) means no auth, which is fine on loopback and warned about on
    anything else.
    """

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=7821, ge=1, le=65535)
    auth_token_env: str = "MEMSTEM_HTTP_TOKEN"
    """Name of the environment variable holding the bearer token. The
    token lives in the daemon's environment, not in this config file —
    config.yaml sits inside the vault, and the vault is exactly what the
    token protects. Empty string disables the lookup entirely."""


class McpServerConfig(BaseModel):
    """MCP server configuration.

    After ``idle_timeout_seconds`` without tool activity, release the
    SQLite index and reopen it lazily on demand. Zero keeps it open.
    The stdio connection stays available until the client disconnects.
    """

    idle_timeout_seconds: int = Field(default=1800, ge=0)  # 30 minutes

    read_only: bool = False
    """Serve only the read tools (``memstem_upsert`` is not registered) and open
    the index read-only, so the process can never write to the vault or the
    index. Equivalent to ``memstem mcp --read-only``; the flag wins when
    either is set. The key lives in the vault's own config file, so it also
    makes the vault owner's local ``memstem mcp`` read-only — to restrict a
    *remote* client, prefer the flag in the forced command."""


class OpenClawLayout(BaseModel):
    """Per-workspace path conventions.

    All fields are relative to the workspace root and default to the
    canonical OpenClaw layout (`MEMORY.md`, `CLAUDE.md`, `memory/`,
    `skills/`). Override any of them to point the adapter at a workspace
    with a non-standard memory layout — e.g. memory under
    `notes/` instead of `memory/`, or skills disabled entirely.
    """

    memory_md: str | None = "MEMORY.md"
    """Always-loaded core file path (relative to workspace). Set to
    ``None`` to skip — useful for workspaces that don't follow the
    MEMORY.md convention."""

    claude_md: str | None = "CLAUDE.md"
    """Per-agent operational rules file path. ``None`` to skip."""

    memory_dirs: list[str] = Field(default_factory=lambda: ["memory"])
    """Directories whose ``*.md`` descendants get ingested as memories.
    Each directory is walked recursively. Empty list = no recursive
    memory ingestion (only top-level MEMORY.md / CLAUDE.md)."""

    skills_dirs: list[str] = Field(default_factory=lambda: ["skills"])
    """Directories whose ``**/SKILL.md`` descendants get ingested as
    skills. Empty list = no skill ingestion."""

    plugin_skill_roots: list[Path] = Field(default_factory=list)
    """Explicit plugin skill directories, absolute or relative to workspace.
    Symlink destinations must fall within these or plugin_skill_allowed_roots.
    No copies are made; canonical resolved paths identify skills."""

    plugin_skill_allowed_roots: list[Path] = Field(default_factory=list)
    """Additional approved destinations for plugin directory/file symlinks.
    These authorize traversal but are not themselves discovery roots."""

    trajectory_sqlite_roots: list[Path] = Field(default_factory=list)
    """Opt-in OpenClaw state roots, absolute or relative to workspace.
    Discover agents/*/agent/openclaw-agent.sqlite beneath each root."""

    trajectory_poll_seconds: float = Field(default=30.0, ge=0.1)
    """Native database and plugin discovery interval; independent of debounce."""

    session_dirs: list[str] = Field(default_factory=list)
    """Directories whose ``*.trajectory.jsonl`` descendants get ingested
    as session records. Empty by default — opt in by listing the
    directories where the agent runtime writes full conversation
    trajectories (e.g. ``["agents/main/sessions"]`` for OpenClaw's
    standard layout). Each trajectory becomes one ``type:session``
    record containing the chronological transcript of user prompts and
    assistant responses."""

    max_trajectory_bytes: int = 64 * 1024 * 1024
    """Skip trajectory files larger than this (ADR 0035). Parsing reads
    the whole file into the daemon process, so one runaway multi-hundred-MB
    trajectory can monopolize it for the duration. Oversized files are
    skipped with a warning naming the file and the cap; truncate/archive
    the file or raise this to ingest it. ``0`` disables the cap."""

    extra_files: list[str] = Field(default_factory=list)
    """Additional top-level files (relative to workspace root) to ingest
    as memory records. Each gets the workspace's ``agent:<tag>`` tag,
    same as ``MEMORY.md``/``CLAUDE.md``. Use this for per-agent system
    files beyond the two-file convention — e.g. ``SOUL.md``, ``USER.md``,
    ``AGENTS.md``. Auto-discovery is intentionally NOT done: workspaces
    often hold dated snapshots and append-only logs that would churn
    the index, so the operator enumerates what's worth indexing."""


class OpenClawWorkspace(BaseModel):
    """One OpenClaw agent workspace and its display tag.

    Records emitted from this workspace get an `agent:<tag>` tag so callers
    can filter or group results per agent. Override ``layout`` to point at
    a workspace with a non-standard memory layout.
    """

    path: Path
    tag: str
    layout: OpenClawLayout = Field(default_factory=OpenClawLayout)


class OpenClawAdapterConfig(BaseModel):
    """Configuration for the OpenClaw adapter."""

    agent_workspaces: list[OpenClawWorkspace] = Field(default_factory=list)
    """Per-agent workspaces. Each `<path>/MEMORY.md`, `CLAUDE.md`,
    `memory/*.md`, and `skills/*/SKILL.md` becomes a record tagged with
    `agent:<tag>`."""

    shared_files: list[Path] = Field(default_factory=list)
    """Agent-agnostic files (e.g. `~/atlas/HARD-RULES.md`). Emitted with a
    `shared` tag instead of an `agent:*` tag."""

    scheduled_session_ttl_days: int | None = Field(default=None, ge=0)
    """ADR 0049. When set, OpenClaw scheduled-job (``[cron:…]``) session
    transcripts are tagged transient and expire this many days after the
    job ran (``valid_to = created + N days``), so heartbeats and cron runs
    stop accumulating in search. ``None`` (default) keeps them as ordinary
    sessions. ``hygiene cleanup-retro --noise`` applies the same rule to
    records already in the vault."""


class ClaudeCodeAdapterConfig(BaseModel):
    """Configuration for the Claude Code adapter."""

    project_roots: list[Path] = Field(default_factory=list)
    """Roots under which to find session JSONL files (recursively)."""

    extra_files: list[Path] = Field(default_factory=list)
    """Additional CLAUDE.md or instructions files to ingest as memories."""

    skills_root: Path | None = None
    """User-skills directory (ADR 0051). Defaults to ``$CLAUDE_CONFIG_DIR/skills``,
    else ``~/.claude/skills``. Hidden folders and symlinked skills are skipped."""

    ingest_skills: bool = True
    """Index ``<skills_root>/<name>/SKILL.md`` as ``type: skill`` records."""


class CodexAdapterConfig(BaseModel):
    """Configuration for the Codex (OpenAI) adapter.

    See ADR 0022. Each root is optional; a missing root is silently
    skipped, so this adapter is safe to enable by default on hosts
    without Codex installed.
    """

    codex_home: Path | None = None
    """Root of the Codex install (defaults to ``~/.codex``).
    The three roots below default to ``<codex_home>/{sessions,skills,memories}``
    when unset, mirroring the standard Codex layout."""

    sessions_root: Path | None = None
    """Override for the JSONL sessions directory."""

    skills_root: Path | None = None
    """Override for the user-skills directory.
    ``<skills_root>/.system/`` is always skipped (vendor-shipped skills)."""

    memories_root: Path | None = None
    """Override for the user-memories directory."""

    ingest_sessions: bool = True
    ingest_skills: bool = True
    ingest_memories: bool = True


class OpenCodeAdapterConfig(BaseModel):
    """Opt-in OpenCode/Pocket OpenRouter session capture (ADR 0055)."""

    enabled: bool = False
    database: Path | None = None
    """Defaults to $XDG_DATA_HOME/opencode/opencode.db or ~/.local/share/opencode/opencode.db."""
    poll_seconds: float = Field(default=30, ge=1)
    excluded_directories: list[Path] = Field(default_factory=list)
    max_session_bytes: int = Field(default=16 * 1024 * 1024, ge=1024)


class AntigravityAdapterConfig(BaseModel):
    """Opt-in Antigravity CLI (``agy``) conversation capture (ADR 0060)."""

    enabled: bool = False
    root: Path | None = None
    """Defaults to ~/.gemini/antigravity-cli."""
    poll_seconds: float = Field(default=60, ge=1)
    excluded_directories: list[Path] = Field(default_factory=list)
    """Skip conversations whose workspace is inside one of these (probes, test rigs)."""
    include_subagents: bool = False
    """Also capture subagent conversations (those with a parent conversation)."""
    max_transcript_bytes: int = Field(default=32 * 1024 * 1024, ge=1024)


class HandoffRoot(BaseModel):
    """One directory to scan for handoff notes (ADR 0057).

    In YAML a root is either a plain path or a mapping with ``path``."""

    path: Path
    newest_only: bool = False
    """Treat every file of the same name below this root as one note and keep
    only the most recently modified. For a project that writes a fresh copy of
    its rolling note into a new directory each session."""

    @model_validator(mode="before")
    @classmethod
    def _from_plain_path(cls, value: Any) -> Any:
        return {"path": value} if isinstance(value, str | Path) else value


class HandoffAdapterConfig(BaseModel):
    """Opt-in ingestion of project handoff notes (ADR 0057)."""

    enabled: bool = False
    roots: list[HandoffRoot] = Field(default_factory=list)
    patterns: list[str] = Field(default_factory=lambda: ["*handoff*.md"])
    """File-name globs, matched case-insensitively."""
    exclude_patterns: list[str] = Field(default_factory=lambda: ["*template*"])
    exclude_dirs: list[str] = Field(default_factory=list)
    """Directory names to skip, in addition to hidden, dependency and build directories."""
    max_depth: int = Field(default=8, ge=0)
    max_file_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)
    poll_seconds: float = Field(default=300, ge=1)


class AdaptersConfig(BaseModel):
    """Per-adapter configuration block."""

    openclaw: OpenClawAdapterConfig = Field(default_factory=OpenClawAdapterConfig)
    claude_code: ClaudeCodeAdapterConfig = Field(default_factory=ClaudeCodeAdapterConfig)
    codex: CodexAdapterConfig = Field(default_factory=CodexAdapterConfig)
    opencode: OpenCodeAdapterConfig = Field(default_factory=OpenCodeAdapterConfig)
    antigravity: AntigravityAdapterConfig = Field(default_factory=AntigravityAdapterConfig)
    handoff: HandoffAdapterConfig = Field(default_factory=HandoffAdapterConfig)

    reconcile_interval_seconds: int = Field(default=6 * 3600, ge=0)
    """Cadence of the periodic catch-up reconcile (B4 self-heal).

    The daemon re-runs every adapter's reconcile sweep on this interval,
    so records whose file events were missed — most importantly because a
    watchdog observer thread died silently — still get ingested without a
    daemon restart. The sweep is cheap on a settled vault: ADR 0024's
    skip-unchanged check drops records whose body already matches the
    index before any vault I/O. ``0`` disables the periodic sweep
    (startup reconcile still runs)."""


class UpdatesConfig(BaseModel):
    """ADR 0050 — daily update check and anonymous install count."""

    check: bool = True
    """Check once a day whether a newer MemStem is released. Notify only —
    MemStem never updates itself. Env ``MEMSTEM_NO_UPDATE_CHECK=1`` also disables."""

    anonymous_stats: bool = True
    """Send the check through ``endpoint`` with an anonymous count (version, OS,
    Python minor, install type, random install ID). ``False`` — or
    ``DO_NOT_TRACK=1`` / ``MEMSTEM_NO_TELEMETRY=1`` — asks PyPI directly instead,
    sending nothing identifying. See docs/privacy.md."""

    endpoint: str = "https://updates.memstem.dev/v1/check"
    interval_hours: int = Field(default=24, ge=1)


class Config(BaseModel):
    """Top-level Memstem configuration."""

    vault_path: Path
    index_path: Path | None = None  # defaults to <vault>/_meta/index.db
    #: Accelerated sqlite-vec build: ``auto`` loads the one
    #: ``memstem vec-accel build`` installed (if present and verified),
    #: a path loads that file, unset loads the bundled wheel's build.
    sqlite_vec_path: str | None = None
    embedding: EmbeddingConfig = EmbeddingConfig()
    search: SearchConfig = SearchConfig()
    hygiene: HygieneConfig = HygieneConfig()
    http: HttpServerConfig = Field(default_factory=HttpServerConfig)
    mcp: McpServerConfig = Field(default_factory=McpServerConfig)
    adapters: AdaptersConfig = Field(default_factory=AdaptersConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
