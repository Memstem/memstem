"""Command-line interface for Memstem."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
import yaml

import memstem
from memstem.adapters.antigravity import AntigravityAdapter
from memstem.adapters.base import Adapter, MemoryRecord
from memstem.adapters.claude_code import ClaudeCodeAdapter, is_subagent_transcript
from memstem.adapters.codex import CodexAdapter, is_subagent_rollout
from memstem.adapters.handoff import HandoffAdapter
from memstem.adapters.openclaw import OpenClawAdapter
from memstem.adapters.opencode import OpenCodeAdapter
from memstem.client import (
    DaemonClient,
    DaemonError,
    find_daemon,
)
from memstem.client import (
    SearchHit as DaemonSearchHit,
)
from memstem.config import (
    PROVIDER_PROFILES,
    AdaptersConfig,
    ClaudeCodeAdapterConfig,
    Config,
    EmbeddingConfig,
    OpenClawAdapterConfig,
    OpenClawLayout,
    OpenClawWorkspace,
)
from memstem.core import vec_accel
from memstem.core.dedup import normalized_body_hash
from memstem.core.embed_worker import drain_once, run_workers
from memstem.core.embeddings import (
    Embedder,
    EmbeddingError,
    embed_for,
)
from memstem.core.index import Index
from memstem.core.jev_shadow import build_jev_shadow
from memstem.core.pipeline import Pipeline
from memstem.core.recency import policy_from_config
from memstem.core.rerank import Reranker, build_reranker, effective_rerank_top_n
from memstem.core.search import Search
from memstem.core.storage import Vault
from memstem.discovery import (
    build_default_adapters_config,
    discover_claude_code_extras,
    discover_claude_code_root,
    discover_openclaw_candidates,
    discover_shared_files,
    discover_workspace_extras,
)
from memstem.integration import (
    Change,
    apply_directive,
    claude_md_targets_for_openclaw,
    mcp_env_from_embedding,
    openclaw_config_for_workspace,
    register_codex_mcp_server,
    register_mcp_server,
    register_openclaw_mcp_server,
    remove_flipclaw_hook,
    remove_legacy_mcp_server,
)
from memstem.progress import phase, set_verbose
from memstem.servers.mcp_server import _Resources, build_server
from memstem.star_nudge import maybe_print as _maybe_print_star_nudge

logger = logging.getLogger(__name__)

DEFAULT_VAULT_DIRS = ("memories", "skills", "sessions", "daily", "_meta")
DEFAULT_VAULT_PATH = Path.home() / "memstem-vault"
DEFAULT_OPENCLAW_PATHS = (
    Path.home() / "ari" / "memory",
    Path.home() / "ari" / "skills",
)
DEFAULT_CLAUDE_CODE_PATHS = (Path.home() / ".claude" / "projects",)
DEFAULT_CLAUDE_SETTINGS = Path.home() / ".claude.json"
DEFAULT_LEGACY_CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
DEFAULT_CLAUDE_USER_MD = Path.home() / ".claude" / "CLAUDE.md"
DEFAULT_CODEX_HOME = Path.home() / ".codex"
DEFAULT_CODEX_CONFIG_TOML = DEFAULT_CODEX_HOME / "config.toml"
DEFAULT_CODEX_AGENTS_MD = DEFAULT_CODEX_HOME / "AGENTS.md"


app = typer.Typer(
    name="memstem",
    help="Unified memory and skill infrastructure for AI agents.",
    no_args_is_help=True,
)


@app.callback()
def _root_callback() -> None:
    """Unified memory and skill infrastructure for AI agents."""
    # ADR 0050: one line on an interactive terminal when a newer release is known
    # (read from the daemon's cached check; no network, never on pipes/MCP stdio).
    try:
        from memstem.update_check import maybe_print_cli_notice

        maybe_print_cli_notice(lambda msg: typer.echo(msg, err=True))
    except Exception:  # a notice must never break a command
        pass


auth_app = typer.Typer(
    name="auth",
    help="Manage stored API keys for embedder providers.",
    no_args_is_help=True,
)
app.add_typer(auth_app)

hygiene_app = typer.Typer(
    name="hygiene",
    help="Run vault hygiene tasks (importance bumps, distillation, retro cleanup, etc.).",
    no_args_is_help=True,
)
app.add_typer(hygiene_app)

vec_accel_app = typer.Typer(
    name="vec-accel",
    help="Build and inspect the optional AVX-accelerated sqlite-vec extension.",
    no_args_is_help=True,
)
app.add_typer(vec_accel_app)


@contextmanager
def _stage_lock(
    db: sqlite3.Connection,
    stage: str,
    *,
    max_age_seconds: int = 3600,
) -> Iterator[None]:
    """Coordinate CLI hygiene runs with the in-daemon hygiene loop (ADR 0023).

    Acquires a per-stage lock row in ``hygiene_state`` before yielding.
    If the lock is already held, prints a friendly diagnostic and raises
    ``typer.Exit(2)``. On clean exit, records ``last_run:<stage>`` so the
    loop doesn't immediately re-run the stage. Always releases the lock
    on exit, whether the body raised or not.

    Used only for CLI commands that *write* (apply). Dry
    runs read only and don't need the lock.
    """
    from memstem.hygiene.state import (
        acquire_stage_lock,
        release_stage_lock,
        set_last_run,
    )

    if not acquire_stage_lock(db, stage, max_age_seconds=max_age_seconds):
        typer.echo(
            f"hygiene {stage}: another runner holds the lock — the "
            "in-daemon loop may be mid-cycle. Re-try in a minute, or "
            "check `memstem doctor` and the daemon logs.",
            err=True,
        )
        raise typer.Exit(2)
    try:
        yield
        set_last_run(db, stage, datetime.now(UTC))
    finally:
        release_stage_lock(db, stage)


def _resolve_vault_path(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env = os.environ.get("MEMSTEM_VAULT")
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_VAULT_PATH


def _default_config(vault_path: Path, cfg_path: Path, reason: str) -> Config:
    """Built-in defaults plus a visible warning that no usable config was
    found. Without this the fallback is silent: a wrong ``--vault`` (or a
    container whose vault is mounted off the default path) drops to the
    built-in ``ollama`` embedder and surfaces only as a confusing
    "connection refused" / empty-result at query time."""
    cfg = Config(vault_path=vault_path)
    logger.warning(
        "%s at %s — using built-in defaults (embedder=%s). If your vault "
        "lives elsewhere, pass --vault or set MEMSTEM_VAULT.",
        reason,
        cfg_path,
        cfg.embedding.provider,
    )
    return cfg


def _load_config(vault_path: Path) -> Config:
    cfg_path = vault_path / "_meta" / "config.yaml"
    if not cfg_path.is_file():
        return _default_config(vault_path, cfg_path, "no config.yaml")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return _default_config(vault_path, cfg_path, "empty or malformed config.yaml")
    raw.setdefault("vault_path", str(vault_path))
    return Config.model_validate(raw)


def _open_index(
    config: Config, on_dimension_mismatch: Literal["fail", "rebuild"] = "fail"
) -> Index:
    """Connect to the index, enforcing the A5 embedder guards.

    ``connect()`` fails loud (:class:`EmbeddingDimensionMismatchError`)
    when the config's dimensions no longer match the vec table — pass
    ``on_dimension_mismatch="rebuild"`` only from ``memstem reindex``,
    the documented remedy, which drops the vectors and re-embeds. The
    signature check then warns + requeues on a same-dimensions embedder
    switch.
    """
    db_path = config.index_path or config.vault_path / "_meta" / "index.db"
    idx = Index(
        db_path,
        dimensions=config.embedding.dimensions,
        on_dimension_mismatch=on_dimension_mismatch,
        vec_extension=vec_accel.resolve(config.sqlite_vec_path).path,
    )
    idx.connect()
    idx.verify_embedding_signature(_embedding_signature(config))
    return idx


def _open_index_readonly(config: Config) -> Index:
    """Open the index read-only for ``memstem mcp --read-only``.

    No migration, no vec-table creation, no signature re-stamp or requeue:
    those are writes, and the daemon that owns the vault does them. A
    differing embedder signature is only warned about, because query
    vectors from a different model would rank poorly against the stored ones.
    """
    db_path = config.index_path or config.vault_path / "_meta" / "index.db"
    idx = Index(
        db_path,
        dimensions=config.embedding.dimensions,
        vec_extension=vec_accel.resolve(config.sqlite_vec_path).path,
    )
    idx.connect_readonly()
    stored = idx.peek_embedding_signature()
    current = _embedding_signature(config)
    if stored is not None and stored != current:
        logger.warning(
            "read-only index was embedded with %s but this config embeds queries with %s; "
            "semantic results will rank poorly until the vault owner reindexes",
            stored,
            current,
        )
    return idx


def _maybe_embedder(config: Config) -> Embedder | None:
    """Build the configured embedder; return None on failure (logged)."""
    try:
        return embed_for(config.embedding)
    except EmbeddingError as exc:
        logger.warning("embedder unavailable: %s", exc)
        return None
    except Exception as exc:  # connection refused, DNS, ...
        logger.warning("embedder unavailable: %s", exc)
        return None


def _maybe_reranker(config: Config) -> Reranker | None:
    """Build the configured reranker (ADR 0017); None when disabled or on error.

    Reranker construction is lazy (no network until the first score), so
    a misconfigured endpoint surfaces at search time, not here. A bad
    ``provider`` value still raises from :func:`build_reranker`; we log
    and fall back to no rerank rather than break the search command."""
    try:
        rc = config.search.reranker
        return build_reranker(
            enabled=rc.enabled,
            provider=rc.provider,
            model=rc.model,
            base_url=rc.base_url,
            api_key_env=rc.api_key_env,
        )
    except Exception as exc:
        logger.warning("reranker unavailable: %s", exc)
        return None


def _embedding_signature(config: Config) -> str:
    """Stable string identifying the embedder configuration.

    Used by the pipeline + worker to detect provider/model switches and
    decide whether existing vectors are still valid. Format is
    ``"<provider>:<model>:<dimensions>"`` — three things that, when
    combined, uniquely determine the vector space we're embedding into.
    """
    e = config.embedding
    return f"{e.provider}:{e.model}:{e.dimensions}"


def _run_init_wizard(home: Path) -> AdaptersConfig:
    """Interactive wizard: ask which OpenClaw agents and Claude Code paths to ingest.

    OpenClaw workspaces and their shared files default to **not** included —
    on a multi-agent host you usually want to scope the vault to one or two
    agents, not every workspace discovery turns up. Claude Code paths default
    to included since they're per-user and unambiguous.
    """
    candidates = discover_openclaw_candidates(home)

    workspaces: list[OpenClawWorkspace] = []
    if candidates:
        typer.echo(f"\nFound {len(candidates)} OpenClaw agent candidate(s):")
        for cand in candidates:
            typer.echo(f"  {cand.tag:<10} — {cand.describe()}")
        typer.echo("")
        for cand in candidates:
            include = typer.confirm(f"Include {cand.tag}?", default=False)
            if not include:
                continue
            extras = discover_workspace_extras(cand.workspace)
            layout = OpenClawLayout()
            if extras:
                listing = ", ".join(extras)
                if typer.confirm(
                    f"  Index {len(extras)} top-level system file(s) ({listing})?",
                    default=True,
                ):
                    layout = OpenClawLayout(extra_files=list(extras))
            workspaces.append(OpenClawWorkspace(path=cand.workspace, tag=cand.tag, layout=layout))
    else:
        typer.echo("\nNo OpenClaw agents found.")

    shared_candidates = discover_shared_files(home)
    chosen_shared: list[Path] = []
    for shared in shared_candidates:
        if typer.confirm(f"Include shared file {shared}?", default=False):
            chosen_shared.append(shared)

    claude_root = discover_claude_code_root(home)
    project_roots: list[Path] = []
    if claude_root is not None and typer.confirm(
        f"Include Claude Code sessions from {claude_root}?", default=True
    ):
        project_roots.append(claude_root)

    extras_found = discover_claude_code_extras(home)
    chosen_extras: list[Path] = []
    for extra in extras_found:
        if typer.confirm(f"Include Claude Code instructions {extra}?", default=True):
            chosen_extras.append(extra)

    return AdaptersConfig(
        openclaw=OpenClawAdapterConfig(
            agent_workspaces=workspaces,
            shared_files=chosen_shared,
        ),
        claude_code=ClaudeCodeAdapterConfig(
            project_roots=project_roots,
            extra_files=chosen_extras,
        ),
    )


@app.command()
def init(
    vault_path: Annotated[str, typer.Argument(help="Path to create the vault at")],
    force: Annotated[bool, typer.Option(help="Overwrite an existing config.yaml")] = False,
    non_interactive: Annotated[
        bool,
        typer.Option(
            "--non-interactive",
            "-y",
            help=(
                "Skip prompts; write a Claude-Code-only config. "
                "OpenClaw workspaces are not auto-included — "
                "edit config.yaml or re-run `memstem init` interactively to add them."
            ),
        ),
    ] = False,
    home: Annotated[
        str | None,
        typer.Option(help="Home directory to scan for agents (default: $HOME)"),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help=(
                "Embedder provider to pre-populate the config with. "
                f"Known: {', '.join(sorted(PROVIDER_PROFILES))}. "
                "Default: ollama (local, no API key). For cloud "
                "providers also run `memstem auth set <provider> <key>` "
                "after init."
            ),
        ),
    ] = None,
) -> None:
    """Initialize a new Memstem vault, with an optional setup wizard."""
    path = Path(vault_path).expanduser().resolve()
    for sub in DEFAULT_VAULT_DIRS:
        (path / sub).mkdir(parents=True, exist_ok=True)
    cfg_path = path / "_meta" / "config.yaml"
    if cfg_path.exists() and not force:
        typer.echo(f"config.yaml exists at {cfg_path}; use --force to overwrite")
        raise typer.Exit(0)

    if provider is not None:
        try:
            embedding_cfg = EmbeddingConfig.for_provider(provider)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(2) from exc
    else:
        embedding_cfg = EmbeddingConfig()

    home_path = Path(home).expanduser() if home else Path.home()
    if non_interactive:
        adapters = build_default_adapters_config(home_path)
        typer.echo(
            f"Auto-selected {len(adapters.openclaw.agent_workspaces)} OpenClaw "
            f"workspace(s), {len(adapters.openclaw.shared_files)} shared file(s), "
            f"{len(adapters.claude_code.project_roots)} Claude Code root(s)."
        )
    else:
        adapters = _run_init_wizard(home_path)

    cfg = Config(vault_path=path, adapters=adapters, embedding=embedding_cfg)
    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    typer.echo(f"\ninitialized vault at {path}")
    typer.echo(f"config:  {cfg_path}")
    typer.echo(f"embedder: {embedding_cfg.provider} ({embedding_cfg.model})")
    if embedding_cfg.api_key_env:
        typer.echo(
            f"NOTE: {embedding_cfg.provider} needs an API key. "
            f"Run `memstem auth set {embedding_cfg.provider} <key>` "
            f"or export ${embedding_cfg.api_key_env}."
        )
    typer.echo(f"Run `memstem doctor --vault {path}` to verify.")
    _maybe_print_star_nudge(typer.echo)


@app.command()
def search(
    query: Annotated[str, typer.Argument(help="Search query")],
    limit: Annotated[int, typer.Option(help="Maximum number of results")] = 10,
    types: Annotated[
        list[str] | None,
        typer.Option(help="Filter by memory type(s)"),
    ] = None,
    vault: Annotated[
        str | None,
        typer.Option(help="Vault path override"),
    ] = None,
    no_daemon: Annotated[
        bool,
        typer.Option(
            "--no-daemon",
            help=(
                "Skip the daemon delegation probe and open the SQLite "
                "index directly. Useful for debugging the direct path; "
                "normally the CLI auto-detects a running daemon."
            ),
        ),
    ] = False,
    rerank: Annotated[
        bool | None,
        typer.Option(
            "--rerank/--no-rerank",
            help=(
                "Override the configured reranker (ADR 0017) for this query. "
                "--rerank re-scores the top candidates with the configured "
                "reranker; --no-rerank skips it. Omit to use config."
            ),
        ),
    ] = None,
    mmr: Annotated[
        float | None,
        typer.Option(
            "--mmr",
            help=(
                "Override MMR diversification lambda (ADR 0016) in [0,1] for "
                "this query. 0.5-0.7 trade relevance for topic spread. Omit "
                "to use config (mmr off by default)."
            ),
        ),
    ] = None,
    rerank_top_n: Annotated[
        int | None,
        typer.Option(
            "--rerank-top-n",
            help="Override the rerank candidate-pool size (implies --rerank).",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "-v",
            "--verbose",
            help=(
                "Print phase markers (start/done with elapsed seconds) "
                "to stderr. Useful for diagnosing slow searches."
            ),
        ),
    ] = False,
) -> None:
    """One-shot hybrid search of the vault.

    When a local daemon is reachable on loopback and is serving the
    same vault, the CLI delegates to its HTTP `/search` endpoint —
    that hits the daemon's already-open SQLite connection and warm
    embedder, returning in tens of milliseconds regardless of vault
    size. When no daemon is running (or `--no-daemon` is passed), the
    CLI opens the index directly and runs `Search` itself. The direct
    path never applies Jev reranking (ADR 0047), so where that is served
    the order can differ from the daemon's.
    """
    set_verbose(verbose)
    with phase("search"):
        cfg = _load_config(_resolve_vault_path(vault))

        # Resolve per-query overrides against config. `--rerank-top-n`
        # implies `--rerank` unless `--no-rerank` was explicitly passed.
        rerank_enabled = (
            rerank
            if rerank is not None
            else (cfg.search.reranker.enabled or rerank_top_n is not None)
        )
        top_n = effective_rerank_top_n(
            rerank_top_n if rerank_top_n is not None else cfg.search.rerank_top_n,
            reranker_enabled=rerank_enabled,
        )

        if not no_daemon:
            with phase("daemon-probe") as probe_details:
                client = find_daemon(cfg)
                probe_details["found"] = client is not None
            if client is not None:
                try:
                    _search_via_daemon(
                        client,
                        cfg,
                        query=query,
                        limit=limit,
                        types=list(types) if types else None,
                        # None lets the daemon apply its own mmr settings.
                        mmr_lambda=mmr,
                        # 0 explicitly disables rerank on the daemon side;
                        # None lets the daemon use its own configured default.
                        rerank_top_n=top_n if rerank_enabled else 0,
                    )
                    return
                except DaemonError as exc:
                    logger.warning("daemon /search failed (%s); falling back to direct DB", exc)
                finally:
                    client.close()

        _search_via_direct_db(
            cfg,
            query=query,
            limit=limit,
            types=list(types) if types else None,
            mmr_lambda=mmr,
            rerank_top_n=top_n,
            reranker_enabled=rerank_enabled,
        )


def _search_via_daemon(
    client: DaemonClient,
    cfg: Config,
    *,
    query: str,
    limit: int,
    types: list[str] | None,
    mmr_lambda: float | None = None,
    rerank_top_n: int | None = None,
) -> None:
    """Render a search result list fetched from the daemon. Kept
    separate from `_search_via_direct_db` so the two transports stay
    symmetrical and easy to reason about — both end in the same
    `_print_search_hits` shape.

    ``mmr_lambda`` / ``rerank_top_n`` forward per-query overrides to the
    daemon's ``/search``; the daemon applies them with its own configured
    reranker (rerank only does real work if the daemon has one enabled)."""
    with phase("daemon-search") as details:
        hits = client.search(
            query,
            limit=limit,
            types=types,
            rrf_k=cfg.search.rrf_k,
            bm25_weight=cfg.search.bm25_weight,
            vector_weight=cfg.search.vector_weight,
            importance_weight=cfg.search.importance_weight,
            type_bias=cfg.search.type_bias,
            mmr_lambda=mmr_lambda,
            rerank_top_n=rerank_top_n,
        )
        details["results"] = len(hits)
    _print_search_hits(hits)


def _search_via_direct_db(
    cfg: Config,
    *,
    query: str,
    limit: int,
    types: list[str] | None,
    mmr_lambda: float | None = None,
    rerank_top_n: int | None = None,
    reranker_enabled: bool = False,
) -> None:
    """Open the index directly and run `Search`. Used when no daemon
    is reachable, or when the user passes `--no-daemon`."""
    vault_obj = Vault(cfg.vault_path)
    with phase("connect"):
        index = _open_index(cfg)
    embedder = _maybe_embedder(cfg)
    # Build the reranker only when this query asks for it (config or
    # --rerank). _maybe_reranker honours config.reranker; when the flag
    # forces rerank on but config has it disabled, build directly.
    reranker: Reranker | None = None
    if reranker_enabled:
        rc = cfg.search.reranker
        reranker = _maybe_reranker(cfg) or build_reranker(
            enabled=True,
            provider=rc.provider,
            model=rc.model,
            base_url=rc.base_url,
            api_key_env=rc.api_key_env,
        )
    try:
        with phase("direct-search") as details:
            outcome = Search(vault_obj, index, embedder, reranker=reranker).search_with_status(
                query,
                limit=limit,
                types=types,
                rrf_k=cfg.search.rrf_k,
                bm25_weight=cfg.search.bm25_weight,
                vector_weight=cfg.search.vector_weight,
                importance_weight=cfg.search.importance_weight,
                type_bias=cfg.search.type_bias,
                recency=policy_from_config(cfg.search.recency),
                mmr_lambda=mmr_lambda if mmr_lambda is not None else cfg.search.mmr_lambda,
                mmr_scope="all" if mmr_lambda is not None else cfg.search.mmr_scope,
                rerank_top_n=rerank_top_n if reranker_enabled else None,
                log_client="cli" if cfg.hygiene.query_log_enabled else None,
                log_max_rows=cfg.hygiene.query_log_max_rows,
            )
            results = outcome.results
            details["results"] = len(results)
    finally:
        index.close()

    _print_degradation_notice(outcome.degraded)
    if not results:
        typer.echo("(no results)")
        return
    for r in results:
        title = r.memory.frontmatter.title or "(untitled)"
        typer.echo(f"[{r.score:.4f}] {r.memory.type.value:<8} {title}  ({r.memory.path})")


def _print_degradation_notice(degraded: bool) -> None:
    """One stderr line when a search fell back to keyword-only (ADR 0032).

    Stderr on purpose: scripts piping the CLI's stdout keep parsing the
    unchanged result lines, while humans see why recall looks thin."""
    if degraded:
        typer.echo(
            "note: embedder unreachable — results are keyword-only (BM25 fallback). "
            "Run `memstem doctor embedder` to diagnose.",
            err=True,
        )


def _print_search_hits(hits: list[DaemonSearchHit]) -> None:
    """Render daemon SearchHit objects in the same shape the direct-DB
    path uses. Pulled out so the two code paths produce identical
    output — anything else is a regression that breaks scripts piping
    the CLI."""
    _print_degradation_notice(any(h.embedder_degraded for h in hits))
    if not hits:
        typer.echo("(no results)")
        return
    for h in hits:
        title = h.title or "(untitled)"
        typer.echo(f"[{h.score:.4f}] {h.type:<8} {title}  ({h.path})")


@app.command()
def reindex(
    vault: str | None = typer.Option(None, help="Vault path override"),
    embed: bool = typer.Option(
        True, help="Enqueue every record for re-embedding (run `memstem embed` to drain)"
    ),
    reseed_importance: bool = typer.Option(
        False,
        "--reseed-importance",
        help=(
            "Compute the ADR 0008 importance heuristic seed for every record "
            "that doesn't already have one and write it back to the canonical "
            "markdown frontmatter. Use --force-reseed to overwrite existing values."
        ),
    ),
    force_reseed: bool = typer.Option(
        False,
        "--force-reseed",
        help=(
            "When combined with --reseed-importance, overwrite existing "
            "importance values instead of preserving them. Ignored without "
            "--reseed-importance."
        ),
    ),
) -> None:
    """Rebuild the index from the canonical vault.

    Re-walks every markdown file, replaces its memories/tags/links/FTS5
    rows, and (with ``--embed``) enqueues each record for re-embedding.
    The actual embedding happens via the queue worker — run `memstem
    embed` for a one-shot drain or `memstem daemon` to drain
    continuously. Use this after switching embedding providers.

    With ``--reseed-importance``, the heuristic seed (ADR 0008 Tier 1
    PR-A) is computed for each record and written to the canonical
    markdown frontmatter. By default this only fills in missing values;
    pass ``--force-reseed`` to overwrite existing scores.
    """
    from memstem.core.importance_seed import compute_seed
    from memstem.core.storage import Memory

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    # reindex is the documented remedy for an embedder dimension change:
    # opt into the vec-table rebuild instead of the fail-loud default.
    index = _open_index(cfg, on_dimension_mismatch="rebuild")
    try:
        count = 0
        reseeded = 0
        for memory in vault_obj.walk():
            target = memory
            if reseed_importance and (memory.frontmatter.importance is None or force_reseed):
                seeded = compute_seed(
                    memory_type=memory.frontmatter.type,
                    body_length=len(memory.body),
                    created=memory.frontmatter.created,
                )
                new_fm = memory.frontmatter.model_copy(update={"importance": seeded})
                target = Memory(frontmatter=new_fm, body=memory.body, path=memory.path)
                vault_obj.write(target)
                reseeded += 1
            index.upsert(target)
            if embed:
                index.enqueue_embed(str(target.id))
            count += 1
        # Rebuild means mirror-the-vault: rows whose markdown is gone are
        # pruned unconditionally (explicit operator action — no safety
        # valve, unlike the daemon's automatic sweeps).
        pruned = _prune_deleted_vault_files(vault_obj, index, max_fraction=None)
        typer.echo(f"reindexed {count} memories")
        if pruned:
            typer.echo(f"pruned {pruned} record(s) whose vault file no longer exists")
        if reseed_importance:
            typer.echo(f"reseeded importance on {reseeded} record(s)")
        if embed:
            stats = index.queue_stats()
            typer.echo(
                f"queue: {stats['pending']} pending — run `memstem embed` to drain "
                f"or `memstem daemon` to drain continuously."
            )
    finally:
        index.close()


@app.command()
def embed(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    retry_failed: Annotated[
        bool,
        typer.Option(
            "--retry-failed",
            help="Reset records previously marked failed (max retries exceeded) before draining",
        ),
    ] = False,
    batch_size: Annotated[
        int,
        typer.Option(help="Records pulled per worker iteration"),
    ] = 0,
) -> None:
    """Drain the embedding queue once (then exit).

    Useful after a fresh `memstem migrate` or `memstem reindex`, or to
    backfill embeddings overnight without running the full daemon.
    For continuous draining, use `memstem daemon` instead.
    """
    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    embedder = _maybe_embedder(cfg)
    if embedder is None:
        typer.echo("no embedder configured (or unavailable). Aborting.")
        index.close()
        raise typer.Exit(1)

    if retry_failed:
        n = index.reset_failed_queue()
        typer.echo(f"reset {n} failed record(s) to pending")

    stats_before = index.queue_stats()
    typer.echo(f"queue: {stats_before['pending']} pending, {stats_before['failed']} failed")
    if stats_before["pending"] == 0:
        typer.echo("nothing to embed.")
        embedder.close()
        index.close()
        return

    bs = batch_size or cfg.embedding.batch_size

    def _progress(n: int) -> None:
        typer.echo(f"  ... {n} records embedded")

    try:
        result = asyncio.run(
            drain_once(
                vault=vault_obj,
                index=index,
                embedder=embedder,
                batch_size=bs,
                on_progress=_progress,
                embedding_signature=_embedding_signature(cfg),
            )
        )
        stats_after = index.queue_stats()
        typer.echo(
            f"\nDone. Processed {result['processed']}; remaining: "
            f"{stats_after['pending']} pending, {stats_after['failed']} failed."
        )
    finally:
        embedder.close()
        index.close()


@app.command()
def migrate(
    apply: Annotated[
        bool, typer.Option("--apply/--dry-run", help="Actually write to the vault")
    ] = False,
    days: Annotated[int, typer.Option(help="Claude Code session lookback window in days")] = 30,
    vault: Annotated[
        str | None,
        typer.Option(help="Vault path override (else MEMSTEM_VAULT or ~/memstem-vault)"),
    ] = None,
    openclaw: Annotated[
        list[str] | None,
        typer.Option(
            help="OpenClaw paths (overrides config; defaults to ~/ari/memory + ~/ari/skills)"
        ),
    ] = None,
    claude_root: Annotated[
        str | None,
        typer.Option(help="Claude Code projects root (defaults to ~/.claude/projects)"),
    ] = None,
    no_embed: Annotated[
        bool,
        typer.Option(
            "--no-embed",
            help=(
                "Skip embedding during migration. Records are still written to the "
                "vault and FTS5-indexed; run `memstem reindex` later to backfill "
                "vectors. Useful for fast bulk imports on CPU-only Ollama."
            ),
        ),
    ] = False,
    progress_every: Annotated[
        int,
        typer.Option(
            help="Print a progress line every N records during --apply (0 = quiet)",
        ),
    ] = 25,
) -> None:
    """One-shot import of FlipClaw / OpenClaw memory into the Memstem vault.

    Default mode is dry-run (counts + sample preview, no writes). Pass
    `--apply` to actually persist. Re-runs are safe — the pipeline
    upserts by `(source, ref)`.
    """
    # Lazy import to break a cli<->migrate cycle: migrate.py reuses cli
    # helpers, so import only when this command actually runs.
    from memstem.migrate import main as _migrate_main

    _migrate_main(
        apply=apply,
        days=days,
        vault=vault,
        openclaw=openclaw,
        claude_root=claude_root,
        no_embed=no_embed,
        progress_every=progress_every,
    )


@app.command()
def mcp(
    vault: str | None = typer.Option(None, help="Vault path override"),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help=(
            "Serve only the read tools (no memstem_upsert) and open the index "
            "read-only, so nothing can write to the vault or index. Safe beside "
            "a running daemon. Also enabled by `mcp.read_only: true` in config.yaml."
        ),
    ),
) -> None:
    """Run the Memstem MCP server on stdio.

    Resources (vault, index, embedder) are loaded lazily on the first
    tool call. The MCP handshake (``initialize`` + ``tools/list``)
    completes immediately so clients with short connection timeouts
    (OpenClaw's bundle-mcp defaults to 30s) don't trip while a large
    index is opening.
    """
    cfg = _load_config(_resolve_vault_path(vault))
    read_only = read_only or cfg.mcp.read_only
    resources = _Resources.lazy(
        build_vault=lambda: Vault(cfg.vault_path),
        build_index=(
            (lambda: _open_index_readonly(cfg)) if read_only else (lambda: _open_index(cfg))
        ),
        build_embedder=lambda: _maybe_embedder(cfg),
        build_reranker=lambda: _maybe_reranker(cfg),
        build_shadow=lambda: build_jev_shadow(cfg.search.jev_shadow, cfg.vault_path),
    )
    server = build_server(
        resources=resources,
        search_config=cfg.search,
        hygiene_config=cfg.hygiene,
        idle_timeout_seconds=cfg.mcp.idle_timeout_seconds,
        read_only=read_only,
    )
    from memstem.servers.stdio import watch_disconnect

    with watch_disconnect():
        try:
            server.run()
        finally:
            resources.close_index()


def _doctor_check(label: str, ok_status: bool, detail: str = "") -> bool:
    mark = "✓" if ok_status else "✗"
    suffix = f"  ({detail})" if detail else ""
    typer.echo(f"  {mark} {label}{suffix}")
    return ok_status


def _doctor_run(cfg: Config) -> int:
    """Returns the count of failed checks."""
    failures = 0

    py_ok = sys.version_info >= (3, 11)
    if not _doctor_check(
        f"Python {sys.version_info.major}.{sys.version_info.minor}",
        py_ok,
        "" if py_ok else "need 3.11+",
    ):
        failures += 1

    if not _doctor_check(f"memstem {memstem.__version__}", True):
        failures += 1

    vault_ok = cfg.vault_path.is_dir()
    if not _doctor_check(f"Vault: {cfg.vault_path}", vault_ok):
        failures += 1

    cfg_path = cfg.vault_path / "_meta" / "config.yaml"
    if not _doctor_check(f"Config: {cfg_path}", cfg_path.is_file()):
        failures += 1

    if vault_ok:
        try:
            idx = _open_index(cfg)
            try:
                _doctor_check("Index opens cleanly", True)
                stats = idx.queue_stats()
                detail = f"{stats['pending']} pending, {stats['failed']} failed"
                _doctor_check("Embed queue", True, detail)
            finally:
                idx.close()
        except Exception as exc:
            _doctor_check("Index opens cleanly", False, str(exc))
            failures += 1

    provider = cfg.embedding.provider
    label = f"{provider} ({cfg.embedding.model})"
    try:
        embedder = embed_for(cfg.embedding)
        vec = embedder.embed("doctor probe")
        embedder.close()
        _doctor_check(label, True, f"{len(vec)} dims")
    except EmbeddingError as exc:
        _doctor_check(label, False, str(exc))
        failures += 1
    except Exception as exc:
        _doctor_check(label, False, str(exc))
        failures += 1

    oc = cfg.adapters.openclaw
    if oc.agent_workspaces:
        for ws in oc.agent_workspaces:
            ws_path = Path(ws.path).expanduser()
            if not _doctor_check(
                f"OpenClaw workspace: {ws_path} (tag={ws.tag})",
                ws_path.is_dir(),
                "" if ws_path.is_dir() else "directory missing",
            ):
                failures += 1
            for rel in ws.layout.extra_files:
                extra_path = ws_path / rel
                if not _doctor_check(
                    f"OpenClaw extra: {extra_path} (tag={ws.tag})",
                    extra_path.is_file(),
                    "" if extra_path.is_file() else "file missing",
                ):
                    failures += 1
    for shared in oc.shared_files:
        sp = Path(shared).expanduser()
        if not _doctor_check(
            f"OpenClaw shared: {sp}",
            sp.is_file(),
            "" if sp.is_file() else "file missing",
        ):
            failures += 1

    cc = cfg.adapters.claude_code
    for root in cc.project_roots:
        rp = Path(root).expanduser()
        if not _doctor_check(
            f"Claude Code root: {rp}",
            rp.is_dir(),
            "" if rp.is_dir() else "directory missing",
        ):
            failures += 1
    for extra in cc.extra_files:
        ep = Path(extra).expanduser()
        if not _doctor_check(
            f"Claude Code extra: {ep}",
            ep.is_file(),
            "" if ep.is_file() else "file missing",
        ):
            failures += 1

    skipped = _scan_source_frontmatter(cfg)
    if not _doctor_check(
        "Source files with unparseable frontmatter",
        not skipped,
        "none" if not skipped else f"{len(skipped)} skipped — outside the index until fixed",
    ):
        failures += 1
        for path, reason in skipped[:25]:
            typer.echo(f"      {path}: {reason}")
        if len(skipped) > 25:
            typer.echo(f"      … and {len(skipped) - 25} more")

    return failures


def _scan_source_frontmatter(cfg: Config) -> list[tuple[Path, str]]:
    """Every markdown source file the adapters would skip for bad frontmatter.

    Walks the same roots the adapters ingest (OpenClaw workspaces and shared
    files, Claude Code roots and extras, Codex skills/memories) and parses
    each ``*.md`` with the adapters' own parser (including the lenient
    recovery of ADR 0052, so a file the daemon ingests is never reported). A
    file with no frontmatter is fine; only a frontmatter block that fails to
    parse is reported. Runs
    in the CLI process, so it works with the daemon stopped — the daemon's
    own view is ``/health`` ``skipped_files``.
    """
    from memstem.adapters.codex import _iter_memory_files, _iter_skill_files
    from memstem.adapters.openclaw import _iter_workspace_files
    from memstem.core.frontmatter import load_post

    # Exactly the markdown the adapters ingest — nothing more, or the check
    # would flag files no adapter ever reads. Claude Code ingests session
    # JSONL from its roots, the listed extra_files and user skills as markdown;
    # Codex ingests <memories_root>/*.md and user SKILL.md files.
    candidates: list[Path] = []
    oc = cfg.adapters.openclaw
    for ws in oc.agent_workspaces:
        try:
            candidates.extend(p for p, _tags in _iter_workspace_files(ws))
        except OSError:
            continue
    candidates.extend(Path(p).expanduser() for p in oc.shared_files)
    candidates.extend(Path(p).expanduser() for p in cfg.adapters.claude_code.extra_files)
    cx = cfg.adapters.codex
    codex_home = Path(cx.codex_home).expanduser() if cx.codex_home else Path.home() / ".codex"
    if cx.ingest_skills:
        candidates.extend(
            _iter_skill_files(Path(cx.skills_root or codex_home / "skills").expanduser())
        )
    if cx.ingest_memories:
        candidates.extend(
            _iter_memory_files(Path(cx.memories_root or codex_home / "memories").expanduser())
        )
    if cfg.adapters.claude_code.ingest_skills:
        from memstem.adapters.claude_code import _iter_skill_files as _iter_claude_skill_files

        candidates.extend(
            _iter_claude_skill_files(_claude_skills_root(cfg.adapters.claude_code.skills_root))
        )

    bad: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            load_post(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            bad.append((path, f"unreadable: {exc}"))
        except Exception as exc:
            bad.append((path, " ".join(str(exc).split())[:160]))
    return bad


doctor_app = typer.Typer(
    name="doctor",
    help="Verify the install: Python, vault, index, embedder, adapter targets.",
    invoke_without_command=True,
    no_args_is_help=False,
)
app.add_typer(doctor_app)


@doctor_app.callback()
def doctor(
    ctx: typer.Context,
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
) -> None:
    """Verify the install: Python, vault, index, Ollama, adapter targets.

    Bare ``memstem doctor`` runs the full install check (unchanged
    behaviour). Subcommands run focused probes — see ``memstem doctor
    embedder`` for the cold-path embedder auth self-test.
    """
    if ctx.invoked_subcommand is not None:
        return
    cfg = _load_config(_resolve_vault_path(vault))
    typer.echo(f"Memstem doctor (vault={cfg.vault_path}):\n")
    failures = _doctor_run(cfg)
    typer.echo()
    if failures > 0:
        typer.echo(f"{failures} issue(s). Run with --vault to point at a different vault.")
        raise typer.Exit(1)
    typer.echo("All checks passed.")
    _doctor_update_line(cfg)
    _maybe_print_star_nudge(typer.echo)


def _doctor_update_line(cfg: Config) -> None:
    """ADR 0050: report whether a newer release exists (fresh check)."""
    from memstem import update_check as uc

    if not uc.checks_enabled(cfg.updates):
        typer.echo("Update check: disabled.")
        return
    status = uc.check_now(cfg.updates)
    if status is None:
        typer.echo("Update check: could not reach the update server or PyPI.")
    elif status.update_available:
        typer.echo(uc.notice_text(status))
    else:
        typer.echo(f"Update check: up to date ({status.current}).")
    if uc.stats_enabled(cfg.updates) and uc.disclosure_pending():
        typer.echo(uc.DISCLOSURE)
        uc.mark_disclosed()


def _http_status_from_exception(exc: BaseException) -> int | None:
    """Dig the HTTP status code out of an exception's cause chain.

    The embedder backends raise :class:`EmbeddingError` ``from`` the
    underlying :class:`httpx.HTTPStatusError`, so the status (401, 413,
    500, ...) lives on ``__cause__``. Network-level failures (connection
    refused, DNS, timeout) have no status — return ``None``.
    """
    import httpx

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, httpx.HTTPStatusError):
            return cur.response.status_code
        cur = cur.__cause__ or cur.__context__
    return None


def _embedder_selftest(cfg: Config) -> dict[str, Any]:
    """Run the embedder auth self-test exactly the way a COLD spawn would.

    Resolves the API key via :func:`memstem.auth.get_secret` (env var
    first, then ``secrets.yaml``) inside the normal ``embed_for``
    construction path, then performs one tiny query-embed round-trip
    against the configured endpoint. Uses ``embed_query`` so the short
    interactive ``query_timeout`` (ADR 0030) applies — the whole test is
    a single small request.

    Returns a structured report; never raises. This is the check that
    catches the "daemon embeds fine (env key) but every cold-spawned MCP
    server gets 401s from a stale secrets.yaml key" failure mode that
    ADR 0031 self-heals.
    """
    import time

    from memstem import auth

    e = cfg.embedding
    provider = e.provider.lower()
    env_name = e.api_key_env or auth.PROVIDERS.get(provider)
    key_source: str | None = None
    masked_key: str | None = None
    if env_name:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            key_source = f"env:{env_name}"
            masked_key = auth.mask(env_val)
        else:
            file_val = auth.get_secret(provider, env_var=env_name)
            if file_val:
                key_source = f"file:{auth.secrets_path()}"
                masked_key = auth.mask(file_val)

    report: dict[str, Any] = {
        "ok": False,
        "provider": provider,
        "model": e.model,
        "base_url": e.base_url,
        "key_source": key_source,
        "key": masked_key,
        "http_status": None,
        "dimensions": None,
        "elapsed_ms": None,
        "error": None,
    }
    started = time.monotonic()
    try:
        with embed_for(e) as embedder:
            report["base_url"] = getattr(embedder, "base_url", e.base_url)
            vec = embedder.embed_query("memstem doctor: embedder self-test")
        report["ok"] = True
        # embed_query succeeded, which for every HTTP backend means a 2xx
        # answer; report the canonical 200 so scripts get a stable field.
        report["http_status"] = 200
        report["dimensions"] = len(vec)
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["http_status"] = _http_status_from_exception(exc)
    report["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    return report


@doctor_app.command("embedder")
def doctor_embedder(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit the report as a single JSON object."),
    ] = False,
) -> None:
    """Cold-path embedder auth self-test (one tiny embedding round-trip).

    Resolves the API key the way a cold-spawned process would — env var
    first, then ``~/.config/memstem/secrets.yaml`` — and embeds a single
    tiny input against the configured endpoint, reporting OK/FAIL with
    the HTTP status. The daemon can embed fine with the key in its
    environment while every per-session ``memstem mcp`` spawn falls back
    to a stale file key, gets 401s, and silently degrades to keyword-only
    search; this command exercises that exact spawn path. Exits 1 on
    failure.
    """
    import json

    cfg = _load_config(_resolve_vault_path(vault))
    report = _embedder_selftest(cfg)
    if json_output:
        typer.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        typer.echo(f"embedder self-test: {'OK' if report['ok'] else 'FAIL'}")
        typer.echo(f"  provider:    {report['provider']} ({report['model']})")
        typer.echo(f"  base_url:    {report['base_url']}")
        typer.echo(f"  key_source:  {report['key_source'] or '(no key resolved)'}")
        if report["key"]:
            typer.echo(f"  key:         {report['key']}")
        if report["http_status"] is not None:
            typer.echo(f"  http_status: {report['http_status']}")
        if report["dimensions"] is not None:
            typer.echo(f"  dimensions:  {report['dimensions']}")
        typer.echo(f"  elapsed_ms:  {report['elapsed_ms']}")
        if report["error"]:
            typer.echo(f"  error:       {report['error']}")
    if not report["ok"]:
        raise typer.Exit(1)


async def _drain_into_pipeline(
    pipeline: Pipeline,
    stream: AsyncGenerator[MemoryRecord, None],
    serial: asyncio.Lock | None = None,
    *,
    skip_unchanged: bool = False,
) -> None:
    """Feed a live watcher stream into the pipeline, off the event loop.

    ``Pipeline.process`` does synchronous markdown writes and index
    upserts. Called inline, a burst of records (an OpenClaw SQLite poll
    re-emitting hundreds of sessions, a large Claude Code transcript)
    held the event loop for tens of seconds, so the HTTP/MCP server could
    not even accept a /search request — the same stall issue #142 fixed
    for the startup reconcile. Each record now runs in a worker thread.

    ``serial`` is shared by every live drain so records are still
    processed one at a time across watchers, exactly as they were when
    the event loop serialized them; ``Index._lock`` keeps the shared
    SQLite connection safe against the embed and search workers.
    """
    lock = serial if serial is not None else asyncio.Lock()
    async for record in stream:
        try:
            async with lock:
                if skip_unchanged and _reconcile_skip_unchanged(pipeline, record):
                    continue
                await asyncio.to_thread(pipeline.process, record)
        except Exception as exc:
            logger.warning("pipeline failed for %s/%s: %s", record.source, record.ref, exc)


# Backpressure tuning (ADR 0035): while any interactive search is in
# flight, the reconcile loop pauses between records in TICK-sized sleeps,
# up to MAX_WAIT per record so bulk ingest always makes forward progress
# even under a steady stream of searches.
_SEARCH_LULL_TICK_S = 0.1
_SEARCH_LULL_MAX_WAIT_S = 10.0


async def _yield_to_searches(pipeline: Pipeline) -> None:
    """Pause bulk ingest while a search is running (ADR 0035).

    Searches read on their own connections, so this is not about lock
    contention — it keeps the CPU/GIL free so a search's Python-side
    scoring isn't time-slicing against back-to-back ``pipeline.process``
    calls. Bounded so ingest can't be starved indefinitely.
    """
    waited = 0.0
    while pipeline.index.searches_in_flight > 0 and waited < _SEARCH_LULL_MAX_WAIT_S:
        await asyncio.sleep(_SEARCH_LULL_TICK_S)
        waited += _SEARCH_LULL_TICK_S


async def _reconcile_into_pipeline(
    pipeline: Pipeline,
    stream: AsyncGenerator[MemoryRecord, None],
    label: str,
) -> int:
    count = 0
    skipped = 0
    seen = 0
    async for record in stream:
        seen += 1
        if _reconcile_skip_unchanged(pipeline, record):
            skipped += 1
            # Skips are two indexed lookups (~5µs); a long run of them
            # still shouldn't monopolize the single-threaded event loop.
            if seen % 200 == 0:
                await asyncio.sleep(0)
        else:
            await _yield_to_searches(pipeline)
            try:
                # process() does synchronous markdown writes + index upserts —
                # the expensive, loop-blocking work. Run it in a WORKER THREAD
                # rather than inline on the event loop. Inline, it pinned the
                # loop thread at 100% CPU and held Index._lock in back-to-back
                # upserts, starving the HTTP/MCP /search handler for ~15-20s
                # mid-reconcile (issue #142). The earlier mitigation — a
                # per-record `await asyncio.sleep(0)` — was not enough: it cedes
                # the loop for one tick, but the loop immediately resumes the
                # next synchronous upsert, so the search worker thread rarely
                # won the GIL or the lock. Offloading frees the loop entirely
                # (and the await yields); Index._lock keeps the shared SQLite
                # connection safe across the reconcile worker, the embed
                # workers, and the search worker.
                await asyncio.to_thread(pipeline.process, record)
                count += 1
            except Exception as exc:
                logger.warning("reconcile failed for %s/%s: %s", record.source, record.ref, exc)
    logger.info(
        "reconcile complete (%s): %d processed, %d unchanged-skipped", label, count, skipped
    )
    return count


def _reconcile_skip_unchanged(pipeline: Pipeline, record: MemoryRecord) -> bool:
    """True when the reconcile can skip this record (ADR 0024).

    A record is unchanged when a record-map entry exists for its
    ``(source, ref)`` and the normalized body hash still maps to that
    same memory id in ``body_hash_index`` — i.e. identical content is
    already stored. Skipping avoids the per-record markdown rewrite +
    index upsert that made the startup reconcile an I/O storm on large
    vaults.

    Both lookups hit small, indexed regular tables and are ~5µs each
    (benchmarked). The signal is ``body_hash_index`` rather than
    ``embed_state`` deliberately: ``body_hash_index`` is written by
    ``Pipeline.process`` itself (``record_body_hash``), so it converges
    after a single reconcile regardless of embedder health, whereas
    ``embed_state.body_hash`` is only written *after* the embed worker
    succeeds — meaning while the embedder is degraded the skip would
    never converge and every restart would re-churn. ``normalized_body_hash``
    also makes the match whitespace-insensitive (the codex adapter, e.g.,
    differs only by a trailing newline on re-parse).

    The skip deliberately does NOT call ``Index.needs_reembed`` (that
    scans ``memories_vec`` — ~30ms/call, the O(N²) stall this exists to
    remove). Embed state is the embed worker's job; records needing
    vectors were enqueued at their original ingest.

    ``body_hash_index`` may not yet cover a record ingested before the
    dedup layer existed; such a record returns False, is reprocessed once
    (which records its hash), and is skipped thereafter — the table
    self-completes over reconciles. New, changed, or never-stored records
    also return False and fall through to ``Pipeline.process``.
    """
    index = pipeline.index
    existing_id = index.lookup_record_mapping(record.source, record.ref)
    if existing_id is None:
        return False
    # Locked Index method: reconcile runs on a daemon thread alongside embed workers.
    return index.find_memory_id_for_body_hash(normalized_body_hash(record.body)) == existing_id


def _is_subagent_ref(source: str, ref: str) -> bool:
    """A record_map ref that points at a subagent transcript (ADR 0046)."""
    if source == "claude-code":
        return is_subagent_transcript(ref)
    if source == "codex":
        return ref.endswith(".jsonl") and is_subagent_rollout(ref)
    return False


def _prune_subagent_records(vault: Vault, index: Index) -> int:
    """Drop Claude Code / Codex subagent-transcript records (ADR 0046).

    Earlier versions ingested subagent transcripts (Claude Code's carry the
    parent's ``sessionId``; Codex's replay the parent's ``session_meta``) and
    wrote them to the parent's ``sessions/<id>.md``, displacing each other on
    every re-emit. The adapters now skip them; this removes what earlier
    versions left: every ``record_map`` row whose ref is a subagent
    transcript, and the memory it points to when no other ref keeps it
    alive. A vault file is deleted only when its own frontmatter names that
    memory and that same subagent ref — a parent session that reclaimed the
    path is never touched. Idempotent; returns memories removed.
    """
    mappings = index.all_source_mappings()
    live_refs: dict[str, int] = {}
    subagent_refs = {(src, ref) for src, ref, _m, _t in mappings if _is_subagent_ref(src, ref)}
    for source, ref, memory_id, _mtype in mappings:
        if (source, ref) not in subagent_refs:
            live_refs[memory_id] = live_refs.get(memory_id, 0) + 1
    removed = 0
    for source, ref, memory_id, mtype in mappings:
        if (source, ref) not in subagent_refs:
            continue
        if mtype is not None and live_refs.get(memory_id, 0) == 0:
            rel_path = index.get_path(memory_id)
            if rel_path is not None:
                try:
                    memory = vault.read(rel_path)
                    prov = memory.frontmatter.provenance
                    prov_ref = prov.ref if prov is not None else None
                    if str(memory.id) == memory_id and prov_ref == ref:
                        vault.delete(rel_path)
                except Exception as exc:  # missing/unreadable file: index rows still go
                    logger.debug("subagent prune: vault read %s: %s", rel_path, exc)
            index.delete(memory_id)
            removed += 1
        index.delete_record_mapping(source, ref)
    if removed:
        logger.info("subagent prune: removed %d subagent-transcript record(s)", removed)
    return removed


def _prune_deleted_vault_files(
    vault: Vault, index: Index, *, max_fraction: float | None = 0.5
) -> int:
    """Remove index rows whose canonical markdown file is gone.

    The markdown vault is canonical and the index is derived — but
    nothing used to notice a deleted vault file, so its memories / FTS /
    vec rows kept serving search results for content that no longer
    existed. This sweep stats every indexed path and prunes the rows
    whose file is missing. Returns the number pruned.

    ``max_fraction`` is a safety valve for the daemon's automatic sweeps:
    when more than ``max(10, max_fraction * total)`` records are missing,
    the cause is far more likely a missing/misconfigured vault mount than
    a mass deletion, and pruning would wipe a healthy index. The sweep is
    skipped with a loud error instead; ``memstem reindex`` (an explicit
    operator action) passes ``None`` to prune unconditionally.

    ``record_map`` rows are intentionally kept: if the upstream source
    still exists and re-emits, the record is re-ingested under its old
    id (stable ids), and its vault file is recreated — deleting the vault
    copy of an adapter-backed record only "forgets" it until the next
    reconcile. Deleting the upstream source (or an MCP-born record's
    file) forgets it permanently.
    """
    rows = index.all_paths()
    missing = [(mid, p) for mid, p in rows if not (vault.root / p).is_file()]
    if not missing:
        return 0
    if max_fraction is not None and len(missing) > max(10, int(len(rows) * max_fraction)):
        logger.error(
            "vault-delete prune skipped: %d of %d indexed records have no vault "
            "file — that looks like a missing or misconfigured vault mount, not "
            "deletions. Fix the vault path, or run `memstem reindex` to force "
            "the prune.",
            len(missing),
            len(rows),
        )
        return 0
    for memory_id, path in missing:
        index.delete(memory_id)
        logger.info("pruned %s: vault file %s deleted", memory_id, path)
    if missing:
        logger.info("vault-delete prune removed %d record(s)", len(missing))
    return len(missing)


# Memory types whose source IS a single authored, user-deletable file (ADR 0026).
# `session` is excluded even though its ref is a real `.jsonl` path — rotating
# session logs must never hide them or the distillations derived from them.
# Generated types (`distillation`, `project`, …) have no deletable source file.
_SOURCE_DELETABLE_TYPES = {"memory", "skill", "daily"}


def _set_source_tombstone(vault: Vault, index: Index, memory_id: str, *, deleted: bool) -> bool:
    """Set or clear ``deleted_at`` on one memory (ADR 0026). Returns True if changed.

    Writes through the vault (canonical) then the index, never the index
    alone — the storage invariant. ``deleted=True`` stamps ``deleted_at=now``
    if unset; ``deleted=False`` clears it if set (clear-on-restore). The body
    is untouched, so ``upsert`` does not re-enqueue an embed.
    """
    from memstem.core.storage import Memory, MemoryNotFoundError

    path = index.get_path(memory_id)
    if path is None:
        return False
    try:
        memory = vault.read(path)
    except MemoryNotFoundError:
        return False
    currently_deleted = memory.frontmatter.deleted_at is not None
    if currently_deleted == deleted:
        return False
    new_value = datetime.now(tz=UTC) if deleted else None
    new_fm = memory.frontmatter.model_copy(update={"deleted_at": new_value})
    vault.write(Memory(frontmatter=new_fm, body=memory.body, path=memory.path))
    index.upsert(Memory(frontmatter=new_fm, body=memory.body, path=memory.path))
    return True


def _sweep_deleted_sources(
    vault: Vault,
    index: Index,
    adapters_by_source: dict[str, Adapter],
    *,
    max_fraction: float | None = 0.5,
) -> int:
    """Tombstone authored memories whose upstream source file was deleted (ADR 0026).

    Reconcile-driven detection: ``stat()`` at reconcile time reflects final
    state, so atomic-save churn (write-temp + rename) never produces a false
    tombstone. For every ``record_map`` row joined to its memory type, an
    authored memory (``memory``/``skill``/``daily``) whose source file is gone
    has its dead ref removed; when a memory has no surviving ref left it is
    soft-tombstoned (``deleted_at``), and when a tombstoned memory regains a
    live ref it is restored. Returns the number of memories tombstoned.

    Guards:
    - **Type join** is the authored-vs-derived guard — ``session`` refs are
      file-backed too, so the ``type`` filter (not ref shape) protects them.
    - **Root liveness:** a dead ref is a real deletion only if its owning
      configured root (``adapter.source_roots()``) still exists. If the whole
      root is gone (unmounted / moved), every ref under it is skipped — never
      mass-tombstoned. Refs with no declared root fall back to a
      containing-directory check.
    - **Per-root valve:** if one root has more than
      ``max(10, max_fraction * authored_total_in_root)`` dead refs in a sweep,
      that is treated as a vanished/partly-mounted root → skipped with a loud
      error. ``max_fraction=None`` forces the sweep (operator action).
    - **Orphan cleanup:** ``record_map`` rows whose memory row is gone (e.g.
      hard-pruned by the vault-delete sweep) are deleted.

    Ordering: when a dead ref is the memory's last surviving ref, the tombstone
    is written BEFORE its ``record_map`` row is deleted — so a failed write
    leaves the row in place for the next sweep instead of stranding a visible,
    unfindable memory.
    """
    from collections import defaultdict

    mappings = index.all_source_mappings()
    if not mappings:
        return 0

    roots_by_source: dict[str, list[Path]] = {
        name: adapter.source_roots() for name, adapter in adapters_by_source.items()
    }

    by_memory: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    orphan_rows: list[tuple[str, str]] = []
    for source, ref, memory_id, mtype in mappings:
        if mtype is None:
            orphan_rows.append((source, ref))
            continue
        by_memory[memory_id].append((source, ref, mtype))

    # Classify every authored ref as alive / dead / skip (unverifiable), and
    # tag it with the root key it belongs to (for the per-root valve).
    # Each entry: (source, ref, status, root_key).
    total_by_root: dict[str, int] = defaultdict(int)
    memory_classes: dict[str, list[tuple[str, str, str, str]]] = {}
    for memory_id, rows in by_memory.items():
        if rows[0][2] not in _SOURCE_DELETABLE_TYPES:
            continue  # derived/generated — never source-tombstoned
        classified: list[tuple[str, str, str, str]] = []
        for source, ref, _mtype in rows:
            owning = _owning_root(ref, roots_by_source.get(source, []))
            root_key = str(owning) if owning is not None else f"{source}::noroot"
            total_by_root[root_key] += 1
            adapter = adapters_by_source.get(source)
            if adapter is None:
                classified.append((source, ref, "skip", root_key))  # unknown source
            elif adapter.source_exists(ref):
                classified.append((source, ref, "alive", root_key))
            elif not _root_alive(owning, ref):
                logger.warning(
                    "source-deletion sweep: skipping %s (ref=%s) — its root is "
                    "missing, which looks like a moved/unmounted root, not a file "
                    "deletion. Run `memstem reindex` to force.",
                    memory_id,
                    ref,
                )
                classified.append((source, ref, "skip", root_key))
            else:
                classified.append((source, ref, "dead", root_key))
        memory_classes[memory_id] = classified

    # Per-root safety valve over confirmed-dead refs.
    blocked_roots: set[str] = set()
    if max_fraction is not None:
        dead_by_root: dict[str, int] = defaultdict(int)
        for classified in memory_classes.values():
            for _source, _ref, status, root_key in classified:
                if status == "dead":
                    dead_by_root[root_key] += 1
        for root_key, dead_count in dead_by_root.items():
            total = total_by_root.get(root_key, 0)
            if dead_count > max(10, int(total * max_fraction)):
                logger.error(
                    "source-deletion sweep skipped for root=%s: %d of %d authored "
                    "records have no source file — that looks like a partly-missing "
                    "mount, not deletions. Fix the path, or run `memstem reindex`.",
                    root_key,
                    dead_count,
                    total,
                )
                blocked_roots.add(root_key)

    # Apply orphan cleanup first.
    for source, ref in orphan_rows:
        index.delete_record_mapping(source, ref)

    tombstoned = 0
    restored = 0
    for memory_id, classified in memory_classes.items():
        live_now: list[tuple[str, str]] = []
        dead_now: list[tuple[str, str]] = []
        unverified = False  # skip refs / blocked-root dead refs → can't conclude
        for source, ref, status, root_key in classified:
            if status == "skip" or (status == "dead" and root_key in blocked_roots):
                unverified = True
                continue
            # Re-stat right before acting (alive or dead): a delete/restore that
            # raced classify must not produce a wrong tombstone or wrong clear.
            adapter = adapters_by_source.get(source)
            if adapter is not None and adapter.source_exists(ref):
                live_now.append((source, ref))
            else:
                dead_now.append((source, ref))

        if dead_now and not live_now and not unverified:
            # Every ref is gone → tombstone FIRST, then drop the dead mappings
            # only if the write succeeded (so a failure is retried, not stranded).
            if _set_source_tombstone(vault, index, memory_id, deleted=True):
                tombstoned += 1
                for source, ref in dead_now:
                    index.delete_record_mapping(source, ref)
                logger.info("source-deletion tombstone: %s (source file deleted)", memory_id)
        else:
            # Memory keeps a live/unverifiable ref → never tombstone. Confirmed-
            # dead refs here are not the last one, so dropping them is safe.
            for source, ref in dead_now:
                index.delete_record_mapping(source, ref)
            if live_now:
                # Clear-on-restore (re-stat above already confirmed a live ref).
                if _set_source_tombstone(vault, index, memory_id, deleted=False):
                    restored += 1
                    logger.info(
                        "source-deletion restore: %s (source file present again)", memory_id
                    )

    if tombstoned or restored:
        logger.info("source-deletion sweep: %d tombstoned, %d restored", tombstoned, restored)
    return tombstoned


def _owning_root(ref: str, roots: list[Path]) -> Path | None:
    """Return the longest configured root that contains ``ref``, or None."""
    try:
        p = Path(ref).resolve()
    except (OSError, ValueError):
        return None
    best: Path | None = None
    for root in roots:
        try:
            rr = root.resolve()
        except (OSError, ValueError):
            continue
        if p == rr or rr in p.parents:
            if best is None or len(str(rr)) > len(str(best)):
                best = rr
    return best


def _root_alive(owning: Path | None, ref: str) -> bool:
    """Is the ref's root live? Uses the declared root when known (ADR 0026),
    else falls back to the ref's containing directory."""
    try:
        if owning is not None:
            return owning.is_dir()
        return Path(ref).parent.is_dir()
    except (OSError, ValueError):
        return False


async def _reconcile_all(
    pipeline: Pipeline,
    streams: list[tuple[AsyncGenerator[MemoryRecord, None], str]],
    adapters_by_source: dict[str, Adapter] | None = None,
) -> None:
    """Run every adapter's startup reconcile as one background task.

    Kept off the daemon's critical path so the HTTP/MCP server, file
    watchers, and embed workers bind and start immediately; the catch-up
    for changes made while the daemon was down then streams in
    concurrently. ``Pipeline.process`` is idempotent (exact-body dedup
    plus ``needs_reembed``), so a record the live watcher also picks up
    mid-reconcile is harmless. A failure in any stream is logged but
    never propagates — the live watchers stay active regardless.
    """
    try:
        # Let the server, watchers, and embed workers reach their first
        # await (bind / start) before this CPU-bound walk begins.
        await asyncio.sleep(0)
        for stream, label in streams:
            await _reconcile_into_pipeline(pipeline, stream, label)
        await asyncio.to_thread(_prune_subagent_records, pipeline.vault, pipeline.index)
        # ADR 0026: tombstone authored memories whose source file was deleted.
        # Runs BEFORE the vault-delete prune so it acts on rows that still
        # exist; the prune then handles any vault copies removed on disk.
        if adapters_by_source:
            await asyncio.to_thread(
                _sweep_deleted_sources, pipeline.vault, pipeline.index, adapters_by_source
            )
        # After every adapter has had its say, drop index rows whose
        # canonical vault file was deleted while the daemon was down.
        await asyncio.to_thread(_prune_deleted_vault_files, pipeline.vault, pipeline.index)
        logger.info("startup reconcile complete for all adapters")
    except Exception:
        logger.exception("startup reconcile failed; live watchers remain active")


async def _periodic_reconcile(
    pipeline: Pipeline,
    make_streams: Callable[[], list[tuple[AsyncGenerator[MemoryRecord, None], str]]],
    interval_seconds: float,
    adapters_by_source: dict[str, Adapter] | None = None,
) -> None:
    """Low-frequency catch-up sweep so missed file events self-heal (B4).

    The live watchers are the primary ingestion path, but a watchdog
    observer thread can die silently (it only surfaces in ``/health`` as
    ``watcher_dead:<name>``) and inotify can drop events under overflow.
    Re-running the adapters' reconcile on a low cadence guarantees every
    record is eventually ingested without a daemon restart. ADR 0024's
    skip-unchanged check keeps the sweep cheap on a settled vault.

    ``make_streams`` builds FRESH reconcile generators per cycle — they
    are one-shot. A failed sweep is logged and retried next interval.
    """
    if interval_seconds <= 0:
        return
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            for stream, label in make_streams():
                await _reconcile_into_pipeline(pipeline, stream, label)
            await asyncio.to_thread(_prune_subagent_records, pipeline.vault, pipeline.index)
            if adapters_by_source:
                await asyncio.to_thread(
                    _sweep_deleted_sources, pipeline.vault, pipeline.index, adapters_by_source
                )
            await asyncio.to_thread(_prune_deleted_vault_files, pipeline.vault, pipeline.index)
            logger.info("periodic reconcile complete for all adapters")
        except Exception:
            logger.exception("periodic reconcile failed; retrying next interval")


def _build_openclaw_adapter(cfg: Config) -> tuple[OpenClawAdapter, list[Path]]:
    """Build the OpenClaw adapter from config; fall back to legacy paths.

    Returns `(adapter, fallback_paths)`. `fallback_paths` is empty when
    workspaces are configured (the adapter walks them via its constructor)
    and only used in legacy mode.
    """
    oc = cfg.adapters.openclaw
    if oc.agent_workspaces or oc.shared_files:
        return (
            OpenClawAdapter(
                workspaces=list(oc.agent_workspaces),
                shared_files=[Path(p).expanduser() for p in oc.shared_files],
            ),
            [],
        )
    return OpenClawAdapter(), list(DEFAULT_OPENCLAW_PATHS)


def _build_claude_adapter(cfg: Config) -> tuple[ClaudeCodeAdapter, list[Path]]:
    """Build the Claude Code adapter from config.

    Returns `(adapter, project_paths)`. The adapter is constructed with any
    `extra_files` from config; `project_paths` are the JSONL session roots.
    """
    cc = cfg.adapters.claude_code
    paths = (
        [Path(p).expanduser() for p in cc.project_roots]
        if cc.project_roots
        else list(DEFAULT_CLAUDE_CODE_PATHS)
    )
    extras = [Path(p).expanduser() for p in cc.extra_files]
    skills_root: Path | None = None
    codex_skills: list[Path] = []
    if cc.ingest_skills:
        skills_root = _claude_skills_root(cc.skills_root)
        cx = cfg.adapters.codex
        if cx.ingest_skills:
            codex_home = Path(cx.codex_home).expanduser() if cx.codex_home else DEFAULT_CODEX_HOME
            codex_skills = [
                Path(cx.skills_root).expanduser() if cx.skills_root else codex_home / "skills"
            ]
    adapter = ClaudeCodeAdapter(
        extra_files=extras, skills_root=skills_root, codex_skills_roots=codex_skills
    )
    return adapter, paths


def _claude_skills_root(configured: Path | None) -> Path:
    """``skills_root`` from config, else ``$CLAUDE_CONFIG_DIR/skills``, else ``~/.claude/skills``."""
    if configured:
        return Path(configured).expanduser()
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config_dir).expanduser() if config_dir else Path.home() / ".claude") / "skills"


