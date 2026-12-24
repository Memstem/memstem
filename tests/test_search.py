"""Tests for hybrid search (RRF over BM25 + sqlite-vec)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from memstem.core.embeddings import OllamaEmbedder
from memstem.core.frontmatter import Frontmatter, validate
from memstem.core.index import FtsHit, Index, VecHit
from memstem.core.search import (
    DEFAULT_RRF_K,
    Result,
    Search,
    SearchOutcome,
    drop_identical,
    rrf_combine,
)
from memstem.core.storage import Memory, Vault


def _make_memory(
    *,
    body: str,
    title: str | None = None,
    tags: list[str] | None = None,
    vault: Vault | None = None,
    importance: float | None = None,
) -> Memory:
    metadata: dict[str, object] = {
        "id": str(uuid4()),
        "type": "memory",
        "created": "2026-04-25T15:00:00+00:00",
        "updated": "2026-04-25T15:00:00+00:00",
        "source": "human",
        "title": title or "untitled",
        "tags": tags or [],
    }
    if importance is not None:
        metadata["importance"] = importance
    fm: Frontmatter = validate(metadata)
    memory = Memory(
        frontmatter=fm,
        body=body,
        path=Path(f"memories/{fm.id}.md"),
    )
    if vault is not None:
        vault.write(memory)
    return memory


def _fake_embedding(seed: int, dims: int = 768) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0.0, 1.0) for _ in range(dims)]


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


class TestRrfCombine:
    def test_empty_inputs_return_empty(self) -> None:
        assert rrf_combine([], []) == []

    def test_bm25_only(self) -> None:
        hits = [FtsHit(memory_id="a", score=-0.5), FtsHit(memory_id="b", score=-0.3)]
        fused = rrf_combine(hits, [], k=60)
        assert [h.memory_id for h in fused] == ["a", "b"]
        assert fused[0].score == pytest.approx(1 / 61)
        assert fused[1].score == pytest.approx(1 / 62)
        assert fused[0].bm25_rank == 1
        assert fused[0].vec_rank is None

    def test_vec_only(self) -> None:
        hits = [
            VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.1),
            VecHit(memory_id="b", chunk_id="b:0", chunk_index=0, distance=0.5),
        ]
        fused = rrf_combine([], hits, k=60)
        assert [h.memory_id for h in fused] == ["a", "b"]
        assert fused[0].vec_rank == 1
        assert fused[0].bm25_rank is None

    def test_overlap_boosts_score(self) -> None:
        bm25 = [FtsHit(memory_id="a", score=-0.5)]
        vec = [VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.1)]
        fused = rrf_combine(bm25, vec, k=60)
        assert fused[0].score == pytest.approx(2 / 61)
        assert fused[0].bm25_rank == 1
        assert fused[0].vec_rank == 1

    def test_best_chunk_is_kept_for_the_preview(self) -> None:
        vec = [
            VecHit(memory_id="a", chunk_id="a:7", chunk_index=7, distance=0.1),
            VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.2),
            VecHit(memory_id="v", chunk_id="v:3", chunk_index=3, distance=0.3),
        ]
        bm25 = [FtsHit(memory_id="a", score=-2.0), FtsHit(memory_id="k", score=-1.0)]
        got = {h.memory_id: h.chunk_index for h in rrf_combine(bm25, vec)}
        assert got == {"a": 7, "v": 3, "k": None}

    def test_dedupes_vec_chunks_per_memory(self) -> None:
        # Two chunks for memory "a" — only the best (rank 1) should count.
        vec = [
            VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.1),
            VecHit(memory_id="a", chunk_id="a:1", chunk_index=1, distance=0.2),
            VecHit(memory_id="b", chunk_id="b:0", chunk_index=0, distance=0.3),
        ]
        fused = rrf_combine([], vec, k=60)
        # "a" ranked 1 (its best chunk), "b" ranked 2.
        a = next(h for h in fused if h.memory_id == "a")
        b = next(h for h in fused if h.memory_id == "b")
        assert a.vec_rank == 1
        assert b.vec_rank == 2
        assert a.score > b.score

    def test_results_sorted_by_score(self) -> None:
        bm25 = [
            FtsHit(memory_id="x", score=-0.1),
            FtsHit(memory_id="y", score=-0.2),
            FtsHit(memory_id="z", score=-0.3),
        ]
        vec = [
            VecHit(memory_id="z", chunk_id="z:0", chunk_index=0, distance=0.1),
        ]
        fused = rrf_combine(bm25, vec)
        # z appears in both → should rank ahead of x even though x is bm25 #1.
        assert fused[0].memory_id == "z"

    def test_default_k_is_60(self) -> None:
        # Smoke check that DEFAULT_RRF_K wires through.
        bm25 = [FtsHit(memory_id="a", score=-0.5)]
        fused = rrf_combine(bm25, [])
        assert fused[0].score == pytest.approx(1 / (DEFAULT_RRF_K + 1))

    def test_bm25_weight_scales_contribution(self) -> None:
        bm25 = [FtsHit(memory_id="a", score=-0.5)]
        fused = rrf_combine(bm25, [], k=60, bm25_weight=2.0)
        assert fused[0].score == pytest.approx(2.0 / 61)

    def test_vector_weight_scales_contribution(self) -> None:
        vec = [VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.1)]
        fused = rrf_combine([], vec, k=60, vector_weight=3.0)
        assert fused[0].score == pytest.approx(3.0 / 61)

    def test_zero_bm25_weight_makes_vec_dominate(self) -> None:
        # bm25_weight=0 effectively disables BM25 contribution; a memory present
        # only in vec ranks above one that's only in BM25.
        bm25 = [FtsHit(memory_id="x", score=-0.1)]
        vec = [VecHit(memory_id="y", chunk_id="y:0", chunk_index=0, distance=0.1)]
        fused = rrf_combine(bm25, vec, k=60, bm25_weight=0.0, vector_weight=1.0)
        assert fused[0].memory_id == "y"
        # x still appears in the result (rank tracking) but with score 0.
        x = next(h for h in fused if h.memory_id == "x")
        assert x.score == 0.0
        assert x.bm25_rank == 1

    def test_zero_vector_weight_makes_bm25_dominate(self) -> None:
        bm25 = [FtsHit(memory_id="x", score=-0.1)]
        vec = [VecHit(memory_id="y", chunk_id="y:0", chunk_index=0, distance=0.1)]
        fused = rrf_combine(bm25, vec, k=60, bm25_weight=1.0, vector_weight=0.0)
        assert fused[0].memory_id == "x"

    def test_weighted_overlap_combines(self) -> None:
        # When a memory hits both, the per-source contributions add with weights.
        bm25 = [FtsHit(memory_id="a", score=-0.5)]
        vec = [VecHit(memory_id="a", chunk_id="a:0", chunk_index=0, distance=0.1)]
        fused = rrf_combine(bm25, vec, k=60, bm25_weight=2.0, vector_weight=3.0)
        assert fused[0].score == pytest.approx(2.0 / 61 + 3.0 / 61)


class TestSearchBm25Only:
    """Search without an embedder falls back to BM25-only ranking."""

    def test_returns_top_n(self, vault: Vault, index: Index) -> None:
        for body in [
            "deploy via cloudflare tunnel",
            "deploy via vercel",
            "deploy notes",
            "unrelated topic",
        ]:
            mem = _make_memory(body=body, vault=vault)
            index.upsert(mem)

        search = Search(vault=vault, index=index, embedder=None)
        results = search.search("deploy", limit=2)
        assert len(results) == 2
        assert all(isinstance(r, Result) for r in results)
        assert all(r.vec_rank is None for r in results)

    def test_filters_by_type(self, vault: Vault, index: Index) -> None:
        memory = _make_memory(body="alpha topic", vault=vault)
        index.upsert(memory)

        skill_meta = validate(
            {
                "id": str(uuid4()),
                "type": "skill",
                "created": "2026-04-25T15:00:00+00:00",
                "updated": "2026-04-25T15:00:00+00:00",
                "source": "human",
                "title": "alpha skill",
                "scope": "universal",
                "verification": "ok",
            }
        )
        skill = Memory(
            frontmatter=skill_meta,
            body="alpha topic",
            path=Path(f"skills/{skill_meta.id}.md"),
        )
        vault.write(skill)
        index.upsert(skill)

        search = Search(vault=vault, index=index)
        only_memories = search.search("alpha", limit=10, types=["memory"])
        only_skills = search.search("alpha", limit=10, types=["skill"])
        assert len(only_memories) == 1 and only_memories[0].memory.type.value == "memory"
        assert len(only_skills) == 1 and only_skills[0].memory.type.value == "skill"

    def test_skips_missing_vault_files(self, vault: Vault, index: Index) -> None:
        # Upsert into the index but DON'T write the file to the vault.
        memory = _make_memory(body="orphaned record")
        index.upsert(memory)
        search = Search(vault=vault, index=index)
        # query_fts will return the orphan; _materialize should skip it.
        results = search.search("orphaned")
        assert results == []

    def test_sanitizes_fts_query(self, vault: Vault, index: Index) -> None:
        index.upsert(_make_memory(body="what is new", vault=vault))
        # An un-sanitized query like 'what-is-new?' would raise FTS5 syntax error.
        results = Search(vault=vault, index=index).search("what-is-new?")
        assert len(results) == 1

    def test_empty_query_returns_empty(self, vault: Vault, index: Index) -> None:
        index.upsert(_make_memory(body="anything", vault=vault))
        results = Search(vault=vault, index=index).search('()[]"^')
        assert results == []


class TestSearchExpiredFilter:
    """ADR 0011 PR-B: records past `valid_to` drop from default search."""

    @staticmethod
    def _make_memory_with_valid_to(body: str, valid_to: datetime | None, vault: Vault) -> Memory:
        metadata: dict[str, Any] = {
            "id": str(uuid4()),
            "type": "memory",
            "created": "2026-04-25T15:00:00+00:00",
            "updated": "2026-04-25T15:00:00+00:00",
            "source": "human",
            "title": "test",
            "tags": [],
        }
        if valid_to is not None:
            metadata["valid_to"] = valid_to.isoformat()
        fm = validate(metadata)
        memory = Memory(frontmatter=fm, body=body, path=Path(f"memories/{fm.id}.md"))
        vault.write(memory)
        return memory

    def test_expired_record_excluded_by_default(self, vault: Vault, index: Index) -> None:
        past = datetime.now(tz=UTC) - timedelta(days=1)
        expired = self._make_memory_with_valid_to("alpha expired", past, vault)
        index.upsert(expired)
        live = self._make_memory_with_valid_to(
            "alpha live", datetime.now(tz=UTC) + timedelta(days=10), vault
        )
        index.upsert(live)
        results = Search(vault=vault, index=index).search("alpha")
        ids = [str(r.memory.id) for r in results]
        assert str(live.id) in ids
        assert str(expired.id) not in ids

    def test_expired_record_included_with_flag(self, vault: Vault, index: Index) -> None:
        past = datetime.now(tz=UTC) - timedelta(days=1)
        expired = self._make_memory_with_valid_to("alpha expired", past, vault)
        index.upsert(expired)
        results = Search(vault=vault, index=index).search("alpha", include_expired=True)
        assert any(str(r.memory.id) == str(expired.id) for r in results)

    def test_no_valid_to_always_included(self, vault: Vault, index: Index) -> None:
        # Records without `valid_to` set must surface normally.
        m = self._make_memory_with_valid_to("alpha forever", None, vault)
        index.upsert(m)
        results = Search(vault=vault, index=index).search("alpha")
        assert any(str(r.memory.id) == str(m.id) for r in results)


class TestSearchHybrid:
    """Search with a stub embedder uses both signals via RRF."""

    class _StubEmbedder:
        """Deterministic embedder that maps text → fixed vectors for tests."""

        dimensions = 768

        def __init__(self, mapping: dict[str, list[float]]) -> None:
            self.mapping = mapping

        def embed(self, text: str) -> list[float]:
            return self.mapping[text]

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

    def test_multi_signal_match_outranks_single_signal_match(
        self, vault: Vault, index: Index
    ) -> None:
        # A memory that scores in BOTH signals (BM25 + vec) should outrank
        # a memory that scores in only one. This is RRF's whole point.
        both_match = _make_memory(body="cloudflare deployment plan", vault=vault)
        bm25_only = _make_memory(body="cloudflare retro thoughts", vault=vault)
        vec_only = _make_memory(body="entirely unrelated body", vault=vault)
        for m in (both_match, bm25_only, vec_only):
            index.upsert(m)

        query_vec = _fake_embedding(1)
        index.upsert_vectors(str(both_match.id), ["c"], [query_vec])
        index.upsert_vectors(str(bm25_only.id), ["c"], [_fake_embedding(99)])
        index.upsert_vectors(str(vec_only.id), ["c"], [_fake_embedding(2)])

        embedder = self._StubEmbedder({"cloudflare": query_vec})
        search = Search(vault=vault, index=index, embedder=embedder)  # type: ignore[arg-type]
        results = search.search("cloudflare", limit=3)
        assert results[0].memory.id == both_match.id
        assert results[0].bm25_rank is not None
        assert results[0].vec_rank is not None

    def test_falls_back_to_bm25_on_embedder_error(self, vault: Vault, index: Index) -> None:
        memory = _make_memory(body="lookup target", vault=vault)
        index.upsert(memory)

        class _BoomEmbedder:
            dimensions = 768

            def embed(self, text: str) -> list[float]:
                raise RuntimeError("boom")

            def embed_query(self, text: str) -> list[float]:
                return self.embed(text)

        search = Search(vault=vault, index=index, embedder=_BoomEmbedder())  # type: ignore[arg-type]
        results = search.search("lookup")
        assert len(results) == 1
        assert results[0].memory.id == memory.id


class TestSearchMmr:
    """ADR 0016: MMR diversifies the top-K when ``mmr_lambda`` is provided."""

    class _FixedEmbedder:
        """Maps each text to a fixed vector. Useful for shaping geometry."""

        dimensions = 768

        def __init__(self, mapping: dict[str, list[float]]) -> None:
            self.mapping = mapping

        def embed(self, text: str) -> list[float]:
            return self.mapping[text]

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

    def test_mmr_disabled_preserves_rrf_order(self, vault: Vault, index: Index) -> None:
        """``mmr_lambda=None`` is the existing pre-MMR behavior."""
        a = _make_memory(body="alpha aligned with x axis", vault=vault)
        b = _make_memory(body="alpha aligned with y axis", vault=vault)
        for m in (a, b):
            index.upsert(m)
        # Vectors don't matter when MMR is disabled, but we need them
        # for vec retrieval to fire.
        index.upsert_vectors(str(a.id), ["c"], [_fake_embedding(1)])
        index.upsert_vectors(str(b.id), ["c"], [_fake_embedding(2)])

        embedder = self._FixedEmbedder({"alpha": _fake_embedding(1)})
        search = Search(vault=vault, index=index, embedder=embedder)  # type: ignore[arg-type]
        results = search.search("alpha", limit=2, mmr_lambda=None)
        assert len(results) == 2

    def test_mmr_demotes_paraphrase_in_favor_of_distinct(self, vault: Vault, index: Index) -> None:
        """With λ=0.7, a near-duplicate ranks below an equally-relevant distinct hit."""
        # Geometry: query supports both x and z. `a` covers x;
        # `paraphrase` is a near-duplicate of a (still covers x);
        # `distinct` covers z. Without MMR, `paraphrase` wins second
        # slot because it has marginally higher vec sim. With MMR
        # diversification, `distinct` wins.
        dim = 768

        def vec(x: float, y: float, z: float) -> list[float]:
            v = [0.0] * dim
            v[0], v[1], v[2] = x, y, z
            return v

        a = _make_memory(body="aligned with axis x", vault=vault)
        paraphrase = _make_memory(body="aligned with axis x prime", vault=vault)
        distinct = _make_memory(body="aligned with axis z entirely", vault=vault)
        for m in (a, paraphrase, distinct):
            index.upsert(m)

        index.upsert_vectors(str(a.id), ["c"], [vec(1.0, 0.0, 0.0)])
        index.upsert_vectors(str(paraphrase.id), ["c"], [vec(0.99, 0.01, 0.0)])
        index.upsert_vectors(str(distinct.id), ["c"], [vec(0.0, 0.0, 1.0)])

        embedder = self._FixedEmbedder({"aligned axis": vec(1.0, 0.0, 1.0)})
        search = Search(vault=vault, index=index, embedder=embedder)  # type: ignore[arg-type]

        # With MMR off, the top of vec retrieval is what wins.
        no_mmr = search.search("aligned axis", limit=2, mmr_lambda=None)
        assert len(no_mmr) == 2
        # With MMR (λ=0.7), the second slot should flip to `distinct`.
        with_mmr = search.search("aligned axis", limit=2, mmr_lambda=0.7)
        assert len(with_mmr) == 2
        ids = [r.memory.id for r in with_mmr]
        assert distinct.id in ids
        # Either `a` or `paraphrase` is at slot 0; whichever wins,
        # `distinct` should be in the result set ahead of the loser.

    @pytest.mark.parametrize("read_only", [False, True])
    def test_scope_jev_keeps_relevance_order_without_jev(
        self, vault: Vault, index: Index, read_only: bool
    ) -> None:
        """ADR 0063: with no serving Jev, MMR is skipped and identical texts show once."""

        def vec(x: float, z: float) -> list[float]:
            return [x, 0.0, z] + [0.0] * 765

        a = _make_memory(body="aligned axis x", vault=vault)
        close = _make_memory(body="aligned axis x prime", vault=vault)
        copy = _make_memory(body="aligned axis x", vault=vault)
        other = _make_memory(body="aligned axis z entirely", vault=vault)
        for m, v in ((a, (1, 0)), (close, (0.99, 0)), (copy, (0.98, 0)), (other, (0.2, 1))):
            index.upsert(m)
            index.upsert_vectors(str(m.id), ["c"], [vec(*v)])
        embedder = self._FixedEmbedder({"aligned axis": vec(1.0, 0.1)})
        search = Search(vault=vault, index=index, embedder=embedder, read_only=read_only)  # type: ignore[arg-type]

        def run(**kw: Any) -> list[str]:
            hits = search.search("aligned axis", limit=3, bm25_weight=0.0, **kw)
            return [r.memory.body for r in hits]

        assert run(mmr_lambda=0.5, mmr_scope="jev") == [a.body, close.body, other.body]
        assert run(mmr_lambda=0.5) == run(mmr_lambda=0.5, mmr_scope="all")
        assert run(mmr_lambda=0.5) != run(mmr_lambda=0.5, mmr_scope="jev")
        # Without mmr_lambda the scope has nothing to act on.
        assert run(mmr_scope="jev") == run() == [a.body, close.body, copy.body]

    def test_drop_identical_keeps_the_newest_copy_and_every_version(self, vault: Vault) -> None:
        def hit(body: str, day: int, score: float) -> Result:
            m = _make_memory(body=body, vault=vault)
            m.frontmatter.updated = datetime(2026, 5, day, tzinfo=UTC)
            return Result(memory=m, score=score, bm25_rank=1, vec_rank=None)

        old, version, new = hit("same", 1, 0.9), hit("same, edited", 2, 0.8), hit("same", 3, 0.7)
        first, second = drop_identical([old, version, new])
        assert first.memory.id == new.memory.id and first.score == 0.9
        assert second.memory.id == version.memory.id

    def test_mmr_falls_back_when_no_query_embedding(self, vault: Vault, index: Index) -> None:
        """Without an embedder, MMR is silently skipped (RRF/BM25 order is final)."""
        a = _make_memory(body="alpha", vault=vault)
        b = _make_memory(body="alpha bravo", vault=vault)
        index.upsert(a)
        index.upsert(b)
        search = Search(vault=vault, index=index, embedder=None)
        # mmr_lambda=0.5 but no embedder; should not crash.
        results = search.search("alpha", limit=2, mmr_lambda=0.5)
        assert len(results) >= 1

    def test_first_chunk_embedding_returns_chunk_zero(self, vault: Vault, index: Index) -> None:
        """The MMR helper fetches exactly chunk 0's vector via the vec0 PK.

        The PK is ``f"{memory_id}:{chunk_index}"`` (``Index.upsert_vectors``);
        the helper must stay in lockstep with that format — a metadata-column
        filter on a vec0 table degrades to a full scan.
        """
        m = _make_memory(body="multi chunk memory", vault=vault)
        index.upsert(m)
        chunk0, chunk1 = _fake_embedding(1), _fake_embedding(2)
        index.upsert_vectors(str(m.id), ["c0", "c1"], [chunk0, chunk1])

        search = Search(vault=vault, index=index, embedder=None)
        got = search._first_chunk_embedding(str(m.id))
        assert got is not None
        assert got == pytest.approx(chunk0)

    def test_first_chunk_embedding_missing_memory_returns_none(
        self, vault: Vault, index: Index
    ) -> None:
        search = Search(vault=vault, index=index, embedder=None)
        assert search._first_chunk_embedding("no-such-id") is None


class TestSearchRerank:
    """ADR 0017: cross-encoder rerank when ``rerank_top_n`` is provided."""

    def test_rerank_disabled_preserves_baseline(self, vault: Vault, index: Index) -> None:
        """``rerank_top_n=None`` is the existing pre-rerank behavior."""
        for body in ["alpha topic", "alpha aside", "alpha aside two"]:
            mem = _make_memory(body=body, vault=vault)
            index.upsert(mem)
        search = Search(vault=vault, index=index, embedder=None)
        no_rerank = search.search("alpha", limit=3, rerank_top_n=None)
        assert len(no_rerank) == 3

    def test_rerank_with_noop_preserves_order(self, vault: Vault, index: Index) -> None:
        """NoOpReranker scores everything 1.0; stable sort preserves RRF order."""
        from memstem.core.rerank import NoOpReranker

        a = _make_memory(body="alpha first match", title="A", vault=vault)
        b = _make_memory(body="alpha second match", title="B", vault=vault)
        c = _make_memory(body="alpha third match", title="C", vault=vault)
        for m in (a, b, c):
            index.upsert(m)

        baseline = Search(vault=vault, index=index, embedder=None).search(
            "alpha", limit=3, rerank_top_n=None
        )
        with_noop = Search(vault=vault, index=index, embedder=None, reranker=NoOpReranker()).search(
            "alpha", limit=3, rerank_top_n=3
        )

        # Same memory IDs in the same order — NoOp + stable sort is identity.
        assert [r.memory.id for r in with_noop] == [r.memory.id for r in baseline]

    def test_rerank_promotes_stub_winner(self, vault: Vault, index: Index) -> None:
        """A stub that scores a low-RRF candidate high promotes it to rank 1."""
        from memstem.core.rerank import StubReranker

        # All three docs match "alpha" via BM25. RRF order is by tokenization;
        # we check rerank can override it regardless.
        a = _make_memory(body="alpha primary", title="A", vault=vault)
        b = _make_memory(body="alpha and bravo extra", title="B", vault=vault)
        c = _make_memory(body="alpha mention only", title="C", vault=vault)
        for m in (a, b, c):
            index.upsert(m)

        stub = StubReranker()
        # Drive `c` (likely lower-ranked by RRF given short body) to score 1.0
        # and the others to 0.0 — rerank must put `c` first.
        stub.set_default(0.0)
        stub.set_score("alpha", str(c.id), 1.0)

        search = Search(vault=vault, index=index, embedder=None, reranker=stub)
        results = search.search("alpha", limit=3, rerank_top_n=3)
        assert len(results) >= 1
        assert results[0].memory.id == c.id

    def test_rerank_only_touches_top_n(self, vault: Vault, index: Index) -> None:
        """Candidates beyond ``rerank_top_n`` keep their original RRF position."""
        from memstem.core.rerank import StubReranker

        a = _make_memory(body="alpha one", vault=vault)
        b = _make_memory(body="alpha two", vault=vault)
        c = _make_memory(body="alpha three", vault=vault)
        d = _make_memory(body="alpha four", vault=vault)
        for m in (a, b, c, d):
            index.upsert(m)

        # Rerank top-2 only: a stub that scores everything high will only
        # see the first two materialized candidates. The rest pass through.
        stub = StubReranker()
        stub.set_default(0.9)

        search = Search(vault=vault, index=index, embedder=None, reranker=stub)
        results = search.search("alpha", limit=4, rerank_top_n=2)
        assert len(results) == 4
        # Top-2 was reranked; the bottom-2 keeps relative RRF order. The
        # exact identity of the top-2 depends on RRF tokenization — what
        # matters is that we got 4 distinct results.
        ids = {r.memory.id for r in results}
        assert ids == {a.id, b.id, c.id, d.id}

    def test_rerank_zero_top_n_is_disabled(self, vault: Vault, index: Index) -> None:
        """``rerank_top_n=0`` is treated identically to ``None``."""
        from memstem.core.rerank import StubReranker

        a = _make_memory(body="alpha first", vault=vault)
        b = _make_memory(body="alpha second", vault=vault)
        for m in (a, b):
            index.upsert(m)

        # A stub that would invert the order, but rerank_top_n=0 should
        # skip the stage entirely.
        stub = StubReranker()
        stub.set_default(0.0)

        search = Search(vault=vault, index=index, embedder=None, reranker=stub)
        with_zero = search.search("alpha", limit=2, rerank_top_n=0)
        without = search.search("alpha", limit=2, rerank_top_n=None)
        assert [r.memory.id for r in with_zero] == [r.memory.id for r in without]


class TestSearchHyde:
    """ADR 0018: HyDE expands the query into a hypothetical passage for vec retrieval."""

    class _RecordingEmbedder:
        """Captures every text passed to ``embed()`` so tests can verify
        whether the HyDE expansion landed."""

        dimensions = 768

        def __init__(self) -> None:
            self.embedded: list[str] = []

        def embed(self, text: str) -> list[float]:
            self.embedded.append(text)
            return _fake_embedding(hash(text) % 10000)

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

    def test_hyde_disabled_uses_original_query_for_embedding(
        self, vault: Vault, index: Index
    ) -> None:
        from memstem.core.hyde import StubExpander

        a = _make_memory(body="alpha topic", vault=vault)
        index.upsert(a)
        index.upsert_vectors(str(a.id), ["c"], [_fake_embedding(1)])

        embedder = self._RecordingEmbedder()
        stub = StubExpander()
        stub.set_hypothesis("alpha topic question", "DIFFERENT KEYWORDS HERE")
        search = Search(
            vault=vault,
            index=index,
            embedder=embedder,  # type: ignore[arg-type]
            hyde=stub,
        )

        search.search("alpha topic question", limit=1, use_hyde=False)
        # Embedder must see the original query, not the stub's hypothesis.
        assert embedder.embedded == ["alpha topic question"]

    def test_hyde_enabled_uses_hypothesis_for_embedding(self, vault: Vault, index: Index) -> None:
        from memstem.core.hyde import StubExpander

        a = _make_memory(body="alpha topic", vault=vault)
        index.upsert(a)
        index.upsert_vectors(str(a.id), ["c"], [_fake_embedding(1)])

        embedder = self._RecordingEmbedder()
        stub = StubExpander()
        # Real-shaped: query is procedural, hypothesis names the
        # commands/files the user would expect.
        stub.set_hypothesis(
            "how do I send a Telegram message",
            "Use bash ~/scripts/tg-send 'message' to send via the relay bot.",
        )
        search = Search(
            vault=vault,
            index=index,
            embedder=embedder,  # type: ignore[arg-type]
            hyde=stub,
        )

        search.search("how do I send a Telegram message", limit=1, use_hyde=True)
        # The hypothesis is what gets embedded for vec retrieval.
        assert embedder.embedded == [
            "Use bash ~/scripts/tg-send 'message' to send via the relay bot."
        ]

    def test_hyde_skips_when_should_expand_rejects(self, vault: Vault, index: Index) -> None:
        """Short query → ``should_expand`` returns False → original used."""
        from memstem.core.hyde import StubExpander

        a = _make_memory(body="alpha", vault=vault)
        index.upsert(a)
        index.upsert_vectors(str(a.id), ["c"], [_fake_embedding(1)])

        embedder = self._RecordingEmbedder()
        stub = StubExpander()
        stub.set_default("MUST NOT BE USED")
        search = Search(
            vault=vault,
            index=index,
            embedder=embedder,  # type: ignore[arg-type]
            hyde=stub,
        )

        # Query has 2 tokens — under MIN_QUERY_TOKENS (3).
        search.search("alpha topic", limit=1, use_hyde=True)
        assert embedder.embedded == ["alpha topic"]

    def test_hyde_no_embedder_silently_skipped(self, vault: Vault, index: Index) -> None:
        """Without an embedder, HyDE has nothing to expand and never fires."""
        from memstem.core.hyde import StubExpander

        a = _make_memory(body="alpha topic body content", vault=vault)
        index.upsert(a)

        called = {"count": 0}

        class _CountingStub(StubExpander):
            def expand(self, query: str) -> str:
                called["count"] += 1
                return super().expand(query)

        stub = _CountingStub()
        stub.set_default("hypothesis")
        search = Search(vault=vault, index=index, embedder=None, hyde=stub)

        # No embedder → no vec retrieval → no HyDE call. BM25 still
        # works on the original query.
        results = search.search("alpha topic content", limit=1, use_hyde=True)
        assert called["count"] == 0
        assert len(results) >= 1

    def test_hyde_falls_back_when_expander_returns_empty(self, vault: Vault, index: Index) -> None:
        """If the expander returns ``""`` (LLM unreachable), original query is used."""
        from memstem.core.hyde import StubExpander

        a = _make_memory(body="alpha topic body", vault=vault)
        index.upsert(a)
        index.upsert_vectors(str(a.id), ["c"], [_fake_embedding(1)])

        embedder = self._RecordingEmbedder()
        # Stub default is empty → expansion returns ""
        stub = StubExpander()
        search = Search(
            vault=vault,
            index=index,
            embedder=embedder,  # type: ignore[arg-type]
            hyde=stub,
        )

        search.search("how do I look up the topic", limit=1, use_hyde=True)
        # Empty hypothesis → fall back to original query.
        assert embedder.embedded == ["how do I look up the topic"]


@pytest.mark.requires_ollama
class TestHybridRecallAgainstOllama:
    """Live integration: 20-doc corpus, verify hybrid > either signal alone."""

    def _seed_corpus(
        self, vault: Vault, index: Index, embedder: OllamaEmbedder
    ) -> dict[str, Memory]:
        corpus = {
            "cloudflare_decision": "Decided to use Cloudflare Registrar for new domains because at-cost pricing saves money.",
            "ollama_install": "Installed Ollama on the EC2 box for local embeddings via nomic-embed-text.",
            "merge_freeze": "Mobile team is cutting a release branch; we're freezing non-critical merges through Friday.",
            "feline_obs": "The cat sat on the mat and watched the rain fall outside.",
            "rug_obs": "A small feline rested on the rug while the storm passed.",
            "qcd_paper": "Quantum chromodynamics is the gauge theory describing the strong interaction.",
            "tunnel_notes": "Cloudflare Tunnel exposes local services at memstem.com without opening firewall ports.",
            "embedding_choice": "Picked nomic-embed-text over OpenAI text-embedding-3-small for offline use.",
            "vault_layout": "The canonical vault stores memories, skills, sessions, and daily logs as markdown.",
            "fts5_notes": "FTS5 is SQLite's full-text search engine; pairs with sqlite-vec for hybrid retrieval.",
            "rrf_def": "Reciprocal Rank Fusion blends two ranked lists by 1/(k+rank).",
            "skill_storage": "Skills live in their own folder with title, scope, and verification fields.",
            "person_brad": "Brad Besner runs TechPro Security and three related businesses.",
            "person_ari": "Ari is the existing OpenClaw assistant powering Brad's daily workflow.",
            "weather": "It rained all afternoon and the wind picked up around dusk.",
            "deploy_steps": "Run pytest, then push to main, then PM2 restart for the affected service.",
            "auth_arch": "OpenClaw agents use OAuth tokens from shared profiles; Claude Code has its own creds.",
            "twilio_voice": "Sarah voice runs on ConversationRelay over webhooks via Cloudflare tunnel.",
            "pricing_note": "Cloudflare Registrar charges at-cost; competitor pricing is roughly 2x.",
            "test_marker": "Custom pytest marker requires_ollama gates live integration tests.",
        }
        memories: dict[str, Memory] = {}
        for key, body in corpus.items():
            memory = _make_memory(body=body, title=key.replace("_", " "), vault=vault)
            index.upsert(memory)
            embeddings = embedder.embed_batch([body])
            index.upsert_vectors(str(memory.id), [body], embeddings)
            memories[key] = memory
        return memories

    def test_semantic_query_finds_synonym_match(self, vault: Vault, index: Index) -> None:
        with OllamaEmbedder() as embedder:
            memories = self._seed_corpus(vault, index, embedder)
            search = Search(vault=vault, index=index, embedder=embedder)
            # "feline" and "rain" only co-occur in feline_obs/rug_obs, but neither
            # uses the word "cat" in the query. Pure BM25 should miss; vec finds it.
            results = search.search("a cat resting while it rains", limit=3)

        result_ids = {r.memory.id for r in results}
        assert memories["feline_obs"].id in result_ids or memories["rug_obs"].id in result_ids

    def test_hybrid_outperforms_either_signal_alone(self, vault: Vault, index: Index) -> None:
        with OllamaEmbedder() as embedder:
            memories = self._seed_corpus(vault, index, embedder)
            search = Search(vault=vault, index=index, embedder=embedder)
            # Query has both a literal keyword ("Cloudflare") AND a semantic
            # angle ("save money on domains"). Hybrid should rank cloudflare_decision
            # (matches both) above tunnel_notes (keyword only) and pricing_note
            # (semantic only).
            results = search.search("Cloudflare saves money on domains", limit=3)

        top_ids = [r.memory.id for r in results]
        assert memories["cloudflare_decision"].id in top_ids


class TestImportanceRanking:
    """ADR 0008 Tier 1: ``final = rrf * (1 + alpha * importance)``.

    Importance is a tiebreaker layered on top of RRF. The boost should:
    1. Re-rank close ties so the higher-importance record wins.
    2. Never override a substantially-stronger relevance signal.
    3. Treat unset importance as a neutral 0.5 default (per ADR 0008).
    4. Default to alpha=0.2 in config but be tunable per-call.
    """

    def test_high_importance_breaks_close_ties(self, vault: Vault, index: Index) -> None:
        # Two records that BM25-tie on the query. With alpha > 0 the higher-
        # importance record must rank first.
        low = _make_memory(body="alpha topic", title="low", vault=vault, importance=0.2)
        high = _make_memory(body="alpha topic", title="high", vault=vault, importance=0.9)
        index.upsert(low)
        index.upsert(high)

        results = Search(vault=vault, index=index).search("alpha", limit=2, importance_weight=0.2)
        assert next(iter(r.memory.id for r in results)) == high.id

    def test_alpha_zero_disables_boost(self, vault: Vault, index: Index) -> None:
        # With alpha=0 the importance field has zero effect. The boost
        # factor (1 + alpha * importance) collapses to 1.0, so the
        # final score equals the bare RRF score.
        memory = _make_memory(body="alpha topic", vault=vault, importance=0.99)
        index.upsert(memory)
        results = Search(vault=vault, index=index).search("alpha", limit=1, importance_weight=0.0)
        # rrf == 1/(60+1), no boost applied → score == 1/61
        assert results[0].score == pytest.approx(1 / 61)

    def test_unrelated_record_does_not_surface_via_importance(
        self, vault: Vault, index: Index
    ) -> None:
        # Importance is a re-ranker over the candidate pool — it cannot
        # raise a memory that does NOT match the query at all into the
        # results. ADR 0008's guarantee that importance is a "tiebreaker,
        # not a forcing function" rests on this.
        relevant = _make_memory(body="alpha topic", vault=vault, importance=0.0)
        unrelated = _make_memory(
            body="entirely different content with no overlap", vault=vault, importance=1.0
        )
        index.upsert(relevant)
        index.upsert(unrelated)

        results = Search(vault=vault, index=index).search("alpha", limit=10, importance_weight=1.0)
        ids = {r.memory.id for r in results}
        assert relevant.id in ids
        assert unrelated.id not in ids

    def test_far_rank_gap_dominates_importance_boost(self, vault: Vault, index: Index) -> None:
        # Once the BM25 rank gap is large enough, no realistic importance
        # value can flip the order. With alpha=0.2 and the maximum
        # importance=1.0 (boost factor 1.2), a rank-1 record's
        # 1/(60+1)=0.0164 score outranks a rank-N record's
        # 1.2/(60+N) once N > 13.
        #
        # We seed 30 decoys (all with importance=0.0 to keep them out
        # of contention) plus a weak match (importance=1.0) past that
        # threshold. The strong record (importance=0.0) at rank 1 must
        # still win.
        strong = _make_memory(
            body=" ".join(["alphaword"] * 8),
            vault=vault,
            importance=0.0,
        )
        index.upsert(strong)
        for _ in range(30):
            decoy = _make_memory(body="alphaword decoy filler", vault=vault, importance=0.0)
            index.upsert(decoy)
        weak = _make_memory(body="alphaword brief mention", vault=vault, importance=1.0)
        index.upsert(weak)

        results = Search(vault=vault, index=index).search(
            "alphaword", limit=3, importance_weight=0.2
        )
        # The strong-relevance record should rank first; importance=1.0
        # on the weak match can't catch up across this rank gap at
        # alpha=0.2 because the multiplicative boost is bounded at 1.2x
        # while the rank-position gap drives the score difference past
        # that.
        assert results[0].memory.id == strong.id

    def test_missing_importance_treated_as_neutral_default(
        self, vault: Vault, index: Index
    ) -> None:
        # A record without an explicit ``importance`` field should be
        # scored as 0.5 (DEFAULT_IMPORTANCE), not 0.0. That way
        # un-annotated records aren't penalized for being un-annotated.
        unset = _make_memory(body="alpha topic", title="unset", vault=vault, importance=None)
        explicit_low = _make_memory(
            body="alpha topic", title="explicit-low", vault=vault, importance=0.1
        )
        index.upsert(unset)
        index.upsert(explicit_low)

        results = Search(vault=vault, index=index).search("alpha", limit=2, importance_weight=0.5)
        ids = [r.memory.id for r in results]
        assert ids[0] == unset.id
        assert ids[1] == explicit_low.id

    def test_importance_value_does_not_crash_on_none(self, vault: Vault, index: Index) -> None:
        # Sanity: a record with importance=None must not produce NaN /
        # raise / sort weirdly. It just gets the default 0.5 boost.
        from memstem.core.search import DEFAULT_IMPORTANCE, DEFAULT_IMPORTANCE_WEIGHT

        memory = _make_memory(body="alpha topic", title="t", vault=vault, importance=None)
        index.upsert(memory)
        results = Search(vault=vault, index=index).search("alpha", limit=1)
        assert len(results) == 1
        # The score should reflect the default boost: rrf * (1 + alpha * 0.5).
        # With one BM25 hit and no vec, rrf == 1/(60+1) == 1/61.
        expected = (1 / 61) * (1.0 + DEFAULT_IMPORTANCE_WEIGHT * DEFAULT_IMPORTANCE)
        assert results[0].score == pytest.approx(expected)

    def test_default_importance_weight_is_safe(self, vault: Vault, index: Index) -> None:
        # Calling Search.search() without an explicit importance_weight
        # uses DEFAULT_IMPORTANCE_WEIGHT (0.2) — a safe non-zero default
        # that doesn't break the v0.1 contract for un-annotated vaults.
        from memstem.core.search import DEFAULT_IMPORTANCE_WEIGHT

        memory = _make_memory(body="alpha topic", vault=vault, importance=1.0)
        index.upsert(memory)
        results = Search(vault=vault, index=index).search("alpha", limit=1)
        # rrf == 1/61, importance == 1.0 → expected = (1/61) * (1 + 0.2*1.0) = 1.2/61
        expected = (1 / 61) * (1.0 + DEFAULT_IMPORTANCE_WEIGHT * 1.0)
        assert results[0].score == pytest.approx(expected)

    def test_expired_records_still_excluded_with_importance(
        self, vault: Vault, index: Index
    ) -> None:
        # The valid_to filter must not be circumvented by a high
        # importance value. ADR 0011 PR-B + ADR 0008 cooperate.
        from datetime import timedelta

        past = datetime.now(tz=UTC) - timedelta(days=1)
        live = _make_memory(body="alpha live", vault=vault, importance=0.0)
        index.upsert(live)

        # Hand-build an expired record with importance=1.0
        meta = {
            "id": str(uuid4()),
            "type": "memory",
            "created": "2026-04-25T15:00:00+00:00",
            "updated": "2026-04-25T15:00:00+00:00",
            "source": "human",
            "title": "expired",
            "tags": [],
            "valid_to": past.isoformat(),
            "importance": 1.0,
        }
        fm = validate(meta)
        expired = Memory(frontmatter=fm, body="alpha expired", path=Path(f"memories/{fm.id}.md"))
        vault.write(expired)
        index.upsert(expired)

        results = Search(vault=vault, index=index).search("alpha", limit=10, importance_weight=0.5)
        ids = {r.memory.id for r in results}
        assert live.id in ids
        assert expired.id not in ids

    def test_importance_boost_is_multiplicative(self, vault: Vault, index: Index) -> None:
        # Concretely verify the formula: final = rrf * (1 + alpha * importance).
        # A record with importance=1.0 and alpha=0.2 should score exactly
        # 1.2x its bare RRF score.
        memory = _make_memory(body="alpha topic", vault=vault, importance=1.0)
        index.upsert(memory)
        results = Search(vault=vault, index=index).search("alpha", limit=1, importance_weight=0.2)
        expected = (1 / 61) * (1.0 + 0.2 * 1.0)
        assert results[0].score == pytest.approx(expected)


class TestSearchConfigImportance:
    """SearchConfig.importance_weight defaults and threading."""

    def test_default_importance_weight_is_0_2(self) -> None:
        # The documented ADR 0008 alpha is 0.2. Don't change this default
        # without intent — it's the contract every shipped vault relies on.
        from memstem.config import SearchConfig

        cfg = SearchConfig()
        assert cfg.importance_weight == pytest.approx(0.2)

    def test_importance_weight_round_trips_through_config(self) -> None:
        # The config field should serialize and deserialize cleanly so
        # users can persist a custom alpha in `_meta/config.yaml`.
        from memstem.config import SearchConfig

        cfg = SearchConfig(importance_weight=0.5)
        dumped = cfg.model_dump(mode="json")
        loaded = SearchConfig.model_validate(dumped)
        assert loaded.importance_weight == pytest.approx(0.5)


def _make_typed_memory(
    *,
    body: str,
    type_: str,
    vault: Vault,
    importance: float | None = None,
) -> Memory:
    """Helper: write a memory of the requested ``type_`` to the vault.

    Distillations and skills require a few extra fields; this hides
    that boilerplate so the test bodies stay focused on ranking.
    """
    metadata: dict[str, object] = {
        "id": str(uuid4()),
        "type": type_,
        "created": "2026-04-25T15:00:00+00:00",
        "updated": "2026-04-25T15:00:00+00:00",
        "source": "test",
        "title": f"item-{type_}",
        "tags": [],
    }
    if importance is not None:
        metadata["importance"] = importance
    if type_ == "skill":
        metadata["scope"] = "universal"
        metadata["verification"] = "verify by hand"
    fm: Frontmatter = validate(metadata)
    folder = {
        "memory": "memories",
        "skill": "skills",
        "session": "sessions",
        "daily": "daily",
        "distillation": "distillations",
        "project": "projects",
    }[type_]
    memory = Memory(frontmatter=fm, body=body, path=Path(f"{folder}/{fm.id}.md"))
    vault.write(memory)
    return memory


class TestTypeBiasRanking:
    """Per-type ranking policy: prefer curated/derived records over raw sessions.

    The default ``SearchConfig.type_bias`` mapping multiplies each
    materialized hit's score by a per-type weight. Derived/curated
    types (distillation, memory, skill, project) are mildly boosted;
    raw ``session`` records are mildly demoted. Tests below pin the
    intended ordering behaviour so the policy is visible and stable.
    """

    def test_distillation_outranks_session_at_equal_relevance(
        self, vault: Vault, index: Index
    ) -> None:
        """Two body-identical hits — one distillation, one session — must
        produce the distillation first under the default type bias.
        Without bias they'd tie on RRF and ordering would be arbitrary."""
        from memstem.config import DEFAULT_TYPE_BIAS

        sess = _make_typed_memory(body="alpha topic", type_="session", vault=vault)
        dist = _make_typed_memory(body="alpha topic", type_="distillation", vault=vault)
        index.upsert(sess)
        index.upsert(dist)
        results = Search(vault=vault, index=index).search(
            "alpha", limit=2, type_bias=dict(DEFAULT_TYPE_BIAS)
        )
        assert [r.memory.type.value for r in results] == ["distillation", "session"]

    def test_memory_outranks_session_at_equal_relevance(self, vault: Vault, index: Index) -> None:
        from memstem.config import DEFAULT_TYPE_BIAS

        sess = _make_typed_memory(body="alpha topic", type_="session", vault=vault)
        mem = _make_typed_memory(body="alpha topic", type_="memory", vault=vault)
        index.upsert(sess)
        index.upsert(mem)
        results = Search(vault=vault, index=index).search(
            "alpha", limit=2, type_bias=dict(DEFAULT_TYPE_BIAS)
        )
        assert [r.memory.type.value for r in results] == ["memory", "session"]

    def test_skill_outranks_session_at_equal_relevance(self, vault: Vault, index: Index) -> None:
        from memstem.config import DEFAULT_TYPE_BIAS

        sess = _make_typed_memory(body="alpha topic", type_="session", vault=vault)
        skill = _make_typed_memory(body="alpha topic", type_="skill", vault=vault)
        index.upsert(sess)
        index.upsert(skill)
        results = Search(vault=vault, index=index).search(
            "alpha", limit=2, type_bias=dict(DEFAULT_TYPE_BIAS)
        )
        assert [r.memory.type.value for r in results] == ["skill", "session"]

    def test_empty_bias_recovers_unbiased_behaviour(self, vault: Vault, index: Index) -> None:
        """Passing an empty dict (or ``None``) must fall back to the
        pre-policy behaviour exactly — score is RRF * importance only.
        This is the operator's escape hatch for shutting the policy off."""
        from memstem.core.search import DEFAULT_IMPORTANCE_WEIGHT

        mem = _make_typed_memory(body="alpha", type_="memory", vault=vault, importance=1.0)
        index.upsert(mem)
        results = Search(vault=vault, index=index).search("alpha", limit=1, type_bias={})
        # rrf=1/61, importance boost=1.2 → score=(1/61)*1.2; no extra
        # type_bias multiplier should be applied.
        expected = (1 / 61) * (1.0 + DEFAULT_IMPORTANCE_WEIGHT * 1.0)
        assert results[0].score == pytest.approx(expected)

    def test_unlisted_type_treated_as_neutral(self, vault: Vault, index: Index) -> None:
        """A type not present in the bias mapping must score with weight
        ``1.0`` — this guards against a future MemoryType being added
        without a matching default and silently zeroing its results."""
        # Use an empty bias plus a hand-typed entry only for "memory":
        bias = {"memory": 1.5}
        sess = _make_typed_memory(body="alpha", type_="session", vault=vault)
        mem = _make_typed_memory(body="alpha", type_="memory", vault=vault)
        index.upsert(sess)
        index.upsert(mem)
        results = Search(vault=vault, index=index).search("alpha", limit=2, type_bias=bias)
        # memory boosted 1.5x, session at neutral 1.0 — memory wins.
        assert results[0].memory.id == mem.id
        # And the session result is still in the list (neutral, not zero):
        assert {r.memory.id for r in results} == {mem.id, sess.id}

    def test_default_bias_is_bounded(self) -> None:
        """The bias is a tiebreaker, not a forcing function: the worst
        case ratio (best-boosted ÷ worst-demoted) must stay small enough
        that a clearly-better RRF rank still wins. A bounded multiplier
        guarantees the policy can't silently drop recall.

        Concretely: with the shipped defaults, the ratio
        ``max_boost / min_boost`` is ~1.29x. RRF scores between rank 1
        and rank N differ by ``(60+N)/(60+1)``, so once the rank gap
        exceeds ~17 the relevance signal wins regardless of bias. Pin
        both bounds so this property is explicit and a future bias
        tweak is forced to acknowledge it.
        """
        from memstem.config import DEFAULT_TYPE_BIAS

        max_boost = max(DEFAULT_TYPE_BIAS.values())
        min_boost = min(DEFAULT_TYPE_BIAS.values())
        assert max_boost <= 1.20, "default type_bias is too aggressive — would override relevance"
        assert min_boost >= 0.80, "default type_bias is too aggressive in the other direction"
        # Worst-case rank-gap break-even point: solve
        # max_boost/(60+1) == min_boost/(60+N) for N.
        rank_breakeven = max_boost * 61 / min_boost - 60
        assert rank_breakeven < 30, (
            f"default type_bias requires a rank gap of {rank_breakeven:.0f} "
            f"to dominate; that's wider than typical retrieval depth"
        )

    def test_apply_type_bias_is_multiplicative(self, vault: Vault, index: Index) -> None:
        """Concretely verify the formula: ``final = score * type_bias[type]``.
        A session record (default bias 0.85) at RRF score X should land
        at exactly X * 0.85 in the materialized output."""
        from memstem.config import DEFAULT_TYPE_BIAS
        from memstem.core.search import DEFAULT_IMPORTANCE_WEIGHT

        sess = _make_typed_memory(body="alpha", type_="session", vault=vault)
        index.upsert(sess)
        results = Search(vault=vault, index=index).search(
            "alpha",
            limit=1,
            type_bias=dict(DEFAULT_TYPE_BIAS),
        )
        # rrf=1/61, importance=DEFAULT (0.5), session bias=0.85.
        bias = DEFAULT_TYPE_BIAS["session"]
        expected = (1 / 61) * (1.0 + DEFAULT_IMPORTANCE_WEIGHT * 0.5) * bias
        assert results[0].score == pytest.approx(expected)


