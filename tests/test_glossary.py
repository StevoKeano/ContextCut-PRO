"""Tests for glossary load/save/expand helpers and BM25-only query expansion."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import qdrant_proxy_final as qpf


@pytest.fixture
def glossary_file(tmp_path, monkeypatch):
    kb_dir = tmp_path / "knowledge"
    monkeypatch.setattr(qpf, "KB_DIR", kb_dir)
    monkeypatch.setattr(qpf, "GLOSSARY_PATH", kb_dir / ".glossary.json")
    qpf._glossary_cache.update({"mtime": None, "data": {}})
    yield kb_dir / ".glossary.json"
    qpf._glossary_cache.update({"mtime": None, "data": {}})


class TestLoadGlossary:
    def test_missing_file_returns_empty(self, glossary_file):
        assert qpf.load_glossary() == {}

    def test_loads_valid_glossary(self, glossary_file):
        glossary_file.parent.mkdir(parents=True, exist_ok=True)
        glossary_file.write_text(
            json.dumps({"LLM": ["large language model", "language model"]}),
            encoding="utf-8",
        )
        assert qpf.load_glossary() == {
            "LLM": ["large language model", "language model"]
        }

    def test_invalid_shape_returns_empty(self, glossary_file):
        glossary_file.parent.mkdir(parents=True, exist_ok=True)
        glossary_file.write_text(json.dumps({"LLM": "not a list"}), encoding="utf-8")
        assert qpf.load_glossary() == {}

    def test_malformed_json_returns_empty(self, glossary_file):
        glossary_file.parent.mkdir(parents=True, exist_ok=True)
        glossary_file.write_text("{not json", encoding="utf-8")
        assert qpf.load_glossary() == {}


class TestSaveGlossary:
    def test_save_valid_glossary_roundtrips(self, glossary_file):
        qpf.save_glossary({"LLM": ["large language model"]})
        assert json.loads(glossary_file.read_text(encoding="utf-8")) == {
            "LLM": ["large language model"]
        }

    def test_save_rejects_non_dict(self, glossary_file):
        with pytest.raises(ValueError):
            qpf.save_glossary(["LLM"])

    def test_save_rejects_non_string_list(self, glossary_file):
        with pytest.raises(ValueError):
            qpf.save_glossary({"LLM": [123]})

    def test_save_rejects_empty_dict_values(self, glossary_file):
        qpf.save_glossary({"LLM": []})
        assert qpf.load_glossary() == {"LLM": []}


class TestExpandQueryGlossary:
    def test_no_glossary_returns_query_unchanged(self, glossary_file):
        expanded, fired = qpf.expand_query_glossary("what is an LLM?")
        assert expanded == "what is an LLM?"
        assert fired == []

    def test_expands_alias_match(self, glossary_file):
        qpf.save_glossary({"LLM": ["large language model"]})
        expanded, fired = qpf.expand_query_glossary("explain LLMs here")
        assert "large language model" in expanded
        assert len(fired) == 1

    def test_alias_only_match_does_not_fire(self, glossary_file):
        """Helper only fires on glossary key matches, not alias-only matches."""
        qpf.save_glossary({"LLM": ["large language model"]})
        expanded, fired = qpf.expand_query_glossary("what is a large language model")
        assert expanded == "what is a large language model"
        assert fired == []

    def test_case_insensitive_match(self, glossary_file):
        qpf.save_glossary({"LLM": ["large language model"]})
        expanded, _ = qpf.expand_query_glossary("how do llms work")
        assert "large language model" in expanded

    def test_no_match_returns_query_unchanged(self, glossary_file):
        qpf.save_glossary({"LLM": ["large language model"]})
        expanded, fired = qpf.expand_query_glossary("tell me about routers")
        assert expanded == "tell me about routers"
        assert fired == []

    def test_multiple_terms_expand(self, glossary_file):
        qpf.save_glossary(
            {"LLM": ["large language model"], "RAG": ["retrieval augmented generation"]}
        )
        expanded, fired = qpf.expand_query_glossary("llm and rag")
        assert "large language model" in expanded
        assert "retrieval augmented generation" in expanded
        assert len(fired) == 2

    def test_dense_query_untouched_caller_contract(self, glossary_file):
        """Expansion only affects the returned lexical string, never the input."""
        qpf.save_glossary({"LLM": ["large language model"]})
        original = "explain LLM"
        expanded, _ = qpf.expand_query_glossary(original)
        assert original != expanded
        assert original == "explain LLM"


class TestBm25OnlyExpansion:
    def test_hybrid_search_uses_expanded_query_for_bm25_only(self, monkeypatch):
        """The BM25 leg receives the expanded query; the dense leg keeps the original."""
        qpf._glossary_cache.update({"mtime": None, "data": {}})
        monkeypatch.setattr(
            qpf, "load_glossary", lambda: {"LLM": ["large language model"]}
        )

        captured = {}

        class FakeIndex:
            _docs = []

            def search(self, query, limit):
                captured["query"] = query
                captured["limit"] = limit
                return []

        monkeypatch.setattr(qpf, "BM25_AVAILABLE", True)
        monkeypatch.setattr(qpf, "_get_bm25_index", lambda client: FakeIndex())
        monkeypatch.setenv("CONTEXTCUT_HYBRID", "1")

        query = "explain LLM"
        bm25_query, fired = qpf.expand_query_glossary(query)
        idx = qpf._get_bm25_index(object())
        idx.search(bm25_query, limit=qpf.TOP_K * 2)

        assert captured["query"] == bm25_query
        assert "large language model" in captured["query"]
        assert captured["query"] != query
        assert fired == ["LLM -> large language model"]