def _build_codex_adapter(cfg: Config) -> CodexAdapter:
    """Build the Codex adapter from config (see ADR 0022).

    Each ingestion path can be individually disabled via config. Missing
    paths on disk are no-ops, so this adapter is safe to leave enabled
    on hosts without Codex installed.
    """
    codex_cfg = cfg.adapters.codex
    home = Path(codex_cfg.codex_home).expanduser() if codex_cfg.codex_home else DEFAULT_CODEX_HOME

    sessions_root: Path | None = None
    if codex_cfg.ingest_sessions:
        sessions_root = (
            Path(codex_cfg.sessions_root).expanduser()
            if codex_cfg.sessions_root
            else home / "sessions"
        )

    skills_root: Path | None = None
    if codex_cfg.ingest_skills:
        skills_root = (
            Path(codex_cfg.skills_root).expanduser() if codex_cfg.skills_root else home / "skills"
        )

    memories_root: Path | None = None
    if codex_cfg.ingest_memories:
        memories_root = (
            Path(codex_cfg.memories_root).expanduser()
            if codex_cfg.memories_root
            else home / "memories"
        )

    return CodexAdapter(
        sessions_root=sessions_root,
        skills_root=skills_root,
        memories_root=memories_root,
    )


def _build_opencode_adapter(cfg: Config) -> OpenCodeAdapter | None:
    oc = cfg.adapters.opencode
    if not oc.enabled:
        return None
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    return OpenCodeAdapter(
        database=oc.database or data / "opencode/opencode.db",
        poll_seconds=oc.poll_seconds,
        excluded_directories=oc.excluded_directories,
        max_session_bytes=oc.max_session_bytes,
    )


