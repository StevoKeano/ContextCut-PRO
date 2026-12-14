"""
Standalone smoke tests for context_mode_store (Context Mode local store).

Verifies:
  * M1: sqlite3 + FTS5 schema (events journal, chunks, porter/trigram tables)
  * M2: structure-aware chunking (<=4096 UTF-8 bytes, heading hierarchy titles,
        fenced code block preservation)
  * M3: hybrid search - porter stemming, trigram substring/path matching,
        RRF fusion (1/(60+rank)), fuzzy fallback, UTF-8-safe snippet capping
  * M4: get_stats telemetry (raw/returned bytes, bytes_saved, ratio, per-tool)
"""

import os
import sqlite3

import pytest

import context_mode_store
from context_mode_store import ContextModeStore, chunk_text


@pytest.fixture()
def store(tmp_path):
    db_path = str(tmp_path / "contextcut_cm_testsession.db")
    s = ContextModeStore("testsession", db_path=db_path)
    assert os.path.exists(db_path)
    yield s
    s.close()


# ---------------------------------------------------------------------------
# M1: schema
# ---------------------------------------------------------------------------

def test_schema_tables_exist(store):
    names = {
        r[0]
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN"
            " ('events', 'chunks', 'chunks_porter', 'chunks_trigram')"
        )
    }
    assert names == {"events", "chunks", "chunks_porter", "chunks_trigram"}

    # events journal has the mandated columns
    cols = {r[1] for r in store.conn.execute("PRAGMA table_info(events)")}
    assert {
        "seq", "ts", "session_id", "event_type", "tool_name",
        "target", "raw_bytes", "returned_bytes", "exit_code", "summary",
    } <= cols

    cols = {r[1] for r in store.conn.execute("PRAGMA table_info(chunks)")}
    assert {"chunk_id", "session_id", "source", "title", "content", "byte_len"} <= cols


# ---------------------------------------------------------------------------
# M2: structure-aware chunking
# ---------------------------------------------------------------------------

def test_chunking_markdown_heading_hierarchy():
    md = (
        "# Guide\n"
        "Intro text.\n"
        "## Install\n"
        "Run the installer.\n"
        "### Windows\n"
        "Use the MSI.\n"
        "### Linux\n"
        "Use the tarball.\n"
        "## Usage\n"
        "Run the app.\n"
    )
    chunks = chunk_text(md, source="guide.md")
    titles = [t for t, _ in chunks]
    assert "Guide > Install > Windows" in titles
    assert "Guide > Install > Linux" in titles
    assert "Guide > Usage" in titles
    for _, content in chunks:
        assert len(content.encode("utf-8")) <= context_mode_store.MAX_CHUNK_BYTES


def test_chunking_preserves_fenced_code_block():
    code = "Before.\n\n```python\nprint('hello')\nprint('world')\n```\n\nAfter.\n"
    chunks = chunk_text(code, source="snippet.py")
    assert len(chunks) == 1
    _, content = chunks[0]
    # The fenced block must survive intact (fences + body together).
    assert "```python\nprint('hello')\nprint('world')\n```" in content
    assert len(content.encode("utf-8")) <= context_mode_store.MAX_CHUNK_BYTES


def test_chunking_respects_4096_byte_cap():
    # A single fenced block far larger than 4096 bytes must be split on blank
    # lines while preserving syntax fences.
    lines = [f"line {i} of a fairly long line to pad the block out" for i in range(200)]
    body = "\n\n".join(lines)
    fenced = "```python\n" + body + "\n```\n"
    chunks = chunk_text(fenced, source="big.py")
    assert len(chunks) > 1
    for _, content in chunks:
        assert len(content.encode("utf-8")) <= context_mode_store.MAX_CHUNK_BYTES
    # Fences preserved on the outer fragments.
    assert chunks[0][1].startswith("```python")
    assert chunks[-1][1].rstrip().endswith("```")


def test_index_text_roundtrip(store):
    n = store.index_text("notes.md", "# Title\n\nBody text about indexing.\n")
    assert n >= 1
    count = store.conn.execute("SELECT COUNT(*) FROM chunks WHERE session_id='testsession'").fetchone()[0]
    assert count == n


# ---------------------------------------------------------------------------
# M3: hybrid search
# ---------------------------------------------------------------------------

