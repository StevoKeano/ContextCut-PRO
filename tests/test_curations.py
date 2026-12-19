"""Tests for the .curations.json helpers in qdrant_proxy_final."""

import json

import pytest

import qdrant_proxy_final as qpf

EMPTY_CURATIONS = {"domains": {}, "pinned": [], "excluded": [], "authority": {}}


@pytest.fixture(autouse=True)
def _fresh_curations(tmp_path, monkeypatch):
    """Point CURATIONS_PATH at a temp file and reset the cache each test."""
    p = tmp_path / ".curations.json"
    monkeypatch.setattr(qpf, "CURATIONS_PATH", p)
    qpf._curations_cache["mtime"] = None
    qpf._curations_cache["data"] = dict(EMPTY_CURATIONS)
    yield
    qpf._curations_cache["mtime"] = None
    qpf._curations_cache["data"] = dict(EMPTY_CURATIONS)


class TestLoadSaveCurations:
    def test_load_missing_returns_empty_defaults(self):
        assert qpf.load_curations() == EMPTY_CURATIONS

    def test_load_empty_after_missing(self):
        qpf.load_curations()
        assert qpf.load_curations() == EMPTY_CURATIONS

    def test_save_then_load_round_trip(self):
        data = {
            "domains": {"rag": ["docs/readme.md"]},
            "pinned": ["docs/notes.md"],
            "excluded": ["junk/*"],
            "authority": {"docs/readme.md": 2.0},
        }
        qpf.save_curations(data)
        assert qpf.load_curations() == data

    def test_save_writes_valid_json_file(self):
        data = {
            "domains": {"core": ["a.py"]},
            "pinned": ["a.py"],
            "excluded": [],
            "authority": {"a.py": 1.5},
        }
        qpf.save_curations(data)
        assert json.loads(qpf.CURATIONS_PATH.read_text(encoding="utf-8")) == data

    def test_save_rejects_bad_shape(self):
        with pytest.raises(ValueError):
            qpf.save_curations(["not", "a", "dict"])

    def test_load_invalid_file_falls_back_to_empty(self):
        qpf.CURATIONS_PATH.write_text(
            json.dumps(["wrong", "shape"]), encoding="utf-8"
        )
        assert qpf.load_curations() == EMPTY_CURATIONS


class TestCurationsValid:
    def test_empty_dict_is_valid(self):
        assert qpf._curations_valid({}) is True

    def test_full_valid_dict(self):
        data = {
            "domains": {"core": ["a.py", "b.py"]},
            "pinned": ["a.py"],
            "excluded": ["tmp/*"],
            "authority": {"a.py": 2.0, "b.py": 1},
        }
        assert qpf._curations_valid(data) is True

    def test_list_is_invalid(self):
        assert qpf._curations_valid([{"id": "a"}]) is False

    def test_bad_domains_value_is_invalid(self):
        assert qpf._curations_valid({"domains": {"core": "not-a-list"}}) is False
        assert qpf._curations_valid({"domains": {"core": [123]}}) is False

    def test_bad_pinned_or_excluded_is_invalid(self):
        assert qpf._curations_valid({"pinned": "a.py"}) is False
        assert qpf._curations_valid({"pinned": [42]}) is False
        assert qpf._curations_valid({"excluded": [None]}) is False

    def test_bad_authority_value_is_invalid(self):
        assert qpf._curations_valid({"authority": {"a.py": "high"}}) is False
        assert qpf._curations_valid({"authority": ["a.py"]}) is False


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