def _build_antigravity_adapter(cfg: Config) -> AntigravityAdapter | None:
    """Build the Antigravity CLI adapter (ADR 0060); ``None`` unless enabled."""
    ac = cfg.adapters.antigravity
    if not ac.enabled:
        return None
    return AntigravityAdapter(
        root=ac.root or Path.home() / ".gemini/antigravity-cli",
        poll_seconds=ac.poll_seconds,
        excluded_directories=ac.excluded_directories,
        include_subagents=ac.include_subagents,
        max_transcript_bytes=ac.max_transcript_bytes,
    )


def _build_handoff_adapter(cfg: Config) -> HandoffAdapter | None:
    """Build the handoff-note adapter (ADR 0057); ``None`` unless enabled with roots."""
    hc = cfg.adapters.handoff
    if not hc.enabled or not hc.roots:
        return None
    return HandoffAdapter(
        roots=list(hc.roots),
        patterns=list(hc.patterns),
        exclude_patterns=list(hc.exclude_patterns),
        exclude_dirs=list(hc.exclude_dirs),
        max_depth=hc.max_depth,
        max_file_bytes=hc.max_file_bytes,
        poll_seconds=hc.poll_seconds,
    )


async def _run_daemon(
    vault_obj: Vault,
    index: Index,
    embedder: Embedder | None,
    workers: int,
    batch_size: int,
    openclaw_adapter: OpenClawAdapter,
    openclaw_paths: list[Path],
    claude_adapter: ClaudeCodeAdapter,
    claude_paths: list[Path],
    codex_adapter: CodexAdapter | None = None,
    embedding_signature: str = "",
    http_config: Any = None,
    search_config: Any = None,
    hygiene_config: Any = None,
    reconcile_interval_seconds: int = 0,
    openclaw_scheduled_session_ttl_days: int | None = None,
    updates_config: Any = None,
    opencode_adapter: OpenCodeAdapter | None = None,
    handoff_adapter: HandoffAdapter | None = None,
    antigravity_adapter: AntigravityAdapter | None = None,
) -> None:
    # Build the boot-echo hash set up front: walk every watched workspace +
    # extra-files location for system-prompt files (CLAUDE.md, MEMORY.md,
    # SOUL.md, USER.md, HARD-RULES.md), hash the first 1KB. Records whose
    # first 1KB hashes to one of these are dropped at ingest as boot echoes
    # (ADR 0011 PR-C — biggest single category in the mem0 audit at 52.7%).
    from memstem.core.extraction import build_boot_echo_hashes

    boot_echo_paths = list({p.expanduser().resolve() for p in (*openclaw_paths, *claude_paths)})
    boot_echo_hashes = build_boot_echo_hashes(boot_echo_paths)
    if boot_echo_hashes:
        logger.info(
            "boot-echo hash table built: %d unique system-prompt heads across %d paths",
            len(boot_echo_hashes),
            len(boot_echo_paths),
        )

    pipeline = Pipeline(
        vault_obj,
        index,
        embedding_signature=embedding_signature,
        boot_echo_hashes=boot_echo_hashes,
        openclaw_scheduled_session_ttl_days=openclaw_scheduled_session_ttl_days,
    )

    # Build the catch-up reconcile streams but DON'T await them here:
    # running them inline blocked the HTTP/MCP server from binding until
    # the entire vault had been re-scanned (minutes, on a large vault).
    # They run as a background task below instead, so the daemon serves
    # immediately and catches up concurrently. A factory rather than a
    # list because the periodic sweep (B4) needs fresh one-shot
    # generators each cycle.
    def make_reconcile_streams() -> list[tuple[AsyncGenerator[MemoryRecord, None], str]]:
        streams: list[tuple[AsyncGenerator[MemoryRecord, None], str]] = [
            (openclaw_adapter.reconcile(openclaw_paths), "openclaw"),
            (claude_adapter.reconcile(claude_paths), "claude-code"),
        ]
        if codex_adapter is not None:
            streams.append((codex_adapter.reconcile([]), "codex"))
        if opencode_adapter is not None:
            streams.append((opencode_adapter.reconcile([]), "opencode"))
        if antigravity_adapter is not None:
            streams.append((antigravity_adapter.reconcile([]), "antigravity"))
        if handoff_adapter is not None:
            streams.append((handoff_adapter.reconcile([]), "handoff"))
        return streams

    live_ingest = asyncio.Lock()
    tasks: list[asyncio.Task[Any]] = [
        asyncio.create_task(
            _drain_into_pipeline(pipeline, openclaw_adapter.watch(openclaw_paths), live_ingest)
        ),
        asyncio.create_task(
            _drain_into_pipeline(pipeline, claude_adapter.watch(claude_paths), live_ingest)
        ),
    ]
    if codex_adapter is not None:
        tasks.append(
            asyncio.create_task(
                _drain_into_pipeline(pipeline, codex_adapter.watch([]), live_ingest)
            )
        )
    if opencode_adapter is not None:
        tasks.append(
            asyncio.create_task(
                _drain_into_pipeline(
                    pipeline, opencode_adapter.watch([]), live_ingest, skip_unchanged=True
                )
            )
        )
    if handoff_adapter is not None:
        tasks.append(
            asyncio.create_task(
                _drain_into_pipeline(
                    pipeline, handoff_adapter.watch([]), live_ingest, skip_unchanged=True
                )
            )
        )
    if antigravity_adapter is not None:
        tasks.append(
            asyncio.create_task(
                _drain_into_pipeline(
                    pipeline, antigravity_adapter.watch([]), live_ingest, skip_unchanged=True
                )
            )
        )
    if embedder is not None:
        tasks.append(
            asyncio.create_task(
                run_workers(
                    workers,
                    vault=vault_obj,
                    index=index,
                    embedder=embedder,
                    batch_size=batch_size,
                    embedding_signature=embedding_signature,
                )
            )
        )
    else:
        logger.warning("no embedder configured — queue will fill but never drain")

    if http_config is not None and getattr(http_config, "enabled", False):
        from memstem.servers.http_server import serve as serve_http

        # /health reports each adapter's watcher-thread liveness (B4).
        adapters: list[Adapter] = [openclaw_adapter, claude_adapter]
        if codex_adapter is not None:
            adapters.append(codex_adapter)
        if opencode_adapter is not None:
            adapters.append(opencode_adapter)
        if handoff_adapter is not None:
            adapters.append(handoff_adapter)
        if antigravity_adapter is not None:
            adapters.append(antigravity_adapter)
        tasks.append(
            asyncio.create_task(
                serve_http(
                    http_config,
                    vault_obj,
                    index,
                    embedder,
                    search_config=search_config,
                    hygiene_config=hygiene_config,
                    adapters=adapters,
                )
            )
        )

    # ADR 0023: in-daemon hygiene loop. Runs distill-sessions,
    # importance, and project-records on intervals
    # configured under ``hygiene:`` in config.yaml. Disabled per
    # config or short-circuited inside HygieneLoop.run() when
    # ``hygiene.loop_enabled`` is false.
    if hygiene_config is not None and getattr(hygiene_config, "loop_enabled", False):
        from memstem.hygiene.loop import HygieneLoop

        hygiene_loop = HygieneLoop(vault_obj, index, hygiene_config)
        tasks.append(asyncio.create_task(hygiene_loop.run()))

    # ADR 0050: daily update check (notify only; anonymous count unless opted out).
    from memstem.update_check import run_periodic as _update_check_loop

    tasks.append(asyncio.create_task(_update_check_loop(updates_config)))

    # ADR 0026: map adapter name -> adapter so the source-deletion sweep can
    # ask the owning adapter whether each record_map ref still exists on disk.
    adapters_by_source: dict[str, Adapter] = {
        openclaw_adapter.name: openclaw_adapter,
        claude_adapter.name: claude_adapter,
    }
    if codex_adapter is not None:
        adapters_by_source[codex_adapter.name] = codex_adapter

    if opencode_adapter is not None:
        adapters_by_source[opencode_adapter.name] = opencode_adapter
    if handoff_adapter is not None:
        adapters_by_source[handoff_adapter.name] = handoff_adapter
    if antigravity_adapter is not None:
        adapters_by_source[antigravity_adapter.name] = antigravity_adapter

    # Startup catch-up runs last and in the background so it never delays
    # the server/watchers/workers coming up (see make_reconcile_streams above).
    tasks.append(
        asyncio.create_task(_reconcile_all(pipeline, make_reconcile_streams(), adapters_by_source))
    )

    # Low-frequency repeat of the same sweep (B4 self-heal) — catches up
    # records whose file events were missed, e.g. after a watcher death.
    if reconcile_interval_seconds > 0:
        tasks.append(
            asyncio.create_task(
                _periodic_reconcile(
                    pipeline,
                    make_reconcile_streams,
                    reconcile_interval_seconds,
                    adapters_by_source,
                )
            )
        )

    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()


