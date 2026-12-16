import os
import sys
import types
from pathlib import Path

import pytest

# Ensure workspace root importable when running `pytest tests/test_jepa_protocol.py`
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import jepa_protocol as jp


class FakePoint:
    def __init__(self, pid, score, payload):
        self.id = pid
        self.score = score
        self.payload = payload


class FakeQueryResp:
    def __init__(self, points):
        self.points = points


class FakeQdrant:
    def __init__(self, points=None):
        self.points = list(points or [])
        self.upserts = []
        self.payload_updates = []
        self.collections_created = []

    def get_collections(self):
        return types.SimpleNamespace(collections=[types.SimpleNamespace(name=jp.JEPA_QDRANT_COLLECTION)])

    def create_collection(self, **kwargs):
        self.collections_created.append(kwargs)

    def upsert(self, collection_name, points, wait=True):
        self.upserts.append({"collection_name": collection_name, "points": points, "wait": wait})

    def query_points(self, **kwargs):
        # default: return all points; tests can override by setting ._query_points
        if hasattr(self, "_query_points"):
            return self._query_points(**kwargs)
        return FakeQueryResp(self.points)

    def search(self, **kwargs):
        if hasattr(self, "_search"):
            return self._search(**kwargs)
        return self.points

    def set_payload(self, collection_name, payload, points, wait=True):
        self.payload_updates.append(
            {"collection_name": collection_name, "payload": payload, "points": points, "wait": wait}
        )
        # mutate local point payloads so cache behavior is observable
        for p in self.points:
            if str(p.id) in {str(x) for x in points}:
                p.payload.update(payload)


@pytest.fixture(autouse=True)
def _reset_jepa(monkeypatch, tmp_path):
    monkeypatch.setenv("JEPA_ENABLED", "true")
    jp.JEPA_ENABLED = True
    jp.JEPA_EMBED_URL = "http://127.0.0.1:8190/v1/embed"
    jp.JEPA_QDRANT_COLLECTION = "contextcut_mm_latent_test"
    jp.JEPA_VECTOR_DIM = 4
    jp.JEPA_DELTA_THRESHOLD = 0.06
    jp.JEPA_DECODE_SCORE_THRESHOLD = 0.72
    jp.JEPA_LAZY_VLM_MODEL = "qwen3.5:27b"
    jp.JEPA_MIN_IMAGE_BYTES = 0
    jp.JEPA_ARTIFACT_DIR = tmp_path / "artifacts"
    jp.reset_runtime_state()
    yield
    jp.reset_runtime_state()


def _png_bytes(marker: int) -> bytes:
    # minimal bytes with PNG signature + marker so sha256 differs
    return b"\x89PNG\r\n\x1a\n" + bytes([marker]) * 128


def test_duplicate_images_filtered_without_vlm(monkeypatch):
    vec = [1.0, 0.0, 0.0, 0.0]
    monkeypatch.setattr(jp, "encode_image_latent", lambda *a, **k: list(vec))
    monkeypatch.setattr(jp, "encode_text_latent", lambda *a, **k: list(vec))

    # no qdrant/vlm should be touched for duplicate
    monkeypatch.setattr(jp, "_get_qdrant_client", lambda: (_ for _ in ()).throw(AssertionError("qdrant should not be called")))
    called = {"vlm": 0}
    monkeypatch.setattr(jp, "_decode_with_ollama", lambda *a, **k: called.__setitem__("vlm", called["vlm"] + 1) or "x")

    msg1 = {"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "AA=="}}]}
    # give real bytes via our decoder path by using actual payload bytes
    b64 = __import__("base64").b64encode(_png_bytes(1)).decode()
    msg1["content"][1]["image_url"]["url"] = f"data:image/png;base64,{b64}"
    msg2 = {"role": "tool", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}

    out1, rep1 = jp.process_messages_for_jepa([msg1], session_id="s1", source="chat")
    # first is novel but indexing will fail because qdrant is forbidden; front door should fail open? No:
    # our code tries to index novel images and on qdrant failure returns record with indexed False but still replaces prompt.
    # That still means no VLM decode was called.
    assert rep1["images_seen"] == 1
    assert called["vlm"] == 0
    # first message became a stub (indexed attempt)
    assert "Visual Artifact indexed" in str(out1[0]["content"])

    # second identical should be filtered as duplicate (no index attempt / no qdrant)
    out2, rep2 = jp.process_messages_for_jepa([msg2], session_id="s1", source="chat")
    assert rep2["filtered"] == 1
    assert "No semantic state change" in str(out2[0]["content"])
    assert jp.get_stats()["filtered_duplicates"] == 1
    assert called["vlm"] == 0


def test_novel_image_indexed_stripped_and_marked_undecoded(monkeypatch, tmp_path):
    vec = [0.0, 1.0, 0.0, 0.0]
    monkeypatch.setattr(jp, "encode_image_latent", lambda *a, **k: list(vec))
    fake = FakeQdrant()
    monkeypatch.setattr(jp, "_get_qdrant_client", lambda: fake)
    monkeypatch.setattr(jp, "ensure_collection", lambda client=None: True)

    b64 = __import__("base64").b64encode(_png_bytes(2)).decode()
    msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is on screen"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ],
    }
    out, rep = jp.process_messages_for_jepa([msg], session_id="sess", source="chat")

    assert rep["indexed"] == 1
    assert rep["filtered"] == 0
    # raw base64 must not remain in the transformed message
    dumped = str(out)
    assert b64 not in dumped
    assert "Visual Artifact indexed:" in dumped
    assert "lazy-decode armed" in dumped

    assert len(fake.upserts) == 1
    pt = fake.upserts[0]["points"][0]
    payload = pt.payload
    assert payload["decoded"] is False
    assert payload["decoded_text"] is None
    assert payload["session_id"] == "sess"
    assert payload["source_tool"] == "chat:user"
    # artifact saved on disk
    assert Path(payload["artifact_path"]).exists()
    assert Path(payload["artifact_path"]).read_bytes().startswith(b"\x89PNG")


