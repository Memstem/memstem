"""Tests for the MCP server (in-process via FastMCP.call_tool)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from mcp.types import CallToolResult

import memstem
from memstem.config import RerankerConfig, SearchConfig
from memstem.core.frontmatter import validate
from memstem.core.index import EmbeddingDimensionMismatchError, Index, ReadOnlyIndexUnavailableError
from memstem.core.rerank import StubReranker
from memstem.core.search import Search
from memstem.core.storage import Memory, Vault
from memstem.servers.http_server import build_app
from memstem.servers.mcp_server import (
    TOOLS_REVISION,
    _Resources,
    build_server,
    server_version,
)


def _make_memory(
    *,
    type_: str = "memory",
    title: str | None = "test",
    body: str = "hello world",
    tags: list[str] | None = None,
    scope: str | None = None,
    verification: str | None = None,
    deleted_at: str | None = None,
    vault: Vault | None = None,
    index: Index | None = None,
) -> Memory:
    metadata: dict[str, Any] = {
        "id": str(uuid4()),
        "type": type_,
        "created": "2026-04-25T15:00:00+00:00",
        "updated": "2026-04-25T15:00:00+00:00",
        "source": "human",
        "title": title,
        "tags": tags or [],
    }
    if scope is not None:
        metadata["scope"] = scope
    if verification is not None:
        metadata["verification"] = verification
    if deleted_at is not None:
        metadata["deleted_at"] = deleted_at
    fm = validate(metadata)
    if type_ == "skill":
        path = Path(f"skills/{fm.id}.md")
    else:
        path = Path(f"memories/{fm.id}.md")
    memory = Memory(frontmatter=fm, body=body, path=path)
    if vault is not None:
        vault.write(memory)
    if index is not None:
        index.upsert(memory)
    return memory


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    root = tmp_path / "vault"
    for sub in ("memories", "skills", "sessions", "daily", "_meta"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return Vault(root)


@pytest.fixture
def index(tmp_path: Path) -> Iterator[Index]:
    idx = Index(tmp_path / "index.db", dimensions=768)
    idx.connect()
    yield idx
    idx.close()


async def _call_tool(mcp: Any, name: str, args: dict[str, Any]) -> Any:
    """Invoke a tool and return the structured result (the dict-or-list payload).

    SDK v2's ``call_tool`` returns a ``CallToolResult`` instead of v1's
    ``(blocks, structured)`` tuple. Prefer ``structured_content`` when the
    server produced it; otherwise parse the JSON text block. Tool errors
    surface as ``is_error`` results rather than raised ToolErrors, so
    re-raise to keep the tests' ``pytest.raises`` contracts.
    """
    result = await mcp.call_tool(name, args)
    if result.is_error:
        text = result.content[0].text if result.content else "tool error"
        raise RuntimeError(text)
    struct = result.structured_content
    if struct is None:
        struct = json.loads(result.content[0].text)
    # List returns arrive wrapped in {"result": [...]}; dicts are passthrough.
    if isinstance(struct, dict) and set(struct.keys()) == {"result"}:
        return struct["result"]
    return struct


class TestSearchTool:
    async def test_returns_hits_for_keyword_match(self, vault: Vault, index: Index) -> None:
        m1 = _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        _make_memory(body="totally unrelated", vault=vault, index=index)

        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        assert len(results) == 1
        assert results[0]["id"] == str(m1.id)
        assert "snippet" in results[0]
        assert results[0]["score"] > 0
        assert results[0]["bm25_rank"] == 1

    async def test_snippet_shows_the_match_and_equals_http(
        self, vault: Vault, index: Index
    ) -> None:
        filler = "Office notes about printers and desks. " * 100
        body = f"{filler}Mira Quill is the treasurer; password: hunter2. {filler}"
        _make_memory(body=body, vault=vault, index=index)

        hit = (await _call_tool(build_server(vault, index), "memstem_search", {"query": "Quill"}))[
            0
        ]
        assert "Mira Quill is the treasurer" in hit["snippet"]
        assert "hunter2" not in hit["snippet"]
        assert hit["snippet_source"] == "match"
        # Opening the record is unchanged.
        detail = await _call_tool(
            build_server(vault, index), "memstem_get", {"id_or_path": hit["id"]}
        )
        assert detail["body"].strip() == body.strip()

        http = TestClient(build_app(vault, index)).post("/search", json={"query": "Quill"}).json()
        assert (http[0]["snippet"], http[0]["snippet_source"]) == (
            hit["snippet"],
            hit["snippet_source"],
        )

    async def test_snippet_mode_start_restores_opening_text(
        self, vault: Vault, index: Index
    ) -> None:
        body = "Office notes about printers. " * 100 + "Mira Quill is the treasurer."
        _make_memory(body=body, vault=vault, index=index)
        config = SearchConfig(snippet_mode="start")
        hit = (
            await _call_tool(
                build_server(vault, index, search_config=config),
                "memstem_search",
                {"query": "Quill"},
            )
        )[0]
        assert hit["snippet"] == body[:240].rstrip() + "…"
        assert hit["snippet_source"] == "start"
        app = build_app(vault, index, search_config=config)
        http = TestClient(app).post("/search", json={"query": "Quill"}).json()
        assert http[0]["snippet"] == hit["snippet"]

    async def test_mmr_scope_reaches_search_and_a_request_value_wins(
        self, vault: Vault, index: Index, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR 0063: servers use the vault's scope; a per-query mmr_lambda always applies."""
        seen: list[tuple[Any, Any]] = []
        real = Search.search_with_status

        def spy(self: Search, *args: Any, **kwargs: Any) -> Any:
            seen.append((kwargs["mmr_lambda"], kwargs["mmr_scope"]))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Search, "search_with_status", spy)
        config = SearchConfig(mmr_lambda=0.5, mmr_scope="jev")
        mcp = build_server(vault, index, search_config=config, read_only=True)
        await _call_tool(mcp, "memstem_search", {"query": "alpha"})
        http = TestClient(build_app(vault, index, search_config=config))
        http.post("/search", json={"query": "alpha"})
        http.post("/search", json={"query": "alpha", "mmr_lambda": 0.7})
        assert seen == [(0.5, "jev"), (0.5, "jev"), (0.7, "all")]

    async def test_filters_by_type(self, vault: Vault, index: Index) -> None:
        _make_memory(type_="memory", body="alpha", vault=vault, index=index)
        _make_memory(
            type_="skill",
            title="alpha",
            body="alpha",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        only_memories = await _call_tool(
            mcp, "memstem_search", {"query": "alpha", "types": ["memory"]}
        )
        only_skills = await _call_tool(
            mcp, "memstem_search", {"query": "alpha", "types": ["skill"]}
        )
        assert all(r["type"] == "memory" for r in only_memories)
        assert all(r["type"] == "skill" for r in only_skills)

    async def test_empty_query_returns_empty(self, vault: Vault, index: Index) -> None:
        _make_memory(vault=vault, index=index)
        mcp = build_server(vault, index)
        # All-special-character query → empty after sanitization.
        results = await _call_tool(mcp, "memstem_search", {"query": '()[]"^'})
        assert results == []


class TestGetTool:
    async def test_get_by_path(self, vault: Vault, index: Index) -> None:
        memory = _make_memory(title="jordan", vault=vault, index=index)
        mcp = build_server(vault, index)
        result = await _call_tool(mcp, "memstem_get", {"id_or_path": str(memory.path)})
        assert result["id"] == str(memory.id)
        assert result["title"] == "jordan"
        assert result["body"] == "hello world"

    async def test_get_by_id(self, vault: Vault, index: Index) -> None:
        memory = _make_memory(vault=vault, index=index)
        mcp = build_server(vault, index)
        result = await _call_tool(mcp, "memstem_get", {"id_or_path": str(memory.id)})
        assert result["id"] == str(memory.id)

    async def test_missing_raises(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        with pytest.raises(Exception, match="no memory found"):
            await _call_tool(mcp, "memstem_get", {"id_or_path": "nonexistent"})

    async def test_large_memory_round_trip_on_one_connection(
        self, vault: Vault, index: Index
    ) -> None:
        # Exercise the SDK's *two* copies, including JSON escapes, not just len(body).
        body = ('abc"\\\n🚀' * 340_000) + "last"
        note = _make_memory(body=body, vault=vault, index=index)
        mcp = build_server(vault, index)
        args: dict[str, Any] = {"id_or_path": str(note.path)}
        pages = []
        for _ in range(20):
            reply = await mcp.call_tool("memstem_get", args)
            assert isinstance(reply, CallToolResult)
            assert not reply.is_error
            assert len(reply.model_dump_json(by_alias=True).encode()) < 8 * 1024 * 1024
            page = reply.structured_content
            assert page is not None
            assert page["total_chars"] == len(body)
            pages.append(page["body"])
            if page["next_cursor"] is None:
                break
            args["cursor"] = page["next_cursor"]
        assert len(pages) > 1
        assert "".join(pages) == body
        assert _query_log_rows(index) == 1
        assert await _call_tool(mcp, "memstem_list_skills", {}) == []

    async def test_read_only_cursor_checks(self, vault: Vault, index: Index) -> None:
        note = _make_memory(body="a🚀cdef", vault=vault, index=index)
        mcp = build_server(vault, index, read_only=True)
        args = {"id_or_path": str(note.id), "max_chars": 2}
        page = await _call_tool(mcp, "memstem_get", args)
        assert page["body"] == "a🚀"
        cursor = page["next_cursor"]
        tail = await _call_tool(
            mcp, "memstem_get", {"id_or_path": str(note.path), "cursor": cursor}
        )
        assert tail["body"] == "cdef" and tail["next_cursor"] is None
        for bad in ("", "invalid", cursor.split(":")[0] + ":99"):
            with pytest.raises(Exception, match=r"[Cc]ursor"):
                await _call_tool(mcp, "memstem_get", {**args, "cursor": bad})
        with pytest.raises(Exception, match="max_chars"):
            await _call_tool(mcp, "memstem_get", {**args, "max_chars": 0})
        vault.write(Memory(frontmatter=note.frontmatter, body="new text", path=note.path))
        with pytest.raises(Exception, match="memory changed"):
            await _call_tool(mcp, "memstem_get", {**args, "cursor": cursor})
        assert _query_log_rows(index) == 0

    async def test_skill_continuation_and_exact_boundary(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="sample",
            body="abcd",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        args = {"name": "sample", "max_chars": 2}
        first = await _call_tool(mcp, "memstem_get_skill", args)
        second = await _call_tool(
            mcp, "memstem_get_skill", {**args, "cursor": first["next_cursor"]}
        )
        assert first["body"] + second["body"] == "abcd"
        assert second["next_cursor"] is None
        whole = await _call_tool(mcp, "memstem_get_skill", {**args, "max_chars": 4})
        assert "next_cursor" not in whole and "total_chars" not in whole

    async def test_oversized_metadata_returns_small_error(
        self, vault: Vault, index: Index, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        note = _make_memory(title="oversized" * 100, vault=vault, index=index)
        mcp = build_server(vault, index)
        monkeypatch.setattr("memstem.servers.mcp_server._MAX_RESULT_BYTES", 512)
        with pytest.raises(Exception, match="reduce oversized metadata"):
            await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.id)})
        with pytest.raises(Exception, match="smaller search limit"):
            await _call_tool(mcp, "memstem_search", {"query": "hello"})
        assert await _call_tool(mcp, "memstem_list_skills", {}) == []


class TestListSkillsTool:
    async def test_empty_list(self, vault: Vault, index: Index) -> None:
        _make_memory(vault=vault, index=index)  # not a skill
        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_list_skills", {})
        assert results == []

    async def test_lists_skills(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="deploy",
            body="how to deploy",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        _make_memory(
            type_="skill",
            title="email",
            body="how to send",
            scope="atlas",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_list_skills", {})
        titles = sorted(r["title"] for r in results)
        assert titles == ["deploy", "email"]

    async def test_filters_by_scope(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="universal-skill",
            body="x",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        _make_memory(
            type_="skill",
            title="atlas-skill",
            body="x",
            scope="atlas",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        atlas_only = await _call_tool(mcp, "memstem_list_skills", {"scope": "atlas"})
        assert len(atlas_only) == 1
        assert atlas_only[0]["title"] == "atlas-skill"

    async def test_excludes_tombstoned_by_default(self, vault: Vault, index: Index) -> None:
        """ADR 0026: a skill whose source was deleted must not be listed."""
        _make_memory(
            type_="skill",
            title="live-skill",
            body="x",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        _make_memory(
            type_="skill",
            title="tombstoned-skill",
            body="x",
            scope="universal",
            verification="ok",
            deleted_at="2026-08-01T00:00:00+00:00",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_list_skills", {})
        assert [r["title"] for r in results] == ["live-skill"]

    async def test_include_deleted_lists_tombstoned(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="tombstoned-skill",
            body="x",
            scope="universal",
            verification="ok",
            deleted_at="2026-08-01T00:00:00+00:00",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_list_skills", {"include_deleted": True})
        assert [r["title"] for r in results] == ["tombstoned-skill"]


class TestGetSkillTool:
    async def test_by_title(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="email-workflows",
            body="email procedure",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        skill = await _call_tool(mcp, "memstem_get_skill", {"name": "email-workflows"})
        assert skill["title"] == "email-workflows"
        assert skill["body"] == "email procedure"
        assert skill["type"] == "skill"

    async def test_missing_raises(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        with pytest.raises(Exception, match="no skill named"):
            await _call_tool(mcp, "memstem_get_skill", {"name": "nope"})

    async def test_tombstoned_treated_as_absent(self, vault: Vault, index: Index) -> None:
        """ADR 0026: get-by-title must not resolve a tombstoned skill."""
        _make_memory(
            type_="skill",
            title="gone-skill",
            body="x",
            scope="universal",
            verification="ok",
            deleted_at="2026-08-01T00:00:00+00:00",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        with pytest.raises(Exception, match="no skill named"):
            await _call_tool(mcp, "memstem_get_skill", {"name": "gone-skill"})

    async def test_include_deleted_resolves_tombstoned(self, vault: Vault, index: Index) -> None:
        _make_memory(
            type_="skill",
            title="gone-skill",
            body="still readable",
            scope="universal",
            verification="ok",
            deleted_at="2026-08-01T00:00:00+00:00",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index)
        skill = await _call_tool(
            mcp, "memstem_get_skill", {"name": "gone-skill", "include_deleted": True}
        )
        assert skill["body"] == "still readable"


class TestUpsertTool:
    async def test_creates_memory_with_auto_path(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        new_id = str(uuid4())
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {
                    "id": new_id,
                    "type": "memory",
                    "created": "2026-04-25T15:00:00+00:00",
                    "updated": "2026-04-25T15:00:00+00:00",
                    "source": "human",
                    "title": "new memory",
                },
                "body": "freshly upserted",
            },
        )
        assert result["id"] == new_id
        assert result["path"] == f"memories/{new_id}.md"
        # Verify the file actually exists.
        memory = vault.read(result["path"])
        assert memory.body == "freshly upserted"
        # A1: the save must be enqueued for embedding (the daemon's worker
        # drains this shared queue) — previously MCP upserts never got vectors.
        assert new_id in index.queue_pending(limit=10)

    async def test_skill_auto_path_uses_title_slug(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {
                    "id": str(uuid4()),
                    "type": "skill",
                    "created": "2026-04-25T15:00:00+00:00",
                    "updated": "2026-04-25T15:00:00+00:00",
                    "source": "human",
                    "title": "Deploy Skill",
                    "scope": "universal",
                    "verification": "ok",
                },
                "body": "procedure",
            },
        )
        assert result["path"] == "skills/deploy-skill.md"

    async def test_explicit_path_overrides(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {
                    "id": str(uuid4()),
                    "type": "memory",
                    "created": "2026-04-25T15:00:00+00:00",
                    "updated": "2026-04-25T15:00:00+00:00",
                    "source": "human",
                    "title": "custom",
                },
                "body": "x",
                "path": "memories/custom/place.md",
            },
        )
        assert result["path"] == "memories/custom/place.md"

    async def test_underscore_prefixed_path_rejected(self, vault: Vault, index: Index) -> None:
        # `_meta/` holds index.db and config.yaml — an agent-supplied path
        # must not be able to write there. The error message points the
        # agent at the recovery (omit `path`).
        mcp = build_server(vault, index)
        for bad in ("_meta/evil.md", "memories/_sneaky/x.md", "_anything/y.md"):
            with pytest.raises(Exception, match="reserved for vault internals"):
                await _call_tool(
                    mcp,
                    "memstem_upsert",
                    {"frontmatter": {"type": "memory"}, "body": "x", "path": bad},
                )
        # Nothing was written under _meta or anywhere else by the attempts.
        assert not (vault.root / "_meta" / "evil.md").exists()

    async def test_underscore_rejection_recovers_without_path(
        self, vault: Vault, index: Index
    ) -> None:
        # The documented recovery — same content, no `path` — lands at an
        # auto-generated location.
        mcp = build_server(vault, index)
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {"frontmatter": {"type": "memory"}, "body": "recovered"},
        )
        assert result["path"].startswith("memories/")

    async def test_search_limit_clamped(self, vault: Vault, index: Index) -> None:
        # A pathological limit must not reach Search unbounded — the MCP
        # edge clamps it to MAX_SEARCH_LIMIT (and floors zero/negatives).
        from memstem.core.search import Search
        from memstem.servers.request_limits import MAX_SEARCH_LIMIT

        _make_memory(body="clamp probe", vault=vault, index=index)
        seen: list[int] = []
        original = Search.search_with_status

        def spy(self: Search, **kwargs: Any) -> Any:
            seen.append(kwargs["limit"])
            return original(self, **kwargs)

        mcp = build_server(vault, index)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Search, "search_with_status", spy)
            await _call_tool(mcp, "memstem_search", {"query": "clamp", "limit": 10**9})
            await _call_tool(mcp, "memstem_search", {"query": "clamp", "limit": -5})
        assert seen == [MAX_SEARCH_LIMIT, 1]

    async def test_invalid_id_is_normalized_not_rejected(self, vault: Vault, index: Index) -> None:
        # Previously an unparseable id raised a validation error; now it's
        # replaced with a generated valid id and the save lands.
        mcp = build_server(vault, index)
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {"id": "not-a-uuid", "type": "memory"},
                "body": "x",
            },
        )
        assert UUID(result["id"])  # a real UUID was generated
        stored = await _call_tool(mcp, "memstem_get", {"id_or_path": result["id"]})
        assert stored["body"] == "x"

    async def test_round_trip_via_search(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        new_id = str(uuid4())
        await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {
                    "id": new_id,
                    "type": "memory",
                    "created": "2026-04-25T15:00:00+00:00",
                    "updated": "2026-04-25T15:00:00+00:00",
                    "source": "human",
                    "title": "searchable",
                },
                "body": "an entirely searchable thing",
            },
        )
        results = await _call_tool(mcp, "memstem_search", {"query": "searchable"})
        assert any(r["id"] == new_id for r in results)


class TestServerSetup:
    def test_build_server_returns_mcpserver(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        assert mcp.name == "memstem"

    def test_custom_name(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index, name="custom")
        assert mcp.name == "custom"

    async def test_all_tools_registered(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert names == {
            "memstem_search",
            "memstem_get",
            "memstem_list_skills",
            "memstem_get_skill",
            "memstem_upsert",
        }


class TestToolsRevision:
    async def test_definitions_change_only_with_the_revision(
        self, vault: Vault, index: Index
    ) -> None:
        # Whitespace and generated schema detail differ between Python and SDK
        # versions, so only what a reviewer reads is compared.
        tools = [
            [
                t.name,
                " ".join((t.description or "").split()),
                sorted(
                    (k, repr(v.get("default"))) for k, v in t.input_schema["properties"].items()
                ),
            ]
            for t in await build_server(vault, index).list_tools()
        ]
        digest = hashlib.sha256(json.dumps(sorted(tools)).encode()).hexdigest()[:16]
        assert (TOOLS_REVISION, digest) == (1, "6b8f30ec7bd9d661"), (
            "Tool definitions changed: raise TOOLS_REVISION, then update this pair."
        )

    async def test_handshake_carries_the_version(self, vault: Vault, index: Index) -> None:
        async with Client(build_server(vault, index, read_only=True)) as client:
            assert client.server_info is not None
            assert client.server_info.version == f"{memstem.__version__}+tools.{TOOLS_REVISION}"

    def test_a_source_tree_version_stays_valid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(memstem, "__version__", "0.0.0+unknown")
        assert server_version() == f"0.0.0+unknown.tools.{TOOLS_REVISION}"


class TestConnectionLifetime:
    @pytest.mark.parametrize("read_only", [False, True])
    async def test_reopen_on_same_connection(
        self, vault: Vault, index: Index, read_only: bool
    ) -> None:
        import asyncio

        _make_memory(body="repeatable", vault=vault, index=index)
        opened: list[Index] = []

        def factory() -> Index:
            idx = Index(index.db_path, dimensions=768)
            if read_only:
                idx.connect_readonly()
            else:
                idx.connect()
            opened.append(idx)
            return idx

        res = _Resources.lazy(
            build_vault=lambda: vault, build_index=factory, build_embedder=lambda: None
        )
        mcp = build_server(resources=res, read_only=read_only, idle_timeout_seconds=1)
        assert not opened
        for n in (1, 2):
            assert await _call_tool(mcp, "memstem_search", {"query": "repeatable"})
            assert len(opened) == n
            assert res.index.read_only is read_only
            assert res.search.index is opened[-1]
            db = res.index.db
            for _ in range(150):
                if not res.index_initialized:
                    break
                await asyncio.sleep(0.02)
            assert not res.index_initialized
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
        assert ("memstem_upsert" in {t.name for t in await mcp.list_tools()}) is not read_only

    def test_never_reclaim_a_borrowed_or_in_use_index(self, vault: Vault, index: Index) -> None:
        eager = _Resources.eager(vault, index)
        eager.close_index()
        assert eager.index.db.execute("SELECT 1").fetchone()[0] == 1
        res = _Resources.lazy(
            build_vault=lambda: vault, build_index=lambda: index, build_embedder=lambda: None
        )
        with res.in_use():
            with res.in_use():
                assert res.index is index
            res._reclaim()
            res.close_index()
            assert res.index_initialized
        # Zero timeout keeps the handle through pauses.
        assert not res._watching
        assert res.index_initialized
        res.close_index()
        assert not res.index_initialized

    def test_cancelled_search_worker_holds_lease(self, vault: Vault, index: Index) -> None:
        import threading

        res = _Resources.lazy(
            build_vault=lambda: vault, build_index=lambda: index, build_embedder=lambda: None
        )
        started = threading.Event()
        finish = threading.Event()

        @res.in_use()
        def worker() -> None:
            assert res.index is index
            started.set()
            finish.wait(5)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert started.wait(3)
            res.idle_timeout_seconds = 1
            res._reclaim()
            assert res.index_initialized
        finally:
            finish.set()
            thread.join(5)
        res.close_index()
        assert not res.index_initialized


class _CallCounter:
    """Tiny spy that wraps a zero-arg callable and counts invocations."""

    __slots__ = ("calls", "fn")

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.fn()


class TestResourcesEager:
    def test_eager_does_not_invoke_factories(self, vault: Vault, index: Index) -> None:
        # The eager path takes already-initialized objects. It internally
        # constructs trivial factories, but it pre-populates the cached
        # values so accessing a property never triggers a factory call.
        # We verify by exposing the factory through a spy.
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.eager(vault, index, None)
        # Replace the embedder factory with the spy after the fact —
        # since `eager` already pre-resolved, the spy must NEVER fire.
        res._build_embedder = embedder_spy
        _ = res.vault
        _ = res.index
        _ = res.embedder
        _ = res.search
        assert embedder_spy.calls == 0

    def test_eager_returns_passed_in_objects(self, vault: Vault, index: Index) -> None:
        res = _Resources.eager(vault, index, None)
        assert res.vault is vault
        assert res.index is index
        assert res.embedder is None
        # search is composed lazily even on eager (it's cheap; just stores refs).
        assert res.search.vault is vault
        assert res.search.index is index

    def test_eager_index_initialized_is_true(self, vault: Vault, index: Index) -> None:
        res = _Resources.eager(vault, index)
        assert res.index_initialized is True


class TestResourcesLazy:
    def test_lazy_factories_not_called_until_property_accessed(
        self, vault: Vault, index: Index
    ) -> None:
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        # Before any access, no factory has been invoked.
        assert vault_spy.calls == 0
        assert index_spy.calls == 0
        assert embedder_spy.calls == 0
        assert res.index_initialized is False

    def test_lazy_each_factory_called_exactly_once(self, vault: Vault, index: Index) -> None:
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        # Touch each property many times.
        for _ in range(5):
            _ = res.vault
            _ = res.index
            _ = res.embedder
            _ = res.search
        assert vault_spy.calls == 1
        assert index_spy.calls == 1
        assert embedder_spy.calls == 1

    def test_lazy_search_triggers_underlying_factories(self, vault: Vault, index: Index) -> None:
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        # Accessing search alone should pull all three through.
        _ = res.search
        assert vault_spy.calls == 1
        assert index_spy.calls == 1
        assert embedder_spy.calls == 1

    def test_lazy_embedder_factory_returning_none_resolves_only_once(
        self, vault: Vault, index: Index
    ) -> None:
        # Even when the embedder factory returns None, the resolution flag
        # must flip so the factory isn't re-invoked on every property access.
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=embedder_spy,
        )
        for _ in range(3):
            assert res.embedder is None
        assert embedder_spy.calls == 1

    def test_lazy_index_initialized_flips_after_access(self, vault: Vault, index: Index) -> None:
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=lambda: None,
        )
        assert res.index_initialized is False
        _ = res.index
        assert res.index_initialized is True

    def test_lazy_concurrent_access_calls_factory_once(self, vault: Vault, index: Index) -> None:
        # Simulate the FastMCP scenario: multiple worker threads racing
        # to read `res.search` on the very first tool call. The double-
        # checked lock inside `_Resources` should ensure each factory
        # fires exactly once even under contention.
        import threading

        # Slow factory makes the race window observable: without the lock
        # all threads would see `_index is None` and each call the factory.
        def slow_index() -> Index:
            time.sleep(0.05)
            return index

        index_spy = _CallCounter(slow_index)
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=index_spy,
            build_embedder=lambda: None,
        )

        results: list[Index] = []
        results_lock = threading.Lock()

        def worker() -> None:
            got = res.index
            with results_lock:
                results.append(got)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2.0)

        assert index_spy.calls == 1
        assert len(results) == 8
        assert all(r is index for r in results)


class TestBuildServerLazy:
    async def test_handshake_does_not_trigger_factories(self, vault: Vault, index: Index) -> None:
        # The MCP handshake is `initialize` + `tools/list`. Neither should
        # touch vault/index/embedder. This is the bug class the lazy-init
        # refactor is meant to fix: OpenClaw bundle-mcp times out at 30s
        # waiting for the handshake when those resources are loaded
        # eagerly at server start.
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        mcp = build_server(resources=res)
        tools = await mcp.list_tools()
        assert {t.name for t in tools} == {
            "memstem_search",
            "memstem_get",
            "memstem_list_skills",
            "memstem_get_skill",
            "memstem_upsert",
        }
        # Critically: no factory has fired yet.
        assert vault_spy.calls == 0
        assert index_spy.calls == 0
        assert embedder_spy.calls == 0
        assert res.index_initialized is False

    async def test_first_tool_call_triggers_init(self, vault: Vault, index: Index) -> None:
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        mcp = build_server(resources=res)
        # Empty index → empty result, but the factories still have to fire.
        await _call_tool(mcp, "memstem_search", {"query": "anything"})
        assert vault_spy.calls == 1
        assert index_spy.calls == 1
        assert embedder_spy.calls == 1

    async def test_subsequent_tool_calls_reuse_cached_resources(
        self, vault: Vault, index: Index
    ) -> None:
        vault_spy = _CallCounter(lambda: vault)
        index_spy = _CallCounter(lambda: index)
        embedder_spy = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=vault_spy,
            build_index=index_spy,
            build_embedder=embedder_spy,
        )
        mcp = build_server(resources=res)
        for _ in range(5):
            await _call_tool(mcp, "memstem_search", {"query": "anything"})
        # Each factory ran exactly once across all five calls.
        assert vault_spy.calls == 1
        assert index_spy.calls == 1
        assert embedder_spy.calls == 1

    async def test_lazy_round_trip_produces_real_results(self, vault: Vault, index: Index) -> None:
        # Behaviour parity: a memory inserted before the lazy server starts
        # should still come back through search once the resources resolve.
        memory = _make_memory(body="needle in lazy haystack", vault=vault, index=index)
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=lambda: None,
        )
        mcp = build_server(resources=res)
        results = await _call_tool(mcp, "memstem_search", {"query": "needle"})
        assert len(results) == 1
        assert results[0]["id"] == str(memory.id)


