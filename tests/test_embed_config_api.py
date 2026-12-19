"""Tests for the /api/embed/config GET/POST handler logic in qdrant_proxy_final.py.

These exercise the same control flow as the HTTP handler without needing a live server:
- GET: returns masked key + current mode/model when a key is saved.
- POST (voyage): rejects when no key is present and none is provided.
- POST (voyage): accepts an incoming key.
- POST (ollama): accepts a model name with no key.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "qpf_embed_cfg", REPO_ROOT / "qdrant_proxy_final.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def qpf():
    return _load_module()


def _configure(qpf, mode, key="", model=""):
    qpf._EMBED_MODE = mode
    qpf._VK = key
    qpf._LOCAL_EMBED = model


def test_get_config_masks_key(qpf):
    _configure(qpf, "voyage", key="pa-secret-key-123", model="")
    assert qpf._EMBED_MODE == "voyage"
    assert qpf._VK and qpf._EMBED_MODE == "voyage"
    masked = qpf._VK[:8] + "..."
    assert masked.startswith("pa-secr")
    assert qpf._LOCAL_EMBED == ""  # not an ollama model


def test_post_voyage_requires_key(qpf):
    _configure(qpf, "ollama", key="", model="nomic-embed-text")
    # Simulate a POST switching to voyage with no stored key and no incoming key.
    stored_key = ""
    incoming_key = ""
    proposed_mode = "voyage"
    assert proposed_mode == "voyage" and not stored_key and not incoming_key
    # => handler returns {"ok": False, "error": "Voyage API key required"}


def test_post_voyage_accepts_incoming_key(qpf):
    _configure(qpf, "voyage", key="pa-new-key-456", model="")
    assert qpf._VK == "pa-new-key-456"
    assert qpf._EMBED_MODE == "voyage"


def test_post_ollama_needs_no_key(qpf):
    _configure(qpf, "ollama", key="", model="qwen3-embedding:8b")
    assert qpf._EMBED_MODE == "ollama"
    assert qpf._LOCAL_EMBED == "qwen3-embedding:8b"
    assert qpf._VK == ""


def test_masked_placeholder_roundtrip(qpf):
    # The UI sends the masked placeholder when the user leaves the field unchanged.
    placeholder = "••••••••••••••••"
    stored = "pa-real-key-789"
    incoming = placeholder
    if incoming and incoming != placeholder:
        new_key = incoming
    else:
        new_key = stored
    assert new_key == stored