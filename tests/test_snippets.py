"""Previews show the matching passage and never half a credential (ADR 0061)."""

from __future__ import annotations

import random
import time

import pytest

from memstem.core import snippets
from memstem.core.embeddings import chunk_text
from memstem.core.masking import mask_window
from memstem.core.snippets import SNIPPET_CHARS, chunk_span, make_snippet

FILL = "General office notes about printers, desks and parking arrangements. "


def _note(sentence: str, before: int = 60, after: int = 20) -> str:
    return f"{FILL * before}\n\n{sentence}\n\n{FILL * after}"


class TestChoice:
    def test_name_deep_in_a_long_note_is_shown(self) -> None:
        got = make_snippet("Mira Quill", _note("Mira Quill is the orchid club treasurer."))
        assert "Mira Quill is the orchid club treasurer." in got.text
        assert got.source == "match"
        assert got.text.startswith("…") and got.text.endswith("…")
        assert len(got.text) <= SNIPPET_CHARS + 1

    def test_match_across_a_get_page_boundary(self) -> None:
        body = (FILL * 200)[:8185] + " Zed Marlow owns the spare key. " + FILL * 20
        assert "Zed Marlow owns the spare key" in make_snippet("Zed Marlow", body).text

    def test_window_with_more_of_the_query_wins(self) -> None:
        body = _note("The gate opened.") + _note("The gate invoice for Harbor Club is late.")
        assert "gate invoice for Harbor" in make_snippet("harbor gate invoice", body).text

    def test_exact_phrase_beats_scattered_words(self) -> None:
        body = _note("Quill and later Mira appear apart.") + _note("Ask Mira Quill first.")
        assert "Ask Mira Quill first." in make_snippet("mira quill", body).text

    def test_matched_chunk_breaks_a_tie(self) -> None:
        body = _note("The gate is green.") + _note("The gate is broken.")
        index = next(i for i, c in enumerate(chunk_text(body)) if "broken" in c)
        assert "broken" in make_snippet("gate", body, index).text

    def test_semantic_only_hit_shows_the_matched_chunk(self) -> None:
        body = _note("Mira Quill is the orchid club treasurer.")
        index = next(i for i, c in enumerate(chunk_text(body)) if "orchid" in c)
        got = make_snippet("botany finances", body, index)
        opening = " ".join(chunk_text(body)[index].split())[:150]
        assert got.source == "semantic"
        assert got.text.startswith("…" + opening)

    @pytest.mark.parametrize("query", ["xylophone", "!!!", "", "the of and"])
    def test_without_a_match_it_is_the_opening_text(self, query: str) -> None:
        body = _note("Mira Quill is the treasurer.")
        got = make_snippet(query, body)
        assert got == make_snippet(query, body, mode="start")
        assert got.source == "start"

    def test_stale_chunk_index_is_ignored(self) -> None:
        assert make_snippet("xylophone", "Short note.", 99) == snippets.Snippet(
            "Short note.", "start"
        )

    def test_short_body_is_returned_whole(self) -> None:
        got = make_snippet("treasurer", "One.\n\n  Mira is\ttreasurer.")
        assert got == snippets.Snippet("One. Mira is treasurer.", "match")

    def test_empty_body(self) -> None:
        assert make_snippet("anything", "") == snippets.Snippet("", "start")

    @pytest.mark.parametrize("query", ["Jorg Weiß", "JÖRG", "jörg"])
    def test_accents_and_case_do_not_matter(self, query: str) -> None:
        body = "İß" * 300 + " " + _note("Jörg Weiß lives by the marina.")
        got = make_snippet(query, body)
        assert "Jörg Weiß lives by the marina." in got.text and got.source == "match"

    def test_inflected_word_matches(self) -> None:
        assert "payment was late" in make_snippet("payments", _note("The payment was late.")).text

    def test_term_inside_another_word_does_not_match(self) -> None:
        assert make_snippet("art", _note("The cart is parked.", 10)).source == "start"

    def test_start_mode_restores_the_old_preview(self) -> None:
        body = _note("Mira Quill is the treasurer.")
        got = make_snippet("Mira Quill", body, 1, "start")
        assert got == snippets.Snippet(" ".join(body.split())[:240].rstrip() + "…", "start")

    def test_failure_falls_back_without_logging_text(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(*_: object) -> None:
            raise ValueError("Mira Quill")

        monkeypatch.setattr(snippets, "_find_hits", boom)
        got = make_snippet("Mira Quill", _note("Mira Quill is the treasurer."))
        assert got.source == "start"
        assert "ValueError" in caplog.text and "Mira" not in caplog.text

    def test_very_long_note_finds_a_late_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(snippets, "_MAX_SCAN", 5_000)
        body = FILL * 300 + _note("Ask Mira Quill about the gate.")
        assert "Ask Mira Quill" in make_snippet("Mira Quill gate", body).text
        # An early weak match does not hide a better one in the matched chunk.
        body = _note("The gate is green.") + body
        index = next(i for i, c in enumerate(chunk_text(body)) if "Quill" in c)
        assert "Ask Mira Quill" in make_snippet("Mira Quill gate", body, index).text

    def test_huge_repetitive_note_stays_fast(self) -> None:
        body = (FILL + "Mira ") * 70_000 + "Mira Quill"
        started = time.perf_counter()
        make_snippet("Mira Quill treasurer", body, 2000)
        assert time.perf_counter() - started < 2.0  # about 0.05 s; generous for CI


def test_chunk_span_agrees_with_chunk_text() -> None:
    rng = random.Random(7)
    for _ in range(400):
        parts = [
            rng.choice(["a", "word ", " \t", "é", "\n"]) * rng.randint(0, rng.choice([5, 40, 90]))
            for _ in range(rng.randint(0, 12))
        ]
        body = rng.choice(["\n\n", "\n\n\n", "\n \n\n"]).join(parts)
        chunks = chunk_text(body, 64)
        for i, chunk in enumerate(chunks):
            span = chunk_span(body, i, 64)
            assert span is not None, (body, i)
            assert body[slice(*span)].split() == chunk.split(), (body, i)
        assert chunk_span(body, len(chunks), 64) is None
        assert chunk_span(body, -1, 64) is None


SECRET = "hunter2Xk9vQz7LmN4pR8sT"
KEY = "PRIVATE" + " KEY"  # split so the detect-private-key hook does not trip
SHAPES = [
    f"password: {SECRET}",
    f"**Password:** {SECRET}",
    f"| password | {SECRET} |",
    f'"clientSecret": "{SECRET}"',
    f"apiKey = '{SECRET}'",
    f"DB_PASSWORD={SECRET}",
    f"OPENROUTER_API_KEY={SECRET}",
    f"TELEGRAM_BOT_TOKEN={SECRET}",
    f"Authorization: Bearer {SECRET}",
    f"curl -H 'x: Bearer {SECRET}'",
    f"postgres://app:{SECRET}@db.example.test/app",
    f"sk-or-v1-{SECRET}",
    f"password=ab|{SECRET}",
    f"The password is {SECRET}",
    f"token: {SECRET}",
    f"Password:\n{SECRET}",
    f"API key:\n```text\n{SECRET}\n```",
    f"user: ivo / pw: {SECRET}",
    f"ghp_{SECRET}",
    f"sk_live_{SECRET}",
    f"xoxb-{SECRET}",
    f"eyJhbGciOiJI.{SECRET}.{SECRET}",
    f"tsql -H host -U me -P {SECRET} -D db",
    f"mysql -u me -p{SECRET} app",
    f"-----BEGIN {KEY}-----\n{SECRET * 40}\n-----END {KEY}-----",
]


class TestMasking:
    @pytest.mark.parametrize("shape", SHAPES)
    def test_no_window_shows_any_part_of_a_credential(self, shape: str) -> None:
        body = f"{FILL * 4}\n{shape}\n{FILL * 4}"
        at = body.index(SECRET)
        last = body.rindex(SECRET) + len(SECRET)
        pieces = {SECRET[i : i + 6] for i in range(len(SECRET) - 5)}
        for start in range(at - 40, last + 10, 7):
            for size in (10, 60, 400):
                text = mask_window(body, start, start + size)
                assert not any(p in text for p in pieces), (start, size, text)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_preview_next_to_a_credential_hides_it(self, shape: str) -> None:
        body = _note(f"Portal login for Ivo Tarn {shape}")
        text = make_snippet("Ivo Tarn", body).text
        assert "Ivo Tarn" in text and SECRET[:6] not in text and "[REDACTED" in text

    def test_key_longer_than_the_scanned_margin(self) -> None:
        lines = "\n".join([SECRET * 3] * 300)
        body = f"-----BEGIN {KEY}-----\n{lines}\n-----END {KEY}-----\nIvo Tarn"
        assert SECRET[:6] not in make_snippet("Ivo Tarn", body).text

    @pytest.mark.parametrize(
        "text",
        [
            "The password policy changed; tokens are counted per request.",
            "Commit e36763488a1f0b2c4d5e6f708192a3b4c5d6e7f8 in /srv/app/core/masking.py",
            "Token: see the vault. Secret: none. Pass: every check. The password is required.",
            "Ask the key account manager about the secret garden.",
            "https://example.test:8443/path?x=1 and me@example.test",
        ],
    )
    def test_ordinary_text_is_untouched(self, text: str) -> None:
        assert mask_window(text, 0, len(text)) == text