class TestSearchConfigTypeBias:
    """SearchConfig.type_bias defaults and threading."""

    def test_default_bias_prefers_distillation_over_session(self) -> None:
        """The shipped default mapping must encode the documented
        policy: distillations win, sessions lose."""
        from memstem.config import DEFAULT_TYPE_BIAS, SearchConfig

        cfg = SearchConfig()
        assert cfg.type_bias["distillation"] > cfg.type_bias["session"]
        assert cfg.type_bias["memory"] > cfg.type_bias["session"]
        assert cfg.type_bias["skill"] > cfg.type_bias["session"]
        # And the default literal isn't accidentally shared between
        # instances — mutating one mustn't bleed into the next.
        cfg.type_bias["session"] = 0.5
        fresh = SearchConfig()
        assert fresh.type_bias["session"] == DEFAULT_TYPE_BIAS["session"]

    def test_type_bias_round_trips_through_config(self) -> None:
        """Operators must be able to persist a custom mapping in
        ``_meta/config.yaml`` and have it survive load/dump."""
        from memstem.config import SearchConfig

        cfg = SearchConfig(type_bias={"distillation": 1.5, "session": 0.5})
        dumped = cfg.model_dump(mode="json")
        loaded = SearchConfig.model_validate(dumped)
        assert loaded.type_bias["distillation"] == pytest.approx(1.5)
        assert loaded.type_bias["session"] == pytest.approx(0.5)