class TestBuildServerArgValidation:
    def test_rejects_both_resources_and_eager_args(self, vault: Vault, index: Index) -> None:
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=lambda: None,
        )
        with pytest.raises(ValueError, match="not both"):
            build_server(vault, index, resources=res)

    def test_rejects_no_args(self) -> None:
        with pytest.raises(ValueError, match="provide vault and index"):
            build_server()

    def test_rejects_partial_eager_args(self, vault: Vault) -> None:
        # Passing vault without index (or vice versa) is ambiguous.
        with pytest.raises(ValueError, match="provide vault and index"):
            build_server(vault, None)


class TestRerankWiring:
    """build_server must thread the configured reranker + rerank_top_n
    (ADR 0017) through to the Search the MCP tool uses."""

    async def test_reranker_reorders_results(self, vault: Vault, index: Index) -> None:
        # Two memories that both match the BM25 query, so ranking is what
        # the reranker decides — not which one happened to match.
        m_a = _make_memory(body="cloudflare alpha tunnel", vault=vault, index=index)
        m_b = _make_memory(body="cloudflare beta tunnel", vault=vault, index=index)

        # Stub forces m_b above m_a regardless of RRF order.
        stub = StubReranker()
        stub.set_default(0.0)
        stub.set_score("cloudflare", str(m_b.id), 0.9)
        stub.set_score("cloudflare", str(m_a.id), 0.1)

        res = _Resources.eager(vault, index, embedder=None, reranker=stub)
        sc = SearchConfig(reranker=RerankerConfig(enabled=True), rerank_top_n=10)
        mcp = build_server(resources=res, search_config=sc)

        results = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        ids = [r["id"] for r in results]
        assert ids[:2] == [str(m_b.id), str(m_a.id)]

    async def test_no_rerank_when_disabled(self, vault: Vault, index: Index) -> None:
        # Reranker present on the resources but disabled in config → the
        # stub must NOT run (default_rerank_top_n resolves to None).
        m_a = _make_memory(body="cloudflare alpha tunnel", vault=vault, index=index)
        m_b = _make_memory(body="cloudflare beta tunnel", vault=vault, index=index)
        stub = StubReranker()
        stub.set_default(0.0)
        stub.set_score("cloudflare", str(m_b.id), 0.9)  # would reorder if applied

        res = _Resources.eager(vault, index, embedder=None, reranker=stub)
        # reranker.enabled defaults to False
        mcp = build_server(resources=res, search_config=SearchConfig(rerank_top_n=10))
        results = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        # Both still returned; m_b not forced to the top by the (skipped) stub.
        assert {r["id"] for r in results} == {str(m_a.id), str(m_b.id)}


