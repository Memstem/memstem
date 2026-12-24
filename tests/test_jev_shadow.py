"""Tests for shadow-mode Jev reranking (ADR 0044)."""

from __future__ import annotations

import json
import random
import sqlite3
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from memstem.config import JevShadowConfig
from memstem.core.frontmatter import validate
from memstem.core.index import Index
from memstem.core.jev_shadow import (
    QUESTION,
    QUESTION_PREFER_RECENT,
    UNKNOWN_COST_RESERVE_USD,
    Candidate,
    JevShadow,
    ShadowSettings,
    ShadowStore,
    build_jev_shadow,
    build_request,
    parse_scores,
    rerank_order,
    select_passages,
    words,
)
from memstem.core.masking import mask_text
from memstem.core.search import Search
from memstem.core.storage import Memory, Vault


def _reference_excerpt(query: str, body: str, budget: int) -> str:
    """The pilot's selector (memstem.eval.jev_trial.excerpt, passages mode)."""
    if len(body) <= budget:
        return body[:budget]
    width = max(100, budget // 3 - 25)
    chunks = [(start, body[start : start + width]) for start in range(0, len(body), width)]
    query_words = words(query)
    selected = sorted(chunks, key=lambda x: (-len(words(x[1]) & query_words), x[0]))[:3]
    return "\n[…]\n".join(part for _, part in sorted(selected))[:budget]


def _answer(score: float) -> dict[str, Any]:
    # Probabilities whose expectation equals ``score`` (0..3).
    low = int(score) if score < 3 else 2
    frac = score - low
    probs = {str(k): 0.0 for k in range(4)}
    probs[str(low)] = 1 - frac
    probs[str(low + 1)] = frac
    return {"type": "score", "score": score, "confidence": 0.9, "probabilities": probs}


def _memory(title: str, body: str) -> Memory:
    fm = validate(
        {
            "id": str(uuid4()),
            "type": "memory",
            "created": "2026-09-01T00:00:00+00:00",
            "updated": "2026-09-02T00:00:00+00:00",
            "source": "human",
            "title": title,
            "tags": [],
        }
    )
    return Memory(frontmatter=fm, body=body, path=Path(f"memories/{fm.id}.md"))


class _Hit:
    def __init__(self, memory: Memory) -> None:
        self.memory = memory


class _Outcome:
    def __init__(self, results: list[_Hit], degraded: bool = False) -> None:
        self.results = results
        self.degraded = degraded


class TestSelectPassages:
    def test_matches_pilot_selector(self) -> None:
        rng = random.Random(7)
        vocab = [
            "memstem", "jev", "rerank", "gateway", "stop-sign", "warehouse", "pm2", "crm",
            "quote", "template", "the", "and", "atlas", "deploy", "rollback", "ß", "naïve",
        ]  # fmt: skip
        mismatches = 0
        for trial in range(300):
            body = " ".join(rng.choice(vocab) for _ in range(rng.randint(50, 3000)))
            body = body.replace(" ", rng.choice([" ", "\n", ", "]), rng.randint(0, 40))
            query = " ".join(rng.sample(vocab, 4))
            for budget in (1600, 1200, 379):
                mismatches += select_passages(query, body, budget) != _reference_excerpt(
                    query, body, budget
                )
            assert trial >= 0
        # Only words cut by a window edge may differ (fragment coincidences).
        assert mismatches <= 3

    def test_short_body_returned_whole(self) -> None:
        assert select_passages("anything", "short body", 1600) == "short body"

    def test_prefers_windows_with_query_words(self) -> None:
        filler = "lorem ipsum " * 400
        body = filler + " jev rerank shadow " + filler
        out = select_passages("jev rerank shadow", body, 600)
        assert "jev rerank shadow" in out


class TestRedaction:
    @pytest.mark.parametrize(
        "shape",
        [
            "DB_PASSWORD={}",
            "STRIPE_API_KEY={}",
            "**Password:** {}",
            '{{"password": "{}"}}',
            "Authorization: Bearer {}",
            "Password:\n{}",
            "postgres://app:{}@db.example.test/app",
        ],
    )
    def test_nothing_sent_contains_a_credential(self, shape: str) -> None:
        secret = "TOPSECRETVALUE9xyz"
        text = shape.format(secret)
        filler = "jev shadow notes " * 200
        payload, _, _ = build_request(
            f"jev shadow {text}",
            "2026-09-26",
            [
                Candidate(
                    id="m1", title=f"jev {text}", updated="u", body=f"{filler}{text}\n{filler}"
                )
            ],
            model="m",
            excerpt_chars=100_000,
            request_byte_limit=1_000_000,
            seed="s",
        )
        assert "TOPSECRET" not in json.dumps(payload)

    def test_common_secret_shapes(self) -> None:
        text = (
            "tsql -S host -U dbuser -P 'hunter22x' -D db\n"
            "password: s3cretvalue\napi_key=abcd1234efgh\n"
            "https://user:pa55word@example.com/x\nsk-or-v1-" + "a" * 30
        )
        out = mask_text(text)
        for secret in ("hunter22x", "s3cretvalue", "abcd1234efgh", "pa55word", "a" * 30):
            assert secret not in out

    def test_secret_straddling_window_edge_is_redacted(self) -> None:
        # Put the secret right at the edge of the only matching window.
        pad = "x " * 300
        body = pad + "jev shadow password: TOPSECRETVALUE9 " + pad * 5
        cands = [Candidate(id="m1", title="t", updated="u", body=body)]
        for budget in (1600, 900, 400, 200):
            payload, _, _ = build_request(
                "jev shadow",
                "2026-09-26",
                cands,
                model="m",
                excerpt_chars=budget,
                request_byte_limit=100_000,
                seed="s",
            )
            text = json.dumps(payload)
            assert "TOPSECRETVALUE9" not in text
            assert "OPSECRETVALUE9" not in text

    def test_titles_redacted(self) -> None:
        cands = [Candidate(id="m1", title="password=abc123456", updated="u", body="b")]
        payload, _, _ = build_request(
            "q", "now", cands, model="m", excerpt_chars=1600, request_byte_limit=30_000, seed="s"
        )
        assert "abc123456" not in json.dumps(payload)


class TestBuildRequest:
    def test_opaque_shuffled_ids_and_mapping(self) -> None:
        cands = [
            Candidate(id=f"mem-{i}", title=f"T{i}", updated="u", body=f"b{i}") for i in range(5)
        ]
        payload, mapping, budget = build_request(
            "q", "now", cands, model="m", excerpt_chars=1600, request_byte_limit=30_000, seed="s"
        )
        assert sorted(mapping) == sorted(c.id for c in cands)
        assert set(payload["state"]["documents"]) == {f"d{i}" for i in range(5)}
        assert "mem-" not in json.dumps(payload)
        for i, cid in enumerate(mapping):
            assert payload["state"]["documents"][f"d{i}"]["title"] == "T" + cid.split("-")[1]
        assert budget == 1600

    def test_shrinks_budget_to_fit(self) -> None:
        cands = [
            Candidate(id=str(i), title="t", updated="u", body="jev " * 5000) for i in range(20)
        ]
        payload, _, budget = build_request(
            "jev", "now", cands, model="m", excerpt_chars=1600, request_byte_limit=30_000, seed="s"
        )
        assert budget < 1600
        assert len(json.dumps(payload).encode()) <= 30_000

    def test_impossible_limit_raises(self) -> None:
        cands = [Candidate(id="1", title="t " * 2500, updated="u", body="b")]
        with pytest.raises(ValueError):
            build_request(
                "q", "now", cands, model="m", excerpt_chars=1600, request_byte_limit=1_000, seed="s"
            )


class TestParseScores:
    def test_valid(self) -> None:
        response = {"answers": {"d0": _answer(3.0), "d1": _answer(1.5)}}
        assert parse_scores(response, ["a", "b"]) == {"a": 1.0, "b": 0.5}

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda r: r["answers"].pop("d1"),
            lambda r: r["answers"]["d0"].update(score=True),
            lambda r: r["answers"]["d0"].update(score=3.5),
            lambda r: r["answers"]["d0"].update(type="classify"),
            lambda r: r["answers"]["d0"]["probabilities"].pop("3"),
            lambda r: r["answers"]["d0"].update(confidence=1.5),
        ],
    )
    def test_invalid(self, mutate: Any) -> None:
        response = {"answers": {"d0": _answer(3.0), "d1": _answer(1.5)}}
        mutate(response)
        with pytest.raises(ValueError):
            parse_scores(response, ["a", "b"])

    def test_rerank_order_ties_keep_pool_order(self) -> None:
        assert rerank_order(["a", "b", "c"], {"a": 0.5, "b": 1.0, "c": 0.5}) == ["b", "a", "c"]

    def test_score_probability_disagreement_is_tolerated(self) -> None:
        # ADR 0047: a valid in-range score whose probabilities point elsewhere
        # is used rather than failing the whole batch.
        response = {"answers": {"d0": _answer(3.0), "d1": _answer(1.5)}}
        response["answers"]["d0"]["score"] = 2.5
        assert parse_scores(response, ["a", "b"])["a"] == pytest.approx(2.5 / 3)