class TestSearchDegradationFlag:
    """ADR 0032 — an embedder failure that forces the BM25 fallback must be
    visible in the outcome, not just a log line."""

    class _BoomEmbedder:
        """Embedder that always fails, like a 401 from a stale key."""

        def embed(self, text: str) -> list[float]:
            raise RuntimeError("OpenAI request failed: 401 Unauthorized")

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

    class _OkEmbedder:
        query_instruction = None

        def __init__(self, vec: list[float]) -> None:
            self._vec = vec

        def embed(self, text: str) -> list[float]:
            return self._vec

        def embed_query(self, text: str) -> list[float]:
            return self.embed(text)

    def test_embedder_failure_sets_degraded(
        self, vault: Vault, index: Index, caplog: pytest.LogCaptureFixture
    ) -> None:
        m = _make_memory(body="cloudflare tunnel notes", vault=vault)
        index.upsert(m)

        search = Search(vault=vault, index=index, embedder=self._BoomEmbedder())  # type: ignore[arg-type]
        import logging

        with caplog.at_level(logging.WARNING, logger="memstem.core.search"):
            outcome = search.search_with_status("cloudflare")

        assert isinstance(outcome, SearchOutcome)
        assert outcome.degraded is True
        assert outcome.degraded_reason is not None
        assert "401" in outcome.degraded_reason
        assert "RuntimeError" in outcome.degraded_reason
        # BM25 results still come back — degraded, not dead.
        assert [str(r.memory.id) for r in outcome.results] == [str(m.id)]
        # The pre-existing log warning is preserved.
        assert "vec query failed; falling back to BM25" in caplog.text

    def test_no_embedder_is_not_degraded(self, vault: Vault, index: Index) -> None:
        """BM25-only is the *normal* mode for embedder-less vaults."""
        m = _make_memory(body="cloudflare tunnel notes", vault=vault)
        index.upsert(m)
        outcome = Search(vault=vault, index=index, embedder=None).search_with_status("cloudflare")
        assert outcome.degraded is False
        assert outcome.degraded_reason is None
        assert len(outcome.results) == 1

    def test_healthy_embedder_is_not_degraded(self, vault: Vault, index: Index) -> None:
        m = _make_memory(body="cloudflare tunnel notes", vault=vault)
        index.upsert(m)
        query_vec = _fake_embedding(1)
        index.upsert_vectors(str(m.id), ["c"], [query_vec])
        search = Search(vault=vault, index=index, embedder=self._OkEmbedder(query_vec))  # type: ignore[arg-type]
        outcome = search.search_with_status("cloudflare")
        assert outcome.degraded is False
        assert outcome.degraded_reason is None
        assert outcome.results

    def test_search_keeps_list_shape(self, vault: Vault, index: Index) -> None:
        """The historical ``search()`` API still returns a plain list."""
        m = _make_memory(body="cloudflare tunnel notes", vault=vault)
        index.upsert(m)
        search = Search(vault=vault, index=index, embedder=self._BoomEmbedder())  # type: ignore[arg-type]
        results = search.search("cloudflare")
        assert isinstance(results, list)
        assert all(isinstance(r, Result) for r in results)


