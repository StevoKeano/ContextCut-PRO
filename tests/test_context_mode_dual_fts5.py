"""
Stage A tests: dual FTS5 (porter + trigram) retrieval, RRF fusion,
code-fence-aware chunking, and graceful trigram degradation.

Verifies:
  * Exact substring / camelCase / snake_case symbol hits via the trigram
    table (e.g. ``qdrant_proxy_final``) with RRF-merged scores.
  * Markdown fenced code blocks survive chunking intact (<= 2,048 bytes)
    with the nearest preceding ``#`` heading carried as the chunk title.
  * Fuzzy substring fallback when FTS5 returns zero direct token hits.
  * Older SQLite builds without the trigram tokenizer degrade gracefully
    (no crash; porter-only retrieval keeps working).
"""

import os
import sqlite3

import pytest

import context_mode_store
from context_mode_store import ContextModeStore, _ensure_trigram_table, chunk_text


@pytest.fixture()
def store(tmp_path):
    db_path = str(tmp_path / "contextcut_cm_dualtest.db")
    s = ContextModeStore("dualtest", db_path=db_path)
    assert os.path.exists(db_path)
    yield s
    s.close()


# ---------------------------------------------------------------------------
# Dual FTS5 schema
# ---------------------------------------------------------------------------

def test_dual_fts5_tables_exist(store):
    names = {
        r[0]
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE name IN ('chunks_porter', 'chunks_trigram')"
        )
    }
    assert names == {"chunks_porter", "chunks_trigram"}
    assert store.trigram_supported is True
    assert _ensure_trigram_table(store.conn) is True


def test_index_text_populates_both_fts_tables(store):
    store.index_text("src.py", "def qdrant_proxy_final(x):\n    return x\n")
    porter = store.conn.execute("SELECT COUNT(*) FROM chunks_porter").fetchone()[0]
    trigram = store.conn.execute("SELECT COUNT(*) FROM chunks_trigram").fetchone()[0]
    chunks = store.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert porter == trigram == chunks >= 1


# ---------------------------------------------------------------------------
# Trigram exact-substring / symbol retrieval (+ RRF scores)
# ---------------------------------------------------------------------------

def test_search_trigram_exact_snake_case_symbol(store):
    store.index_text(
        "qdrant_proxy_final.py",
        "# Proxy core\n\n"
        "The entry point is qdrant_proxy_final which wires the handler.\n"
        "def qdrant_proxy_final(host, port):\n    pass\n",
    )
    results = store.search(["qdrant_proxy_final"], top_k=5)
    assert results, "trigram substring search must find the exact symbol"
    assert any("qdrant_proxy_final" in r["snippet"] for r in results)
    for r in results:
        assert r["score"] > 0
        # RRF: a single-list rank-1 hit scores exactly 1/(60+1).
        assert r["score"] <= 2.0 / 61.0 + 1e-9


def test_search_trigram_camel_case_and_substring(store):
    store.index_text("models.py", "class MyBigClassName:\n    pass\n")
    store.index_text("paths.py", "config_file_path = os.path.join('a', 'b')\n")
    # camelCase symbol (porter lowercases it; trigram matches the raw substring).
    results = store.search(["MyBigClassName"], top_k=5)
    assert results
    assert any("MyBigClassName" in r["snippet"] for r in results)
    # Exact substring inside a longer identifier.
    results = store.search(["config_file_path"], top_k=5)
    assert results
    assert any("config_file_path" in r["snippet"] for r in results)


def test_search_rrf_scores_are_reciprocal_rank_sums(store):
    # Chunk A matches BOTH porter and trigram lists; chunk B only porter.
    store.index_text("a.md", "authentication tokens are stored securely\n")
    store.index_text("b.md", "authentication uses a secure protocol\n")
    results = store.search(["authentication", "tokens"], top_k=5)
    assert results
    scores = [r["score"] for r in results]
    assert scores == sorted(scores, reverse=True)
    for s in scores:
        # Each query contributes at most 2/61 (rank 1 in both FTS lists);
        # chunk A matches both queries, so the theoretical max is 4/61.
        assert 1.0 / 61.0 - 1e-9 <= s <= 4.0 / 61.0 + 1e-9