def _print_change(change: Change, dry_run: bool) -> None:
    prefix = "would " if dry_run else ""
    if change.action == "noop":
        typer.echo(f"  · {change.path}: {change.message}")
        return
    verb = {"created": "create", "updated": "update"}.get(change.action, change.action)
    typer.echo(f"  ✓ {change.path}: {prefix}{verb} ({change.message})")
    if dry_run and change.diff:
        for line in change.diff.splitlines():
            typer.echo(f"    {line}")


def _resolve_openclaw_sources(cfg: Config, overrides: list[str] | None) -> list[Path]:
    """The raw `--openclaw` overrides, or every configured workspace path."""
    if overrides:
        return [Path(p).expanduser() for p in overrides]
    return [Path(ws.path).expanduser() for ws in cfg.adapters.openclaw.agent_workspaces]


def _resolve_openclaw_targets(cfg: Config, overrides: list[str] | None) -> list[Path]:
    """Resolve `--openclaw` overrides (or vault config workspaces) to CLAUDE.md paths."""
    sources = _resolve_openclaw_sources(cfg, overrides)
    targets: list[Path] = []
    for src in sources:
        resolved = claude_md_targets_for_openclaw(src)
        if resolved:
            targets.extend(resolved)
        else:
            typer.echo(f"  · {src}: no CLAUDE.md found, skipping")
    return targets


