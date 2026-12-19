import importlib.util
import math
from pathlib import Path

import pytest

PROXY_PATH = Path(__file__).resolve().parent.parent / "qdrant_proxy_final.py"


def _load_proxy():
    spec = importlib.util.spec_from_file_location("qdrant_proxy_final", PROXY_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    mod = _load_proxy()
    monkeypatch.setattr(mod, "USAGE_COUNTS_PATH", tmp_path / ".usage_counts.json")
    monkeypatch.setattr(mod, "KB_DIR", tmp_path)
    mod._usage_counts_cache["mtime"] = None
    mod._usage_counts_cache["data"] = {}
    return mod


def test_compute_ontorank_default(proxy):
    weight, reasons = proxy.compute_ontorank("doc.md", {}, {})
    assert weight == pytest.approx(1.0)
    assert reasons == []


def test_compute_ontorank_authority_overrides_pinned(proxy):
    cur = {"authority": {"a.py": 1.8}, "pinned": ["a.py"], "domains": {}}
    weight, reasons = proxy.compute_ontorank("a.py", cur, {})
    assert weight == pytest.approx(1.8)
    assert reasons == ["authority:1.8"]


def test_compute_ontorank_pinned_and_domain(proxy):
    cur = {"pinned": ["a.py"], "domains": {"rag": ["a.py"]}, "authority": {}}
    weight, reasons = proxy.compute_ontorank("a.py", cur, {})
    assert weight == pytest.approx(1.8)
    assert reasons == ["pinned", "domain:rag"]


def test_compute_ontorank_refs_boost(proxy):
    weight, reasons = proxy.compute_ontorank("a.py", {}, {"a.py": 10})
    expected = 1.0 + 0.15 * math.log1p(10)
    assert weight == pytest.approx(expected)
    assert reasons == ["refs:10"]


def test_record_and_load_usage_counts(proxy):
    proxy.record_chunk_usage(["a.py", "b.py", "a.py"])
    assert proxy.load_usage_counts() == {"a.py": 2, "b.py": 1}