class TestSearchConcurrency:
    """Search must not queue behind writers holding Index.lock (ADR 0035)."""

    def test_search_completes_while_writer_lock_held(self, vault: Vault, index: Index) -> None:
        for body in ("tunnel deploy alpha", "tunnel deploy beta", "unrelated"):
            index.upsert(_make_memory(body=body, vault=vault))
        search = Search(vault=vault, index=index, embedder=None)

        import threading

        done = threading.Event()
        hits: list[list[Result]] = []

        def run_search() -> None:
            hits.append(search.search("tunnel", limit=2))
            done.set()

        with index.lock:  # bulk ingest owns the shared connection
            t = threading.Thread(target=run_search)
            t.start()
            finished = done.wait(timeout=5.0)
        t.join(timeout=5.0)
        assert finished, "search blocked behind the writer lock"
        assert len(hits[0]) == 2

    def test_search_tracks_in_flight_counter(self, vault: Vault, index: Index) -> None:
        index.upsert(_make_memory(body="counter probe", vault=vault))
        search = Search(vault=vault, index=index, embedder=None)
        assert index.searches_in_flight == 0
        search.search("probe", limit=1)
        # Counter always returns to zero after the call, success or not.
        assert index.searches_in_flight == 0


class TestSemanticDeadline:
    """ADR 0048: an overrunning semantic leg degrades to keyword-only results."""

    class _Embedder:
        def __init__(self, vec: list[float], delay: float = 0.0) -> None:
            self._vec = vec
            self._delay = delay

        def embed_query(self, text: str) -> list[float]:
            import time

            time.sleep(self._delay)
            return self._vec

    def _emb(self, vec: list[float], delay: float = 0.0) -> Any:
        return self._Embedder(vec, delay)

    def _seed(self, vault: Vault, index: Index) -> tuple[Memory, list[float]]:
        m = _make_memory(body="cloudflare tunnel notes", vault=vault)
        index.upsert(m)
        vec = _fake_embedding(7)
        index.upsert_vectors(str(m.id), ["c"], [vec])
        return m, vec

    def test_fast_leg_is_unchanged(self, vault: Vault, index: Index) -> None:
        m, vec = self._seed(vault, index)
        search = Search(vault=vault, index=index, embedder=self._emb(vec), semantic_timeout=5.0)
        outcome = search.search_with_status("cloudflare")
        assert outcome.degraded is False
        assert [str(r.memory.id) for r in outcome.results] == [str(m.id)]
        assert outcome.results[0].vec_rank == 1

    def test_slow_embed_returns_keyword_results_at_deadline(
        self, vault: Vault, index: Index
    ) -> None:
        import time

        m, vec = self._seed(vault, index)
        search = Search(
            vault=vault,
            index=index,
            embedder=self._emb(vec, delay=2.0),
            semantic_timeout=0.3,
        )
        t0 = time.monotonic()
        outcome = search.search_with_status("cloudflare")
        assert time.monotonic() - t0 < 1.5
        assert outcome.degraded is True
        assert outcome.degraded_reason == "semantic search exceeded 0.3s; keyword-only results"
        assert [str(r.memory.id) for r in outcome.results] == [str(m.id)]
        assert outcome.results[0].vec_rank is None

    def test_stuck_vector_scan_is_interrupted(
        self, vault: Vault, index: Index, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scan that never finishes on its own is interrupted, not leaked."""
        import sqlite3
        import threading
        import time

        m, vec = self._seed(vault, index)
        search = Search(vault=vault, index=index, embedder=self._emb(vec), semantic_timeout=0.3)
        done = threading.Event()
        seen: list[BaseException] = []
        conns: list[object] = []

        def stuck_query_vec(embedding: Any, *, limit: int, types: Any, db: Any) -> list[VecHit]:
            conns.append(db)
            try:
                db.execute(
                    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
                    "SELECT count(*) FROM c"
                ).fetchone()
            except BaseException as exc:
                seen.append(exc)
                raise
            finally:
                done.set()
            return []

        monkeypatch.setattr(search, "query_vec", stuck_query_vec)
        outcome = search.search_with_status("cloudflare")
        assert outcome.degraded is True
        assert [str(r.memory.id) for r in outcome.results] == [str(m.id)]
        assert done.wait(2.0), "abandoned scan was not interrupted"
        assert isinstance(seen[0], sqlite3.OperationalError)
        assert "interrupt" in str(seen[0])
        # The scan ran on its own reader, not the caller's connection.
        assert conns[0] is not None and conns[0] is not index.db

        # The next search is healthy again: interrupted reader was not re-pooled.
        monkeypatch.undo()
        time.sleep(0.05)
        healthy = search.search_with_status("cloudflare")
        assert healthy.degraded is False
        assert healthy.results[0].vec_rank == 1

    def test_no_timeout_keeps_inline_path(self, vault: Vault, index: Index) -> None:
        _, vec = self._seed(vault, index)
        search = Search(vault=vault, index=index, embedder=self._emb(vec))
        assert search.semantic_timeout is None
        assert search.search_with_status("cloudflare").degraded is False
        assert search._semantic_pool is None

    def test_config_default_is_fifteen_seconds(self) -> None:
        from memstem.config import SearchConfig

        assert SearchConfig().semantic_timeout_seconds == 15.0
        assert SearchConfig(semantic_timeout_seconds=None).semantic_timeout_seconds is None