def _resolve_openclaw_configs(cfg: Config, overrides: list[str] | None) -> list[Path]:
    """Resolve `--openclaw` overrides (or vault config workspaces) to openclaw.json paths."""
    sources = _resolve_openclaw_sources(cfg, overrides)
    configs: list[Path] = []
    for src in sources:
        resolved = openclaw_config_for_workspace(src)
        if resolved is not None:
            configs.append(resolved)
        else:
            typer.echo(f"  · {src}: no openclaw.json found, skipping MCP registration")
    return configs


@app.command("connect-clients")
def connect_clients(
    claude_code: Annotated[
        bool,
        typer.Option(
            "--claude-code/--no-claude-code",
            help="Register Memstem in ~/.claude.json and patch ~/.claude/CLAUDE.md",
        ),
    ] = True,
    openclaw: Annotated[
        list[str] | None,
        typer.Option(
            "--openclaw",
            help=(
                "OpenClaw workspace dir or CLAUDE.md path to patch with the "
                "Memstem directive. Repeatable. Defaults to every workspace "
                "in the vault config."
            ),
        ),
    ] = None,
    codex: Annotated[
        bool,
        typer.Option(
            "--codex/--no-codex",
            help="Register Memstem in ~/.codex/config.toml and patch ~/.codex/AGENTS.md",
        ),
    ] = True,
    codex_config_path: Annotated[
        str | None,
        typer.Option(
            "--codex-config",
            help="Override the Codex config.toml path (default: ~/.codex/config.toml)",
        ),
    ] = None,
    codex_agents_md_path: Annotated[
        str | None,
        typer.Option(
            "--codex-agents-md",
            help="Override the Codex AGENTS.md path (default: ~/.codex/AGENTS.md)",
        ),
    ] = None,
    remove_flipclaw: Annotated[
        bool,
        typer.Option(
            "--remove-flipclaw/--keep-flipclaw",
            help="Strip the FlipClaw claude-code-bridge.py SessionEnd hook from settings.json",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview changes (unified diff) without writing"),
    ] = False,
    settings_path: Annotated[
        str | None,
        typer.Option(
            "--settings",
            help="Override the Claude Code user-config path (default: ~/.claude.json)",
        ),
    ] = None,
    legacy_settings_path: Annotated[
        str | None,
        typer.Option(
            "--legacy-settings",
            help=(
                "Override the legacy Claude Code settings.json path "
                "(default: ~/.claude/settings.json). The legacy file is "
                "scanned for a stale Memstem mcpServers entry and cleaned "
                "up if found."
            ),
        ),
    ] = None,
    claude_md_path: Annotated[
        str | None,
        typer.Option(
            "--claude-md",
            help="Override the Claude Code user CLAUDE.md path (default: ~/.claude/CLAUDE.md)",
        ),
    ] = None,
    vault: Annotated[
        str | None,
        typer.Option(help="Vault path override (used to read OpenClaw workspaces)"),
    ] = None,
) -> None:
    """Wire Memstem into Claude Code, OpenClaw, and Codex client config files.

    Adds the MCP server registration to ~/.claude.json (the location
    current Claude Code releases read for MCP discovery), removes any
    stale entry from the legacy ~/.claude/settings.json, registers
    `mcp.servers.memstem` in each OpenClaw agent's openclaw.json,
    registers `[mcp_servers.memstem]` in ~/.codex/config.toml so
    Codex CLI sees Memstem MCP, ensures the Memstem directive block
    is present in each CLAUDE.md (and ~/.codex/AGENTS.md), and (with
    --remove-flipclaw) disables the legacy FlipClaw bridge hook.

    Each edit writes a `.bak` next to the file before changing it.
    Re-running is safe: every step is idempotent. The Codex step is
    skipped (not erroring) when ~/.codex/ doesn't exist, so the
    command stays safe on hosts where Codex CLI isn't installed.
    """
    cfg = _load_config(_resolve_vault_path(vault))
    settings_target = Path(settings_path).expanduser() if settings_path else DEFAULT_CLAUDE_SETTINGS
    legacy_target = (
        Path(legacy_settings_path).expanduser()
        if legacy_settings_path
        else DEFAULT_LEGACY_CLAUDE_SETTINGS
    )
    user_md = Path(claude_md_path).expanduser() if claude_md_path else DEFAULT_CLAUDE_USER_MD
    codex_config_target = (
        Path(codex_config_path).expanduser() if codex_config_path else DEFAULT_CODEX_CONFIG_TOML
    )
    codex_agents_md_target = (
        Path(codex_agents_md_path).expanduser() if codex_agents_md_path else DEFAULT_CODEX_AGENTS_MD
    )

    typer.echo(f"connect-clients ({'dry-run' if dry_run else 'apply'}):\n")

    # Resolve the embedder's API key once, up front, so we propagate it
    # into every MCP registration the command writes when it is present in
    # the current shell. Memstem MCP can also read keys from
    # ~/.config/memstem/secrets.yaml, so warn only when neither source is set.
    api_key_env_name = cfg.embedding.api_key_env
    mcp_env = mcp_env_from_embedding(api_key_env_name)
    if api_key_env_name and not mcp_env:
        from memstem.auth import get_secret

        if not get_secret(cfg.embedding.provider, api_key_env_name):
            typer.echo(
                f"warning: ${api_key_env_name} is not set in the current shell and "
                f"no stored {cfg.embedding.provider} key was found. Memstem MCP "
                f"entries will be written without an API key — run "
                f"`memstem auth set {cfg.embedding.provider} <key>` or export "
                f"{api_key_env_name} and re-run.\n"
            )

    if claude_code:
        typer.echo(f"Claude Code user config: {settings_target}")
        change = register_mcp_server(settings_target, env=mcp_env, dry_run=dry_run)
        _print_change(change, dry_run)

        typer.echo(f"\nLegacy settings cleanup: {legacy_target}")
        change = remove_legacy_mcp_server(legacy_target, dry_run=dry_run)
        _print_change(change, dry_run)

        typer.echo(f"\nClaude Code instructions: {user_md}")
        # Create the user CLAUDE.md if it doesn't exist — we want every
        # session to see the directive, even on a fresh box.
        change = apply_directive(user_md, dry_run=dry_run, create_if_missing=True)
        _print_change(change, dry_run)
    else:
        typer.echo("Skipping Claude Code (--no-claude-code).")

    openclaw_overrides = list(openclaw) if openclaw else None
    targets = _resolve_openclaw_targets(cfg, openclaw_overrides)
    if targets:
        typer.echo("\nOpenClaw CLAUDE.md targets:")
        for target in targets:
            change = apply_directive(target, dry_run=dry_run)
            _print_change(change, dry_run)

        typer.echo("\nOpenClaw MCP registrations:")
        configs = _resolve_openclaw_configs(cfg, openclaw_overrides)
        for config_path in configs:
            change = register_openclaw_mcp_server(config_path, env=mcp_env, dry_run=dry_run)
            _print_change(change, dry_run)
    elif openclaw:
        typer.echo("\nNo OpenClaw CLAUDE.md targets resolved from --openclaw arguments.")
    elif cfg.adapters.openclaw.agent_workspaces:
        typer.echo("\nNo CLAUDE.md found in any configured OpenClaw workspace.")

    if codex:
        codex_home = codex_config_target.parent
        if not codex_home.exists():
            typer.echo(f"\nCodex: {codex_home} not found, skipping (pass --no-codex to silence).")
        else:
            typer.echo(f"\nCodex config: {codex_config_target}")
            change = register_codex_mcp_server(codex_config_target, env=mcp_env, dry_run=dry_run)
            _print_change(change, dry_run)

            typer.echo(f"\nCodex instructions: {codex_agents_md_target}")
            change = apply_directive(
                codex_agents_md_target, dry_run=dry_run, create_if_missing=True
            )
            _print_change(change, dry_run)
    else:
        typer.echo("\nSkipping Codex (--no-codex).")

    if remove_flipclaw:
        typer.echo(f"\nRemoving FlipClaw SessionEnd hook from {settings_target}:")
        change = remove_flipclaw_hook(settings_target, dry_run=dry_run)
        _print_change(change, dry_run)

    typer.echo("\nDone." if not dry_run else "\nDry run complete; no files written.")


def _sync_embedder_secret(cfg: Config) -> None:
    """Mirror the daemon's env-resolved embedder key into secrets.yaml (ADR 0031).

    The daemon is typically launched with the key in its environment, so it
    embeds fine even when ``~/.config/memstem/secrets.yaml`` is stale. But
    cold-spawned processes — the per-session ``memstem mcp`` stdio server,
    the plain CLI — run *without* that env var and fall back to the file. If
    the two diverge, those processes get 401s from the embedder and search
    silently degrades to BM25-only. Persisting the resolved key at daemon
    startup guarantees the fallback file can never go stale relative to what
    the daemon actually uses.

    Only providers in :data:`memstem.auth.PROVIDERS` are synced (ollama/local
    needs no key). A write failure is logged, never fatal — the daemon must
    still come up on a read-only ``~/.config``.
    """
    from memstem import auth

    provider = cfg.embedding.provider.lower()
    if provider not in auth.PROVIDERS:
        return
    env_name = cfg.embedding.api_key_env or auth.PROVIDERS[provider]
    try:
        if auth.sync_env_secret_to_file(provider, env_var=cfg.embedding.api_key_env):
            key = os.environ.get(env_name, "").strip()
            logger.info(
                "daemon: persisted %s embedder key %s from $%s to %s so "
                "cold-spawned processes (MCP server, CLI) resolve the same key",
                provider,
                auth.mask(key),
                env_name,
                auth.secrets_path(),
            )
    except OSError as exc:
        logger.warning("daemon: could not persist embedder key to %s: %s", auth.secrets_path(), exc)


@app.command(name="vec-compact")
def vec_compact(
    vault: str | None = typer.Option(None, help="Vault path override"),
    vacuum: bool = typer.Option(
        False,
        "--vacuum",
        help=(
            "Run VACUUM after compaction so the db file actually shrinks. "
            "Needs free disk roughly equal to the post-compaction db size "
            "and blocks until the copy finishes."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Compact even when the table is already near-full (skips no-op check).",
    ),
) -> None:
    """Rebuild the vector table, dropping dead vec0 slots (ADR 0036).

    vec0 frees a chunk only when every slot in it is dead, so a mass
    delete that leaves scattered survivors pins the table — and every
    vector search's scan — at its peak size. This stages the live rows,
    recreates ``memories_vec`` at the same dimensions, and reinserts —
    no re-embedding involved. **Stop the daemon first**: this opens the
    index for writing.
    """
    cfg = _load_config(_resolve_vault_path(vault))
    index = _open_index(cfg)
    try:
        live, slots = index.vec_occupancy()
        dead = slots - live
        db_file = cfg.index_path or cfg.vault_path / "_meta" / "index.db"
        typer.echo(f"vec table: {live} live rows / {slots} slots ({dead} dead)")
        if not force and (slots == 0 or dead == 0):
            typer.echo("nothing to compact (use --force to rebuild anyway)")
            return
        result = index.compact_vectors()
        typer.echo(
            f"compacted: {result.live_rows} rows, slots "
            f"{result.slots_before} -> {result.slots_after} ({result.seconds:.1f}s)"
        )
        if vacuum:
            typer.echo("vacuuming (this copies the whole db file — be patient)...")
            before = db_file.stat().st_size if db_file.exists() else 0
            index.db.execute("VACUUM")
            after = db_file.stat().st_size if db_file.exists() else 0
            typer.echo(f"vacuum done: {before / 1e9:.1f} GB -> {after / 1e9:.1f} GB")
    finally:
        index.close()


@app.command(name="vec-dedupe")
def vec_dedupe(
    vault: str | None = typer.Option(None, help="Vault path override"),
    undo: bool = typer.Option(
        False,
        "--undo",
        help=(
            "Give every alias its own vector row again. Run this, with the daemon "
            "stopped, before downgrading to a release without ADR 0056."
        ),
    ),
    compact: bool = typer.Option(
        True,
        "--compact/--no-compact",
        help="Compact the vector table afterwards to free the slots dedupe leaves dead.",
    ),
    batch_size: int = typer.Option(500, min=1, help="Rows per writer transaction."),
) -> None:
    """Store each distinct vector once; duplicates become aliases (ADR 0056).

    Identical chunks (repeated prompts, shared injected context) embed to
    byte-identical vectors, and every copy costs every vector search a scan.
    This converts each copy into an alias of one row. Results are unchanged
    except for the order of exact ties, and nothing is re-embedded. Resumable
    and batched, so it can run beside the daemon; ``--undo`` reverses it.
    """
    cfg = _load_config(_resolve_vault_path(vault))
    index = _open_index(cfg)
    try:
        live, slots = index.vec_occupancy()
        aliases = index.vec_alias_count()
        typer.echo(f"before: {live} vector rows, {aliases} aliases, {slots} slots")

        def _progress(scanned: int, changed: int) -> None:
            if scanned % (batch_size * 20) < batch_size:
                typer.echo(f"  {scanned} scanned, {changed} changed")

        if undo:
            result = index.undo_vector_dedupe(batch_size=batch_size, progress=_progress)
            typer.echo(
                f"undo: {result.changed} aliases restored as vector rows "
                f"({result.seconds:.1f}s); now {result.canonical_rows} rows, "
                f"{result.aliases} aliases"
            )
            return
        result = index.dedupe_vectors(batch_size=batch_size, progress=_progress)
        typer.echo(
            f"dedupe: {result.scanned} rows scanned, {result.changed} became aliases "
            f"({result.seconds:.1f}s); now {result.canonical_rows} rows, {result.aliases} aliases"
        )
        if compact and result.changed:
            c = index.compact_vectors()
            typer.echo(f"compacted: slots {c.slots_before} -> {c.slots_after} ({c.seconds:.1f}s)")
    finally:
        index.close()


@vec_accel_app.command("build")
def vec_accel_build(
    dest: str | None = typer.Option(
        None, help="Install path (default: the path `sqlite_vec_path: auto` looks for)"
    ),
    allow_unpinned: bool = typer.Option(
        False,
        "--allow-unpinned",
        help="Build a sqlite-vec version with no pinned source hash (skips hash checks).",
    ),
) -> None:
    """Compile sqlite-vec with AVX for this host and install it.

    Downloads the source tag matching the installed ``sqlite-vec``
    package, compiles it with ``-mavx -DSQLITE_VEC_ENABLE_AVX`` (needs
    gcc), verifies it against the bundled build and installs it
    atomically. Set ``sqlite_vec_path: auto`` in config.yaml and restart
    the daemon to use it.
    """
    try:
        path = vec_accel.build(
            Path(dest).expanduser() if dest else None, allow_unpinned=allow_unpinned
        )
    except vec_accel.VecAccelError as exc:
        typer.echo(f"vec-accel build failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"installed verified AVX build: {path}")
    if dest is None:
        typer.echo("enable with `sqlite_vec_path: auto` in config.yaml, then restart the daemon")
    else:
        typer.echo(f"enable with `sqlite_vec_path: {path}` in config.yaml, then restart the daemon")


@vec_accel_app.command("status")
def vec_accel_status(
    vault: str | None = typer.Option(None, help="Vault path override"),
) -> None:
    """Show which sqlite-vec build the index would load, and why."""
    setting: str | None = None
    try:
        setting = _load_config(_resolve_vault_path(vault)).sqlite_vec_path
        source = "config.yaml"
    except Exception as exc:  # no vault is fine for a status check
        source = f"no vault config ({type(exc).__name__})"
    default = vec_accel.default_path()
    typer.echo(f"sqlite-vec package: v{vec_accel.installed_version()}")
    typer.echo(
        f"platform: {'supported' if vec_accel.platform_supported() else 'unsupported'}; "
        f"cpu avx: {'yes' if vec_accel.cpu_has_avx() else 'no'}"
    )
    typer.echo(f"default build path: {default} ({'present' if default.is_file() else 'absent'})")
    typer.echo(f"sqlite_vec_path: {setting!r} (from {source})")
    res = vec_accel.resolve(setting)
    typer.echo(f"loads: {res.path or 'bundled'} — {res.reason}")


@app.command()
def daemon(
    vault: str | None = typer.Option(None, help="Vault path override"),
) -> None:
    """Run adapter reconcile + watch loop, ingesting into the vault and index."""
    # Surface INFO-level operational logs (hygiene cycle timings, embed
    # worker state, compaction results) on stderr so the process manager
    # captures them. Before this, nothing configured logging, so only
    # WARNING+ reached the last-resort handler and multi-day daemon runs
    # produced zero log lines. Override with MEMSTEM_LOG_LEVEL.
    logging.basicConfig(
        level=os.environ.get("MEMSTEM_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    cfg = _load_config(_resolve_vault_path(vault))
    # ADR 0031: self-heal the cold-spawn key fallback before anything else —
    # the embedder key this process resolved from its env becomes the
    # secrets.yaml value every keyless spawn will fall back to.
    _sync_embedder_secret(cfg)
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    embedder = _maybe_embedder(cfg)

    openclaw_adapter, openclaw_paths = _build_openclaw_adapter(cfg)
    claude_adapter, claude_paths = _build_claude_adapter(cfg)
    codex_adapter = _build_codex_adapter(cfg)

    typer.echo(f"daemon: vault={cfg.vault_path}")
    if openclaw_adapter.workspaces:
        for ws in openclaw_adapter.workspaces:
            typer.echo(f"  openclaw workspace: {ws.path}  (tag={ws.tag})")
            if ws.layout.extra_files:
                typer.echo(f"    extras: {', '.join(ws.layout.extra_files)}")
    elif openclaw_paths:
        typer.echo(f"  openclaw legacy paths: {', '.join(str(p) for p in openclaw_paths)}")
    if openclaw_adapter.shared_files:
        typer.echo(
            f"  openclaw shared files: {', '.join(str(p) for p in openclaw_adapter.shared_files)}"
        )
    typer.echo(f"  claude-code roots: {', '.join(str(p) for p in claude_paths)}")
    if claude_adapter.extra_files:
        typer.echo(f"  claude-code extras: {', '.join(str(p) for p in claude_adapter.extra_files)}")
    if claude_adapter.skills_root is not None:
        typer.echo(f"  claude-code skills: {claude_adapter.skills_root}")
    codex_roots = [
        f"{label}={p}"
        for label, p in (
            ("sessions", codex_adapter.sessions_root),
            ("skills", codex_adapter.skills_root),
            ("memories", codex_adapter.memories_root),
        )
        if p is not None
    ]
    if codex_roots:
        typer.echo(f"  codex roots: {', '.join(codex_roots)}")
    if embedder is not None:
        typer.echo(
            f"  embedder: {cfg.embedding.provider} / {cfg.embedding.model} "
            f"({cfg.embedding.workers} worker(s), batch={cfg.embedding.batch_size})"
        )
    else:
        typer.echo("  embedder: (none — queue will fill but not drain)")

    if cfg.http.enabled:
        typer.echo(f"  http server: http://{cfg.http.host}:{cfg.http.port}")

    try:
        asyncio.run(
            _run_daemon(
                vault_obj=vault_obj,
                index=index,
                embedder=embedder,
                workers=cfg.embedding.workers,
                batch_size=cfg.embedding.batch_size,
                openclaw_adapter=openclaw_adapter,
                openclaw_paths=openclaw_paths,
                claude_adapter=claude_adapter,
                claude_paths=claude_paths,
                codex_adapter=codex_adapter,
                opencode_adapter=_build_opencode_adapter(cfg),
                handoff_adapter=_build_handoff_adapter(cfg),
                antigravity_adapter=_build_antigravity_adapter(cfg),
                embedding_signature=_embedding_signature(cfg),
                http_config=cfg.http,
                search_config=cfg.search,
                hygiene_config=cfg.hygiene,
                reconcile_interval_seconds=cfg.adapters.reconcile_interval_seconds,
                openclaw_scheduled_session_ttl_days=(
                    cfg.adapters.openclaw.scheduled_session_ttl_days
                ),
                updates_config=cfg.updates,
            )
        )
    except KeyboardInterrupt:
        typer.echo("daemon: stopped")
    finally:
        index.close()


@auth_app.command("set")
def auth_set(
    provider: Annotated[
        str,
        typer.Argument(help="Provider name: openai, gemini, voyage."),
    ],
    key: Annotated[
        str | None,
        typer.Argument(help="API key. Omit to read from stdin (or be prompted)."),
    ] = None,
) -> None:
    """Store an API key in ``~/.config/memstem/secrets.yaml`` (mode 0600).

    Used as a fallback when the corresponding env var (e.g. ``OPENAI_API_KEY``)
    is not set in the shell — so cron, PM2, and headless servers don't need
    their own export.
    """
    from memstem.auth import PROVIDERS, mask, set_secret

    provider_lc = provider.lower()
    if provider_lc not in PROVIDERS:
        typer.echo(
            f"unknown provider {provider!r}. Known: {', '.join(sorted(PROVIDERS))}",
            err=True,
        )
        raise typer.Exit(2)

    if key is None:
        if sys.stdin.isatty():
            key = typer.prompt("API key", hide_input=True)
        else:
            key = sys.stdin.read().strip()

    if not key or not key.strip():
        typer.echo("error: empty key", err=True)
        raise typer.Exit(2)

    set_secret(provider_lc, key)
    typer.echo(f"stored {provider_lc}: {mask(key)}")


@auth_app.command("show")
def auth_show(
    provider: Annotated[
        str | None,
        typer.Argument(help="Show one provider, or all known providers if omitted."),
    ] = None,
) -> None:
    """Show stored secrets (masked) and where they came from (env vs file)."""
    from memstem.auth import PROVIDERS, list_secrets, mask

    if provider:
        targets = [provider.lower()]
        if targets[0] not in PROVIDERS:
            typer.echo(
                f"unknown provider {provider!r}. Known: {', '.join(sorted(PROVIDERS))}",
                err=True,
            )
            raise typer.Exit(2)
    else:
        targets = sorted(PROVIDERS)

    file_secrets = list_secrets()
    found = False
    for p in targets:
        env_name = PROVIDERS[p]
        env_val = os.environ.get(env_name, "").strip()
        file_val = file_secrets.get(p, "")
        if env_val:
            typer.echo(f"{p}: {mask(env_val)}  (env: {env_name})")
            found = True
        elif file_val:
            typer.echo(f"{p}: {file_val}  (file)")
            found = True
        elif provider:
            typer.echo(f"{p}: not set", err=True)

    if not found and not provider:
        typer.echo(
            "no secrets stored. Try: memstem auth set <provider> <key>",
            err=True,
        )


@auth_app.command("remove")
def auth_remove(
    provider: Annotated[
        str,
        typer.Argument(help="Provider name to remove."),
    ],
) -> None:
    """Remove a stored secret from ``~/.config/memstem/secrets.yaml``."""
    from memstem.auth import PROVIDERS, remove_secret

    provider_lc = provider.lower()
    if provider_lc not in PROVIDERS:
        typer.echo(
            f"unknown provider {provider!r}. Known: {', '.join(sorted(PROVIDERS))}",
            err=True,
        )
        raise typer.Exit(2)

    if remove_secret(provider_lc):
        typer.echo(f"removed {provider_lc}")
    else:
        typer.echo(f"{provider_lc} was not stored", err=True)
        raise typer.Exit(1)


@hygiene_app.command("importance")
def hygiene_importance(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply/--dry-run",
            help=(
                "Apply the importance bumps. Default is --dry-run, which "
                "prints the proposed changes without mutating the vault "
                "or advancing the hygiene cursor."
            ),
        ),
    ] = False,
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
) -> None:
    """Bump importance on memories that recently appeared in retrievals.

    Reads the bounded ``query_log`` written by search/get and proposes
    conservative bumps weighted by rank, recency, and exposure kind.
    Defaults to ``--dry-run`` so the first run is always reviewable;
    pass ``--apply`` to persist.

    Skip rules: records whose ``valid_to`` is in the past or whose
    ``deprecated_by`` is set are not bumped. The cursor in
    ``hygiene_state`` advances only on apply, so re-running is
    idempotent.
    """
    from memstem.hygiene.importance import (
        apply_importance_updates,
        compute_importance_updates,
    )
    from memstem.hygiene.state import STAGE_IMPORTANCE

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    try:
        plan = compute_importance_updates(vault_obj, index)
        if not plan.updates:
            typer.echo("hygiene importance: no bumps proposed.")
            if apply:
                # Still advance the cursor so the next run starts from a
                # fresh window — otherwise empty sweeps re-scan stale
                # rows forever.
                with _stage_lock(index.db, STAGE_IMPORTANCE):
                    apply_importance_updates(vault_obj, index, plan)
            return
        mode = "applying" if apply else "dry-run"
        typer.echo(f"hygiene importance ({mode}): {len(plan.updates)} bump(s) proposed")
        for update in plan.updates:
            delta = update.proposed - update.current
            reasons = "; ".join(update.reasons) if update.reasons else "—"
            typer.echo(
                f"  {update.memory_id}  "
                f"{update.current:.3f} → {update.proposed:.3f}  (+{delta:.3f})  "
                f"[{reasons}]"
            )
        if apply:
            with _stage_lock(index.db, STAGE_IMPORTANCE):
                n = apply_importance_updates(vault_obj, index, plan)
            typer.echo(f"\nhygiene importance: applied {n} bump(s).")
        else:
            typer.echo("\nhygiene importance: dry-run; re-run with --apply to persist these bumps.")
    finally:
        index.close()


@hygiene_app.command("distill")
def hygiene_distill(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    min_cluster_size: Annotated[
        int,
        typer.Option(
            help=(
                "Minimum cluster size to qualify as a candidate. "
                "ADR 0008 Tier 2 sets this at 5 by default."
            ),
        ),
    ] = 5,
) -> None:
    """List distillation candidates: clusters of memories that could be summarized.

    First slice (ADR 0008 PR-D): purely a candidate report — walks
    the vault, groups memories by shared topic tags or by ``type=daily``
    + agent + ISO week, and prints any cluster of at least
    ``--min-cluster-size`` records. **Does not call any LLM**, **does
    not mutate the vault**, **does not create distillation records.**

    The LLM-driven distiller that consumes this report and writes
    actual ``type=distillation`` memories ships in a later PR behind
    an explicit config flag.

    Re-running is cheap: candidates whose every member is already
    linked from an existing distillation memory are filtered out.
    """
    from memstem.hygiene.distillation import find_distillation_candidates

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    candidates = find_distillation_candidates(
        vault_obj,
        min_cluster_size=min_cluster_size,
    )
    if not candidates:
        typer.echo(
            f"hygiene distill: no distillation candidates (min cluster size = {min_cluster_size})."
        )
        return
    typer.echo(
        f"hygiene distill: {len(candidates)} candidate(s) "
        f"(min cluster size = {min_cluster_size}):\n"
    )
    for candidate in candidates:
        typer.echo(
            f"  [{candidate.kind}] {candidate.cluster_id}  "
            f"({candidate.size} members) — {candidate.rationale}"
        )
        for title, path in zip(candidate.member_titles, candidate.member_paths, strict=True):
            typer.echo(f"    · {title}  ({path})")
        typer.echo("")


@hygiene_app.command("distill-sessions")
def hygiene_distill_sessions(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Persist distillations to the vault and index. Default is "
                "dry-run; the apply flag is required to actually write "
                "type=distillation records."
            ),
        ),
    ] = False,
    backfill: Annotated[
        bool,
        typer.Option(
            "--backfill",
            help=(
                "Disable the recency filter so every session in the vault "
                "is considered. Use this for the one-shot post-cutover "
                "pass; default mode only considers sessions updated in "
                "the last --recency-days days."
            ),
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Re-distill sessions that already have a linked "
                "distillation record. Used to refresh after improving "
                "the prompt template or switching summarizer model."
            ),
        ),
    ] = False,
    provider: Annotated[
        str,
        typer.Option(
            "--provider",
            help=(
                "Summarizer provider: 'noop' (default; reports candidates "
                "but writes nothing), 'openai', or 'ollama'. NoOp lets you "
                "preview the candidate set without paying any LLM cost."
            ),
        ),
    ] = "noop",
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help=(
                "Override the provider's default model. "
                "OpenAI default: gpt-5.4-mini. Ollama default: qwen2.5:7b."
            ),
        ),
    ] = None,
    min_turns: Annotated[
        int,
        typer.Option(help="Minimum turn count for a session to qualify."),
    ] = 10,
    min_words: Annotated[
        int,
        typer.Option(help="Minimum body word count for a session to qualify."),
    ] = 100,
    recency_days: Annotated[
        int,
        typer.Option(
            help=("Recency window in days (default 30). Ignored when --backfill is set."),
        ),
    ] = 30,
    refresh_stale: Annotated[
        bool,
        typer.Option(
            "--refresh-stale/--no-refresh-stale",
            help=(
                "Re-distill sessions whose transcript has outgrown their "
                "existing summary by --min-new-words words or "
                "--min-new-turns turns (ADR 0037). Default on; "
                "--no-refresh-stale restores the old existence-only skip."
            ),
        ),
    ] = True,
    min_new_words: Annotated[
        int,
        typer.Option(
            help=(
                "Staleness gate: minimum words the transcript must have "
                "gained since its summary was written to qualify for a "
                "refresh (default 500)."
            ),
        ),
    ] = 500,
    min_new_turns: Annotated[
        int,
        typer.Option(
            help=(
                "Staleness gate: minimum turns the transcript must have "
                "gained since its summary was written to qualify for a "
                "refresh (default 10). Either gate qualifies."
            ),
        ),
    ] = 10,
    max_input_chars: Annotated[
        int | None,
        typer.Option(
            help=(
                "Cap on transcript chars fed to the summarizer (ADR 0038). "
                "Default: the vault's hygiene.summarizer_max_input_chars "
                "(32000 unless raised). Raise only when the summarizer "
                "route reaches a large-context model."
            ),
        ),
    ] = None,
) -> None:
    """Generate type=distillation records for meaningful sessions (ADR 0020).

    Walks every session in the vault, filters by the meaningfulness
    threshold (turn count + word count) and skips sessions that already
    have a *current* linked distillation (a session whose transcript has
    outgrown its summary is re-distilled — ADR 0037, see
    --refresh-stale), then calls the configured summarizer to
    produce a 1-paragraph rollup with structured Key entities /
    Deliverables / Decisions / Status sections.

    Default mode is dry-run + NoOp provider — the safest preview.
    The first real run is typically:

    \b
        memstem hygiene distill-sessions --backfill --provider openai --apply

    after running ``memstem auth set openai <key>`` to store the API
    key. NoOp + ``--apply`` is a no-op (every candidate is skipped
    because the summarizer returns empty).
    """
    from memstem.core.summarizer import (
        DEFAULT_OLLAMA_MODEL,
        DEFAULT_OPENAI_MODEL,
        NoOpSummarizer,
        OllamaSummarizer,
        OpenAISummarizer,
        Summarizer,
    )
    from memstem.hygiene.session_distill import (
        apply_distillations,
        compute_distillation_plan,
        format_plan_summary,
        format_proposals,
    )
    from memstem.hygiene.state import STAGE_DISTILL_SESSIONS

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    effective_max_input = (
        max_input_chars if max_input_chars is not None else cfg.hygiene.summarizer_max_input_chars
    )

    summarizer: Summarizer
    provider_lc = provider.lower()
    if provider_lc == "noop":
        summarizer = NoOpSummarizer()
    elif provider_lc == "openai":
        summarizer = OpenAISummarizer(model=model or DEFAULT_OPENAI_MODEL)
    elif provider_lc == "ollama":
        summarizer = OllamaSummarizer(model=model or DEFAULT_OLLAMA_MODEL)
    else:
        typer.echo(
            f"unknown provider {provider!r}. Known: noop, openai, ollama",
            err=True,
        )
        index.close()
        raise typer.Exit(2)

    typer.echo(
        f"hygiene distill-sessions ({'apply' if apply else 'dry-run'}, "
        f"provider={summarizer.name}, "
        f"backfill={'yes' if backfill else 'no'}, "
        f"force={'yes' if force else 'no'}):"
    )
    try:
        plan = compute_distillation_plan(
            vault_obj,
            summarizer,
            db=index.db,
            min_turns=min_turns,
            min_words=min_words,
            recency_days=None if backfill else recency_days,
            force=force,
            refresh_stale=refresh_stale,
            min_new_words=min_new_words,
            min_new_turns=min_new_turns,
            max_input_chars=effective_max_input,
        )
        typer.echo("")
        typer.echo(format_plan_summary(plan))
        if plan.proposals:
            typer.echo("")
            for line in format_proposals(plan):
                typer.echo(line)
        if not plan.proposals:
            typer.echo("\n(no eligible sessions; re-run with --backfill or relax thresholds)")
            return
        if apply:
            with _stage_lock(index.db, STAGE_DISTILL_SESSIONS):
                # track_failures is daemon-only: a manual CLI run shouldn't
                # accrue retry state (the operator is here on purpose and can
                # re-run / --force).
                result = apply_distillations(
                    vault_obj,
                    index,
                    plan,
                    track_failures=False,
                    max_input_chars=effective_max_input,
                )
            typer.echo(
                f"\napplied: {result.written} distillation(s) written, "
                f"{result.skipped_no_summary} skipped (empty summary), "
                f"{len(result.apply_errors)} error(s)"
            )
            for err in result.apply_errors:
                typer.echo(f"  ERROR: {err}", err=True)
        else:
            typer.echo("\n(dry-run; re-run with --apply to persist these distillations)")
    finally:
        index.close()