class TestShadowStoreMigration:
    def test_adds_mode_column_to_old_ledger(self, tmp_path: Path) -> None:
        path = tmp_path / "_meta" / "jev-shadow.db"
        path.parent.mkdir()
        db = sqlite3.connect(path)
        db.executescript(
            "CREATE TABLE shadow_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
            " day TEXT NOT NULL, client TEXT NOT NULL, query TEXT NOT NULL,"
            " served_limit INTEGER NOT NULL, status TEXT NOT NULL, served_ids TEXT NOT NULL,"
            " cost_usd REAL NOT NULL DEFAULT 0, cost_known INTEGER NOT NULL DEFAULT 1);"
            "INSERT INTO shadow_runs (ts, day, client, query, served_limit, status, served_ids)"
            " VALUES ('t', '2026-09-26', 'mcp', 'q', 10, 'ok', '[]');"
        )
        db.commit()
        db.close()
        store = ShadowStore(path)
        db = sqlite3.connect(store.path)
        assert db.execute("SELECT mode FROM shadow_runs").fetchone() == ("shadow",)
        assert db.execute("SELECT variant FROM shadow_runs").fetchone() == ("base",)
        store.record(
            {
                "ts": "t",
                "day": "d",
                "client": "http",
                "query": "q",
                "served_limit": 5,
                "status": "ok",
                "served_ids": "[]",
                "mode": "served",
            }
        )
        assert [r[0] for r in db.execute("SELECT mode FROM shadow_runs ORDER BY id")] == [
            "shadow",
            "served",
        ]


