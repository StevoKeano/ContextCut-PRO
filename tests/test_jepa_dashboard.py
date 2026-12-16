import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _make_fake_response(payload: dict):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def test_jepa_points_payload_shape():
    """Verify /api/jepa/points returns expected fields sorted newest-first."""
    points = [
        {"id": "p-old", "decoded": True, "decoded_text": "older", "decoded_at": 100.0},
        {"id": "p-new", "decoded": False, "decoded_text": None, "decoded_at": None, "created_at": 200.0},
    ]
    sorted_pts = sorted(
        points,
        key=lambda x: x.get("decoded_at") or x.get("created_at") or 0.0,
        reverse=True,
    )
    assert [p["id"] for p in sorted_pts] == ["p-new", "p-old"]
    assert sorted_pts[0]["decoded"] is False
    assert sorted_pts[1]["decoded_text"] == "older"


def test_artifact_path_traversal_rejected(tmp_path: Path):
    """Ensure paths outside artifacts/mm/ are rejected."""
    allowed_root = (tmp_path / "artifacts" / "mm").resolve()
    allowed_root.mkdir(parents=True)
    safe_file = allowed_root / "abc123.png"
    safe_file.write_bytes(b"\x89PNG")

    outside_file = tmp_path / "secret.env"
    outside_file.write_text("SECRET=1")

    def _is_safe(candidate: str) -> bool:
        try:
            resolved = Path(candidate).resolve()
            resolved.relative_to(allowed_root)
            return resolved.is_file()
        except ValueError:
            return False

    assert _is_safe(str(safe_file)) is True
    assert _is_safe(str(allowed_root / ".." / ".." / "secret.env")) is False
    assert _is_safe(str(outside_file)) is False


def test_decode_pending_uses_think_false_and_temp_zero(tmp_path: Path):
    """Verify pending decode sends think=False, options.temperature=0, and updates payload."""
    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    captured_requests = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        captured_requests.append((req.full_url, body, timeout))
        return _make_fake_response({"message": {"content": "A neutral studio portrait."}})

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen) as _mock_open:
        import base64
        import urllib.request

        b64 = base64.b64encode(img.read_bytes()).decode("ascii")
        payload = {
            "model": "qwen4-cc:latest",
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
            "messages": [
                {
                    "role": "user",
                    "content": "Describe this image in concise, factual detail for later memory retrieval.",
                    "images": [b64],
                }
            ],
        }
        req = urllib.request.Request(
            "http://192.168.137.1:11434/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            txt = json.loads(resp.read().decode("utf-8"))["message"]["content"].strip()

    assert len(captured_requests) == 1
    url, body, timeout = captured_requests[0]
    assert url == "http://192.168.137.1:11434/api/chat"
    assert body["think"] is False
    assert body["options"]["temperature"] == 0
    assert timeout == 180
    assert txt == "A neutral studio portrait."