@hygiene_app.command("project-records")
def hygiene_project_records(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Persist project records to the vault and index. Default "
                "is dry-run; the apply flag is required to actually write "
                "type=project records."
            ),
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Re-summarize project records that already exist, bypassing "
                "the input check and the summarizer cache, "
                "including those flagged manual:true. Without --force, "
                "manual records have only their links and updated "
                "timestamp refreshed."
            ),
        ),
    ] = False,
    provider: Annotated[
        str,
        typer.Option(
            "--provider",
            help=(
                "Summarizer provider: 'noop' (default; reports candidates "
                "but writes nothing), 'openai', or 'ollama'. NoOp lets you "
                "preview the candidate set without paying any LLM cost."
            ),
        ),
    ] = "noop",
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help=(
                "Override the provider's default model. "
                "OpenAI default: gpt-5.4-mini. Ollama default: qwen2.5:7b."
            ),
        ),
    ] = None,
    min_sessions: Annotated[
        int,
        typer.Option(help="Minimum sessions per project tag to qualify."),
    ] = 2,
) -> None:
    """Generate type=project records for Claude Code project tags (ADR 0021).

    Walks every session in the vault, groups by Claude Code project
    tag (the encoded directory under ``~/.claude/projects/``), and for
    each tag with at least ``--min-sessions`` sessions runs the
    configured summarizer to produce a single project rollup at
    ``vault/memories/projects/<slug>.md``.

    Body source preference: linked session distillations first, raw
    session bodies second. For best results, run
    ``memstem hygiene distill-sessions --backfill --provider <X>
    --apply`` before this command so the project writer sees clean
    inputs.

    Default mode is dry-run + NoOp provider — the safest preview.
    The first real run is typically:

    \b
        memstem hygiene project-records --provider openai --apply

    Records flagged ``manual: true`` in their frontmatter have only
    their ``links`` and ``updated`` fields refreshed, preserving the
    hand-edited body. Pass ``--force`` to override that protection.
    """
    from memstem.core.summarizer import (
        DEFAULT_OLLAMA_MODEL,
        DEFAULT_OPENAI_MODEL,
        NoOpSummarizer,
        OllamaSummarizer,
        OpenAISummarizer,
        Summarizer,
    )
    from memstem.hygiene.project_records import (
        apply_project_records,
        compute_project_record_plan,
        format_plan_summary,
        format_proposals,
    )
    from memstem.hygiene.state import STAGE_PROJECT_RECORDS

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)

    summarizer: Summarizer
    provider_lc = provider.lower()
    if provider_lc == "noop":
        summarizer = NoOpSummarizer()
    elif provider_lc == "openai":
        summarizer = OpenAISummarizer(model=model or DEFAULT_OPENAI_MODEL)
    elif provider_lc == "ollama":
        summarizer = OllamaSummarizer(model=model or DEFAULT_OLLAMA_MODEL)
    else:
        typer.echo(
            f"unknown provider {provider!r}. Known: noop, openai, ollama",
            err=True,
        )
        index.close()
        raise typer.Exit(2)

    typer.echo(
        f"hygiene project-records ({'apply' if apply else 'dry-run'}, "
        f"provider={summarizer.name}, "
        f"force={'yes' if force else 'no'}):"
    )
    try:
        plan = compute_project_record_plan(
            vault_obj,
            summarizer,
            db=index.db,
            min_sessions=min_sessions,
            force=force,
        )
        typer.echo("")
        typer.echo(format_plan_summary(plan))
        if plan.proposals:
            typer.echo("")
            for line in format_proposals(plan):
                typer.echo(line)
        if not plan.proposals:
            typer.echo("\n(no qualifying project tags; relax --min-sessions or check your vault)")
            return
        if apply:
            with _stage_lock(index.db, STAGE_PROJECT_RECORDS):
                result = apply_project_records(vault_obj, index, plan)
            typer.echo(
                f"\napplied: {result.written} new, "
                f"{result.updated} updated, "
                f"{result.unchanged} unchanged, "
                f"{result.links_only_updates} links-only refresh, "
                f"{result.skipped_no_summary} skipped (empty), "
                f"{len(result.apply_errors)} error(s)"
            )
            for err in result.apply_errors:
                typer.echo(f"  ERROR: {err}", err=True)
        else:
            typer.echo("\n(dry-run; re-run with --apply to persist these records)")
    finally:
        index.close()


