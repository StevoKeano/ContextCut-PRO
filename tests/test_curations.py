"""Tests for the .curations.json helpers in qdrant_proxy_final."""

import json

import pytest

import qdrant_proxy_final as qpf


@pytest.fixture(autouse=True)
def _fresh_curations(tmp_path, monkeypatch):
    """Point CURATIONS_PATH at a temp file and reset the cache each test."""
    p = tmp_path / ".curations.json"
    monkeypatch.setattr(qpf, "CURATIONS_PATH", p)
    qpf._curations_cache["mtime"] = None
    qpf._curations_cache["data"] = []
    yield
    qpf._curations_cache["mtime"] = None
    qpf._curations_cache["data"] = []


class TestLoadSaveCurations:
    def test_load_missing_returns_empty_list(self):
        assert qpf.load_curations() == []

    def test_load_empty_after_missing(self):
        qpf.load_curations()
        assert qpf.load_curations() == []

    def test_save_then_load_round_trip(self):
        data = [
            {"id": "c1", "query": "what is ContextCut?", "response": "A RAG proxy."},
            {"id": "c2", "query": "how to add files?", "response": "Use the KB upload."},
        ]
        qpf.save_curations(data)
        assert qpf.load_curations() == data

    def test_save_writes_valid_json_file(self):
        data = [{"id": "x", "query": "q", "response": "a"}]
        qpf.save_curations(data)
        assert json.loads(qpf.CURATIONS_PATH.read_text(encoding="utf-8")) == data

    def test_save_rejects_bad_shape(self):
        with pytest.raises(ValueError):
            qpf.save_curations({"not": "a list"})

    def test_load_invalid_file_falls_back_to_empty(self):
        qpf.CURATIONS_PATH.write_text(
            json.dumps({"wrong": "shape"}), encoding="utf-8"
        )
        assert qpf.load_curations() == []


class TestCurationsValid:
    def test_empty_list_is_valid(self):
        assert qpf._curations_valid([]) is True

    def test_valid_entries(self):
        data = [
            {"id": "a", "query": "q", "response": "r"},
            {"id": "b", "query": "q2", "response": "r2"},
        ]
        assert qpf._curations_valid(data) is True

    def test_dict_is_invalid(self):
        assert qpf._curations_valid({"id": "a"}) is False

    def test_missing_id_is_invalid(self):
        assert qpf._curations_valid([{"query": "q", "response": "r"}]) is False

    def test_non_string_response_is_invalid(self):
        assert (
            qpf._curations_valid([{"id": "a", "query": "q", "response": 42}])
            is False
        )

    def test_non_dict_entry_is_invalid(self):
        assert qpf._curations_valid(["just a string"]) is False

    def test_mixed_valid_invalid_is_invalid(self):
        data = [{"id": "a", "query": "q", "response": "r"}, "nope"]
        assert qpf._curations_valid(data) is False


def _apply_curations(fused, cur):
    """Replicate the curation filtering block from qdrant_context()."""
    import fnmatch

    excluded_globs = cur.get("excluded", [])
    authority = cur.get("authority", {})
    pinned = set(cur.get("pinned", []))
    excluded_count = 0
    weighted = []
    for pid, rrfv, payload in fused:
        src = payload.get("filename", payload.get("source", ""))
        if any(fnmatch.fnmatch(src, g) for g in excluded_globs):
            excluded_count += 1
            continue
        if src in authority:
            weight = authority[src]
        elif src in pinned:
            weight = 1.5
        else:
            weight = 1.0
        weighted.append((pid, rrfv * weight, payload))
    return weighted, excluded_count


def _fused():
    return [
        ("p1", 1.0, {"filename": "docs/readme.md"}),
        ("p2", 1.0, {"filename": "docs/notes.md"}),
        ("p3", 1.0, {"filename": "junk/log.txt"}),
    ]


class TestExclusionFiltering:
    def test_excluded_glob_filters_chunks(self):
        cur = {"excluded": ["junk/*"], "authority": {}, "pinned": []}
        weighted, excluded_count = _apply_curations(_fused(), cur)
        assert excluded_count == 1
        assert all(p[0] != "p3" for p in weighted)
        assert [p[0] for p in weighted] == ["p1", "p2"]

    def test_exact_filename_exclusion(self):
        cur = {"excluded": ["docs/notes.md"], "authority": {}, "pinned": []}
        weighted, excluded_count = _apply_curations(_fused(), cur)
        assert excluded_count == 1
        assert [p[0] for p in weighted] == ["p1", "p3"]

    def test_no_exclusions_when_no_matching_glob(self):
        cur = {"excluded": ["nope/*.xyz"], "authority": {}, "pinned": []}
        weighted, excluded_count = _apply_curations(_fused(), cur)
        assert excluded_count == 0
        assert len(weighted) == 3

    def test_multiple_exclusions_counted(self):
        cur = {"excluded": ["junk/*", "docs/notes.md"], "authority": {}, "pinned": []}
        weighted, excluded_count = _apply_curations(_fused(), cur)
        assert excluded_count == 2
        assert [p[0] for p in weighted] == ["p1"]

    def test_empty_curations_is_noop(self):
        weighted, excluded_count = _apply_curations(_fused(), {})
        assert excluded_count == 0
        assert [p[0] for p in weighted] == ["p1", "p2", "p3"]
        assert all(v == 1.0 for _, v, _ in weighted)


class TestPinnedAndAuthority:
    def test_pinned_boost_is_1_5x(self):
        cur = {"excluded": [], "authority": {}, "pinned": ["docs/notes.md"]}
        weighted, _ = _apply_curations(_fused(), cur)
        scores = {pid: v for pid, v, _ in weighted}
        assert scores["p2"] == pytest.approx(1.5)
        assert scores["p1"] == pytest.approx(1.0)

    def test_explicit_authority_multiplier(self):
        cur = {
            "excluded": [],
            "authority": {"docs/readme.md": 2.0},
            "pinned": [],
        }
        weighted, _ = _apply_curations(_fused(), cur)
        scores = {pid: v for pid, v, _ in weighted}
        assert scores["p1"] == pytest.approx(2.0)
        assert scores["p2"] == pytest.approx(1.0)

    def test_authority_takes_precedence_over_pinned(self):
        cur = {
            "excluded": [],
            "authority": {"docs/notes.md": 3.0},
            "pinned": ["docs/notes.md"],
        }
        weighted, _ = _apply_curations(_fused(), cur)
        scores = {pid: v for pid, v, _ in weighted}
        assert scores["p2"] == pytest.approx(3.0)

    def test_unlisted_source_defaults_to_1_0(self):
        cur = {"excluded": [], "authority": {"other.md": 2.0}, "pinned": ["other.md"]}
        weighted, _ = _apply_curations(_fused(), cur)
        assert all(v == 1.0 for _, v, _ in weighted)