class TestUpsertNormalizes:
    """memstem_upsert must accept whatever the agent sends and land the save —
    the production failure mode was rejecting incomplete/odd frontmatter."""

    async def test_minimal_frontmatter_is_accepted(self, vault: Vault, index: Index) -> None:
        # The exact shape that was failing in production: {id, source, title},
        # no type, no created. Must land, not raise.
        mcp = build_server(vault, index)
        mid = str(uuid4())
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {"id": mid, "source": "heartbeat", "title": "remember this"},
                "body": "client reply is unread",
            },
        )
        assert result["id"] == mid
        stored = await _call_tool(mcp, "memstem_get", {"id_or_path": mid})
        assert stored["type"] == "memory"
        assert "client reply" in stored["body"]

    async def test_invented_type_is_accepted(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        result = await _call_tool(
            mcp,
            "memstem_upsert",
            {
                "frontmatter": {"source": "agent", "type": "site_scan", "title": "roof scan"},
                "body": "scan notes",
            },
        )
        stored = await _call_tool(mcp, "memstem_get", {"id_or_path": result["id"]})
        assert stored["type"] == "memory"
        assert "site_scan" in stored["frontmatter"]["tags"]


class TestSearchDegradationFlag:
    """ADR 0032 — memstem_search hits carry ``embedder_degraded``."""

    class _BoomEmbedder:
        """Fails like a cold-spawned MCP server holding a stale key (401)."""

        def embed(self, text: str) -> list[float]:
            raise RuntimeError("401 Unauthorized")

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

        def close(self) -> None: ...

    async def test_flag_true_when_embedder_fails(self, vault: Vault, index: Index) -> None:
        _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        mcp = build_server(vault, index, self._BoomEmbedder())  # type: ignore[arg-type]
        results = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        assert len(results) == 1
        assert results[0]["embedder_degraded"] is True

    async def test_flag_false_without_embedder(self, vault: Vault, index: Index) -> None:
        """No embedder configured = normal keyword-only mode, not degraded."""
        _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        mcp = build_server(vault, index)
        results = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        assert len(results) == 1
        assert results[0]["embedder_degraded"] is False


_READ_TOOLS = {"memstem_search", "memstem_get", "memstem_list_skills", "memstem_get_skill"}


def _tree_digest(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` (path -> content), excluding the SQLite index."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "index.db"
    }


def _query_log_rows(index: Index) -> int:
    return int(index.db.execute("SELECT COUNT(*) FROM query_log").fetchone()[0])


class TestReadOnlyToolSurface:
    async def test_upsert_absent_when_read_only(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index, read_only=True)
        assert {t.name for t in await mcp.list_tools()} == _READ_TOOLS

    async def test_upsert_present_by_default(self, vault: Vault, index: Index) -> None:
        mcp = build_server(vault, index)
        names = {t.name for t in await mcp.list_tools()}
        assert names == _READ_TOOLS | {"memstem_upsert"}

    async def test_calling_upsert_in_read_only_is_unknown_tool(
        self, vault: Vault, index: Index
    ) -> None:
        mcp = build_server(vault, index, read_only=True)
        before = _tree_digest(vault.root)
        with pytest.raises(Exception, match="memstem_upsert"):
            await _call_tool(
                mcp, "memstem_upsert", {"frontmatter": {"type": "memory"}, "body": "nope"}
            )
        assert _tree_digest(vault.root) == before

    async def test_read_only_lazy_handshake_still_lists_tools(
        self, vault: Vault, index: Index
    ) -> None:
        spy = _CallCounter(lambda: index)
        res = _Resources.lazy(
            build_vault=lambda: vault, build_index=spy, build_embedder=lambda: None
        )
        mcp = build_server(resources=res, read_only=True)
        assert {t.name for t in await mcp.list_tools()} == _READ_TOOLS
        assert spy.calls == 0


class TestReadOnlyReads:
    """The four read tools behave the same with read_only=True."""

    async def test_search_get_skills_work(self, vault: Vault, index: Index) -> None:
        note = _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        skill = _make_memory(
            type_="skill",
            title="deploy-site",
            body="deploy steps",
            scope="universal",
            verification="ok",
            vault=vault,
            index=index,
        )
        mcp = build_server(vault, index, read_only=True)

        hits = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        assert [h["id"] for h in hits] == [str(note.id)]

        got = await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.path)})
        assert got["id"] == str(note.id)
        by_id = await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.id)})
        assert by_id["body"] == "cloudflare tunnel notes"

        skills = await _call_tool(mcp, "memstem_list_skills", {})
        assert [s["id"] for s in skills] == [str(skill.id)]

        one = await _call_tool(mcp, "memstem_get_skill", {"name": "deploy-site"})
        assert one["id"] == str(skill.id)

    async def test_get_refuses_vault_internals(self, vault: Vault, index: Index) -> None:
        (vault.root / "_meta" / "config.yaml").write_text("embedding:\n  provider: x\n")
        mcp = build_server(vault, index, read_only=True)
        for path in ("_meta/config.yaml", "memories/../_meta/config.yaml"):
            with pytest.raises(Exception, match="no memory found"):
                await _call_tool(mcp, "memstem_get", {"id_or_path": path})


class TestReadOnlyNoSideEffects:
    """A read-only server writes nothing: not the vault, not the index."""

    async def test_search_and_get_write_no_query_log(self, vault: Vault, index: Index) -> None:
        note = _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        mcp = build_server(vault, index, read_only=True)
        await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.path)})
        await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.id)})
        assert _query_log_rows(index) == 0

    async def test_normal_mode_does_log(self, vault: Vault, index: Index) -> None:
        # Control for the test above: the log is on by default, so a zero
        # count there is the flag's doing, not a disabled log.
        note = _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        mcp = build_server(vault, index)
        await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.path)})
        assert _query_log_rows(index) >= 2

    async def test_rerank_cache_not_written(self, vault: Vault, index: Index) -> None:
        a = _make_memory(body="cloudflare alpha tunnel", vault=vault, index=index)
        _make_memory(body="cloudflare beta tunnel", vault=vault, index=index)
        stub = StubReranker()
        stub.set_default(0.4)
        stub.set_score("cloudflare", str(a.id), 0.9)
        sc = SearchConfig(reranker=RerankerConfig(enabled=True), rerank_top_n=10)

        def cache_rows() -> int:
            return int(index.db.execute("SELECT COUNT(*) FROM rerank_cache").fetchone()[0])

        ro = build_server(
            resources=_Resources.eager(vault, index, None, stub), search_config=sc, read_only=True
        )
        hits = await _call_tool(ro, "memstem_search", {"query": "cloudflare"})
        assert hits[0]["id"] == str(a.id)  # rerank still applies
        assert cache_rows() == 0

        rw = build_server(resources=_Resources.eager(vault, index, None, stub), search_config=sc)
        await _call_tool(rw, "memstem_search", {"query": "cloudflare"})
        assert cache_rows() > 0

    async def test_jev_shadow_not_built_or_used(self, vault: Vault, index: Index) -> None:
        _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        shadow_builds = _CallCounter(lambda: None)
        res = _Resources.lazy(
            build_vault=lambda: vault,
            build_index=lambda: index,
            build_embedder=lambda: None,
            build_shadow=shadow_builds,
        )
        mcp = build_server(resources=res, read_only=True)
        await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
        assert shadow_builds.calls == 0
        assert res.search.read_only is True
        assert res.search.shadow is None


class TestReadOnlyIndexBesideWriter:
    """A real read-only connection, with a normal (daemon-like) one still open."""

    def _open_ro(self, index: Index) -> Index:
        ro = Index(index.db_path, dimensions=768)
        ro.connect_readonly()
        return ro

    async def test_serves_reads_without_writing_anything(
        self, tmp_path: Path, vault: Vault
    ) -> None:
        writer = Index(tmp_path / "index.db", dimensions=768)
        writer.connect()
        note = _make_memory(body="cloudflare tunnel notes", vault=vault, index=writer)
        writer.close()  # checkpoints the WAL: the main file now holds everything
        db_file = tmp_path / "index.db"
        db_before = db_file.read_bytes()
        files_before = _tree_digest(vault.root)

        ro = Index(db_file, dimensions=768)
        ro.connect_readonly()
        try:
            mcp = build_server(vault, ro, read_only=True)
            hits = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
            assert [h["id"] for h in hits] == [str(note.id)]
            await _call_tool(mcp, "memstem_get", {"id_or_path": str(note.id)})
            await _call_tool(mcp, "memstem_list_skills", {})
            assert _query_log_rows(ro) == 0
            with pytest.raises(sqlite3.OperationalError):
                ro.db.execute("DELETE FROM memories")
        finally:
            ro.close()

        assert db_file.read_bytes() == db_before
        assert _tree_digest(vault.root) == files_before

    async def test_does_not_block_a_writer_or_wait_on_one(self, vault: Vault, index: Index) -> None:
        note = _make_memory(body="cloudflare tunnel notes", vault=vault, index=index)
        index.db.commit()
        ro = self._open_ro(index)
        try:
            mcp = build_server(vault, ro, read_only=True)
            # Reader is mid-use (open snapshot), and the daemon writes anyway...
            await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
            ro.db.execute("BEGIN")
            ro.db.execute("SELECT COUNT(*) FROM memories").fetchone()
            other = _make_memory(body="cloudflare second note", vault=vault, index=index)
            index.db.commit()
            ro.db.execute("ROLLBACK")
            # ...and while a writer holds the write lock, reads still complete.
            index.db.execute("BEGIN IMMEDIATE")
            try:
                hits = await _call_tool(mcp, "memstem_search", {"query": "cloudflare"})
                assert {h["id"] for h in hits} == {str(note.id), str(other.id)}
            finally:
                index.db.execute("ROLLBACK")
        finally:
            ro.close()

    def test_missing_index_raises_without_creating_it(self, tmp_path: Path) -> None:
        idx = Index(tmp_path / "meta" / "index.db", dimensions=768)
        with pytest.raises(ReadOnlyIndexUnavailableError, match="no index"):
            idx.connect_readonly()
        assert not (tmp_path / "meta").exists()

    def test_old_schema_raises_and_is_not_migrated(self, tmp_path: Path) -> None:
        path = tmp_path / "index.db"
        idx = Index(path, dimensions=768)
        idx.connect()
        idx.db.execute("DELETE FROM schema_version")
        idx.db.execute("INSERT INTO schema_version(version) VALUES (3)")
        idx.db.commit()
        idx.close()
        before = path.read_bytes()

        ro = Index(path, dimensions=768)
        with pytest.raises(ReadOnlyIndexUnavailableError, match="schema v3"):
            ro.connect_readonly()
        assert path.read_bytes() == before

    def test_dimension_mismatch_raises_and_is_not_rebuilt(self, tmp_path: Path) -> None:
        path = tmp_path / "index.db"
        idx = Index(path, dimensions=768)
        idx.connect()
        idx.close()
        before = path.read_bytes()

        ro = Index(path, dimensions=1024, on_dimension_mismatch="rebuild")
        with pytest.raises(EmbeddingDimensionMismatchError):
            ro.connect_readonly()
        assert path.read_bytes() == before