def _transport(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _shadow(tmp_path: Path, handler: Any, **settings: Any) -> JevShadow:
    return JevShadow(
        ShadowSettings(**settings),
        api_key="test-key",
        store=ShadowStore(tmp_path / "_meta" / "jev-shadow.db"),
        client=_transport(handler),
    )


def _ok_handler(seen: list[dict[str, Any]]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append({"payload": payload, "auth": request.headers["authorization"]})
        docs = payload["state"]["documents"]
        answers = {
            key: _answer(3.0 if "winner" in doc["body"] else 0.0) for key, doc in docs.items()
        }
        return httpx.Response(
            200,
            json={"answers": answers, "model": "typesafe/jev-1.13-test", "usage": {"cost": 0.0004}},
        )

    return handler


def _rows(shadow: JevShadow) -> list[dict[str, Any]]:
    db = sqlite3.connect(shadow.store.path)
    db.row_factory = sqlite3.Row
    return [dict(r) for r in db.execute("SELECT * FROM shadow_runs ORDER BY id")]


class TestJevShadowRun:
    def _job_args(self) -> dict[str, Any]:
        served = [_Hit(_memory(f"served {i}", f"plain body {i}")) for i in range(3)]
        winner = _Hit(_memory("pool winner", "this is the winner body"))
        # The search's materialized candidates: served hits plus next-best.
        candidates = [served[0], served[1], winner, served[2]]
        return {"served": served, "winner": winner, "candidates": candidates}

    def _submit(self, shadow: JevShadow, a: dict[str, Any], **overrides: Any) -> bool:
        kwargs: dict[str, Any] = {
            "client": "mcp",
            "query": "which is the winner",
            "limit": 3,
            "served": a["served"],
            "candidates": a["candidates"],
            "degraded": False,
        }
        kwargs.update(overrides)
        return shadow.submit(**kwargs)

    def test_success_records_would_be_order(self, tmp_path: Path) -> None:
        seen: list[dict[str, Any]] = []
        shadow = _shadow(tmp_path, _ok_handler(seen))
        a = self._job_args()
        assert self._submit(shadow, a)
        shadow.drain()
        (row,) = _rows(shadow)
        assert row["status"] == "ok"
        pool_ids = json.loads(row["pool_ids"])
        # Pool = served hits in served order, then the next-best candidates.
        assert pool_ids[:3] == [str(h.memory.id) for h in a["served"]]
        assert pool_ids[3] == str(a["winner"].memory.id)
        assert json.loads(row["jev_order"])[0] == str(a["winner"].memory.id)
        assert json.loads(row["served_ids"]) == [str(h.memory.id) for h in a["served"]]
        assert row["cost_usd"] == pytest.approx(0.0004)
        assert row["model"] == "typesafe/jev-1.13-test"
        assert seen[0]["auth"] == "Bearer test-key"
        assert row["prep_ms"] is not None and row["api_ms"] is not None
        assert stat.S_IMODE(shadow.store.path.stat().st_mode) == 0o600

    def test_pool_capped_at_pool_size(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), pool_size=5)
        served = [_Hit(_memory(f"s{i}", "body")) for i in range(3)]
        extra = [_Hit(_memory(f"e{i}", "body")) for i in range(10)]
        row = shadow.run(_job({"served": served, "candidates": served + extra}))
        assert row["n_candidates"] == 5

    def test_waits_for_in_flight_searches(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), idle_wait_seconds=5.0)
        calls = iter([2, 1, 0])
        row = shadow.run(_job(self._job_args(), busy=lambda: next(calls, 0)))
        assert row["status"] == "ok" and row["wait_ms"] >= 90

    def test_idle_wait_is_bounded(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), idle_wait_seconds=0.2)
        row = shadow.run(_job(self._job_args(), busy=lambda: 1))
        assert row["status"] == "ok" and 150 <= row["wait_ms"] < 2000

    def test_timeout_records_error_and_reserve(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        shadow = _shadow(tmp_path, handler)
        self._submit(shadow, self._job_args())
        shadow.drain()
        (row,) = _rows(shadow)
        assert row["status"] == "error" and "ReadTimeout" in row["error"]
        assert row["cost_usd"] == UNKNOWN_COST_RESERVE_USD and row["cost_known"] == 0
        assert row["jev_order"] is None

    def test_invalid_response_is_error(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, lambda r: httpx.Response(200, json={"answers": {}}))
        row = shadow.run(_job(self._job_args()))
        assert row["status"] == "error" and "ValueError" in row["error"]

    def test_budget_exhausted_skips_call(self, tmp_path: Path) -> None:
        seen: list[dict[str, Any]] = []
        shadow = _shadow(tmp_path, _ok_handler(seen), daily_budget_usd=0.001)
        row = shadow.run(_job(self._job_args()))
        assert row["status"] == "budget_skipped" and not seen

    def test_empty_served_not_queued(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]))
        assert not self._submit(shadow, self._job_args(), served=[])

    @pytest.mark.parametrize(
        ("query", "limit", "types"),
        [
            ("memstem watchdog liveness probe", 1, ["__watchdog__"]),
            ("normal question here", 10, ["__watchdog__"]),
            ("normal question here", 2, None),
            ("what is the router admin password", 10, None),
            ("   ", 10, None),
        ],
    )
    def test_filters(self, tmp_path: Path, query: str, limit: int, types: Any) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]))
        assert not shadow.wants(query, limit, types)

    def test_sampling(self, tmp_path: Path) -> None:
        assert not _shadow(tmp_path, _ok_handler([]), sample_rate=0.0).wants("q words", 10, None)
        assert _shadow(tmp_path, _ok_handler([])).wants("q words", 10, None)

    def test_full_queue_drops_without_blocking(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), queue_size=1)
        shadow._worker = _AliveThread()  # type: ignore[assignment]  # worker never drains
        a = self._job_args()
        assert self._submit(shadow, a)
        assert not self._submit(shadow, a)
        assert shadow.dropped == 1