def test_search_porter_stemming(store):
    store.index_text(
        "journal.md",
        "# Running\n\nThe system is running tests and the runner is running fast.\n",
    )
    # "running" and "run" stem to the same porter token.
    results = store.search(["running"], top_k=5)
    assert results, "porter search should find stemmed match"
    assert any("running" in r["snippet"].lower() or "runner" in r["snippet"].lower() for r in results)


def test_search_trigram_substring(store):
    store.index_text(
        "src/utils/helpers.py",
        "def my_helper(x):\n    return x + 1\n",
    )
    # Identifier substring queries hit the trigram index.
    results = store.search(["my_helper"], top_k=5)
    assert results
    assert any("my_helper" in r["snippet"] for r in results)


def test_search_rrf_fusion_scores(store):
    # Chunk A matches BOTH the porter query and the trigram query.
    store.index_text("a.md", "authentication tokens are stored securely\n")
    # Chunk B matches only the porter query.
    store.index_text("b.md", "authentication uses a secure protocol\n")

    results = store.search(["authentication", "tokens"], top_k=5)
    assert results
    # Every score must be a positive RRF sum of 1/(60+rank) terms.
    for r in results:
        assert r["score"] > 0
        expected_single_hit = 1.0 / (60 + 1)
        assert r["score"] >= expected_single_hit
    # A document hit by both lists must out-rank one hit by a single list.
    by_source = {r["source"]: r for r in results}
    assert "a.md" in by_source
    if "b.md" in by_source:
        assert by_source["a.md"]["score"] > by_source["b.md"]["score"]


def test_search_fuzzy_fallback(store):
    store.index_text("logs.txt", "the quick brown dogs are barking\n")
    # A 2-char query is below the trigram minimum and not a porter token,
    # so FTS returns nothing and the substring fallback must kick in.
    results = store.search(["do"], top_k=5)
    assert results, "fuzzy/prefix fallback should rescue a zero-hit FTS search"
    assert any("dogs" in r["snippet"] for r in results)


def test_search_snippet_cap_utf8_safe(store):
    store.index_text("prose.md", "# Big\n\n" + ("é€ñ test sentence. " * 200) + "\n")
    results = store.search(["test"], top_k=1)
    assert results
    snippet = results[0]["snippet"]
    assert len(snippet.encode("utf-8")) <= 800
    # Must round-trip cleanly (no partial multi-byte characters).
    assert snippet.encode("utf-8").decode("utf-8") == snippet


def test_search_empty_queries(store):
    store.index_text("x.md", "# x\n\ncontent\n")
    assert store.search([], top_k=5) == []
    assert store.search(["nomatchtermhere"], top_k=5) == []


# ---------------------------------------------------------------------------
# M4: telemetry
# ---------------------------------------------------------------------------

def test_get_stats_telemetry(store):
    store.log_event("prompt", tool_name="llm", target="gpt", raw_bytes=1000, returned_bytes=200)
    store.log_event("file_edit", tool_name="edit_file", target="a.py", raw_bytes=500, returned_bytes=100)

    stats = store.get_stats()
    assert stats["session_id"] == "testsession"
    assert stats["raw_bytes"] == 1500
    assert stats["returned_bytes"] == 300
    assert stats["bytes_saved"] == 1200
    assert stats["compression_ratio"] == pytest.approx(5.0)
    assert stats["per_tool"]["llm"]["raw_bytes"] == 1000
    assert stats["per_tool"]["edit_file"]["bytes_saved"] == 400


def test_get_stats_empty_session(store):
    stats = store.get_stats()
    assert stats["raw_bytes"] == 0
    assert stats["returned_bytes"] == 0
    assert stats["bytes_saved"] == 0
    assert stats["compression_ratio"] == 0.0
    assert stats["per_tool"] == {}


# ---------------------------------------------------------------------------
# Module-level convenience API + default db path
# ---------------------------------------------------------------------------

def test_module_api_and_default_path(tmp_path):
    db_path = str(tmp_path / "cm.db")
    assert context_mode_store.index_document("s1", "a.md", "# H\n\nbody\n", db_path=db_path) >= 1
    results = context_mode_store.search("s1", ["body"], top_k=5, db_path=db_path)
    assert results
    stats = context_mode_store.get_stats("s1", db_path=db_path)
    assert stats["events"] >= 1  # index_write event was journaled

    # Default path convention: /tmp/contextcut_cm_{session_id}.db
    p = context_mode_store.db_path_for("abc123")
    assert p == os.path.join("/tmp", "contextcut_cm_abc123.db")