@hygiene_app.command("cleanup-retro")
def hygiene_cleanup_retro(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Persist mutations to the vault. Default is dry-run; the "
                "apply flag is required to actually write deprecated_by / "
                "valid_to fields and skill review tickets."
            ),
        ),
    ] = False,
    dedup: Annotated[
        bool,
        typer.Option("--dedup/--no-dedup", help="Run the body-hash dedup retro pass."),
    ] = True,
    noise: Annotated[
        bool,
        typer.Option("--noise/--no-noise", help="Run the noise-rule retro replay."),
    ] = True,
    json_out: Annotated[
        Path | None,
        typer.Option("--json-out", help="Write the full plan + apply result as JSON."),
    ] = None,
    noise_kind: Annotated[
        list[str] | None,
        typer.Option(
            "--noise-kind",
            help=(
                "Restrict the noise replay to these rule kinds (repeatable), e.g. "
                "--noise-kind openclaw_scheduled_session. Default: every kind."
            ),
        ),
    ] = None,
) -> None:
    """Retroactively apply Layer-1 dedup + noise rules to the existing vault.

    The pipeline catches new duplicates and new noise at ingest. This
    command applies the same logic to records already in the vault —
    typically ~20% of a long-lived vault is byte-hash duplicate damage
    from re-ingestion before Layer 1 dedup landed.

    By default both passes run; use ``--no-dedup`` or ``--no-noise``
    to scope. Default is dry-run; ``--apply`` writes the changes.

    Skill collisions never auto-merge — they route to
    ``vault/skills/_review/`` for operator review per ADR 0012.
    """
    import json

    from memstem.hygiene.cleanup_retro import (
        apply_dedup_collisions,
        apply_noise_expiry,
        find_dedup_collisions,
        find_noise_hits,
        format_dedup_report,
        format_noise_report,
    )

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    payload: dict[str, Any] = {
        "vault": str(cfg.vault_path),
        "applied": apply,
    }
    try:
        if dedup:
            plan = find_dedup_collisions(vault_obj, index)
            typer.echo(format_dedup_report(plan))
            payload["dedup"] = {
                "groups": len(plan.groups),
                "deprecate_count": plan.deprecate_count,
                "skill_groups": len(plan.skill_groups),
                "coin_flip_groups": sum(1 for w in plan.winners if w.coin_flip),
            }
            if apply:
                result = apply_dedup_collisions(vault_obj, index, plan)
                typer.echo(
                    f"\ndedup applied: {result.deprecated} deprecated, "
                    f"{result.skill_review_tickets} skill ticket(s), "
                    f"{result.audit_rows} audit row(s), "
                    f"{len(result.apply_errors)} error(s)"
                )
                payload["dedup"].update(
                    deprecated=result.deprecated,
                    skill_review_tickets=result.skill_review_tickets,
                    audit_rows=result.audit_rows,
                    apply_errors=result.apply_errors,
                )
                for err in result.apply_errors:
                    typer.echo(f"  ERROR: {err}", err=True)

        if noise:
            noise_plan = find_noise_hits(
                vault_obj,
                index,
                openclaw_scheduled_session_ttl_days=cfg.adapters.openclaw.scheduled_session_ttl_days,
                kinds=frozenset(noise_kind) if noise_kind else None,
            )
            typer.echo("")
            typer.echo(format_noise_report(noise_plan))
            payload["noise"] = {
                "drops": len(noise_plan.drops),
                "transients": len(noise_plan.transients),
            }
            if apply:
                noise_result = apply_noise_expiry(vault_obj, index, noise_plan)
                typer.echo(
                    f"\nnoise applied: {noise_result.expired} record(s) expired, "
                    f"{len(noise_result.apply_errors)} error(s)"
                )
                payload["noise"].update(
                    expired=noise_result.expired,
                    apply_errors=noise_result.apply_errors,
                )
                for err in noise_result.apply_errors:
                    typer.echo(f"  ERROR: {err}", err=True)

        if not apply:
            typer.echo("\n(dry-run; re-run with --apply to persist these changes)")

        if json_out is not None:
            json_out.write_text(json.dumps(payload, indent=2, default=str))
            typer.echo(f"\nJSON report written to {json_out}")
    finally:
        index.close()