class TestJevServe:
    """ADR 0047: inline rerank returns Jev's order, or None on any failure."""

    def _args(self) -> dict[str, Any]:
        served = [_Hit(_memory(f"served {i}", f"plain body {i}")) for i in range(3)]
        winner = _Hit(_memory("pool winner", "this is the winner body"))
        return {
            "client": "http",
            "query": "which is the winner",
            "limit": 3,
            "served": served,
            "candidates": [served[0], served[1], winner, served[2]],
            "degraded": False,
        }

    def test_returns_jev_order_truncated_to_limit(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), serve=True)
        a = self._args()
        out = shadow.serve(**a)
        assert out is not None and len(out) == 3
        assert out[0].memory.frontmatter.title == "pool winner"
        assert [r.memory.id for r in out[1:]] == [r.memory.id for r in a["served"][:2]]
        (row,) = _rows(shadow)
        assert row["mode"] == "served" and row["status"] == "ok"
        assert json.loads(row["served_ids"]) == [str(r.memory.id) for r in a["served"]]
        assert row["wait_ms"] == 0 or row["wait_ms"] < 50

    def test_limit_above_pool_size_keeps_the_rest_of_the_normal_order(self, tmp_path: Path) -> None:
        # A limit-30 search with pool_size 20 used to come back with only 20 hits.
        served = [_Hit(_memory(f"served {i}", f"plain body {i}")) for i in range(7)]
        served[3] = _Hit(_memory("pool winner", "this is the winner body"))
        shadow = _shadow(tmp_path, _ok_handler([]), serve=True, pool_size=5)
        out = shadow.serve(
            client="mcp",
            query="which is the winner",
            limit=7,
            served=served,
            candidates=served,
            degraded=False,
        )
        assert out is not None and len(out) == 7
        assert out[0].memory.frontmatter.title == "pool winner"
        assert len({r.memory.id for r in out}) == 7
        assert [r.memory.id for r in out[5:]] == [r.memory.id for r in served[5:]]
        (row,) = _rows(shadow)
        assert len(json.loads(row["pool_ids"])) == 5

    def test_timeout_returns_none_and_logs(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow")

        shadow = _shadow(tmp_path, handler, serve=True)
        assert shadow.serve(**self._args()) is None
        (row,) = _rows(shadow)
        assert row["mode"] == "served" and row["status"] == "error"
        assert row["error"].startswith("ReadTimeout")

    def test_budget_stop_returns_none(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), serve=True, daily_budget_usd=0.0)
        assert shadow.serve(**self._args()) is None
        (row,) = _rows(shadow)
        assert row["status"] == "budget_skipped"

    def test_empty_served_returns_none(self, tmp_path: Path) -> None:
        shadow = _shadow(tmp_path, _ok_handler([]), serve=True)
        a = self._args()
        a["served"] = []
        assert shadow.serve(**a) is None and _rows(shadow) == []