# ---------------------------------------------------------------------------
# Code-fence preservation during chunking
# ---------------------------------------------------------------------------

def test_chunking_preserves_fenced_block_with_heading_title():
    md = (
        "# Retrieval\n"
        "Hybrid search example:\n"
        "```python\n"
        "results = store.search(['qdrant_proxy_final'])\n"
        "print(results)\n"
        "```\n"
        "That is the whole example.\n"
    )
    chunks = chunk_text(md, source="guide.md")
    assert len(chunks) == 1
    title, content = chunks[0]
    assert "Retrieval" in title
    # The fence must survive intact (opening + body + closing together).
    assert "```python\nresults = store.search(['qdrant_proxy_final'])\nprint(results)\n```" in content
    assert len(content.encode("utf-8")) <= 2048


def test_chunking_fenced_block_under_heading_kept_intact(store):
    md = "## Usage\n\n```bash\npytest -q\n```\n"
    n = store.index_text("usage.md", md)
    assert n == 1
    row = store.conn.execute(
        "SELECT title, content FROM chunks WHERE session_id='dualtest'"
    ).fetchone()
    assert row is not None
    title, content = row
    assert "Usage" in title
    assert title is not None and "Usage" in title
    # The fenced block survives intact within the chunk content.
    assert "```bash\npytest -q\n```" in content
    assert len(content.encode("utf-8")) <= 2048


# ---------------------------------------------------------------------------
# Fuzzy fallback when FTS5 has no direct token hit
# ---------------------------------------------------------------------------

def test_search_fuzzy_fallback_on_zero_fts_hits(store):
    store.index_text("logs.txt", "the quick brown dogs are barking\n")
    # 2-char query: below the trigram minimum and not a porter token, so both
    # FTS5 tables return zero hits and the substring fallback must kick in.
    results = store.search(["do"], top_k=5)
    assert results, "fuzzy fallback should rescue a zero-hit FTS search"
    assert any("dogs" in r["snippet"] for r in results)
    assert all(r["match"] == "fuzzy" for r in results)


def test_search_sanitizes_fts5_special_operators(store):
    store.index_text("notes.md", "value AND value OR NOT value\n")
    # Raw FTS5 operators in the query must be treated as literal text
    # (sanitized via double-quoting), never crash or silently mis-parse.
    results = store.search(["AND"], top_k=5)
    assert results
    results = store.search(["value OR NOT value"], top_k=5)
    assert results
    # A query with unbalanced quotes must not raise.
    results = store.search(['say "hello'], top_k=5)
    assert isinstance(results, list)


# ---------------------------------------------------------------------------
# Graceful trigram degradation on older SQLite builds
# ---------------------------------------------------------------------------

def test_graceful_degradation_without_trigram_table(store):
    # Simulate an older SQLite build: drop the trigram table and flip the flag.
    store.conn.execute("DROP TABLE chunks_trigram")
    store.conn.commit()
    store.trigram_supported = False

    # index_text must not crash and must still populate porter.
    n = store.index_text("notes.md", "the quick brown fox\n")
    assert n >= 1
    porter = store.conn.execute("SELECT COUNT(*) FROM chunks_porter").fetchone()[0]
    assert porter >= 1

    # search must still work via the porter table.
    results = store.search(["quick"], top_k=5)
    assert results
    assert any("quick" in r["snippet"] for r in results)

    # Zero-hit FTS path still falls back to fuzzy substring matching.
    results = store.search(["fox"], top_k=5)
    assert results


def test_ensure_trigram_table_is_idempotent(store):
    assert _ensure_trigram_table(store.conn) is True
    assert _ensure_trigram_table(store.conn) is True
    count = store.conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='chunks_trigram'"
    ).fetchone()[0]
    assert count == 1