@hygiene_app.command("strip-expired-vectors")
def hygiene_strip_expired_vectors(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Delete the vector chunks. Default is dry-run."),
    ] = False,
    type_: Annotated[
        list[str] | None,
        typer.Option(
            "--type",
            help="Only records of these types (repeatable), e.g. --type session. Default: all.",
        ),
    ] = None,
    json_out: Annotated[
        Path | None,
        typer.Option("--json-out", help="Write the plan (ids, types, chunk counts) as JSON."),
    ] = None,
) -> None:
    """Drop vector chunks of records already hidden by an elapsed ``valid_to``.

    Expired records are filtered out of search, but only after the vector
    scan, so their chunks still cost every query. This removes those chunks
    and keeps the markdown, the index row, FTS and ``embed_state`` (nothing
    re-embeds them). The freed vec0 slots are reclaimed by the daily
    ``vec_compact`` stage or ``memstem vec-compact``.
    """
    import json

    from memstem.hygiene.expired_vectors import apply_strip, find_expired_with_vectors

    cfg = _load_config(_resolve_vault_path(vault))
    index = _open_index(cfg)
    try:
        plan = find_expired_with_vectors(index, types=frozenset(type_) if type_ else None)
        by_type: dict[str, list[int]] = {}
        for h in plan.hits:
            agg = by_type.setdefault(h.type, [0, 0])
            agg[0] += 1
            agg[1] += h.chunks
        typer.echo(
            f"expired records holding vectors: {len(plan.hits)} ({plan.chunks} chunks)"
            + "".join(f"\n  {t}: {n} records, {c} chunks" for t, (n, c) in sorted(by_type.items()))
        )
        removed = 0
        if apply:
            removed = apply_strip(index, plan)
            typer.echo(f"stripped {removed} chunks from {len(plan.hits)} records")
        else:
            typer.echo("dry-run: re-run with --apply to delete these chunks")
        if json_out is not None:
            json_out.write_text(
                json.dumps(
                    {
                        "applied": apply,
                        "chunks_removed": removed,
                        "hits": [
                            {"id": h.id, "type": h.type, "title": h.title, "chunks": h.chunks}
                            for h in plan.hits
                        ],
                    },
                    indent=2,
                )
            )
    finally:
        index.close()


@hygiene_app.command("lift-noise-expiry")
def hygiene_lift_noise_expiry(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Clear the expiries and re-queue embeds. Default: dry-run."),
    ] = False,
) -> None:
    """Lift expiries that retired noise-filter rules set (ADR 0058).

    Before ADR 0058 the filter expired any record saying e.g. "deploy by
    Friday" 28 days after its last save, and cleanup-retro could expire
    records the heartbeat / cron / tool-dump rules no longer drop. Lists
    (or, with --apply, un-expires and re-embeds) unstamped expiries whose body
    matches one of those rules and which the current filter keeps. Expiries on
    records matching none of the rules are never touched.
    """
    from memstem.hygiene.noise_expiry import apply_lift, find_liftable

    cfg = _load_config(_resolve_vault_path(vault))
    index = _open_index(cfg)
    try:
        vault_obj = Vault(cfg.vault_path)
        plan = find_liftable(
            vault_obj,
            index,
            openclaw_scheduled_session_ttl_days=cfg.adapters.openclaw.scheduled_session_ttl_days,
        )
        typer.echo(f"records with an expiry: {plan.examined}; liftable: {len(plan.hits)}")
        for h in plan.hits:
            typer.echo(f"  {h.id}  {h.type:<8} {h.old_rule:<14} {h.valid_to[:10]}  {h.title or ''}")
        if apply:
            n = apply_lift(vault_obj, index, plan)
            typer.echo(f"lifted {n} expiries; their embeds are queued")
        else:
            typer.echo("dry-run: re-run with --apply to lift these expiries")
    finally:
        index.close()


@hygiene_app.command("verify")
def hygiene_verify(
    vault: Annotated[str | None, typer.Option(help="Vault path override")] = None,
    json_out: Annotated[
        Path | None,
        typer.Option(
            "--json-out",
            help="Write the full report as JSON (suitable for CI / monitoring scrapers).",
        ),
    ] = None,
    min_turns: Annotated[
        int,
        typer.Option(help="Minimum turn count for the undistilled-eligible scan."),
    ] = 10,
    min_words: Annotated[
        int,
        typer.Option(help="Minimum word count for the undistilled-eligible scan."),
    ] = 100,
) -> None:
    """Verify post-cleanup, post-backfill state of a vault.

    Reports the counts an operator needs after running
    ``hygiene cleanup-retro`` and ``hygiene distill-sessions
    --backfill``: total memories, type breakdown, deprecated /
    valid_to counts, sessions covered by distillation, undistilled
    eligible sessions still remaining, active duplicate / noise
    findings cleanup-retro would still flag, open skill review
    tickets, and any parser/validation skips encountered while
    walking the vault.

    Read-only. Safe to run on a production vault.

    Example:

    \b
        memstem hygiene verify --json-out /tmp/memstem-state.json
    """
    import json

    from memstem.hygiene.verify import format_report, verify_vault

    cfg = _load_config(_resolve_vault_path(vault))
    vault_obj = Vault(cfg.vault_path)
    index = _open_index(cfg)
    try:
        report = verify_vault(
            vault_obj,
            index,
            min_turns=min_turns,
            min_words=min_words,
        )
        typer.echo(format_report(report))
        if json_out is not None:
            json_out.write_text(json.dumps(report.as_json(), indent=2, default=str))
            typer.echo(f"\nJSON report written to {json_out}")
    finally:
        index.close()


if __name__ == "__main__":
    app()