class TestPreferRecent:
    """ADR 0054: opt-in stale-if-contradicted prompt + content dates."""

    def _args(self, served: list[_Hit]) -> dict[str, Any]:
        return {
            "client": "http",
            "query": "which is the winner",
            "limit": 3,
            "served": served,
            "candidates": served,
            "degraded": False,
        }

    def _distillation_hit(self) -> _Hit:
        fm = validate(
            {
                "id": str(uuid4()),
                "type": "distillation",
                "created": "2026-10-20T00:00:00+00:00",
                "updated": "2026-10-20T00:00:00+00:00",
                "source": "hygiene-worker",
                "title": "digest",
                "tags": [],
                "provenance": {
                    "source": "hygiene-worker",
                    "source_updated": "2026-06-01T00:00:00+00:00",
                },
            }
        )
        return _Hit(Memory(frontmatter=fm, body="winner digest", path=Path(f"d/{fm.id}.md")))

    def _documents(self, seen: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(seen[0]["payload"]["state"]["documents"].values())

    def test_default_keeps_base_prompt_and_file_date(self, tmp_path: Path) -> None:
        seen: list[dict[str, Any]] = []
        shadow = _shadow(tmp_path, _ok_handler(seen), serve=True)
        hits = [self._distillation_hit()] + [_Hit(_memory(f"m{i}", f"body {i}")) for i in range(2)]
        assert shadow.serve(**self._args(hits)) is not None
        questions = seen[0]["payload"]["questions"]
        for key, q in questions.items():
            assert q["instructions"] == QUESTION.format(doc=key)
        assert any(d["updated"].startswith("2026-10-20") for d in self._documents(seen))
        (row,) = _rows(shadow)
        assert row["variant"] == "base"

    def test_prefer_recent_prompt_content_date_and_variant(self, tmp_path: Path) -> None:
        seen: list[dict[str, Any]] = []
        shadow = _shadow(tmp_path, _ok_handler(seen), serve=True, prefer_recent=True)
        hits = [self._distillation_hit()] + [_Hit(_memory(f"m{i}", f"body {i}")) for i in range(2)]
        assert shadow.serve(**self._args(hits)) is not None
        questions = seen[0]["payload"]["questions"]
        for key, q in questions.items():
            assert q["instructions"] == QUESTION_PREFER_RECENT.format(doc=key)
        dates = [d["updated"] for d in self._documents(seen)]
        assert any(d.startswith("2026-06-01") for d in dates)
        assert not any(d.startswith("2026-10-20") for d in dates)
        (row,) = _rows(shadow)
        assert row["variant"] == "prefer-recent"

    def test_config_flag_reaches_settings(self, tmp_path: Path, monkeypatch: Any) -> None:
        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        cfg = JevShadowConfig(enabled=True, prefer_recent=True)
        shadow = build_jev_shadow(cfg, tmp_path)
        assert shadow is not None and shadow.settings.prefer_recent is True
        assert JevShadowConfig().prefer_recent is False


class _AliveThread:
    def is_alive(self) -> bool:
        return True


def _job(a: dict[str, Any], busy: Any = None) -> Any:
    from memstem.core.jev_shadow import _Job

    return _Job(
        "mcp",
        "which is the winner",
        3,
        a["served"],
        a["candidates"],
        False,
        busy or (lambda: 0),
    )


class TestBuildJevShadow:
    def test_disabled_returns_none(self, tmp_path: Path) -> None:
        assert build_jev_shadow(JevShadowConfig(), tmp_path) is None

    def test_missing_key_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_TEST_NO_KEY", "")
        monkeypatch.setattr("memstem.auth.get_secret", lambda *a, **k: None)
        cfg = JevShadowConfig(enabled=True, api_key_env="MEMSTEM_TEST_NO_KEY")
        assert build_jev_shadow(cfg, tmp_path) is None

    def test_enabled_with_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMSTEM_TEST_JEV_KEY", "k")
        cfg = JevShadowConfig(enabled=True, api_key_env="MEMSTEM_TEST_JEV_KEY", pool_size=25)
        shadow = build_jev_shadow(cfg, tmp_path)
        assert shadow is not None and shadow.settings.pool_size == 25
        assert (tmp_path / "_meta" / "jev-shadow.db").exists()

    def test_unwritable_ledger_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMSTEM_TEST_JEV_KEY", "k")
        blocker = tmp_path / "file"
        blocker.write_text("not a dir")
        cfg = JevShadowConfig(enabled=True, api_key_env="MEMSTEM_TEST_JEV_KEY")
        assert build_jev_shadow(cfg, blocker) is None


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


class TestSearchIntegration:
    def _seed(self, vault: Vault, index: Index) -> None:
        for i in range(30):
            memory = _memory(
                f"note {i}", f"shadow rerank note {i} " + ("winner " if i == 25 else "")
            )
            vault.write(memory)
            index.upsert(memory)

    def test_served_results_unchanged_and_job_logged(
        self, vault: Vault, index: Index, tmp_path: Path
    ) -> None:
        self._seed(vault, index)
        # rerank_top_n with the NoOp reranker widens materialization to 20
        # without reordering, standing in for MMR's overfetch here.
        params: dict[str, Any] = {"limit": 5, "rerank_top_n": 20}
        plain = Search(vault=vault, index=index).search_with_status("shadow rerank", **params)
        shadow = _shadow(tmp_path, _ok_handler([]))
        search = Search(vault=vault, index=index, shadow=shadow)
        served = search.search_with_status("shadow rerank", shadow_client="mcp", **params)
        assert [r.memory.id for r in served.results] == [r.memory.id for r in plain.results]
        shadow.drain()
        (row,) = _rows(shadow)
        assert row["status"] == "ok" and row["client"] == "mcp"
        pool_ids = json.loads(row["pool_ids"])
        assert len(pool_ids) == 20
        assert pool_ids[:5] == [str(r.memory.id) for r in served.results]
        assert row["wait_ms"] is not None

    def test_without_overfetch_pool_is_served_only(
        self, vault: Vault, index: Index, tmp_path: Path
    ) -> None:
        self._seed(vault, index)
        shadow = _shadow(tmp_path, _ok_handler([]))
        search = Search(vault=vault, index=index, shadow=shadow)
        search.search_with_status("shadow rerank", limit=5, shadow_client="http")
        shadow.drain()
        (row,) = _rows(shadow)
        assert row["n_candidates"] == 5

    def test_filtered_query_not_logged(self, vault: Vault, index: Index, tmp_path: Path) -> None:
        self._seed(vault, index)
        shadow = _shadow(tmp_path, _ok_handler([]))
        search = Search(vault=vault, index=index, shadow=shadow)
        search.search_with_status("shadow rerank", limit=1, shadow_client="http")
        shadow.drain()
        assert _rows(shadow) == []

    def test_no_shadow_client_no_job(self, vault: Vault, index: Index, tmp_path: Path) -> None:
        self._seed(vault, index)
        shadow = _shadow(tmp_path, _ok_handler([]))
        search = Search(vault=vault, index=index, shadow=shadow)
        search.search_with_status("shadow rerank", limit=5)
        shadow.drain()
        assert _rows(shadow) == []

    def test_serve_mode_returns_jev_order(self, vault: Vault, index: Index, tmp_path: Path) -> None:
        self._seed(vault, index)
        params: dict[str, Any] = {"limit": 5, "rerank_top_n": 20}
        plain = Search(vault=vault, index=index).search_with_status("shadow rerank", **params)
        # Jev "prefers" the hit the normal order served fourth; it must come first.
        favourite = plain.results[3].memory.body

        def handler(request: httpx.Request) -> httpx.Response:
            docs = json.loads(request.content)["state"]["documents"]
            answers = {k: _answer(3.0 if d["body"] == favourite else 0.0) for k, d in docs.items()}
            return httpx.Response(200, json={"answers": answers, "usage": {"cost": 0.0004}})

        shadow = _shadow(tmp_path, handler, serve=True)
        search = Search(vault=vault, index=index, shadow=shadow)
        out = search.search_with_status("shadow rerank", shadow_client="http", **params)
        assert len(out.results) == 5
        assert out.results[0].memory.id == plain.results[3].memory.id
        assert [r.memory.id for r in out.results[1:4]] == [r.memory.id for r in plain.results[:3]]
        assert out.degraded == plain.degraded
        (row,) = _rows(shadow)
        assert row["mode"] == "served" and row["status"] == "ok"
        assert json.loads(row["served_ids"]) == [str(r.memory.id) for r in plain.results]
        assert json.loads(row["jev_order"])[:5] == [str(r.memory.id) for r in out.results]

    def test_serve_mode_failure_keeps_normal_order(
        self, vault: Vault, index: Index, tmp_path: Path
    ) -> None:
        self._seed(vault, index)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "down"})

        params: dict[str, Any] = {"limit": 5, "rerank_top_n": 20}
        plain = Search(vault=vault, index=index).search_with_status("shadow rerank", **params)
        shadow = _shadow(tmp_path, handler, serve=True)
        search = Search(vault=vault, index=index, shadow=shadow)
        out = search.search_with_status("shadow rerank", shadow_client="mcp", **params)
        assert [r.memory.id for r in out.results] == [r.memory.id for r in plain.results]
        (row,) = _rows(shadow)
        assert row["mode"] == "served" and row["status"] == "error"

    @pytest.mark.parametrize("status", [200, 500])
    def test_mmr_scope_jev(self, vault: Vault, index: Index, tmp_path: Path, status: int) -> None:
        """ADR 0063: Jev gets the same request either way; a failure falls back to relevance."""
        self._seed(vault, index)
        seen: list[Any] = []

        def handler(request: httpx.Request) -> httpx.Response:
            docs = json.loads(request.content)["state"]["documents"]
            seen.append(sorted(d["body"] for d in docs.values()))
            answers = {k: _answer(3.0 if "winner" in d["body"] else 0.0) for k, d in docs.items()}
            return httpx.Response(status, json={"answers": answers, "usage": {"cost": 0.0004}})

        class Embedder:
            def embed_query(self, text: str) -> list[float]:
                return [1.0] + [0.0] * 767

        # Every fifth note points the query's way; MMR spreads the rest apart.
        for i, (mid,) in enumerate(index.db.execute("SELECT id FROM memories").fetchall()):
            v = [0.0] * 768
            v[0], v[1 + i % 5] = 1.0 - i / 40, i / 40
            index.upsert_vectors(mid, ["c"], [v])
        search = Search(vault=vault, index=index, embedder=Embedder())  # type: ignore[arg-type]
        params: dict[str, Any] = {"limit": 5, "mmr_lambda": 0.3}

        def ids(**kw: Any) -> list[str]:
            hits = search.search_with_status("shadow rerank", **params, **kw).results
            return [str(r.memory.id) for r in hits]

        relevance, diverse = ids(mmr_scope="jev"), ids()
        assert relevance != diverse
        search.shadow = _shadow(tmp_path, handler, serve=True)
        scoped = ids(mmr_scope="jev", shadow_client="mcp")
        assert scoped == (relevance if status == 500 else ids(shadow_client="mcp"))
        if status == 200:
            assert seen[0] == seen[1]
        # Jev skips searches that ask for credentials: relevance order, no request.
        sent = len(seen)
        search.search_with_status("api key note", shadow_client="mcp", mmr_scope="jev", **params)
        assert len(seen) == sent

    def test_shadow_error_never_reaches_caller(
        self, vault: Vault, index: Index, tmp_path: Path
    ) -> None:
        self._seed(vault, index)

        class Exploding(JevShadow):
            def submit(self, **kwargs: Any) -> bool:
                raise RuntimeError("shadow bug")

        shadow = Exploding(
            ShadowSettings(), api_key="k", store=ShadowStore(tmp_path / "_meta" / "s.db")
        )
        plain = Search(vault=vault, index=index).search_with_status("shadow rerank", limit=5)
        search = Search(vault=vault, index=index, shadow=shadow)
        out = search.search_with_status("shadow rerank", limit=5, shadow_client="http")
        assert [r.memory.id for r in out.results] == [r.memory.id for r in plain.results]