def test_low_similarity_query_does_not_trigger_decode(monkeypatch):
    # query vector orthogonal to stored point
    monkeypatch.setattr(jp, "encode_text_latent", lambda text: [1.0, 0.0, 0.0, 0.0])
    fake = FakeQdrant([
        FakePoint("p1", 0.12, {"artifact_id": "abc123", "artifact_path": "/tmp/nope.png", "decoded": False, "decoded_text": None}),
    ])
    monkeypatch.setattr(jp, "_get_qdrant_client", lambda: fake)
    monkeypatch.setattr(jp, "ensure_collection", lambda client=None: True)
    calls = {"n": 0}
    monkeypatch.setattr(jp, "_decode_with_ollama", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1) or "decoded")

    hits = jp.retrieve_and_lazy_decode("unrelated query", score_threshold=0.72)
    assert hits == []
    assert calls["n"] == 0
    assert jp.get_stats()["lazy_decodes_triggered"] == 0

def test_high_similarity_decodes_once_then_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(jp, "encode_text_latent", lambda text: [0.0, 1.0, 0.0, 0.0])
    artifact = tmp_path / "shot.png"
    artifact.write_bytes(_png_bytes(7))
    fake = FakeQdrant([
        FakePoint(
            "11111111-1111-1111-1111-111111111111",
            0.91,
            {
                "artifact_id": "deadbeefcafebabe",
                "artifact_path": str(artifact),
                "decoded": False,
                "decoded_text": None,
                "source_tool": "chat:user",
            },
        ),
    ])
    monkeypatch.setattr(jp, "_get_qdrant_client", lambda: fake)
    monkeypatch.setattr(jp, "ensure_collection", lambda client=None: True)

    calls = {"n": 0}

    def fake_decode(path, model=None, upstream=None):
        calls["n"] += 1
        assert path == str(artifact)
        return "UI: login screen. Error: invalid password."

    monkeypatch.setattr(jp, "_decode_with_ollama", fake_decode)

    hits1 = jp.retrieve_and_lazy_decode("login error screenshot", score_threshold=0.72)
    assert len(hits1) == 1
    assert hits1[0]["decoded"] is True
    assert hits1[0]["cache_hit"] is False
    assert "invalid password" in (hits1[0]["decoded_text"] or "")
    assert calls["n"] == 1
    assert len(fake.payload_updates) == 1
    assert fake.payload_updates[0]["payload"]["decoded"] is True

    # second query should use cached decoded_text (no VLM call)
    hits2 = jp.retrieve_and_lazy_decode("password error on login", score_threshold=0.72)
    assert len(hits2) == 1
    assert hits2[0]["decoded"] is True
    assert hits2[0]["cache_hit"] is True
    assert calls["n"] == 1  # no second decode

    stats = jp.get_stats()
    assert stats["lazy_decodes_triggered"] == 1
    assert stats["cache_hits"] == 1


def test_process_messages_fails_open_when_sidecar_unavailable(monkeypatch):
    monkeypatch.setattr(jp, "encode_image_latent", lambda *a, **k: None)
    # even if qdrant exists, no vector means no index and original should remain
    monkeypatch.setattr(jp, "_get_qdrant_client", lambda: (_ for _ in ()).throw(AssertionError("no qdrant")))
    b64 = __import__("base64").b64encode(_png_bytes(9)).decode()
    msg = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}
    out, rep = jp.process_messages_for_jepa([msg], session_id="s", source="chat")
    # fail open: original content preserved
    assert out[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert rep["indexed"] == 0
    assert rep["filtered"] == 0


def test_format_visual_recall_block():
    block = jp.format_visual_recall_block([
        {"artifact_id": "abcdef1234567890", "score": 0.88, "cache_hit": False, "decoded_text": "UI: dashboard"},
        {"artifact_id": "0000", "score": 0.9, "cache_hit": True, "decoded_text": "   "},
    ])
    assert "Visual memory recall (JEPA" in block
    assert "abcdef123456" in block
    assert "lazy-decoded" in block
    assert "UI: dashboard" in block


def test_embed_latency_tracked_in_stats(monkeypatch):
    # successful sidecar embeds should record a rolling average latency
    calls = {"n": 0}

    def fake_post(url, payload, timeout):
        calls["n"] += 1
        return {"vector": [1.0, 0.0, 0.0, 0.0]}

    monkeypatch.setattr(jp, "_post_json", fake_post)
    v1 = jp.encode_image_latent(_png_bytes(1))
    v2 = jp.encode_image_latent(_png_bytes(2))
    assert v1 is not None and v2 is not None
    stats = jp.get_stats()
    assert stats["embed_calls_ok"] == 2
    assert isinstance(stats["avg_embed_latency_ms"], float)
    assert stats["avg_embed_latency_ms"] >= 0.0
    assert jp._stats["embed_latency_ms_total"] > 0.0
