#!/usr/bin/env python3
# Version: fbe5ec4 — grep for this to verify you're on the latest commit
"""
ContextCut-PRO — Qdrant-enriching reverse proxy for any local LLM endpoint.

  Proxy port    (CONTEXTCUT_PROXY_PORT)      — receives requests, injects context, forwards to LLM
  Dashboard port (CONTEXTCUT_DASHBOARD_PORT)  — Chat interface + real-time monitor

Configuration via environment variables (all optional — defaults shown):
  CONTEXTCUT_UPSTREAM        http://localhost:11434   Ollama or OpenAI-compatible endpoint
  CONTEXTCUT_QDRANT_HOST     localhost                Qdrant host
  CONTEXTCUT_QDRANT_PORT     6333                     Qdrant port
  CONTEXTCUT_COLLECTION      contextcut               Qdrant collection name
  CONTEXTCUT_PROXY_PORT      18788                    Proxy listen port
  CONTEXTCUT_DASHBOARD_PORT  18787                    Dashboard listen port
  CONTEXTCUT_CTX_LIMIT       32768                    Model context window size
  CONTEXTCUT_REASONING_BUDGET_TOKENS  256             Strata thinking cap (0 disables)
  CONTEXTCUT_TOP_K           5                        Max Qdrant chunks to retrieve
  CONTEXTCUT_MIN_SCORE       0.30                     Minimum relevance score (0.0-1.0)
  CONTEXTCUT_MODEL                                    Default model name for chat tab
  DIFFUSION_WORKER_URL       http://127.0.0.1:8189    Sibling diffusion worker endpoint
  DIFFUSION_IMAGE_BASE_URL   (auto)                   Override returned image link base URL
  DIFFUSION_ENABLED          true                     Expose local image generation/edits
  DIFFUSION_OUTPUT_DIR       ./outputs/images         Shared generated-image directory
  TTS_BASE_URL               http://localhost:8000/v1 BlueTTS OpenAI-compatible endpoint
  TTS_API_KEY                local                    Bearer key sent to BlueTTS
  TTS_DEFAULT_VOICE          noa                      Default voice for speech requests
  TTS_FORMAT                 wav                      Output format (wav/pcm/mp3/flac/opus/aac)
  TTS_ENABLED                true                     Expose local text-to-speech tools/routes
  TTS_OUTPUT_DIR             ./outputs/audio          Shared generated-audio directory
  VOYAGE_API_KEY             (required)               Voyage AI API key
"""

import os
import sys
import uuid
import json
import asyncio
import html
import time
import socket
import sqlite3
import random
import threading
import platform
import hashlib
import base64
import codecs
import ipaddress
import urllib.request
import urllib.error
import urllib.parse
import re
import fnmatch
import math
from collections import deque
from pathlib import Path
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

from diffusion import client as diffusion_client
from diffusion.tools import make_image_tools
from tts import client as tts_client
from tts.tools import make_tts_tools
from untrusted_content import UNTRUSTED_GUIDANCE, strip_untrusted_markers, wrap_untrusted
from capabilities import CAPABILITIES_BLURB, capabilities_block, is_meta_question
from scan_sanitize import sanitize_scan_html
from agent_policy import is_private_url
from injection_guard import get_alerts_since, get_recent_alerts, latest_seq

try:
    from langchain_openai import StreamChunkTimeoutError
except ImportError:  # pragma: no cover - optional dependency drift
    class StreamChunkTimeoutError(TimeoutError):
        timeout_s = 0.0
        model_name = None
        chunks_received = 0

_VOYAGE_AVAILABLE = False
_voyage_mod = None
try:
    import voyageai

    _voyage_mod = voyageai
    _VOYAGE_AVAILABLE = True
except ImportError:
    pass

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    VectorParams,
    PointIdsList,
    Filter,
    FieldCondition,
    MatchValue,
)

# BM25 hybrid search
try:
    from bm25_store import BM25Index, BM25_AVAILABLE
except Exception as e:
    print(f"[contextcut] BM25 import failed: {e}")
    BM25_AVAILABLE = False
    BM25Index = None

_bm25_index = None
_bm25_lock = threading.Lock()

EMBED_DIM_MAP = {
    "nomic-embed-text": 768,
    "nomic-embed-text-v1.5": 768,
    "nomic-embed-text-v2-moe": 768,
    "mxbai-embed-large": 1024,
    "bge-m3": 1024,
    "qwen3-embedding:0.6b": 4096,
    "qwen3-embedding:4b": 4096,
    "qwen3-embedding:8b": 4096,
    "snowflake-arctic-embed-l": 1024,
    "all-minilm": 384,
}


_FONT_TAG_RE = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)


def _strip_font_tags(value):
    """Remove stray font/XML styling tags without touching inner text or LaTeX."""
    if isinstance(value, str):
        return _FONT_TAG_RE.sub("", value)
    return value


def _clean_font_tags(value):
    if isinstance(value, str):
        return _strip_font_tags(value)
    if isinstance(value, list):
        return [_clean_font_tags(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean_font_tags(item) for key, item in value.items()}
    return value


def _get_embed_dim(model: str) -> int:
    if not model:
        return 1024
    base = model.split(":")[0]
    return EMBED_DIM_MAP.get(model, EMBED_DIM_MAP.get(base, 1024))


def _file_id(path: Path) -> str:
    return hashlib.md5(str(path).encode()).hexdigest()


def _remove_qdrant_point(path: Path):
    try:
        qc = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        qc.delete(
            collection_name=COLLECTION,
            points_selector=Filter(
                must=[FieldCondition(key="filename", match=MatchValue(value=path.name))]
            ),
        )
        return True
    except Exception as e:
        print(f"[contextcut] Qdrant delete error for {path.name}: {e}")
        return False


# ── Secure Credential Manager (Machine-bound encryption) ─────────────────────
class CredentialManager:
    """Stores API keys encrypted with a machine-derived key.
    If copied to another machine, the file is useless."""

    _cred_file = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), ".contextcut_creds.enc"
    )

    @staticmethod
    def _machine_key():
        raw = ""
        try:
            if platform.system() == "Linux":
                with open("/etc/machine-id") as f:
                    raw = f.read().strip()
            elif platform.system() == "Darwin":
                import subprocess

                raw = subprocess.check_output(
                    ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                    encoding="utf-8",
                ).strip()

                match = re.search(r'"IOPlatformSerialNumber"\s*=\s*"([^"]+)"', raw)
                if match:
                    raw = match.group(1)
            else:
                raw = platform.node()
        except Exception:
            raw = "fallback-constant-key"
        return hashlib.sha256(raw.encode()).digest()

    @classmethod
    def _get_fernet(cls):
        from cryptography.fernet import Fernet

        key = base64.urlsafe_b64encode(cls._machine_key())
        return Fernet(key)

    @classmethod
    def save(cls, key_name, value):
        creds = cls.load_all()
        creds[key_name] = value
        f = cls._get_fernet()
        encrypted = f.encrypt(json.dumps(creds).encode())
        with open(cls._cred_file, "wb") as fh:
            fh.write(encrypted)
        os.chmod(cls._cred_file, 0o600)

    @classmethod
    def get(cls, key_name):
        return cls.load_all().get(key_name)

    @classmethod
    def load_all(cls):
        if not os.path.exists(cls._cred_file):
            return {}
        try:
            f = cls._get_fernet()
            with open(cls._cred_file, "rb") as fh:
                encrypted = fh.read()
            return json.loads(f.decrypt(encrypted).decode())
        except Exception:
            return {}


# ── Config ────────────────────────────────────────────────────────────────────
UPSTREAM = os.getenv("CONTEXTCUT_UPSTREAM", "http://localhost:11434")
QDRANT_HOST = os.getenv("CONTEXTCUT_QDRANT_HOST", "localhost")
QDRANT_PORT = int(os.getenv("CONTEXTCUT_QDRANT_PORT", "6333"))
COLLECTION = os.getenv("CONTEXTCUT_COLLECTION", "contextcut")
KB_DIR = Path(
    os.getenv("CONTEXTCUT_KB_DIR", str(Path.home() / "contextcut" / "knowledge"))
).expanduser()

ALLOWED_EXT = {
    ".md",
    ".txt",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".css",
    ".csv",
    ".json",
    ".xml",
    ".yaml",
    ".yml",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".sh",
    ".sql",
    ".log",
    ".pdf",
    ".docx",
    ".xlsx",
}
GLOSSARY_PATH = KB_DIR / ".glossary.json"
_glossary_cache = {"mtime": None, "data": {}}


def _glossary_valid(data) -> bool:
    return isinstance(data, dict) and all(
        isinstance(v, list) and all(isinstance(a, str) for a in v)
        for v in data.values()
    )


def load_glossary() -> dict:
    """Load the user glossary (canonical term -> aliases). Empty dict if absent.

    Mtime-checked so edits in ~/contextcut/knowledge/.glossary.json take effect
    immediately without a proxy restart.
    """
    try:
        mtime = GLOSSARY_PATH.stat().st_mtime
    except OSError:
        _glossary_cache["mtime"] = None
        _glossary_cache["data"] = {}
        return {}
    if _glossary_cache["mtime"] != mtime:
        try:
            data = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))
            if not _glossary_valid(data):
                data = {}
        except Exception:
            data = {}
        _glossary_cache["mtime"] = mtime
        _glossary_cache["data"] = data
    return _glossary_cache["data"]


def save_glossary(data) -> None:
    """Validate and persist the glossary map. Raises ValueError on bad shape."""
    if not _glossary_valid(data):
        raise ValueError("glossary must be an object mapping terms to lists of strings")
    KB_DIR.mkdir(parents=True, exist_ok=True)
    GLOSSARY_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    _glossary_cache["mtime"] = GLOSSARY_PATH.stat().st_mtime
    _glossary_cache["data"] = data


def expand_query_glossary(query: str) -> tuple[str, list[str]]:
    """Expand a query with glossary aliases for lexical (BM25) search only.

    Matches glossary keys and aliases case-insensitively against the query and
    appends any missing counterpart terms. The dense embedding query is never
    modified — callers pass the original query to the vector search.
    Returns (expanded_query, fired_labels).
    """
    glossary = load_glossary()
    if not glossary:
        return query, []
    ql = query.lower()
    fired = []
    additions = []
    for term, aliases in glossary.items():
        keys = [term] + [a for a in aliases if isinstance(a, str)]
        hit_key = None
        hit_alias = None
        for k in keys:
            kl = k.lower().strip()
            if kl and (f" {kl} " in f" {ql} " or kl in ql):
                if k == term:
                    hit_key = k
                else:
                    hit_alias = k
                break
        if hit_key is None:
            continue
        fired.append(f"{hit_key} -> {', '.join(glossary[hit_key])}")
        for k in keys:
            if k.lower() not in ql and k not in additions:
                additions.append(k)
    if not additions:
        return query, fired
    expanded = query + " " + " ".join(additions)
    return expanded, fired


CURATIONS_PATH = KB_DIR / ".curations.json"
_curations_cache = {"mtime": None, "data": {}}


def _default_curations() -> dict:
    return {"domains": {}, "pinned": [], "excluded": [], "authority": {}}


def _curations_valid(data) -> bool:
    if not isinstance(data, dict):
        return False
    domains = data.get("domains", {})
    pinned = data.get("pinned", [])
    excluded = data.get("excluded", [])
    authority = data.get("authority", {})
    return (
        isinstance(domains, dict)
        and all(
            isinstance(k, str)
            and isinstance(v, list)
            and all(isinstance(x, str) for x in v)
            for k, v in domains.items()
        )
        and isinstance(pinned, list)
        and all(isinstance(x, str) for x in pinned)
        and isinstance(excluded, list)
        and all(isinstance(x, str) for x in excluded)
        and isinstance(authority, dict)
        and all(
            isinstance(k, str) and isinstance(v, (int, float))
            for k, v in authority.items()
        )
    )


def load_curations() -> dict:
    """Load the user curations dict. Empty defaults if absent.

    Mtime-checked so edits in ~/contextcut/knowledge/.curations.json take effect
    immediately without a proxy restart.
    """
    try:
        mtime = CURATIONS_PATH.stat().st_mtime
    except OSError:
        _curations_cache["mtime"] = None
        _curations_cache["data"] = _default_curations()
        return _curations_cache["data"]
    if _curations_cache["mtime"] != mtime:
        try:
            data = json.loads(CURATIONS_PATH.read_text(encoding="utf-8"))
            if not _curations_valid(data):
                data = _default_curations()
            else:
                data = {
                    "domains": data.get("domains", {}),
                    "pinned": data.get("pinned", []),
                    "excluded": data.get("excluded", []),
                    "authority": data.get("authority", {}),
                }
        except Exception:
            data = _default_curations()
        _curations_cache["mtime"] = mtime
        _curations_cache["data"] = data
    return _curations_cache["data"]


def save_curations(data) -> None:
    """Validate and persist the curations dict. Raises ValueError on bad shape."""
    if not _curations_valid(data):
        raise ValueError(
            "curations must be a dict with domains, pinned, excluded, and authority"
        )
    normalized = {
        "domains": data.get("domains", {}),
        "pinned": data.get("pinned", []),
        "excluded": data.get("excluded", []),
        "authority": data.get("authority", {}),
    }
    KB_DIR.mkdir(parents=True, exist_ok=True)
    CURATIONS_PATH.write_text(
        json.dumps(normalized, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    _curations_cache["mtime"] = CURATIONS_PATH.stat().st_mtime
    _curations_cache["data"] = normalized


USAGE_COUNTS_PATH = KB_DIR / ".usage_counts.json"
_usage_counts_cache = {"mtime": None, "data": {}}


def load_usage_counts() -> dict:
    """Load the chunk usage counts dict. Returns {} if absent or invalid.

    Mtime-checked so external edits take effect without a proxy restart.
    """
    try:
        mtime = USAGE_COUNTS_PATH.stat().st_mtime
    except OSError:
        _usage_counts_cache["mtime"] = None
        _usage_counts_cache["data"] = {}
        return _usage_counts_cache["data"]
    if _usage_counts_cache["mtime"] != mtime:
        try:
            data = json.loads(USAGE_COUNTS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        _usage_counts_cache["mtime"] = mtime
        _usage_counts_cache["data"] = data
    return _usage_counts_cache["data"]


def record_chunk_usage(sources: list) -> None:
    """Increment usage counts for each non-empty source string and persist JSON."""
    counts = load_usage_counts()
    changed = False
    for src in sources or []:
        if isinstance(src, str) and src.strip():
            counts[src] = int(counts.get(src, 0)) + 1
            changed = True
    if not changed:
        return
    try:
        KB_DIR.mkdir(parents=True, exist_ok=True)
        USAGE_COUNTS_PATH.write_text(
            json.dumps(counts, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        _usage_counts_cache["mtime"] = USAGE_COUNTS_PATH.stat().st_mtime
        _usage_counts_cache["data"] = counts
    except OSError:
        pass


def compute_ontorank(src: str, cur: dict, usage: dict | None = None) -> tuple[float, list[str]]:
    """Compute the ranking weight for a source file from curation + usage signals."""
    weight = 1.0
    reasons = []
    if src in cur.get("authority", {}):
        weight *= float(cur["authority"][src])
        reasons.append(f"authority:{cur['authority'][src]}")
    elif src in cur.get("pinned", []):
        weight *= 1.5
        reasons.append("pinned")
    for dom, files in cur.get("domains", {}).items():
        if src in files:
            weight *= 1.2
            reasons.append(f"domain:{dom}")
    refs = int((usage or {}).get(src, 0))
    if refs > 0:
        weight *= 1.0 + 0.15 * math.log1p(refs)
        reasons.append(f"refs:{refs}")
    return (weight, reasons)


LISTEN_PORT = int(os.getenv("CONTEXTCUT_PROXY_PORT", "18788"))
DASHBOARD_PORT = int(os.getenv("CONTEXTCUT_DASHBOARD_PORT", "18787"))
CTX_LIMIT = int(os.getenv("CONTEXTCUT_CTX_LIMIT", "32768"))
TOP_K = int(os.getenv("CONTEXTCUT_TOP_K", "5"))
MIN_SCORE = float(os.getenv("CONTEXTCUT_MIN_SCORE", "0.50"))
MAX_CTX_CHARS = int(os.getenv("CONTEXTCUT_MAX_CTX_CHARS", str(CTX_LIMIT * 3)))
DEFAULT_MODEL = os.getenv("CONTEXTCUT_MODEL", "qwen3:14b-q8_0")
PROXY_RETRIES = int(os.getenv("CONTEXTCUT_RETRIES", "2"))
PROXY_RETRY_BACKOFF = float(os.getenv("CONTEXTCUT_RETRY_BACKOFF", "1.0"))

# Fast/slow model routing (Ember/Wonder pattern)
FAST_ROUTER_ENABLED = os.getenv("CONTEXTCUT_FAST_ROUTER_ENABLED", "true").strip().lower() in ("1","true","yes","on")
FAST_MODEL = os.getenv("CONTEXTCUT_FAST_MODEL", "").strip()
FAST_MAX_TOKENS = int(os.getenv("CONTEXTCUT_FAST_MAX_TOKENS", "1200"))
_ROUTE_STATS = {"fast_routed": 0, "deep_routed": 0, "last_route_reason": "init"}

# HITL / watcher / preference-memory feature flags
HITL_GATE_ENABLED_DEFAULT = os.getenv("CONTEXTCUT_HITL_GATE_ENABLED", "true").strip().lower() in ("1","true","yes","on")
HITL_TIMEOUT_SEC = int(os.getenv("CONTEXTCUT_HITL_TIMEOUT_SEC", "300"))
WATCHER_ENABLED = os.getenv("CONTEXTCUT_WATCHER_ENABLED", "true").strip().lower() in ("1","true","yes","on")
ALERT_WEBHOOK_URL = os.getenv("CONTEXTCUT_ALERT_WEBHOOK_URL", "").strip()
PREF_MEMORY_ENABLED = os.getenv("CONTEXTCUT_PREF_MEMORY_ENABLED", "true").strip().lower() in ("1","true","yes","on")


DIFFUSION_WORKER_URL = os.getenv("DIFFUSION_WORKER_URL", "http://127.0.0.1:8189")
DIFFUSION_ENABLED = os.getenv("DIFFUSION_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
OUTPUTS_DIR = Path(
    os.getenv(
        "DIFFUSION_OUTPUT_DIR",
        str(Path(__file__).resolve().parent / "outputs" / "images"),
    )
).expanduser().resolve()
diffusion_client.configure(DIFFUSION_WORKER_URL, DIFFUSION_ENABLED)

# JEPA multimodal front-door (decoder-free latent filter + lazy decode)
JEPA_ENABLED = os.getenv("JEPA_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
JEPA_EMBED_URL = os.getenv("JEPA_EMBED_URL", "http://192.168.137.1:8190/v1/embed").strip()
JEPA_QDRANT_COLLECTION = os.getenv("JEPA_QDRANT_COLLECTION", "contextcut_mm_latent").strip() or "contextcut_mm_latent"
JEPA_VECTOR_DIM = int(os.getenv("JEPA_VECTOR_DIM", "768"))
JEPA_DELTA_THRESHOLD = float(os.getenv("JEPA_DELTA_THRESHOLD", "0.06"))
JEPA_DECODE_SCORE_THRESHOLD = float(os.getenv("JEPA_DECODE_SCORE_THRESHOLD", "0.72"))
JEPA_LAZY_VLM_MODEL = os.getenv("JEPA_LAZY_VLM_MODEL", "qwen3.5:27b").strip() or "qwen3.5:27b"
_jepa = None
def _get_jepa():
    global _jepa
    if _jepa is False:
        return None
    if _jepa is None:
        try:
            import jepa_protocol as _jp
            _jp.JEPA_ENABLED = JEPA_ENABLED
            _jp.JEPA_EMBED_URL = JEPA_EMBED_URL
            _jp.JEPA_QDRANT_COLLECTION = JEPA_QDRANT_COLLECTION
            _jp.JEPA_VECTOR_DIM = JEPA_VECTOR_DIM
            _jp.JEPA_DELTA_THRESHOLD = JEPA_DELTA_THRESHOLD
            _jp.JEPA_DECODE_SCORE_THRESHOLD = JEPA_DECODE_SCORE_THRESHOLD
            _jp.JEPA_LAZY_VLM_MODEL = JEPA_LAZY_VLM_MODEL
            _jepa = _jp
        except Exception as _e:
            _slog(f"[jepa] disabled (import error): {_e}")
            _jepa = False
    return _jepa


TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://localhost:8000/v1")
TTS_API_KEY = os.getenv("TTS_API_KEY", "local")
TTS_DEFAULT_VOICE = os.getenv("TTS_DEFAULT_VOICE", "noa")
TTS_FORMAT = os.getenv("TTS_FORMAT", "wav")
TTS_ENABLED = os.getenv("TTS_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
tts_client.configure(
    base_url=TTS_BASE_URL,
    api_key=TTS_API_KEY,
    voice=TTS_DEFAULT_VOICE,
    response_format=TTS_FORMAT,
    enabled=TTS_ENABLED,
)

_TTS_EVENT_LOCK = threading.Lock()
_TTS_EVENTS = deque(maxlen=200)
_TTS_EVENT_SEQ = {"value": 0}


def announce_tts_event(payload: dict) -> dict:
    url = str(payload.get("url") or "").strip()
    if not url.startswith("/outputs/audio/"):
        raise ValueError("url must be under /outputs/audio/")
    with _TTS_EVENT_LOCK:
        _TTS_EVENT_SEQ["value"] += 1
        event = {
            "seq": _TTS_EVENT_SEQ["value"],
            "run_id": str(payload.get("run_id") or "")[:80],
            "step": str(payload.get("step") or "")[:80],
            "role": str(payload.get("role") or "assistant")[:40],
            "voice": str(payload.get("voice") or tts_client.DEFAULT_VOICE)[:40],
            "url": url,
            "text": str(payload.get("text") or "")[:500],
            "ts": time.time(),
        }
        _TTS_EVENTS.append(event)
        try:
            log_path = Path(tts_client.OUTPUT_DIR) / "handoff-events.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return {"ok": True, "seq": event["seq"], "event": event}


def get_tts_events(since: int = 0) -> list[dict]:
    with _TTS_EVENT_LOCK:
        return [dict(event) for event in _TTS_EVENTS if event["seq"] > since]


def latest_tts_event_seq() -> int:
    with _TTS_EVENT_LOCK:
        return _TTS_EVENT_SEQ["value"]


def reset_tts_events() -> None:
    with _TTS_EVENT_LOCK:
        _TTS_EVENTS.clear()
        _TTS_EVENT_SEQ["value"] = 0


def diffusion_model_names() -> list:
    return list(diffusion_client.model_ids()) if DIFFUSION_ENABLED else []


# ── Dynamic Provider Settings ────────────────────────────────────────────────
PROVIDERS = {
    "Ollama": {"url": "http://localhost:11434", "key_required": False},
    "OpenAI": {"url": "https://api.openai.com", "key_required": True},
    "OpenRouter": {"url": "https://openrouter.ai/api", "key_required": True},
    "Anthropic": {"url": "https://api.anthropic.com", "key_required": True},
    "xAI": {"url": "https://api.x.ai", "key_required": True},
    "Custom": {"url": "", "key_required": True},
}
_provider_name = "Ollama"
_custom_base_url = ""
_ollama_url = ""
_api_key = ""
_free_only = False
_local_only = True
_selected_model = DEFAULT_MODEL


def load_saved_credentials():
    global \
        _provider_name, \
        _custom_base_url, \
        _ollama_url, \
        _api_key, \
        _free_only, \
        _local_only, \
        _selected_model, \
        DIFFUSION_WORKER_URL, \
        DIFFUSION_ENABLED, \
        TTS_BASE_URL, \
        TTS_API_KEY, \
        TTS_DEFAULT_VOICE, \
        TTS_FORMAT, \
        TTS_ENABLED
    global _EMBED_MODE, _VK, _LOCAL_EMBED
    creds = CredentialManager.load_all()
    if creds.get("diffusion_worker_url"):
        DIFFUSION_WORKER_URL = creds["diffusion_worker_url"]
    if creds.get("diffusion_enabled") is not None:
        DIFFUSION_ENABLED = bool(creds["diffusion_enabled"])
    diffusion_client.configure(DIFFUSION_WORKER_URL, DIFFUSION_ENABLED)
    if creds.get("tts_base_url"):
        TTS_BASE_URL = creds["tts_base_url"]
    if creds.get("tts_api_key"):
        TTS_API_KEY = creds["tts_api_key"]
    if creds.get("tts_default_voice"):
        TTS_DEFAULT_VOICE = creds["tts_default_voice"]
    if creds.get("tts_format"):
        TTS_FORMAT = creds["tts_format"]
    if creds.get("tts_enabled") is not None:
        TTS_ENABLED = bool(creds["tts_enabled"])
    tts_client.configure(
        base_url=TTS_BASE_URL,
        api_key=TTS_API_KEY,
        voice=TTS_DEFAULT_VOICE,
        response_format=TTS_FORMAT,
        enabled=TTS_ENABLED,
    )
    _provider_name = creds.get("provider", "Ollama")
    _custom_base_url = creds.get("custom_url", "")
    _ollama_url = creds.get("ollama_url", "")
    _api_key = creds.get("api_key", "")
    _free_only = creds.get("free_only", False)
    _local_only = creds.get("local_only", True)
    _selected_model = creds.get("model", DEFAULT_MODEL) or DEFAULT_MODEL

    saved_embed_mode = creds.get("embed_mode", "")
    if saved_embed_mode:
        _EMBED_MODE = saved_embed_mode
    saved_voyage = creds.get("voyage_key", "")
    if saved_voyage:
        _VK = saved_voyage
    saved_model = creds.get("embed_model", "")
    if saved_model:
        _LOCAL_EMBED = saved_model


def normalize_custom_base(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def get_current_upstream():
    global _provider_name, _custom_base_url, _ollama_url
    if _provider_name == "Custom":
        return normalize_custom_base(_custom_base_url)
    if _provider_name == "Ollama":
        return _ollama_url if _ollama_url else UPSTREAM
    return PROVIDERS.get(_provider_name, {}).get("url", "")


def get_current_api_key():
    return _api_key if PROVIDERS.get(_provider_name, {}).get("key_required") else None


def is_local_lan_upstream(url: str | None = None) -> bool:
    """True for loopback/private-LAN upstreams that do not send data off-LAN."""
    target = (url or get_current_upstream() or "").strip()
    if not target:
        return False
    try:
        parsed = urllib.parse.urlparse(target)
    except Exception:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # Treat loopback and RFC1918/link-local as local/LAN. Exclude docs/TEST-NET
    # and other non-global reserved ranges that are not on the user's LAN.
    if ip.is_loopback or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        rfc1918 = (
            ip in ipaddress.ip_network("10.0.0.0/8")
            or ip in ipaddress.ip_network("172.16.0.0/12")
            or ip in ipaddress.ip_network("192.168.0.0/16")
        )
        return rfc1918
    return bool(getattr(ip, "is_private", False) and not ip.is_global)


def is_cloud_provider(provider: str | None = None, upstream: str | None = None) -> bool:
    prov = provider if provider is not None else _provider_name
    url = upstream if upstream is not None else get_current_upstream()
    if prov == "Ollama":
        return not _local_only
    return not is_local_lan_upstream(url)


_MODEL_TOOL_WARNING_CACHE = {}


def model_tool_template_warning(model_name: str, upstream: str | None = None,
                                provider: str | None = None) -> str | None:
    """Return an advisory warning for Ollama models without a tools template.

    Some models advertise tool capability but have an empty/short chat template,
    which makes them prone to printing raw ``<function=...>`` syntax as text.
    This is advisory only: the agent still runs, and the runtime repairs raw
    calls when possible.
    """
    if not model_name:
        return None
    prov = provider if provider is not None else _provider_name
    if prov != "Ollama":
        return None
    base = (upstream or get_current_upstream() or "").rstrip("/")
    if not base:
        return None
    cache_key = f"{base}|{model_name}"
    now = time.time()
    cached = _MODEL_TOOL_WARNING_CACHE.get(cache_key)
    if cached and now - cached[0] < 300:
        return cached[1]

    warning = None
    try:
        payload = json.dumps({"model": model_name}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/show",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        caps = {str(c).lower() for c in (data.get("capabilities") or [])}
        template = (data.get("template") or "").lower()
        has_tool_caps = "tools" in caps
        has_tool_template = any(
            marker in template
            for marker in (
                "tool_call",
                "tool_calls",
                "<tools",
                "tools>",
                ".tools",
                "<function",
                "function=",
            )
        )
        if not has_tool_caps:
            warning = (
                f"Model '{model_name}' does not advertise tool support. Agent mode "
                "may fail; switch to qwen3:14b-q8_0 or qwen3:32b, or turn Agent OFF."
            )
        elif not has_tool_template:
            warning = (
                f"Model '{model_name}' advertises tools but its Ollama template has "
                "no tool-call scaffolding. If it prints raw <function=...> text, "
                "switch to qwen3:14b-q8_0 or qwen3:32b, or turn Agent OFF."
            )
    except Exception:
        warning = None
    _MODEL_TOOL_WARNING_CACHE[cache_key] = (now, warning)
    return warning


load_saved_credentials()
DEFAULT_TEMP = float(os.getenv("CONTEXTCUT_TEMP", "0.7"))
DEFAULT_MAX_TK = int(os.getenv("CONTEXTCUT_MAX_TOKENS", "8192"))
MAX_OUTPUT_TOKENS = int(os.getenv("CONTEXTCUT_MAX_OUTPUT_TOKENS", str(DEFAULT_MAX_TK)))
DEFAULT_REASONING_BUDGET_TOKENS = int(
    os.getenv("CONTEXTCUT_REASONING_BUDGET_TOKENS", "256")
)
STRATA_METRICS_URL = os.getenv("CONTEXTCUT_STRATA_METRICS_URL", os.getenv("STRATA_METRICS_URL", "")).strip()
STRATA_METRICS_API_KEY = os.getenv(
    "CONTEXTCUT_STRATA_API_KEY", os.getenv("STRATA_API_KEY", "")
).strip()
MAX_BODY_BYTES = int(os.getenv("CONTEXTCUT_MAX_BODY_BYTES", str(16 * 1024 * 1024)))
MAX_LOOP_RETRIES = int(os.getenv("CONTEXTCUT_MAX_LOOP_RETRIES", "5"))
AGENT_RECURSION_LIMIT = max(
    25, int(os.getenv("CONTEXTCUT_AGENT_RECURSION_LIMIT", "150"))
)
APPROVAL_TIMEOUT = int(os.getenv("CONTEXTCUT_APPROVAL_TIMEOUT", "300"))
BIND_HOST = os.getenv("CONTEXTCUT_BIND", "0.0.0.0")
DEFAULT_TOP_P = float(os.getenv("CONTEXTCUT_TOP_P", "1.0"))
CLIENT_TIMEOUT_MS = int(os.getenv("CONTEXTCUT_CLIENT_TIMEOUT", "900")) * 1000
UPSTREAM_TIMEOUT = int(os.getenv("CONTEXTCUT_UPSTREAM_TIMEOUT", "600"))
AGENT_TIMEOUT = int(os.getenv("CONTEXTCUT_AGENT_TIMEOUT", "900"))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "")
    if not raw:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


USE_OPENCODE = _env_bool("CONTEXTCUT_USE_OPENCODE", False)
OPENCODE_CACHE = _env_bool("CONTEXTCUT_OPENCODE_CACHE", False)
# Non-interactive `opencode run` REJECTS every permission prompt by default
# ("The user rejected permission to use this specific tool call"), which kills
# Agent runs mid-task. --auto auto-approves prompts that are not explicitly
# denied in opencode config. Keep ON unless you want prompts to fail closed.
OPENCODE_AUTO = _env_bool("CONTEXTCUT_OPENCODE_AUTO", True)
AGENT_KB_DEFAULT = _env_bool("CONTEXTCUT_AGENT_KB", False)
_DEFAULT_WORKSPACE = str(Path(__file__).resolve().parent)
_ENV_AGENT_WORKSPACE = os.getenv("CONTEXTCUT_AGENT_WORKSPACE", "").strip()
_ENV_OPENCODE_WORKSPACE = os.getenv("CONTEXTCUT_OPENCODE_WORKSPACE", "").strip()
OPENCODE_WORKSPACE = (
    _ENV_OPENCODE_WORKSPACE or _ENV_AGENT_WORKSPACE or _DEFAULT_WORKSPACE
)
AGENT_WORKSPACE = (
    _ENV_AGENT_WORKSPACE or _ENV_OPENCODE_WORKSPACE or _DEFAULT_WORKSPACE
)


def _opencode_chat_model(model_name: str | None) -> str | None:
    env_model = os.getenv("CONTEXTCUT_OPENCODE_MODEL", "").strip()
    if env_model:
        return env_model
    if model_name and "/" in model_name:
        return model_name
    return None


def _has_substantive_text(text: str | None) -> bool:
    return bool(re.search(r"[A-Za-z]{3,}|[\u4e00-\u9fff]", text or ""))


def agent_text_after_last_tool(timeline: list[tuple]) -> str:
    from agent_handler import extract_textual_tool_calls, strip_textual_tool_calls

    tool_indexes = [
        index for index, item in enumerate(timeline) if item[0] == "tool"
    ]
    if not tool_indexes:
        return ""
    segment = "".join(
        text for kind, text in timeline[tool_indexes[-1] + 1:] if kind == "text"
    )
    if extract_textual_tool_calls(segment):
        segment = strip_textual_tool_calls(segment)
    return segment


def agent_merge_text_state(
    full_output: str,
    best_text: str,
    text_after_last_tool: str,
    candidate: str,
    segment: str,
) -> tuple[str, str, str]:
    if candidate.strip():
        full_output = candidate
        best_text = candidate
    if _has_substantive_text(segment):
        text_after_last_tool = segment
    return full_output, best_text, text_after_last_tool


def agent_tool_digest(tool_records: list[dict] | None, limit: int = 240) -> str:
    lines = []
    for record in (tool_records or [])[:12]:
        if not isinstance(record, dict):
            continue
        name = str(record.get("name") or "tool")[:40]
        result = str(record.get("result") or "").strip()
        result = re.sub(r"\s+", " ", result)
        if len(result) > limit:
            result = result[:limit].rstrip() + "…"
        lines.append(f"- {name}: {result or 'no output'}")
    return "\n".join(lines)


def agent_completion_text(
    tool_count: int,
    goal: str | None = None,
    tool_records: list[dict] | None = None,
) -> str:
    """Fallback summary when an Agent run ends without textual output."""
    if not tool_count:
        return "✅ Agent finished but returned no textual response."
    digest = agent_tool_digest(tool_records)
    if not digest:
        return (
            f"✅ Agent finished after {tool_count} tool call"
            f"{'s' if tool_count != 1 else ''}, but returned no textual summary."
        )
    parts = [
        f"I completed the request using {tool_count} tool call"
        f"{'s' if tool_count != 1 else ''}, but the model did not return a final summary."
    ]
    if goal:
        parts.append("Request: " + re.sub(r"\s+", " ", str(goal))[:240])
    parts.append("Tool results:\n" + digest)
    return "\n".join(parts)[:4000]


def _opencode_permission_denied(tool_records: list[dict] | None) -> bool:
    markers = ("rejected permission", "user rejected")
    for record in tool_records or []:
        if not isinstance(record, dict):
            continue
        result = str(record.get("result") or "").lower()
        if any(marker in result for marker in markers):
            return True
    return False

# Track last OpenCode session ID per ContextCut session (or task_id)
_opencode_sessions: dict[str, str] = {}

async def _run_opencode_chat(
    prompt: str,
    *,
    model: str | None = None,
    cache: bool = False,
    session_id: str | None = None,
    cc_session_id: str | None = None,
    emit=None,
    auto: bool | None = None,
) -> tuple[str, str]:
    """Run one chat turn through ``opencode run --format json``.

    Returns ``(output, error_text)``. Text chunks and tool starts are forwarded
    to *emit* (when provided) using the same dict shape as the native agent
    stream so the dashboard renders them unchanged.
    """
    from coding_agent import build_opencode_command

    use_auto = OPENCODE_AUTO if auto is None else auto
    # Prefer explicit session_id; otherwise build_opencode_command can fall back to --continue when cache=True
    cmd = build_opencode_command(
        prompt,
        agent="build",
        model=model,
        cache=cache and not session_id,
        auto=use_auto,
    )
    if session_id:
        # Insert before the trailing positional prompt so CLI flags precede positional args
        if cmd and cmd[-1] == prompt:
            cmd[-1:-1] = ["--session", session_id]
        else:
            cmd.extend(["--session", session_id])
    workspace = Path(OPENCODE_WORKSPACE).expanduser()
    if not workspace.is_dir():
        return "", f"OpenCode workspace is not a directory: {workspace}"

    # opencode resolves its session directory from $PWD (falling back to cwd),
    # so the inherited PWD must match cwd or it runs in the proxy's directory.
    run_env = dict(os.environ)
    run_env["PWD"] = str(workspace)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workspace),
            env=run_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
    except FileNotFoundError:
        return "", "opencode binary was not found on PATH"
    except OSError as exc:
        return "", f"could not start opencode: {exc}"

    deadline = time.monotonic() + AGENT_TIMEOUT
    output_parts: list[str] = []
    error_text = ""
    tool_records: list[dict] = []
    tool_count = 0
    started_tools: set[str] = set()
    stderr_task = (
        asyncio.create_task(proc.stderr.read())
        if proc.stderr is not None
        else None
    )

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                await proc.wait()
                raise asyncio.TimeoutError()
            try:
                raw_line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=remaining
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                output_parts.append(line)
                if emit:
                    emit({"token": line})
                continue
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("type") or "").strip().lower()
            part = event.get("part") if isinstance(event.get("part"), dict) else {}

            oc_sid = (
                event.get("sessionID")
                or event.get("session_id")
                or part.get("sessionID")
            )
            if isinstance(oc_sid, str) and oc_sid:
                if cc_session_id:
                    _opencode_sessions[cc_session_id] = oc_sid
                if emit:
                    emit({"opencode_session_id": oc_sid})

            if event_type == "text":
                text = part.get("text") or event.get("text") or event.get("content")
                if isinstance(text, str) and text:
                    output_parts.append(text)
                    if emit:
                        emit({"token": text})
            elif event_type in ("reasoning", "reasoning_part"):
                text = part.get("text") or event.get("text")
                if isinstance(text, str) and text and emit:
                    emit({"reasoning": text})
            elif event_type in ("tool_use", "tool-use", "tool"):
                name = str(
                    part.get("tool")
                    or part.get("name")
                    or event.get("tool")
                    or event.get("name")
                    or ""
                )
                # opencode >= 1.x nests input/output/status under part.state
                state = (
                    part.get("state")
                    if isinstance(part.get("state"), dict)
                    else {}
                )
                arguments = (
                    part.get("input")
                    or state.get("input")
                    or part.get("arguments")
                    or event.get("input")
                    or {}
                )
                status = str(state.get("status") or "").lower()
                call_key = str(part.get("id") or part.get("callID") or "")
                if not call_key:
                    call_key = f"anon-{len(output_parts)}-{tool_count}"
                if call_key not in started_tools:
                    started_tools.add(call_key)
                    tool_count += 1
                    if emit:
                        emit(
                            {
                                "name": name,
                                "input": arguments,
                                "run_id": call_key,
                                "type": "tool",
                            }
                        )
                if status in ("completed", "error", "failed"):
                    failed = status in ("error", "failed")
                    if failed:
                        err = state.get("error")
                        if isinstance(err, dict):
                            err = err.get("message") or json.dumps(err)
                        result_text = str(err or "tool error")
                    else:
                        out = state.get("output")
                        result_text = (
                            out
                            if isinstance(out, str)
                            else json.dumps(out, default=str)
                        )
                    result_text = result_text.strip()
                    tool_records.append({"name": name, "result": result_text})
                    if emit and result_text:
                        emit(
                            {
                                "name": name,
                                "result": result_text[:4000],
                                "type": "tool_result",
                                "run_id": call_key,
                            }
                        )
            elif event_type == "error":
                err = part.get("text") or event.get("text") or event.get("error")
                if err:
                    error_text = str(err)
            else:
                text = part.get("text") or event.get("text")
                if isinstance(text, str) and text:
                    output_parts.append(text)
                    if emit:
                        emit({"token": text})
    finally:
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    stderr = b""
    if stderr_task is not None:
        try:
            stderr = await stderr_task
        except Exception:
            pass
    stderr_text = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode not in (0, None) and not error_text:
        error_text = (
            stderr_text.splitlines()[-1][:400]
            if stderr_text
            else f"opencode exited with status {proc.returncode}"
        )

    output = "\n".join(chunk for chunk in output_parts if chunk).strip()
    if error_text:
        output = (output + "\n" if output else "") + f"Error: {error_text}"
    if not output and not error_text:
        output = agent_completion_text(
            tool_count, goal=prompt, tool_records=tool_records
        )
    if (
        output
        and _opencode_permission_denied(tool_records)
        and not use_auto
        and "rejected a tool permission" not in output
    ):
        output += (
            "\n\n⚠ opencode auto-rejected a tool permission prompt: non-interactive "
            "`opencode run` denies every prompt unless --auto is passed. Enable the "
            "OpenCode \"auto-approve\" checkbox (or CONTEXTCUT_OPENCODE_AUTO=1) "
            "and re-run."
        )
    return output, error_text

# ── Token estimation ──────────────────────────────────────────────────────────
try:
    import tiktoken

    _enc = tiktoken.get_encoding("cl100k_base")

    def count_tokens(text: str) -> int:
        if isinstance(text, list):
            text = ' '.join(p.get('text', '') if isinstance(p, dict) else str(p) for p in text)
        elif isinstance(text, dict):
            text = text.get('text', '') or str(text)
        elif not isinstance(text, str):
            text = str(text or '')
        return len(_enc.encode(text))

    TOKEN_METHOD = "tiktoken (exact)"
except ImportError:

    def count_tokens(text: str) -> int:
        return int(len(text.split()) * 1.35)

    TOKEN_METHOD = "estimate ±5%"


def extract_reasoning(chunk) -> str:
    ak = getattr(chunk, "additional_kwargs", None) or {}
    for key in ("reasoning_content", "reasoning"):
        val = ak.get(key)
        if isinstance(val, str) and val:
            return val
    meta = getattr(chunk, "response_metadata", None) or {}
    for key in ("reasoning_content", "reasoning"):
        val = meta.get(key)
        if isinstance(val, str) and val:
            return val
    content = getattr(chunk, "content", None)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("reasoning", "thinking"):
                parts.append(block.get("reasoning") or block.get("text") or "")
        if parts:
            return "".join(parts)
    return ""


# ── Shared state ──────────────────────────────────────────────────────────────
_lock = threading.Lock()
_log = deque(maxlen=100)
_stats = {
    "total_requests": 0,
    "total_saved": 0,
    "max_tokens_seen": 0,
    "last_seen": None,
    "start_time": datetime.now().isoformat(),
    "cache_hits": 0,
}


def record(entry: dict):
    with _lock:
        _log.appendleft(entry)
        _stats["total_requests"] += 1
        t = entry.get("tokens_after", 0)
        b = entry.get("tokens_before", 0)
        _stats["total_saved"] += max(0, b - t) if b > 5 else 0
        if t > _stats["max_tokens_seen"]:
            _stats["max_tokens_seen"] = t
        _stats["last_seen"] = entry["ts"]


# ── Cache for frequent queries ───────────────────────────────────────────────
CACHE_MAX_SIZE = 100
CACHE_TTL = 300
_response_cache: dict[str, dict] = {}


def cache_key(query: str, model: str) -> str:
    return f"{model}:{query.strip().lower()}"


def cache_get(query: str, model: str) -> str | None:
    with _lock:
        key = cache_key(query, model)
        entry = _response_cache.get(key)
        if entry and (time.time() - entry["ts"]) < CACHE_TTL:
            _stats["cache_hits"] += 1
            return entry["response"]
        if entry:
            del _response_cache[key]
        return None


def cache_put(query: str, model: str, response: str):
    with _lock:
        if len(_response_cache) >= CACHE_MAX_SIZE:
            oldest = min(_response_cache, key=lambda k: _response_cache[k]["ts"])
            del _response_cache[oldest]
        key = cache_key(query, model)
        _response_cache[key] = {"response": response, "ts": time.time()}


# ── 2b: Session Management ───────────────────────────────────────────────────
MAX_HISTORY_MESSAGES = 50
MAX_HISTORY_TOKENS = 4096

_sessions: dict[str, dict] = {}
_current_sid: str | None = None

# Pending human-in-the-loop approvals, keyed by task_id.
_APPROVALS: dict[str, dict] = {}
_APPROVALS_LOCK = threading.Lock()

# ── SQLite persistence ──────────────────────────────────────────────────────────

SESSION_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".contextcut_sessions.db"
)
_JSON_LEGACY = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".contextcut_sessions.json"
)


def _get_db() -> sqlite3.Connection:
    return sqlite3.connect(SESSION_FILE, check_same_thread=False, timeout=10.0)


def _init_db():
    db = _get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id               TEXT PRIMARY KEY,
            title            TEXT DEFAULT '',
            created          TEXT NOT NULL,
            msg_count        INTEGER DEFAULT 0,
            total_tokens     INTEGER DEFAULT 0,
            ctx_limit_reached INTEGER DEFAULT 0,
            preview          TEXT DEFAULT '',
            task_id          TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            role        TEXT NOT NULL,
            content     TEXT NOT NULL,
            tokens      INTEGER DEFAULT 0,
            position    INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
        CREATE INDEX IF NOT EXISTS idx_sessions_created  ON sessions(created DESC);
        CREATE TABLE IF NOT EXISTS agent_memory (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL,
            updated TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS hitl_approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT DEFAULT '',
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            risk_reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            note TEXT DEFAULT '',
            created_at REAL NOT NULL,
            resolved_at REAL
        );""")
    try:
        db.execute("ALTER TABLE sessions ADD COLUMN task_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        db.execute("ALTER TABLE messages ADD COLUMN scan_html TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass  # column already exists
    db.commit()
    db.close()




def ensure_hitl_db():
    db = _get_db()
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS hitl_approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT DEFAULT '',
                tool_name TEXT NOT NULL,
                args_json TEXT NOT NULL,
                risk_reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT DEFAULT '',
                created_at REAL NOT NULL,
                resolved_at REAL
            )
        """)
        db.commit()
    finally:
        db.close()

def start_proactive_watcher():
    global _proactive_daemon
    if not WATCHER_ENABLED:
        return None
    if _proactive_daemon is not None:
        return _proactive_daemon
    try:
        from proactive_daemon import ProactiveWatcherDaemon

        _proactive_daemon = ProactiveWatcherDaemon(
            db_path=SESSION_FILE,
            poll_interval=5.0,
            enabled=True,
        )
        _proactive_daemon.start()
        print("[contextcut] Proactive watcher → enabled")
    except Exception as exc:
        print(f"[contextcut] Proactive watcher: failed to start: {exc}")
        _proactive_daemon = None
    return _proactive_daemon


def create_hitl_approval(session_id: str, tool_name: str, args: dict, risk_reason: str) -> dict:
    ensure_hitl_db()
    db = _get_db()
    try:
        cur = db.execute(
            "INSERT INTO hitl_approvals(session_id, tool_name, args_json, risk_reason, status, created_at) VALUES(?,?,?,?,?,?)",
            (session_id or "", tool_name or "", json.dumps(args or {}, ensure_ascii=False), risk_reason or "", "pending", time.time()),
        )
        db.commit()
        row = db.execute("SELECT * FROM hitl_approvals WHERE id=?", (cur.lastrowid,)).fetchone()
        cols = [d[1] for d in db.execute("PRAGMA table_info(hitl_approvals)").fetchall()]
        return dict(zip(cols, row))
    finally:
        db.close()

def get_hitl_approval(approval_id: int):
    ensure_hitl_db()
    db = _get_db()
    try:
        row = db.execute("SELECT * FROM hitl_approvals WHERE id=?", (int(approval_id),)).fetchone()
        cols = [d[1] for d in db.execute("PRAGMA table_info(hitl_approvals)").fetchall()]
        return dict(zip(cols, row)) if row else None
    finally:
        db.close()

def list_hitl_approvals(limit: int = 200):
    ensure_hitl_db()
    db = _get_db()
    try:
        rows = db.execute("SELECT * FROM hitl_approvals ORDER BY created_at DESC LIMIT ?", (max(1,min(int(limit),500)),)).fetchall()
        cols = [d[1] for d in db.execute("PRAGMA table_info(hitl_approvals)").fetchall()]
        return [dict(zip(cols, r)) for r in rows]
    finally:
        db.close()
def _migrate_json_to_sqlite():
    if not os.path.exists(_JSON_LEGACY):
        return
    try:
        with open(_JSON_LEGACY) as f:
            data = json.load(f)
    except Exception:
        return
    db = _get_db()
    try:
        for sid, sess in data.get("active", {}).items():
            db.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created, msg_count, total_tokens, ctx_limit_reached, preview) VALUES (?,?,?,?,?,?,?)",
                (sid, "", sess.get("created", ""), sess.get("msg_count", 0), 0, 0, ""),
            )
            history = sess.get("history", [])
            for i, m in enumerate(history):
                db.execute(
                    "INSERT INTO messages (session_id, role, content, tokens, position) VALUES (?,?,?,?,?)",
                    (sid, m["role"], m["content"], 0, i),
                )
            if history:
                preview = history[0]["content"][:80]
                title = ""
                for m in history:
                    if m["role"] == "user":
                        title = m["content"][:60]
                        break
                total_tok = sum(count_tokens(m["content"]) for m in history)
                db.execute(
                    "UPDATE sessions SET title=?, preview=?, msg_count=?, total_tokens=? WHERE id=?",
                    (title, preview, len(history), total_tok, sid),
                )
        for _, s in data.get("archive", {}).items():
            sid = s["id"]
            db.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created, msg_count, total_tokens, ctx_limit_reached, preview) VALUES (?,?,?,?,?,?,?)",
                (
                    sid,
                    s.get("title", ""),
                    s.get("created", ""),
                    s.get("msg_count", 0),
                    s.get("total_tokens", 0),
                    1 if s.get("ctx_limit_reached") else 0,
                    s.get("preview", ""),
                ),
            )
            history = s.get("history", [])
            for i, m in enumerate(history):
                db.execute(
                    "INSERT INTO messages (session_id, role, content, tokens, position) VALUES (?,?,?,?,?)",
                    (sid, m["role"], m["content"], 0, i),
                )
        db.commit()
        os.rename(_JSON_LEGACY, _JSON_LEGACY + ".migrated")
        print(f"[contextcut] Migrated {_JSON_LEGACY} → {SESSION_FILE}")
    except Exception as e:
        db.rollback()
        print(f"[contextcut] Migration error: {e}")
    finally:
        db.close()


def new_session() -> str:
    global _current_sid
    if _current_sid:
        _update_session_on_disk(_current_sid)
    sid = str(uuid.uuid4())[:8]
    _sessions[sid] = {
        "history": [],
        "created": datetime.now().isoformat(),
        "msg_count": 0,
        "ctx_limit_reached": False,
        "shell_confirm_mode": "ask",
        "_db_inserted": False,
        "task_id": "",
    }
    _current_sid = sid
    return sid


def get_session(sid: str) -> dict | None:
    if sid and sid in _sessions:
        return _sessions[sid]
    return None


def add_to_history(sid: str, role: str, content: str):
    session = _sessions.get(sid)
    if not session:
        return
    session["history"].append({"role": role, "content": content})
    session["msg_count"] += 1
    _trim_history(session, sid)
    try:
        db = _get_db()
        if not session.get("_db_inserted"):
            db.execute(
                "INSERT OR IGNORE INTO sessions (id, created) VALUES (?,?)",
                (sid, session["created"]),
            )
            session["_db_inserted"] = True
        pos = session["msg_count"] - 1
        tok = count_tokens(content)
        db.execute(
            "INSERT INTO messages (session_id, role, content, tokens, position) VALUES (?,?,?,?,?)",
            (sid, role, content, tok, pos),
        )
        db.commit()
        db.close()
    except Exception as e:
        print(f"[contextcut] DB insert message error: {e}")


def _update_session_on_disk(sid: str):
    session = _sessions.get(sid)
    if not session or not session.get("history"):
        return
    history = session["history"]
    total_tok = sum(count_tokens(m["content"]) for m in history)
    ctx_hit = session.get("ctx_limit_reached", False) or total_tok > CTX_LIMIT * 0.8
    title = ""
    for m in history:
        if m["role"] == "user":
            title = m["content"][:60]
            break
    preview = history[0]["content"][:80] if history else ""
    try:
        db = _get_db()
        db.execute(
            "UPDATE sessions SET title=?, preview=?, msg_count=?, total_tokens=?, ctx_limit_reached=?, task_id=? WHERE id=?",
            (title, preview, len(history), total_tok, 1 if ctx_hit else 0, session.get("task_id", ""), sid),
        )
        db.commit()
        db.close()
    except Exception as e:
        print(f"[contextcut] DB update session error: {e}")


def clear_session(sid: str):
    _update_session_on_disk(sid)
    session = _sessions.get(sid)
    if session:
        session["history"] = []
        session["msg_count"] = 0


def _trim_history(session: dict, sid: str | None = None):
    trimmed = False
    while len(session["history"]) > MAX_HISTORY_MESSAGES:
        session["history"].pop(0)
        trimmed = True
    total = sum(count_tokens(m["content"]) for m in session["history"])
    while total > MAX_HISTORY_TOKENS and len(session["history"]) > 2:
        removed = session["history"].pop(0)
        total -= count_tokens(removed["content"])
        trimmed = True
    if trimmed and sid:
        _insert_session_checkpoint(session, sid)


def _insert_session_checkpoint(session: dict, sid: str) -> None:
    """Wire build_compaction_snapshot into the session trim path.

    Replaces the oldest retained history turn with a ``<session_checkpoint>``
    message so the compacted turns retain the structured checkpoint block.
    """
    try:
        import context_mode_store

        snapshot = context_mode_store.build_compaction_snapshot(sid)
    except Exception:
        return
    if not snapshot or not snapshot.strip():
        return
    checkpoint = {"role": "user", "content": snapshot}
    if session["history"]:
        session["history"][0] = checkpoint
    else:
        session["history"].append(checkpoint)


# ---------------------------------------------------------------------------
# Stage B: Universal Proxy Tool Firewall
# ---------------------------------------------------------------------------

# Inbound role="tool" messages larger than this are compressed.
# Raised from 4096 to 12288 so standard 150-250 line code slices pass through
# intact without triggering re-read loops, while large logs/tracebacks (> 12 KB)
# still compress cleanly.
INBOUND_TOOL_COMPRESS_THRESHOLD_BYTES = 12288

# Hard cap for the replacement digest (spec: <= 1,500 bytes).
INBOUND_TOOL_DIGEST_MAX_BYTES = 1500


def _derive_cm_session_id(messages) -> str:
    """Derive a Context Mode session id from the first system/user message.

    Falls back to ``"default"`` when no system/user message is present.
    """
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") in ("system", "user"):
            content = m.get("content")
            if isinstance(content, str) and content.strip():
                return "cm_" + hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
    return "default"


def _compress_tool_content(content: str, session_id: str) -> str:
    """Index *content* in full and return a <= 1,500-byte BM25 digest.

    The digest contains the top BM25 snippets for the head of the content
    plus a retrieval handle (``ctx_search`` / ``ctx_resume``).
    """
    raw_bytes = len(content.encode("utf-8"))
    source = f"inbound_tool:{int(time.time() * 1_000_000)}"

    try:
        import context_mode_store

        context_mode_store.index_document(session_id, source, content)
    except Exception:
        pass

    directive = (
        f"[Context Mode firewall: {raw_bytes}B tool output indexed as "
        f'source="{source}". Use ctx_search(queries=[...], source="{source}") '
        f"or ctx_resume(seq) to retrieve details.]"
    )

    # Snippet budget: whatever room remains under the 1,500-byte digest cap.
    budget = INBOUND_TOOL_DIGEST_MAX_BYTES - len(directive.encode("utf-8")) - 2

    snippets: list[str] = []
    total = 0
    try:
        import context_mode_store

        results = context_mode_store.search(
            session_id, [content[:200]], top_k=3, source=source
        )
    except Exception:
        results = []
    for r in results:
        snippet = str(r.get("snippet", "") or "")
        if not snippet:
            continue
        remaining = budget - total
        if remaining <= 0:
            break
        snippet = snippet.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
        if not snippet:
            continue
        snippets.append(snippet)
        total += len(snippet.encode("utf-8"))

    if snippets:
        digest = "\n\n".join(snippets) + "\n\n" + directive
    else:
        digest = directive

    # Hard byte cap on the whole digest.
    data = digest.encode("utf-8")
    if len(data) > INBOUND_TOOL_DIGEST_MAX_BYTES:
        digest = data[:INBOUND_TOOL_DIGEST_MAX_BYTES].decode("utf-8", errors="ignore")
    return digest


def compress_inbound_chat_messages(
    messages: list[dict], session_id: str | None = None
) -> tuple[list[dict], dict]:
    """Universal Proxy Tool Firewall — compress oversized inbound tool messages.

    Any inbound message with ``role == "tool"`` whose content exceeds 4,096
    UTF-8 bytes has its full content indexed into ``ContextModeStore``
    (keyed by *session_id*, or derived from a hash of the first
    system/user message) and its content replaced with a <= 1,500-byte
    digest containing top BM25 snippets plus a ``ctx_search`` / ``ctx_resume``
    retrieval handle. Telemetry (``raw_bytes`` / ``returned_bytes``) is
    journaled.

    Returns ``(new_messages, stats)`` where ``stats`` reports
    ``compressed``, ``raw_bytes``, ``returned_bytes`` and the resolved
    ``session_id``.
    """
    stats = {
        "compressed": 0,
        "raw_bytes": 0,
        "returned_bytes": 0,
        "session_id": session_id,
    }
    if not messages:
        return list(messages or []), stats

    if not session_id:
        session_id = _derive_cm_session_id(messages)
    stats["session_id"] = session_id

    out: list[dict] = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "tool":
            content = m.get("content")
            if isinstance(content, str):
                raw_bytes = len(content.encode("utf-8"))
                if raw_bytes > INBOUND_TOOL_COMPRESS_THRESHOLD_BYTES:
                    digest = _compress_tool_content(content, session_id)
                    m = dict(m)
                    m["content"] = digest
                    stats["compressed"] += 1
                    stats["raw_bytes"] += raw_bytes
                    stats["returned_bytes"] += len(digest.encode("utf-8"))
        out.append(m)

    # Journal the interception with raw/returned byte accounting.
    if stats["compressed"]:
        try:
            import context_mode_store

            context_mode_store.log_event(
                session_id,
                "tool_output_intercepted",
                tool_name="inbound_tool_firewall",
                target=None,
                raw_bytes=stats["raw_bytes"],
                returned_bytes=stats["returned_bytes"],
                summary=(
                    f"compressed {stats['compressed']} inbound tool message(s); "
                    f"saved {stats['raw_bytes'] - stats['returned_bytes']}B"
                ),
            )
        except Exception:
            pass

    return out, stats


def apply_inbound_tool_firewall(body: dict, headers) -> tuple[dict, dict]:
    """Apply the Universal Proxy Tool Firewall to an inbound chat body.

    Honors the ``X-ContextCut-Bypass-CM: 1`` opt-out header: when set, the
    body is returned unchanged.  Otherwise oversized ``role="tool"`` messages
    are compressed via :func:`compress_inbound_chat_messages` (session keyed
    by the body ``session_id`` or a hash of the first system/user message).

    Returns ``(new_body, stats)`` where *stats* carries the
    ``raw_bytes`` / ``returned_bytes`` telemetry.
    """
    stats = {
        "compressed": 0,
        "raw_bytes": 0,
        "returned_bytes": 0,
        "session_id": None,
    }
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return body, stats
    try:
        bypass = headers.get("X-ContextCut-Bypass-CM", "")
    except Exception:
        bypass = ""
    if isinstance(bypass, str) and bypass.strip() == "1":
        return body, stats
    session_id = body.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = None
    try:
        messages, stats = compress_inbound_chat_messages(
            body["messages"], session_id=session_id
        )
    except Exception:
        return body, stats
    new_body = dict(body)
    new_body["messages"] = messages
    return new_body, stats


def build_messages_with_history(sid: str, new_user_msg: str) -> list[dict]:
    session = _sessions.get(sid)
    if not session or not session["history"]:
        return [{"role": "user", "content": new_user_msg}]
    return session["history"] + [{"role": "user", "content": new_user_msg}]


def detect_dynamic_action(content: str | list) -> str | None:
    if isinstance(content, list):
        content = " ".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    elif not isinstance(content, str):
        content = str(content or "")
    lower = content.strip().lower()
    if lower in (
        "stop",
        "halt",
        "cease",
        "that's enough",
        "thats enough",
        "that is enough",
    ):
        return "stop"
    if lower in ("continue", "go on", "keep going", "more", "elaborate"):
        return "continue"
    if (
        lower.startswith("revise")
        or lower.startswith("rewrite")
        or lower.startswith("rephrase")
    ):
        return "revise"
    return None


def build_revision_prompt(
    last_user: str, last_assistant: str, revision_request: str
) -> list[dict]:
    return [
        {"role": "user", "content": last_user},
        {"role": "assistant", "content": last_assistant},
        {
            "role": "user",
            "content": f"{revision_request}. Please revise your previous response accordingly.",
        },
    ]


def load_sessions():
    if not os.path.exists(SESSION_FILE):
        return
    try:
        db = _get_db()
        cur = db.execute(
            "SELECT id, created, msg_count, ctx_limit_reached FROM sessions ORDER BY created"
        )
        rows = cur.fetchall()
        with _lock:
            for sid, created, msg_count, ctx_hit in rows:
                mcur = db.execute(
                    "SELECT role, content, tokens FROM messages WHERE session_id=? ORDER BY position",
                    (sid,),
                )
                history = [{"role": r, "content": c} for r, c, _ in mcur.fetchall()]
                if not history and not msg_count:
                    continue
                _sessions[sid] = {
                    "history": history,
                    "created": created,
                    "msg_count": msg_count or len(history),
                    "ctx_limit_reached": bool(ctx_hit),
                    "shell_confirm_mode": "ask",
                    "_db_inserted": True,
                }
        db.close()
        print(f"[contextcut] Loaded {len(_sessions)} sessions from {SESSION_FILE}")
    except Exception as e:
        print(f"[contextcut] Session load error: {e}")


def check_license_status() -> dict:
    with _lock:
        return dict(_license_state)


def release_license():
    if not LICENSE_KEY or not _license_state.get("valid"):
        return
    try:
        secret = _license_state.get("instance_secret")
        if not secret:
            secret_path = os.path.join(
                os.path.expanduser("~"), ".contextcut", "instance_secret"
            )
            if os.path.exists(secret_path):
                with open(secret_path) as f:
                    secret = f.read().strip()
        payload = json.dumps(
            {
                "license_key": LICENSE_KEY,
                "instance_id": _instance_id,
                "instance_secret": secret or "",
            }
        ).encode()
        req = urllib.request.Request(
            f"{LICENSE_SERVER}/v1/license/release",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "ContextCutPRO/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
        print(f"[contextcut] License seat released: {data.get('message', 'OK')}")
    except Exception as e:
        print(f"[contextcut] License release error (non-fatal): {e}")


_shutdown_done = False
_proactive_daemon = None


def shutdown_hook():
    global _shutdown_done, _proactive_daemon
    if _shutdown_done:
        return
    _shutdown_done = True
    if _proactive_daemon is not None:
        try:
            _proactive_daemon.stop()
        except Exception:
            pass
    release_license()
    if _current_sid:
        _update_session_on_disk(_current_sid)


import atexit

atexit.register(shutdown_hook)

# ── License Validation ────────────────────────────────────────────────────────
LICENSE_SERVER = os.getenv(
    "CONTEXTCUT_LICENSE_SERVER", "https://api.contextcut-pro.com"
).rstrip("/")
LICENSE_KEY = os.getenv("CONTEXTCUT_LICENSE_KEY", "")
HEARTBEAT_INTERVAL = int(os.getenv("CONTEXTCUT_HEARTBEAT_SEC", "900"))
GRACE_PERIOD = int(os.getenv("CONTEXTCUT_GRACE_SEC", "3600"))

_instance_id = os.getenv("CONTEXTCUT_INSTANCE_ID") or str(uuid.uuid4())

_license_state = {
    "valid": False,
    "instance_id": _instance_id,
    "instance_secret": None,
    "last_heartbeat": None,
    "license_type": None,
    "message": "Not yet validated",
    "seats": 0,
}


def get_fingerprint() -> dict:
    import platform
    import hashlib

    mac_addr = ""
    try:
        import uuid

        mac_addr = str(uuid.getnode())
    except Exception:
        pass
    return {
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "node": mac_addr,
    }


def validate_license() -> bool:
    global _license_state
    if not LICENSE_KEY:
        _license_state["message"] = (
            "No license key provided. Set CONTEXTCUT_LICENSE_KEY."
        )
        return False
    try:
        fp = get_fingerprint()
        payload = json.dumps(
            {
                "license_key": LICENSE_KEY,
                "instance_id": _instance_id,
                "fingerprint": fp,
                "version": "PRO-1.0",
                "action": "activate",
            }
        ).encode()
        req = urllib.request.Request(
            f"{LICENSE_SERVER}/v1/license/validate",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "ContextCutPRO/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        if data.get("valid"):
            secret = data.get("instance_secret")
            _license_state.update(
                {
                    "valid": True,
                    "activated_at": data.get("activated_at"),
                    "license_type": data.get("license_type", "single"),
                    "seats": data.get("seats", 1),
                    "expires_at": data.get("expires_at"),
                    "message": data.get("message", "License validated"),
                    "instance_secret": secret,
                }
            )
            if secret:
                secret_path = os.path.join(
                    os.path.expanduser("~"), ".contextcut", "instance_secret"
                )
                os.makedirs(os.path.dirname(secret_path), exist_ok=True)
                with open(secret_path, "w") as f:
                    f.write(secret)
                os.chmod(secret_path, 0o600)
            return True
        else:
            _license_state["message"] = data.get("error", "License invalid")
            return False
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            err = json.loads(body)
            _license_state["message"] = err.get("error", f"HTTP {e.code}")
        except Exception:
            _license_state["message"] = f"HTTP {e.code}: {body}"
        return False
    except urllib.error.URLError as e:
        _license_state["message"] = f"Network error: {e.reason}"
        return False
    except Exception as e:
        _license_state["message"] = f"Validation error: {e}"
        return False


def send_heartbeat() -> bool:
    if not LICENSE_KEY:
        return False
    try:
        payload = json.dumps(
            {
                "license_key": LICENSE_KEY,
                "instance_id": _instance_id,
                "uptime": time.time(),
                "fingerprint": get_fingerprint(),
            }
        ).encode()
        req = urllib.request.Request(
            f"{LICENSE_SERVER}/v1/heartbeat",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "ContextCutPRO/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        _license_state["last_heartbeat"] = datetime.now().isoformat()
        if not data.get("valid", True):
            _license_state["valid"] = False
            _license_state["message"] = data.get("error", "Heartbeat rejected")
            return False
        return True
    except Exception:
        return True  # network blip — don't deactivate, keep running


def heartbeat_loop():
    time.sleep(HEARTBEAT_INTERVAL)
    while True:
        send_heartbeat()
        time.sleep(HEARTBEAT_INTERVAL)


import signal


def _handle_signal(signum, frame):
    print("\n[contextcut] Shutting down gracefully...")
    shutdown_hook()
    os._exit(0)


# ── Load .env into os.environ early so module-level defaults reflect .env ──
_env_path = Path(__file__).parent / ".env"
if _env_path.exists():
    for _line in _env_path.read_text().splitlines():
        if "=" in _line and not _line.startswith("#"):
            _k, _v = _line.split("=", 1)
            _k, _v = _k.strip(), _v.strip().strip('"').strip("'")
            if _k and _k not in os.environ:
                os.environ[_k] = _v

# Re-read workspace overrides after .env is loaded.
_ENV_AGENT_WORKSPACE = os.getenv("CONTEXTCUT_AGENT_WORKSPACE", "").strip()
_ENV_OPENCODE_WORKSPACE = os.getenv("CONTEXTCUT_OPENCODE_WORKSPACE", "").strip()
if _ENV_AGENT_WORKSPACE or _ENV_OPENCODE_WORKSPACE:
    AGENT_WORKSPACE = _ENV_AGENT_WORKSPACE or _ENV_OPENCODE_WORKSPACE
    OPENCODE_WORKSPACE = _ENV_OPENCODE_WORKSPACE or _ENV_AGENT_WORKSPACE

# ── Lazy clients ──────────────────────────────────────────────────────────────
_vc = None
_qclient = None
_last_embed_ts = 0.0
_VK = (
    os.environ.get("VOYAGE_API_KEY", "").strip().strip('"').strip("'")
)  # strip accidental quotes
_LOCAL_EMBED = (
    os.environ.get("CONTEXTCUT_EMBED_MODEL", "").strip().strip('"').strip("'")
)
_EMBED_MODE = (
    os.environ.get("CONTEXTCUT_EMBED_MODE", "voyage").strip().strip('"').strip("'")
)


def get_clients():
    global _vc, _qclient
    if _vc is None and _VK and _VOYAGE_AVAILABLE:
        print(f"[contextcut] Voyage API key loaded: {_VK[:8]}...")
        _vc = _voyage_mod.Client(api_key=_VK)
    if _qclient is None:
        _qclient = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
    return _vc, _qclient


def _slog(msg: str):
    try:
        print(msg, flush=True)
    except OSError:
        pass

def _ollama_embed(text: str, model: str) -> list[float] | None:
    """Embed using Ollama's /api/embed endpoint."""
    try:
        payload = json.dumps({"model": model, "input": text}).encode()
        req = urllib.request.Request(
            f"{UPSTREAM}/api/embed", data=payload, method="POST"
        )
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embeddings = data.get("embeddings", [])
        if embeddings:
            return embeddings[0]
        return None
    except Exception as e:
        _slog(f"[contextcut] Ollama embed error: {e}")
        return None


# ── Qdrant lookup ─────────────────────────────────────────────────────────────
def _safe_embed(query: str, input_type: str) -> list[float] | None:
    """Embed with retry. Uses configured backend: voyage or ollama."""
    global _last_embed_ts

    if _EMBED_MODE == "voyage" and _VK and _VOYAGE_AVAILABLE:
        max_retries = 3
        for attempt in range(max_retries):
            elapsed = time.time() - _last_embed_ts
            if elapsed < 22.0:
                time.sleep(22.0 - elapsed)
            try:
                vc, _ = get_clients()
                result = vc.embed([query], model="voyage-3", input_type=input_type)
                _last_embed_ts = time.time()
                return result.embeddings[0]
            except Exception as e:
                err_msg = str(e).lower()
                if "rate" in err_msg or "429" in err_msg:
                    wait = 60 + random.uniform(5, 15)
                    _slog(
                        f"[contextcut] Voyage rate-limited, backing off {wait:.0f}s (attempt {attempt + 1}/{max_retries})"
                    )
                    time.sleep(wait)
                else:
                    _slog(f"[contextcut] Voyage embed error: {e}")
                    if _LOCAL_EMBED:
                        _slog(
                            f"[contextcut] Falling back to Ollama embed: {_LOCAL_EMBED}"
                        )
                        return _ollama_embed(query, _LOCAL_EMBED)
                    return None
        _slog(f"[contextcut] Voyage embed failed after {max_retries} retries")
        if _LOCAL_EMBED:
            return _ollama_embed(query, _LOCAL_EMBED)
        return None

    # Ollama local embed
    if _LOCAL_EMBED:
        return _ollama_embed(query, _LOCAL_EMBED)

    _slog("[contextcut] WARNING: No embedding backend configured")
    return None


def _sync_env_on_startup():
    """Sync embed settings between .env and runtime variables.
    On fresh install, .env (set by install.sh) is authoritative for ingest.py.
    Runtime creds (from dashboard settings) take precedence when set."""
    try:
        env_path = Path(__file__).parent / ".env"
        env_lines = {}
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env_lines[k.strip()] = v.strip()

        # If runtime embed mode is empty, pull from .env (fresh install path)
        global _EMBED_MODE, _LOCAL_EMBED, _VK
        if not _EMBED_MODE:
            _EMBED_MODE = env_lines.get("CONTEXTCUT_EMBED_MODE", "")
        if not _LOCAL_EMBED:
            _LOCAL_EMBED = env_lines.get("CONTEXTCUT_EMBED_MODEL", "")
        # Default local embed model if mode is ollama but no model specified
        if _EMBED_MODE == "ollama" and not _LOCAL_EMBED:
            _LOCAL_EMBED = "nomic-embed-text"
        if not _VK:
            _VK = env_lines.get("VOYAGE_API_KEY", "")

        # Now sync runtime -> .env so ingest.py subprocess picks them up
        env_lines["CONTEXTCUT_EMBED_MODE"] = _EMBED_MODE
        if _EMBED_MODE == "ollama":
            env_lines["CONTEXTCUT_EMBED_MODEL"] = _LOCAL_EMBED
        elif "CONTEXTCUT_EMBED_MODEL" in env_lines:
            del env_lines["CONTEXTCUT_EMBED_MODEL"]
        if _VK:
            env_lines["VOYAGE_API_KEY"] = _VK

        with open(env_path, "w") as f:
            for k, v in env_lines.items():
                f.write(f"{k}={v}\n")
        if _EMBED_MODE == "voyage":
            print(f"[contextcut] .env synced: mode=voyage (voyage-3)")
        else:
            print(f"[contextcut] .env synced: mode=ollama model={_LOCAL_EMBED}")
    except Exception as e:
        print(f"[contextcut] .env sync warning: {e}")


def _persist_env_key(key: str, value: str) -> None:
    """Update or append a single key in the local .env file."""
    try:
        env_path = Path(__file__).parent / ".env"
        lines = env_path.read_text().splitlines() if env_path.exists() else []
        out = []
        found = False
        for line in lines:
            if line.strip().startswith(key + "="):
                out.append(f"{key}={value}")
                found = True
            else:
                out.append(line)
        if not found:
            out.append(f"{key}={value}")
        env_path.write_text("\n".join(out) + "\n")
    except Exception as e:
        print(f"[contextcut] .env update warning: {e}")


def ensure_collection_dim():
    """Check Qdrant collection dimension matches current embed model; recreate if needed."""
    try:
        expected_dim = _get_embed_dim(_LOCAL_EMBED if _EMBED_MODE == "ollama" else "")
        qclient = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        try:
            info = qclient.get_collection(COLLECTION)
            actual_dim = info.config.params.vectors.size
            if actual_dim != expected_dim:
                print(
                    f"[contextcut] Dimension mismatch: collection={actual_dim}, model={expected_dim}. Recreating..."
                )
                qclient.delete_collection(COLLECTION)
                time.sleep(2)
                qclient.create_collection(
                    collection_name=COLLECTION,
                    vectors_config=VectorParams(
                        size=expected_dim, distance=Distance.COSINE
                    ),
                )
                print(f"[contextcut] Collection recreated with dim={expected_dim}")
            else:
                print(f"[contextcut] Qdrant collection dim={actual_dim} OK")
        except Exception:
            # Collection doesn't exist yet, create it
            print(f"[contextcut] Creating Qdrant collection with dim={expected_dim}")
            qclient.create_collection(
                collection_name=COLLECTION,
                vectors_config=VectorParams(
                    size=expected_dim, distance=Distance.COSINE
                ),
            )
    except Exception as e:
        print(f"[contextcut] Collection dimension check warning: {e}")


def _get_bm25_index(qclient):
    global _bm25_index
    if not BM25_AVAILABLE or BM25Index is None:
        return None
    with _bm25_lock:
        if _bm25_index is None:
            try:
                _bm25_index = BM25Index(qclient, COLLECTION, ttl_seconds=30)
                _bm25_index.ensure_fresh()
            except Exception as e:
                _slog(f"[contextcut] BM25 index init error: {e}")
                _bm25_index = None
        else:
            try:
                _bm25_index.ensure_fresh()
            except Exception:
                pass
        return _bm25_index


def qdrant_context(query: str) -> tuple[str, list[dict]]:
    try:
        emb = _safe_embed(query, input_type="query")
        if emb is None:
            _slog(
                f"[contextcut] qdrant_context: embed returned None for query={query[:60]!r}"
            )
            return "", []
        vc, qclient = get_clients()

        # Dense (vector) results
        response = qclient.query_points(
            collection_name=COLLECTION,
            query=emb,
            limit=TOP_K * 2,
            with_payload=True,
            with_vectors=False,
        )
        chunks_out, meta_out, seen_ids = [], [], set()
        dense_map = {}
        for h in response.points:
            score = round(h.score, 3)
            if score < MIN_SCORE:
                _slog(
                    f"[contextcut] skip score={score} < {MIN_SCORE} for {h.payload.get('filename', '?')}"
                )
                continue
            seen_ids.add(h.id)
            dense_map[h.id] = {
                "score": score,
                "payload": h.payload,
                "rank": len(dense_map),  # order by query_points results
            }
            src = h.payload.get("filename", h.payload.get("source", "?"))
            text = h.payload.get("text", "")
            chunks_out.append(f"[{src} | relevance={score}]\n{text}")
            meta_out.append({"source": src, "score": score, "chars": len(text), "src": "vector"})

        # Try hybrid BM25 if enabled via header/env heuristic? We'll also check a global flag
        use_hybrid = os.getenv("CONTEXTCUT_HYBRID", "1").strip().lower() not in ("0", "false", "no", "off")
        if use_hybrid and BM25_AVAILABLE:
            try:
                idx = _get_bm25_index(qclient)
                if idx is not None:
                    bm25_query, _glossary_fired = expand_query_glossary(query)
                    bm25_res = idx.search(bm25_query, limit=TOP_K * 2)
                    if bm25_res:
                        k = 60
                        rrf = {}
                        # score dense
                        for pid, d in dense_map.items():
                            rrf[pid] = rrf.get(pid, 0.0) + 1.0 / (k + d.get("rank", 0) + 1)
                        # score bm25
                        for br, b in enumerate(bm25_res):
                            pid = b["id"]
                            rrf[pid] = rrf.get(pid, 0.0) + 1.0 / (k + br + 1)
                        # build fused list
                        fused = []
                        # build lookup from bm25 docs by id
                        bm25_by_id = {}
                        try:
                            if idx is not None and hasattr(idx, '_docs'):
                                for d in getattr(idx, '_docs', []):
                                    bm25_by_id[d.get('id')] = d
                        except Exception:
                            pass
                        # have payloads for dense
                        for pid, val in rrf.items():
                            payload = None
                            if pid in dense_map:
                                payload = dense_map[pid]["payload"]
                            elif pid in bm25_by_id:
                                bd = bm25_by_id[pid]
                                payload = {"filename": bd.get("filename"), "text": bd.get("text")}
                            else:
                                payload = None
                            if payload is None:
                                continue
                            fused.append((pid, val, payload))
                        # curations: exclusion globs + ontorank weights
                        cur = load_curations()
                        usage = load_usage_counts()
                        excluded_globs = cur.get("excluded", [])
                        excluded_count = 0
                        weighted = []
                        for pid, rrfv, payload in fused:
                            src = payload.get("filename", payload.get("source", ""))
                            if any(fnmatch.fnmatch(src, g) for g in excluded_globs):
                                excluded_count += 1
                                continue
                            weight, reasons = compute_ontorank(src, cur, usage)
                            rrfv *= weight
                            payload["_ontorank"] = {"score": round(weight, 2), "reasons": reasons}
                            weighted.append((pid, rrfv, payload))
                        if excluded_count > 0:
                            _slog(f"[curations] excluded {excluded_count} chunk(s) from context")
                        fused = weighted
                        fused.sort(key=lambda x: x[1], reverse=True)
                        # rebuild chunks/meta
                        chunks_out, meta_out, seen_ids = [], [], set()
                        for pid, rrfv, payload in fused[:TOP_K * 2]:
                            if pid in seen_ids:
                                continue
                            score = dense_map.get(pid, {}).get("score")
                            src = payload.get("filename", payload.get("source", "?"))
                            text = payload.get("text", "")
                            if score is not None and score < MIN_SCORE and rrfv < 0.01:
                                continue
                            seen_ids.add(pid)
                            if score is not None:
                                chunks_out.append(f"[{src} | relevance={score} | hybrid={rrfv:.4f}]\n{text}")
                                meta_out.append({"source": src, "score": score, "chars": len(text), "src": "hybrid"})
                            else:
                                chunks_out.append(f"[{src} | hybrid={rrfv:.4f}]\n{text}")
                                meta_out.append({"source": src, "score": 0.5, "chars": len(text), "src": "bm25"})
                        # if we got results from hybrid fusion, we're good
            except Exception as he:
                _slog(f"[contextcut] hybrid bm25 error: {he}")
                # fall through to existing chunks_out/meta_out

        # keyword fallback: proper nouns from query → substring match in Python (keep as last resort)
        if not meta_out:
            query_words = query.split()
            proper_nouns = [w for w in query_words if len(w) > 2 and w[0].isupper()]
            if proper_nouns:
                try:
                    all_points = qclient.scroll(COLLECTION, limit=500, with_payload=True)[0]
                    for kw in proper_nouns:
                        kw_lower = kw.lower()
                        matched = 0
                        for h in all_points:
                            if matched >= 3:
                                break
                            if h.id in seen_ids:
                                continue
                            txt = (h.payload.get("text", "") or "").lower()
                            fn = (h.payload.get("filename", "") or "").lower()
                            if kw_lower in txt or kw_lower in fn:
                                seen_ids.add(h.id)
                                src = h.payload.get("filename", "?")
                                text = h.payload.get("text", "")
                                chunks_out.append(f"[{src} | keyword:{kw}]\n{text}")
                                meta_out.append({"source": src, "score": 0.0, "chars": len(text), "keyword": kw})
                                matched += 1
                except Exception:
                    pass

        if meta_out:
            _slog(
                f"[contextcut] qdrant_context: {len(meta_out)} hits for query={query[:60]!r} (hybrid={use_hybrid and BM25_AVAILABLE})"
            )
        else:
            _slog(f"[contextcut] qdrant_context: 0 hits for query={query[:60]!r}")
        ctx_str = "\n\n---\n\n".join(chunks_out)
        if len(ctx_str) > MAX_CTX_CHARS:
            _slog(f"[contextcut] truncating context {len(ctx_str)} → {MAX_CTX_CHARS} chars")
            ctx_str = ctx_str[:MAX_CTX_CHARS] + "\n\n[...truncated...]"
        try:
            record_chunk_usage([m.get("source", "") for m in meta_out[:TOP_K]])
        except Exception:
            pass
        return ctx_str, meta_out
    except Exception as e:
        _slog(f"[contextcut] Qdrant error: {e}")
        import traceback
        tb = traceback.format_exc()
        _slog(tb)
        return "", []


_IMAGE_REQUEST_RE = re.compile(
    r"\b(gen|generate|create|make|draw|render|edit|redraw|redo|modify|change|adjust)\b"
    r"[^\n]{0,120}\b(image|images|photo|photos|picture|pictures|render|scene|shot)\b"
    r"|\b(image|images|photo|photos|picture|pictures)\s+of\b"
    r"|\b(generate_image|edit_image)\b",
    re.IGNORECASE,
)


def _tool_output_content(output) -> str:
    """Best-effort text content of a tool result (str, ToolMessage, or content list)."""
    if output is None:
        return ""
    content = getattr(output, "content", output)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text") or ""))
            else:
                parts.append(str(block))
        return "".join(parts)
    return str(content)


def tool_output_for_display(output, limit: int | None = None) -> str:
    """Clean tool output for the dashboard/log: unwrap ToolMessage, drop markers."""
    text = strip_untrusted_markers(_tool_output_content(output)).strip()
    if limit is not None and len(text) > limit:
        text = text[:limit]
    return text


def image_markdown_from_tool_output(output: str) -> str:
    text = str(output or "")
    match = re.search(
        r"https?://[^\s\"'<>)]+/outputs/images/[^\s\"'<>)]+",
        text,
    )
    if match:
        return f"![Generated image]({match.group(0)})"
    match = re.search(r"(/outputs/images/[^\s\"'<>)]+)", text)
    if not match:
        return ""
    return f"![Generated image]({match.group(1)})"


def image_reply_from_tool_output(output: str) -> str:
    text = str(output or "")
    markdown = image_markdown_from_tool_output(text)
    if not markdown:
        return ""
    elapsed_match = re.search(r'"?elapsed_seconds"?\s*:\s*([0-9.]+)', text)
    if not elapsed_match:
        return markdown
    try:
        elapsed = float(elapsed_match.group(1))
    except ValueError:
        return markdown
    if elapsed <= 0:
        return markdown
    return f"{markdown}\n\nGenerated in {elapsed:.1f}s."


def is_image_request(text: str, history=None) -> bool:
    query = str(text or "")
    if _IMAGE_REQUEST_RE.search(query):
        return True
    for entry in history or []:
        if isinstance(entry, dict):
            content = entry.get("content", "")
        else:
            content = getattr(entry, "content", entry)
        content = str(content)
        if "/outputs/images/" in content or "generate_image" in content:
            return True
    return False


def _timed_qdrant_context(query: str, source: str) -> tuple[str, list[dict]]:
    started = time.monotonic()
    ctx, hits = qdrant_context(query)
    print(
        f"[{datetime.now().strftime('%H:%M:%S')}] [timing] KB lookup ({source}) "
        f"{time.monotonic() - started:.2f}s hits={len(hits)}",
        flush=True,
    )
    return ctx, hits


# ── Context injection ─────────────────────────────────────────────────────────
SYSTEM_BASE = (
    "You are a helpful AI assistant. "
    "Use the provided context to answer the user's question. "
    "Cite the source filename in brackets (e.g., [filename.md]) for each "
    "claim you make from the context. "
    "If the context does not contain relevant information, say so clearly "
    "rather than fabricating details."
    "\n\n"
    + UNTRUSTED_GUIDANCE
    + "\n\n"
    + CAPABILITIES_BLURB
)


def inject_context(body: dict, context: str, query: str = "") -> dict:
    messages = body.get("messages", [])
    has_system = bool(messages and messages[0].get("role") == "system")
    ctx_block = ""
    if context:
        safe_context = wrap_untrusted(
            context, source="knowledge-base", kind="retrieved-context"
        )
        ctx_block = (
            "## Relevant context (semantic search, untrusted):\n\n"
            + safe_context
            + "\n\n---"
        )
    meta_block = capabilities_block() if query and is_meta_question(query) else ""
    if has_system:
        existing = messages[0]["content"]
        parts = [existing, SYSTEM_BASE]
        if meta_block:
            parts.append(meta_block)
        if ctx_block:
            parts.append(ctx_block)
        messages[0]["content"] = "\n\n".join(parts)
    else:
        parts = [SYSTEM_BASE]
        if meta_block:
            parts.append(meta_block)
        if ctx_block:
            parts.append(ctx_block)
        messages.insert(0, {"role": "system", "content": "\n\n".join(parts)})
    body["messages"] = messages
    return body


def count_body_tokens(body: dict) -> int:
    total = 0
    for msg in body.get("messages", []):
        c = msg.get("content", "")
        total += count_tokens(c if isinstance(c, str) else str(c))
    return total


def count_message_tokens(messages) -> int:
    total = 0
    for message in messages or []:
        content = getattr(message, "content", "")
        total += count_tokens(content if isinstance(content, str) else str(content))
    return total


def agent_kb_enabled(body: dict | None) -> bool:
    if body and "kb" in body:
        return bool(body.get("kb"))
    return AGENT_KB_DEFAULT


def record_kb_lookup(query: str, tokens_before: int, tokens_after: int, hits: list) -> None:
    pct = round(tokens_after / CTX_LIMIT * 100, 1) if CTX_LIMIT else 0.0
    record(
        {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "query": str(query)[:120],
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "ctx_limit": CTX_LIMIT,
            "pct": pct,
            "hits": hits,
            "type": "agent-kb",
        }
    )


# ── Server base ───────────────────────────────────────────────────────────────
def cleanup_stale_context_mode_dbs(max_age_hours: float = 24.0) -> int:
    """Delete stale Context Mode session databases.

    Removes ``/tmp/contextcut_cm_*.db`` files whose last-modified time is
    older than *max_age_hours* (default 24 hours). Returns the number of
    files removed. Never raises.
    """
    import glob as _glob

    cutoff = time.time() - max_age_hours * 3600.0
    removed = 0
    for path in _glob.glob("/tmp/contextcut_cm_*.db"):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed


class ReusableHTTPServer(ThreadingMixIn, HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# ── Broken-pipe suppression mixin ────────────────────────────────────────────
class _SuppressBrokenPipe:
    """Silently swallow BrokenPipeError / ConnectionResetError from client disconnects."""

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass


def _clamp_generation_params(body: dict) -> dict:
    """Clamp client-controlled generation parameters to server limits."""
    for key in ("max_tokens", "max_completion_tokens", "num_predict"):
        if key in body and body[key] is not None:
            try:
                value = int(body[key])
            except Exception:
                body.pop(key, None)
                continue
            if value > 0:
                body[key] = min(value, MAX_OUTPUT_TOKENS)
    if "num_ctx" in body and body["num_ctx"] is not None:
        try:
            body["num_ctx"] = min(max(1, int(body["num_ctx"])), CTX_LIMIT)
        except Exception:
            body.pop("num_ctx", None)
    options = body.get("options")
    if isinstance(options, dict):
        for key in ("num_ctx", "num_predict"):
            if key in options and options[key] is not None:
                try:
                    value = int(options[key])
                except Exception:
                    options.pop(key, None)
                    continue
                if key == "num_ctx":
                    options[key] = min(max(1, value), CTX_LIMIT)
                elif value > 0:
                    options[key] = min(value, MAX_OUTPUT_TOKENS)
    return body


def _is_strata_request(model_name=None, upstream=None, provider=None) -> bool:
    name = str(model_name or "").lower()
    host = str(upstream or "").lower()
    prov = str(provider or "").lower()
    # A custom upstream that points at the same host as the configured Strata
    # metrics endpoint IS the Strata backend (e.g. Strata set as the custom LLM
    # URL), even when the model name is a generic alias that does not start with
    # "deepseek". Compare hostname only (ignore port) so the LLM port and the
    # metrics port may differ.
    try:
        upstream_host = urllib.parse.urlparse(str(upstream or "")).hostname or ""
    except Exception:
        upstream_host = ""
    try:
        metrics_host = urllib.parse.urlparse(STRATA_METRICS_URL).hostname or ""
    except Exception:
        metrics_host = ""
    same_host = bool(upstream_host) and bool(metrics_host) and upstream_host == metrics_host
    return (
        name.startswith("deepseek")
        or "ds4" in name
        or "strata" in host
        or "strata" in prov
        or "deepseek" in prov
        or same_host
    )


def _apply_strata_reasoning_defaults(body: dict) -> dict:
    if not isinstance(body, dict):
        return body
    if not _is_strata_request(
        body.get("model") or _selected_model or DEFAULT_MODEL, get_current_upstream(), _provider_name
    ):
        return body
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    if effort in {"none", "off", "false"}:
        return body
    if not effort or effort == "default":
        body["reasoning_effort"] = "low"
    if DEFAULT_REASONING_BUDGET_TOKENS > 0 and "reasoning_budget_tokens" not in body:
        body["reasoning_budget_tokens"] = DEFAULT_REASONING_BUDGET_TOKENS
    return body



def _estimate_prompt_tokens(body: dict) -> int:
    try:
        return count_body_tokens(body)
    except Exception:
        msgs = (body or {}).get("messages", [])
        return sum(len(str(m.get("content",""))) // 4 for m in msgs if isinstance(m, dict))

def _is_deep_reasoning_request(body: dict) -> bool:
    msgs = (body or {}).get("messages") or []
    last = msgs[-1] if msgs else {}
    role = str(last.get("role") or "")
    content = last.get("content")
    text = content if isinstance(content, str) else str(content)
    low = text.lower()
    keywords = ("architect", "refactor", "prove", "debug", "multi-file", "plan")
    if any(k in low for k in keywords):
        return True
    if role == "tool":
        return False
    if role == "assistant" and len(low) < 400:
        return False
    if any(p in low for p in ("summarize", "summary", "tl;dr", "briefly")) and len(low) < 1200:
        return False
    return False

def _pick_smallest_ollama_model(upstream: str):
    try:
        req = urllib.request.Request(upstream.rstrip("/") + "/api/tags")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        models = data.get("models") or []
        best = None
        best_size = None
        for m in models:
            name = str(m.get("name") or m.get("model") or "").strip()
            if not name:
                continue
            size = m.get("size")
            try:
                size_n = int(size)
            except Exception:
                size_n = None
            if size_n is None:
                continue
            if best_size is None or size_n < best_size:
                best, best_size = name, size_n
        return best
    except Exception:
        return None

def select_routed_model(payload: dict, headers=None) -> tuple[str, str]:
    """Return (selected_model, route_reason). Never breaks existing behavior."""
    headers = headers or {}
    requested = str((payload or {}).get("model") or _selected_model or DEFAULT_MODEL or "")
    header_values = {}
    for k, v in (headers or {}).items():
        header_values[str(k).strip().lower()] = v
    lock_value = header_values.get("x-contextcut-model-lock", "")
    lock = str(lock_value).strip().lower() in ("1","true","yes","on")
    if lock:
        return requested, "locked_header"
    if requested and requested != str(_selected_model or DEFAULT_MODEL or "") and requested != "default":
        return requested, "explicit_model_override"
    if not FAST_ROUTER_ENABLED:
        return requested, "router_disabled"
    fast = FAST_MODEL
    if not fast:
        up = get_current_upstream()
        if _provider_name == "Ollama" or "11434" in str(up):
            fast = _pick_smallest_ollama_model(up) or ""
    if not fast:
        return requested, "no_fast_model_fallback"
    prompt_tokens = _estimate_prompt_tokens(payload or {})
    msgs = (payload or {}).get("messages") or []
    last = msgs[-1] if msgs else {}
    last_role = str(last.get("role") or "")
    deep = _is_deep_reasoning_request(payload or {})
    routine_tool = last_role == "tool"
    low = str((last.get("content") if isinstance(last.get("content"), str) else last.get("content", ""))).lower()
    summarization = any(k in low for k in ("summarize", "summary", "tl;dr", "briefly"))
    lightweight = (
        (prompt_tokens > 0 and prompt_tokens <= FAST_MAX_TOKENS and not deep)
        or routine_tool
        or summarization
    )
    if lightweight:
        return fast, "fast:lightweight(tokens=%s,last_role=%s)" % (prompt_tokens, last_role)
    return requested, "deep:tokens=%s,last_role=%s,deep=%s" % (prompt_tokens, last_role, deep)

# ── Proxy ─────────────────────────────────────────────────────────────────────
class ProxyHandler(_SuppressBrokenPipe, BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_output_image(self):
        name = urllib.parse.unquote(self.path.split("?", 1)[0].rsplit("/", 1)[-1])
        target = (OUTPUTS_DIR / name).resolve() if name else OUTPUTS_DIR
        if (
            not name
            or name != os.path.basename(name)
            or not target.is_relative_to(OUTPUTS_DIR)
            or target.suffix.lower() != ".png"
            or not target.is_file()
        ):
            self._send_json(404, {"error": "not found"})
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _models_with_diffusion(self) -> bool:
        try:
            req = urllib.request.Request(
                get_current_upstream().rstrip("/") + "/v1/models", method="GET"
            )
            api_key = get_current_api_key()
            if api_key:
                req.add_header("Authorization", f"Bearer {api_key}")
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            self.send_response(exc.code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
            return True
        except Exception as exc:
            self.send_response(502)
            self.end_headers()
            self.wfile.write(str(exc).encode())
            return True
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list):
            known = {item.get("id") for item in items if isinstance(item, dict)}
            for name in diffusion_model_names():
                if name not in known:
                    items.append(
                        {"id": name, "object": "model", "owned_by": "local"}
                    )
        if TTS_ENABLED and "bluev3" not in known:
            items.append({"id": "bluev3", "object": "model", "owned_by": "local"})
        self._send_json(200, data)
        return True

    def _serve_output_audio(self):
        name = urllib.parse.unquote(self.path.split("?", 1)[0].rsplit("/", 1)[-1])
        target = (
            tts_client.OUTPUT_DIR / name if name else tts_client.OUTPUT_DIR
        ).resolve()
        if (
            not name
            or name != os.path.basename(name)
            or not target.is_relative_to(tts_client.OUTPUT_DIR)
            or target.suffix.lower() not in (
                ".wav",
                ".pcm",
                ".mp3",
                ".flac",
                ".opus",
                ".aac",
            )
            or not target.is_file()
        ):
            self._send_json(404, {"error": "not found"})
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type", tts_client.content_type(target.suffix.lstrip("."))
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_tts_voices(self):
        if not TTS_ENABLED:
            self._send_json(503, {"error": "local text-to-speech is disabled"})
            return
        self._send_json(
            200,
            {
                "voices": list(tts_client.voices()),
                "models": list(tts_client.models()),
                "default_voice": tts_client.normalize_voice(),
                "format": tts_client.normalize_format(),
                "aliases": tts_client.VOICE_ALIASES,
                "role_voices": tts_client.ROLE_VOICES,
            },
        )

    def _handle_tts_speech(self, raw_body: bytes):
        if not TTS_ENABLED:
            self._send_json(503, {"error": "local text-to-speech is disabled"})
            return
        try:
            body = json.loads(raw_body or b"{}")
        except Exception:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        if not isinstance(body, dict) or not str(body.get("input") or "").strip():
            self._send_json(400, {"error": "input is required"})
            return
        kwargs = {
            "text": str(body["input"]),
            "voice": str(body.get("voice") or TTS_DEFAULT_VOICE),
            "response_format": str(body.get("response_format") or TTS_FORMAT),
            "speed": body.get("speed", 1.0),
            "language": body.get("language") or None,
            "model": str(body.get("model") or "bluev3"),
        }
        streaming = body.get("stream") is True or str(
            body.get("stream_format") or ""
        ) == "audio"
        started = False
        try:
            if streaming:
                started = True
                self.send_response(200)
                self.send_header("Content-Type", tts_client.content_type(kwargs["response_format"]))
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for piece in tts_client.iter_speech(**kwargs):
                    self.wfile.write(
                        f"{len(piece):X}\r\n".encode() + piece + b"\r\n"
                    )
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                return
            audio = tts_client.synthesize(**kwargs)
            self.send_response(200)
            self.send_header("Content-Type", tts_client.content_type(kwargs["response_format"]))
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            self.wfile.write(audio)
        except Exception as exc:
            print(f"[tts] speech request failed: {exc}", flush=True)
            if not started:
                self._send_json(502, {"error": str(exc)[:300]})
            else:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                except Exception:
                    pass

    def _handle_image_request(self, raw_body: bytes, content_type: str):
        if not DIFFUSION_ENABLED:
            self._send_json(503, {"error": "local image diffusion is disabled"})
            return
        ollama_url = get_current_upstream() if _provider_name == "Ollama" else None
        try:
            status, payload = diffusion_client.forward_raw(
                urllib.parse.urlparse(self.path).path,
                raw_body,
                content_type,
                ollama_url=ollama_url,
            )
        except Exception as exc:
            self._send_json(502, {"error": str(exc)[:500]})
            return
        self._send_json(status, payload)

    def _forward(
        self,
        method: str,
        raw_body: bytes,
        streaming: bool = False,
        session_id: str = None,
    ):
        upstream = get_current_upstream()
        route_reason = getattr(self, "_route_reason", None)
        routed_model = getattr(self, "_routed_model", None)

        if method == "POST" and self.path.startswith(
            ("/v1/chat/completions", "/v1/completions", "/api/chat", "/api/generate")
        ):
            diffusion_client.unload_if_active()

        # Cloud providers use {base}/v1/chat/completions, Ollama uses {base}/v1/chat/completions too
        upstream_url = upstream + self.path

        req = urllib.request.Request(
            upstream_url, data=raw_body if method == "POST" else None, method=method
        )

        # Inject API key header for cloud providers
        api_key = get_current_api_key()
        if api_key:
            req.add_header("Authorization", f"Bearer {api_key}")

        for k, v in self.headers.items():
            if k.lower() not in (
                "host",
                "content-length",
                "origin",
                "referer",
                "cookie",
                "authorization",
                "accept-encoding",
            ):
                req.add_header(k, v)
        req.add_header("Accept-Encoding", "identity")
        if raw_body:
            req.add_header("Content-Length", str(len(raw_body)))

        # ── Retryable upstream call (POST only) ────────────────────────────────
        attempt = 0
        while True:
            try:
                resp = urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT)
                break
            except urllib.error.HTTPError as e:
                if method == "POST" and e.code >= 500 and attempt < PROXY_RETRIES:
                    attempt += 1
                    _slog(
                        f"[contextcut] retry {attempt}/{PROXY_RETRIES} on HTTP {e.code} for {self.path}"
                    )
                    time.sleep(PROXY_RETRY_BACKOFF * attempt)
                    continue
                err_body = e.read()
                self.send_response(e.code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
                return
            except (
                urllib.error.URLError,
                ConnectionError,
                socket.timeout,
                TimeoutError,
            ) as e:
                if method == "POST" and attempt < PROXY_RETRIES:
                    attempt += 1
                    _slog(
                        f"[contextcut] retry {attempt}/{PROXY_RETRIES} on {type(e).__name__}: {e}"
                    )
                    time.sleep(PROXY_RETRY_BACKOFF * attempt)
                    continue
                self.send_response(502)
                self.end_headers()
                self.wfile.write(str(e).encode())
                return
            except Exception as e:
                self.send_response(502)
                self.end_headers()
                self.wfile.write(str(e).encode())
                return

        started = False
        try:
            with resp:
                self.send_response(resp.status)
                started = True
                for k, v in resp.getheaders():
                    if k.lower() not in ("transfer-encoding", "content-length"):
                        self.send_header(k, v)
                if route_reason:
                    self.send_header("X-ContextCut-Route-Reason", str(route_reason)[:200])
                if routed_model:
                    self.send_header("X-ContextCut-Routed-Model", str(routed_model)[:200])
                if streaming:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    full_response = []
                    read_chunk = getattr(resp, "read1", resp.read)
                    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
                    text_buf = ""

                    def _clean_sse_line(line):
                        stripped = line.strip()
                        if stripped.startswith("data: ") and stripped != "data: [DONE]":
                            try:
                                chunk_data = json.loads(stripped[6:])
                                choices = chunk_data.get("choices") or []
                                if choices and isinstance(choices[0], dict):
                                    delta = choices[0].get("delta") or {}
                                    content = delta.get("content")
                                    if isinstance(content, str):
                                        clean = _strip_font_tags(content)
                                        if clean:
                                            full_response.append(clean)
                                        if clean != content:
                                            delta["content"] = clean
                                            return "data: " + json.dumps(
                                                chunk_data, ensure_ascii=False
                                            )
                            except Exception:
                                pass
                        return line

                    def _write_sse_text(value):
                        if not value:
                            return
                        payload = value.encode("utf-8")
                        self.wfile.write(
                            f"{len(payload):X}\r\n".encode() + payload + b"\r\n"
                        )
                        self.wfile.flush()

                    while True:
                        chunk = read_chunk(4096)
                        if not chunk:
                            text_buf += decoder.decode(b"", final=True)
                            if text_buf:
                                _write_sse_text(
                                    _clean_sse_line(text_buf.rstrip("\r")) + "\n"
                                )
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                            if session_id and full_response:
                                add_to_history(
                                    session_id, "assistant", "".join(full_response)
                                )
                            break
                        text_buf += decoder.decode(chunk)
                        out_lines = []
                        while "\n" in text_buf:
                            line, text_buf = text_buf.split("\n", 1)
                            out_lines.append(_clean_sse_line(line.rstrip("\r")) + "\n")
                        _write_sse_text("".join(out_lines))
                else:
                    resp_body = resp.read()
                    try:
                        resp_json = json.loads(resp_body)
                        changed = False
                        for choice in resp_json.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            message = choice.get("message")
                            if isinstance(message, dict):
                                content = message.get("content")
                                if isinstance(content, str):
                                    clean = _strip_font_tags(content)
                                    if clean != content:
                                        message["content"] = clean
                                        changed = True
                            text = choice.get("text")
                            if isinstance(text, str):
                                clean = _strip_font_tags(text)
                                if clean != text:
                                    choice["text"] = clean
                                    changed = True
                        if changed:
                            resp_body = json.dumps(resp_json, ensure_ascii=False).encode()
                    except Exception:
                        pass
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)
                    if session_id:
                        try:
                            resp_json = json.loads(resp_body)
                            assistant_msg = (
                                resp_json.get("choices", [{}])[0]
                                .get("message", {})
                                .get("content", "")
                            )
                            if assistant_msg:
                                add_to_history(session_id, "assistant", assistant_msg)
                        except Exception:
                            pass
        except Exception as e:
            if started:
                if streaming:
                    try:
                        err_payload = json.dumps(
                            {"error": (str(e) or "upstream connection lost")[:500]}
                        ).encode()
                        self.wfile.write(b"data: " + err_payload + b"\n\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
            else:
                try:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(str(e).encode())
                except Exception:
                    pass

    def _write_error(self, msg: str):
        try:
            err_path = os.path.join(os.path.dirname(__file__), ".proxy_error")
            with open(err_path, "a") as f:
                f.write(f"{datetime.now()} | {msg}\n")
        except Exception:
            pass

    def do_GET(self):
        try:
            route = urllib.parse.urlparse(self.path).path
            if route == "/api/jepa/stats":
                jp = _get_jepa()
                payload = {"ok": True, **jp.get_stats()} if jp else {"ok": True, "enabled": False, "jepa_sidecar_healthy": False}
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if route == "/api/jepa/points":
                try:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    req = urllib.request.Request(
                        "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll",
                        data=json.dumps({"limit": limit, "with_payload": True, "with_vector": False}).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                    with opener.open(req, timeout=15) as resp:
                        raw_pts = json.loads(resp.read().decode()).get("result", {}).get("points", [])
                    pts = []
                    for pt in raw_pts:
                        pl = pt.get("payload") or {}
                        pts.append({
                            "id": str(pt.get("id")),
                            "artifact_path": pl.get("artifact_path"),
                            "decoded": bool(pl.get("decoded") and pl.get("decoded_text")),
                            "decoded_text": pl.get("decoded_text"),
                            "decoded_at": pl.get("decoded_at"),
                            "created_at": pl.get("created_at"),
                        })
                    pts.sort(key=lambda x: x.get("decoded_at") or x.get("created_at") or 0.0, reverse=True)
                    body = json.dumps({"ok": True, "points": pts}).encode()
                    self.send_response(200)
                except Exception as _je:
                    body = json.dumps({"ok": False, "error": str(_je), "points": []}).encode()
                    self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if route.startswith("/api/jepa/artifact/"):
                import mimetypes
                point_id = route.split("/api/jepa/artifact/", 1)[1].strip("/")
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{urllib.parse.quote(point_id)}", timeout=10) as resp:
                        pl = (json.loads(resp.read().decode()).get("result") or {}).get("payload") or {}
                    ap = pl.get("artifact_path") or ""
                    allowed = Path("~/contextcut/artifacts/mm").expanduser().resolve()
                    target = Path(ap).expanduser().resolve()
                    target.relative_to(allowed)
                    if not target.is_file():
                        raise FileNotFoundError("Artifact missing")
                    data = target.read_bytes()
                    mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (ValueError, FileNotFoundError):
                    self.send_response(404)
                    self.end_headers()
                except Exception:
                    self.send_response(500)
                    self.end_headers()
                return
            if route.startswith("/outputs/images/"):
                self._serve_output_image()
                return
            if route.startswith("/outputs/audio/"):
                self._serve_output_audio()
                return
            if route.rstrip("/") == "/v1/audio/voices" and TTS_ENABLED:
                self._handle_tts_voices()
                return
            if route.rstrip("/") == "/v1/models" and (DIFFUSION_ENABLED or TTS_ENABLED):
                self._models_with_diffusion()
                return
            self._forward("GET", b"")
        except Exception:
            import traceback
            tb = traceback.format_exc()
            self._write_error(f"do_GET crash:\n{tb}")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(tb.encode("utf-8"))
            except Exception:
                pass

    def do_POST(self):
        try:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except Exception:
                length = 0
            if length < 0 or length > MAX_BODY_BYTES:
                resp = json.dumps(
                    {"error": f"request body too large (max {MAX_BODY_BYTES} bytes)"}
                ).encode()
                self.send_response(413)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                self.close_connection = True
                return
            raw_body = self.rfile.read(length)
            if urllib.parse.urlparse(self.path).path in (
                "/v1/images/generations",
                "/v1/images/edits",
            ):
                self._handle_image_request(
                    raw_body, self.headers.get("Content-Type", "")
                )
                return
            if urllib.parse.urlparse(self.path).path == "/v1/audio/speech":
                self._handle_tts_speech(raw_body)
                return
            try:
                body = json.loads(raw_body)
            except Exception:
                body = None
            if isinstance(body, dict):
                body = _clamp_generation_params(body)
                if "messages" in body:
                    body = _apply_strata_reasoning_defaults(body)
                raw_body = json.dumps(body).encode()

            # Stage B: Universal Proxy Tool Firewall — compress oversized
            # inbound role="tool" messages before forwarding upstream.
            # Opt out with the X-ContextCut-Bypass-CM: 1 header.
            if (
                isinstance(body, dict)
                and "messages" in body
                and urllib.parse.urlparse(self.path).path == "/v1/chat/completions"
            ):
                body, _fw_stats = apply_inbound_tool_firewall(body, self.headers)
                raw_body = json.dumps(body).encode()

            query = ""
            hits_meta = []
            tok_before = tok_after = 0

            if body and "messages" in body:
                session_id = body.pop("session_id", None)
                use_history = body.pop("use_history", True)

                if use_history:
                    if not session_id or session_id not in _sessions:
                        session_id = new_session()
                    body["session_id"] = session_id

                    new_user_content = (
                        body["messages"][-1].get("content", "") if body["messages"] else ""
                    )
                    action = detect_dynamic_action(new_user_content)

                    if action == "revise":
                        session = _sessions.get(session_id)
                        if session and session["history"]:
                            last_user = ""
                            last_assistant = ""
                            for msg in reversed(session["history"]):
                                if msg["role"] == "assistant" and not last_assistant:
                                    last_assistant = msg["content"]
                                elif msg["role"] == "user" and not last_user:
                                    last_user = msg["content"]
                                    break
                            if last_assistant:
                                body["messages"] = build_revision_prompt(
                                    last_user, last_assistant, new_user_content
                                )

                    elif action == "continue":
                        session = _sessions.get(session_id)
                        if session and session["history"]:
                            body["messages"] = list(session["history"])
                            body["messages"].append(
                                {
                                    "role": "user",
                                    "content": "Please continue your previous response.",
                                }
                            )

                    elif action != "stop":
                        if len(body["messages"]) == 1:
                            body["messages"] = build_messages_with_history(
                                session_id, new_user_content
                            )

                    add_to_history(session_id, "user", new_user_content)
                    # Implicit behavioral preference memory (deterministic, no LLM)
                    if PREF_MEMORY_ENABLED and isinstance(new_user_content, str) and new_user_content.strip():
                        try:
                            from context_mode_store import ContextModeStore as _CMS
                            with _CMS(session_id or "default") as _pstore:
                                _pstore.extract_and_store_preferences(new_user_content)
                        except Exception:
                            pass

                    session = _sessions.get(session_id)
                    image_followup = (
                        session.pop("last_image_tool_content", None)
                        if session
                        else None
                    )
                    if image_followup:
                        body["messages"].insert(
                            max(0, len(body["messages"]) - 1),
                            {"role": "assistant", "content": image_followup},
                        )

                # JEPA front-door: strip/replace large image payloads before context build
                jepa_report = None
                jp = _get_jepa()
                if jp is not None and isinstance(body.get("messages"), list):
                    body["messages"], jepa_report = jp.process_messages_for_jepa(
                        body["messages"], session_id=session_id or "_default", source="chat"
                    )
                    if jepa_report.get("images_seen"):
                        _slog(f"[jepa] chat intercept: {jepa_report}")

                for msg in reversed(body["messages"]):
                    if msg.get("role") == "user":
                        c = msg.get("content", "")
                        query = c if isinstance(c, str) else str(c)
                        break
                tok_before = count_body_tokens(body)
                if query:
                    if is_image_request(query, body.get("messages")):
                        ctx, hits_meta = "", []
                    else:
                        ctx, hits_meta = _timed_qdrant_context(query, "chat")
                    # Lazy visual recall (decoder runs only on high-similarity hits)
                    if jp is not None and ctx is not None:
                        try:
                            visual_hits = jp.retrieve_and_lazy_decode(
                                query,
                                session_id=session_id,
                                top_k=3,
                                score_threshold=JEPA_DECODE_SCORE_THRESHOLD,
                                upstream=get_current_upstream(),
                                decode_model=JEPA_LAZY_VLM_MODEL,
                            )
                            vctx = jp.format_visual_recall_block(visual_hits)
                            if vctx:
                                ctx = (ctx + "\n\n---\n\n" + vctx) if ctx else vctx
                                hits_meta = list(hits_meta) + [
                                    {"source": f"jepa:{h.get('artifact_id','?')[:12]}", "score": h.get("score", 0.0), "chars": len(h.get("decoded_text") or ""), "src": "jepa"}
                                    for h in visual_hits if h.get("decoded_text")
                                ]
                        except Exception as _je:
                            _slog(f"[jepa] recall error: {_je}")
                    session = _sessions.get(session_id)
                    if session:
                        session["_kb_context"] = ctx
                    body = inject_context(body, ctx, query)
                    tok_after = count_body_tokens(body)
                    if tok_after > CTX_LIMIT:
                        pruned = 0
                        for msg in body.get("messages", []):
                            if msg.get("role") == "system" and msg["content"].startswith(
                                "## Relevant context"
                            ):
                                parts = msg["content"].split("\n\n---\n\n")
                                while (
                                    len(parts) > 2 and count_body_tokens(body) > CTX_LIMIT
                                ):
                                    removed = parts.pop(-2)
                                    msg["content"] = "\n\n---\n\n".join(parts)
                                    pruned += 1
                                    tok_after = count_body_tokens(body)
                                if pruned:
                                    _slog(
                                        f"[contextcut] context truncated: removed {pruned} chunk(s) to fit {CTX_LIMIT}"
                                    )
                                    if session_id and session_id in _sessions:
                                        _sessions[session_id]["ctx_limit_reached"] = True
                                break
                    raw_body = json.dumps(body).encode()
                tok_after = count_body_tokens(body)
                pct = round(tok_after / CTX_LIMIT * 100, 1)
                ts = datetime.now().strftime("%H:%M:%S")
                model_name = body.get("model", "?")
                _slog(
                    f"[contextcut] {ts} | model={model_name} | {tok_before}→{tok_after}/{CTX_LIMIT} ({pct}%) | hits:{len(hits_meta)} | {query[:60]}"
                )
                record(
                    {
                        "ts": ts,
                        "query": query[:120],
                        "tokens_before": tok_before,
                        "tokens_after": tok_after,
                        "ctx_limit": CTX_LIMIT,
                        "pct": pct,
                        "hits": hits_meta,
                    }
                )

            routed_reason = None
            routed_model = None
            if isinstance(body, dict):
                try:
                    routed_model, routed_reason = select_routed_model(body, self.headers)
                    if routed_model and routed_model != body.get("model"):
                        body["model"] = routed_model
                    _ROUTE_STATS["last_route_reason"] = routed_reason
                    if str(routed_reason).startswith("fast:"):
                        _ROUTE_STATS["fast_routed"] += 1
                    else:
                        _ROUTE_STATS["deep_routed"] += 1
                    self._route_reason = routed_reason
                    self._routed_model = routed_model
                except Exception:
                    routed_reason = None
            if isinstance(body, dict) and _provider_name == "Ollama":
                stripped = False
                if body.pop("reasoning_effort", None) is not None:
                    stripped = True
                if body.pop("reasoning_budget_tokens", None) is not None:
                    stripped = True
                if stripped:
                    raw_body = json.dumps(body).encode()
            if isinstance(body, dict) and routed_reason:
                raw_body = json.dumps(body).encode()

            is_streaming = isinstance(body, dict) and body.get("stream", False)
            if self.path in (
                "/api/pull",
                "/api/push",
                "/api/delete",
                "/api/copy",
                "/api/create",
            ):
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Blocked by proxy"}).encode())
                return
            self._forward(
                "POST",
                raw_body,
                streaming=is_streaming,
                session_id=body.get("session_id") if body else None,
            )
        except Exception:
            import traceback
            tb = traceback.format_exc()
            self._write_error(f"do_POST crash:\n{tb}")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(tb.encode("utf-8"))
            except Exception:
                pass

    def do_DELETE(self):
        if self.path.startswith("/api/session/"):
            session_id = self.path.split("/api/session/")[-1]
            clear_session(session_id)
            resp = json.dumps({"status": "cleared", "session_id": session_id}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        self.send_response(404)
        self.end_headers()


# ── Dashboard ─────────────────────────────────────────────────────────────────
def pct_color(p):
    return "#22c55e" if p < 60 else "#f59e0b" if p < 80 else "#ef4444"


def make_stats_json() -> dict:
    with _lock:
        rows = list(_log)
        s = dict(_stats)
    r = rows[0] if rows else {}
    return {
        "pct": r.get("pct", 0),
        "tokens_before": r.get("tokens_before", 0),
        "tokens_after": r.get("tokens_after", 0),
        "hits": r.get("hits", []),
        "total_saved": s["total_saved"],
        "total_requests": s["total_requests"],
        "max_tokens_seen": s["max_tokens_seen"],
        "cache_hits": s["cache_hits"],
        "start_time": s["start_time"],
    }


def make_dashboard() -> str:
    with _lock:
        rows = list(_log)
        s = dict(_stats)

    last_pct = rows[0]["pct"] if rows else 0
    last_tok = rows[0]["tokens_after"] if rows else 0
    bc = pct_color(last_pct)

    rows_html = ""
    for r in rows:
        p = r["pct"]
        col = pct_color(p)
        hits_str = (
            " ".join(
                f'<span class="hit">{html.escape(h["source"].replace(".md", ""))} <em>{h["score"]}</em></span>'
                for h in r.get("hits", [])
            )
            or '<span class="nh">—</span>'
        )
        bar = f'<div class="mini-bar"><div class="mini-fill" style="width:{min(p, 100)}%;background:{col}"></div></div>'
        rows_html += f"""<tr>
          <td class="ts">{r["ts"]}</td>
          <td class="qcell">{html.escape(r["query"])}</td>
          <td class="num">{r["tokens_before"]}</td>
          <td class="num">{r["tokens_after"]}</td>
          <td class="num" style="color:{col}">{p}%{bar}</td>
          <td class="hitcell">{hits_str}</td>
        </tr>"""

    no_rows = '<tr><td colspan="6" class="empty">No requests yet — send a message below</td></tr>'

    return f"""<!DOCTYPE html>
"""



# Re-exported from pages.py (extracted to shrink legacy.py)
from .pages import (
    make_dashboard,
    make_experiments_page,
    make_settings_page,
    make_swarm_page,
)







_OPS_DRAWER_HTML = """
<style>
.cc-ops-fab{position:fixed;right:14px;bottom:16px;z-index:6000;background:#7c3aed;color:#fff;border:1px solid #a78bfa;border-radius:999px;padding:8px 14px;font:600 12px 'JetBrains Mono',monospace;cursor:pointer;box-shadow:0 4px 18px rgba(0,0,0,.45)}
.cc-ops-fab:hover{background:#8b5cf6}
.cc-ops-count{display:inline-block;min-width:18px;margin-left:6px;padding:1px 5px;border-radius:9px;background:#ef4444;color:#fff;font-size:10px}
.cc-ops-drawer{position:fixed;top:0;right:0;bottom:0;width:min(440px,94vw);z-index:6500;background:var(--surf,#131a2b);border-left:1px solid var(--border,#1e2d42);box-shadow:-8px 0 30px rgba(0,0,0,.5);transform:translateX(105%);transition:transform .2s ease;overflow:auto;padding:16px;font:12px 'JetBrains Mono',monospace}
.cc-ops-drawer.open{transform:translateX(0)}
.cc-ops-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px}
.cc-ops-head h2{font:800 16px 'Syne',sans-serif;color:var(--accent,#00d4ff)}
.cc-ops-close{background:transparent;border:1px solid var(--border,#1e2d42);color:var(--text,#d1dce8);border-radius:4px;padding:4px 9px;cursor:pointer}
.cc-ops-section{border:1px solid var(--border,#1e2d42);border-radius:6px;padding:10px;margin-bottom:12px;background:var(--surf2,#182233)}
.cc-ops-section h3{margin:0 0 8px;font-size:12px;color:var(--accent,#00d4ff)}
.cc-ops-row{border-top:1px solid var(--border,#1e2d42);padding:8px 0;font-size:11px;line-height:1.5}
.cc-ops-row:first-of-type{border-top:0}
.cc-ops-actions{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.cc-ops-actions button,.cc-ops-add button{background:var(--surf,#131a2b);border:1px solid var(--border,#1e2d42);color:var(--text,#d1dce8);border-radius:4px;padding:3px 8px;font-size:10px;cursor:pointer}
.cc-ops-actions button:hover,.cc-ops-add button:hover{border-color:var(--accent,#00d4ff)}
.cc-ops-empty{color:var(--muted,#5a7a9a);font-size:11px}
.cc-ops-add{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:8px}
.cc-ops-add input,.cc-ops-add select{width:100%;background:var(--bg,#0d111e);border:1px solid var(--border,#1e2d42);color:var(--text,#d1dce8);border-radius:4px;padding:5px;font:11px 'JetBrains Mono',monospace}
.cc-ops-add .wide{grid-column:1/-1}
</style>
<button id="ccOpsFab" class="cc-ops-fab" onclick="ccOpsToggle()" title="Approvals, alerts, watches, preferences">Ops <span id="ccOpsCount" class="cc-ops-count">0</span></button>
<div id="ccOpsDrawer" class="cc-ops-drawer">
  <div class="cc-ops-head"><h2>Operations</h2><button class="cc-ops-close" onclick="ccOpsToggle()">Close ✕</button></div>
  <div class="cc-ops-section"><h3>⏳ Pending approvals</h3><div id="ccOpsApprovals" class="cc-ops-empty">Loading…</div></div>
  <div class="cc-ops-section"><h3>🔔 Proactive alerts</h3><div id="ccOpsAlerts" class="cc-ops-empty">Loading…</div></div>
  <div class="cc-ops-section"><h3>👁 Watches</h3><div id="ccOpsWatches" class="cc-ops-empty">Loading…</div>
    <div class="cc-ops-add">
      <input id="ccOpsWatchName" placeholder="name" aria-label="Watch name">
      <select id="ccOpsWatchType" aria-label="Watch type"><option value="url_diff">url_diff</option><option value="rss">rss</option><option value="git_status">git_status</option><option value="health_check">health_check</option></select>
      <input id="ccOpsWatchTarget" class="wide" placeholder="https://… or /path/to/repo" aria-label="Watch target">
      <input id="ccOpsWatchInterval" type="number" min="15" value="300" aria-label="Interval seconds">
      <button onclick="ccOpsAddWatch()">Add watch</button>
    </div>
  </div>
  <div class="cc-ops-section"><h3>📚 Preferences</h3><div id="ccOpsPrefs" class="cc-ops-empty">Loading…</div></div>
</div>
<script>
function ccOpsEsc(value){return String(value == null ? "" : value).replace(/[&<>"']/g,function(c){return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];});}
function ccOpsFetch(path,options){return fetch(path,Object.assign({cache:"no-store"},options||{})).then(function(r){return r.json();}).catch(function(){return {ok:false};});}
function ccOpsToggle(){var d=document.getElementById("ccOpsDrawer");if(d)d.classList.toggle("open");ccOpsLoad();}
function ccOpsResolve(id,decision){ccOpsFetch("/api/approvals/"+encodeURIComponent(id)+"/resolve",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({decision:decision,note:"resolved from dashboard"})}).then(ccOpsLoad);}
function ccOpsDeleteWatch(id){ccOpsFetch("/api/watches/"+encodeURIComponent(id),{method:"DELETE"}).then(ccOpsLoad);}
function ccOpsDeletePref(id){ccOpsFetch("/api/preferences/"+encodeURIComponent(id),{method:"DELETE"}).then(ccOpsLoad);}
function ccOpsAddWatch(){
  var name=(document.getElementById("ccOpsWatchName")||{}).value||"";
  var watchType=(document.getElementById("ccOpsWatchType")||{}).value||"url_diff";
  var target=(document.getElementById("ccOpsWatchTarget")||{}).value||"";
  var interval=Number((document.getElementById("ccOpsWatchInterval")||{}).value||300);
  if(!name.trim()||!target.trim()){alert("name and target are required");return;}
  ccOpsFetch("/api/watches",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:name.trim(),watch_type:watchType,target:target.trim(),interval_sec:interval})}).then(function(){document.getElementById("ccOpsWatchName").value="";document.getElementById("ccOpsWatchTarget").value="";ccOpsLoad();});
}
function ccOpsRenderApprovals(data){
  var el=document.getElementById("ccOpsApprovals");if(!el)return 0;
  var tools=(data.tool_approvals||[]).filter(function(a){return a.status==="pending";});
  var exps=(data.approvals||[]).filter(function(a){return a.status==="pending";});
  var html="";
  tools.forEach(function(a){
    html+="<div class=\\"cc-ops-row\\"><b>"+ccOpsEsc(a.tool_name)+"</b> — "+ccOpsEsc(a.risk_reason||"high-risk action")+"<div class=\\"cc-ops-actions\\"><button onclick=\\"ccOpsResolve("+Number(a.id)+",'approve')\\">Approve</button><button onclick=\\"ccOpsResolve("+Number(a.id)+",'reject')\\">Reject</button></div></div>";
  });
  exps.forEach(function(a){html+="<div class=\\"cc-ops-row\\">Experiment: "+ccOpsEsc(a.experiment_id||a.id)+" <a href=\\"/experiments\\">review →</a></div>";});
  el.innerHTML=html||"<div class=\\"cc-ops-empty\\">No pending approvals</div>";
  return tools.length+exps.length;
}
function ccOpsRenderAlerts(data){
  var el=document.getElementById("ccOpsAlerts");if(!el)return 0;
  var alerts=data.alerts||[];
  el.innerHTML=alerts.slice(0,25).map(function(a){return "<div class=\\"cc-ops-row\\"><b>"+ccOpsEsc(a.title)+"</b> <span style=\\"color:#f59e0b\\">"+ccOpsEsc(a.priority||"normal")+"</span><br>"+ccOpsEsc(a.body||"")+"</div>";}).join("")||"<div class=\\"cc-ops-empty\\">No alerts yet</div>";
  return Number(data.unread||0);
}
function ccOpsRenderWatches(data){
  var el=document.getElementById("ccOpsWatches");if(!el)return;
  var watches=data.watches||[];
  el.innerHTML=watches.map(function(w){return "<div class=\\"cc-ops-row\\"><b>"+ccOpsEsc(w.name)+"</b> <span style=\\"color:#5a7a9a\\">"+ccOpsEsc(w.watch_type)+"</span><br>"+ccOpsEsc(w.target)+"<div class=\\"cc-ops-actions\\"><button onclick=\\"ccOpsDeleteWatch("+Number(w.id)+")\\">Delete</button></div></div>";}).join("")||"<div class=\\"cc-ops-empty\\">No watches configured</div>";
}
function ccOpsRenderPrefs(data){
  var el=document.getElementById("ccOpsPrefs");if(!el)return;
  var prefs=data.preferences||[];
  el.innerHTML=prefs.map(function(p){return "<div class=\\"cc-ops-row\\">"+ccOpsEsc(p.rule_text)+"<div class=\\"cc-ops-actions\\"><button onclick=\\"ccOpsDeletePref("+Number(p.id)+")\\">Delete</button></div></div>";}).join("")||"<div class=\\"cc-ops-empty\\">No learned preferences yet</div>";
}
function ccOpsLoad(){
  Promise.all([
    ccOpsFetch("/api/approvals?status=all&limit=50"),
    ccOpsFetch("/api/alerts?limit=25"),
    ccOpsFetch("/api/watches"),
    ccOpsFetch("/api/preferences")
  ]).then(function(results){
    var approvals=ccOpsRenderApprovals(results[0]||{});
    var unread=ccOpsRenderAlerts(results[1]||{});
    ccOpsRenderWatches(results[2]||{});
    ccOpsRenderPrefs(results[3]||{});
    var count=document.getElementById("ccOpsCount");
    if(count)count.textContent=String(approvals+unread);
  });
}
ccOpsLoad();
setInterval(ccOpsLoad,5000);
</script>
"""



# ── Dashboard handler ─────────────────────────────────────────────────────────
def _agent_config(task_id: str) -> dict:
    return {
        "recursion_limit": AGENT_RECURSION_LIMIT,
        "configurable": {"thread_id": task_id or "default"},
    }


def _stream_chunk_timeout_message(exc) -> str:
    timeout_s = float(getattr(exc, "timeout_s", 0) or 0)
    model = getattr(exc, "model_name", None) or "unknown"
    chunks = int(getattr(exc, "chunks_received", 0) or 0)
    return (
        f"Model stream stalled for {timeout_s:.0f}s after {chunks} chunk(s) "
        f"(model={model}). No answer was generated. Retry, raise "
        "CONTEXTCUT_STREAM_CHUNK_TIMEOUT, or use a faster model."
    )


def _action_to_dict(action) -> dict:
    if isinstance(action, dict):
        return {
            "name": action.get("name", ""),
            "args": action.get("args", {}),
            "description": action.get("description", ""),
        }
    return {
        "name": getattr(action, "name", ""),
        "args": getattr(action, "args", {}) or {},
        "description": getattr(action, "description", ""),
    }


def _extract_interrupt_requests(state) -> list[dict]:
    """Return normalized interrupt payloads from a LangGraph state snapshot."""
    requests = []
    for task in getattr(state, "tasks", ()) or ():
        for intr in getattr(task, "interrupts", ()) or ():
            value = getattr(intr, "value", intr)
            if not isinstance(value, dict):
                continue
            actions = value.get("action_requests", []) or []
            configs = value.get("review_configs", []) or []
            requests.append(
                {
                    "actions": [_action_to_dict(a) for a in actions],
                    "review_configs": configs,
                }
            )
    return requests


def _reject_decisions(count: int, message: str = "Approval denied or timed out.") -> list[dict]:
    return [{"type": "reject", "message": message} for _ in range(max(0, count))]


async def _resolve_approval_requests(
    requests: list[dict],
    *,
    mode: str,
    task_id: str,
    sid: str,
    emit=None,
) -> list[dict]:
    """Resolve interrupt action requests into HITL decisions."""
    count = sum(len(r.get("actions", [])) for r in requests)
    if count <= 0:
        return []
    if mode == "always":
        return [{"type": "approve"} for _ in range(count)]
    if mode == "reject" or emit is None:
        return _reject_decisions(count, "Rejected by policy or non-streaming request.")

    approval_id = uuid.uuid4().hex
    actions = []
    for req in requests:
        actions.extend(req.get("actions", []))
    gate = {
        "event": threading.Event(),
        "decisions": None,
        "created": time.time(),
        "approval_id": approval_id,
        "actions": actions,
    }
    with _APPROVALS_LOCK:
        _APPROVALS[task_id] = gate
    try:
        emit(
            {
                "type": "approval_required",
                "approval": True,
                "approval_id": approval_id,
                "task_id": task_id,
                "session_id": sid,
                "actions": actions,
                "timeout": APPROVAL_TIMEOUT,
            }
        )
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Approval] requested "
            f"task={task_id[:8]} id={approval_id[:8]} actions={len(actions)} "
            f"timeout={APPROVAL_TIMEOUT}s",
            flush=True,
        )
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, gate["event"].wait, APPROVAL_TIMEOUT
            )
        except Exception:
            pass
        expired = not gate["event"].is_set()
        decisions = gate.get("decisions")
        if not isinstance(decisions, list) or len(decisions) != count:
            status = "expired" if expired else "rejected"
            message = (
                f"Approval expired after {APPROVAL_TIMEOUT}s."
                if expired
                else "Approval denied or invalid decision."
            )
            print(
                f"[{datetime.now().strftime('%H:%M:%S')}] [Approval] {status} "
                f"task={task_id[:8]} id={approval_id[:8]}",
                flush=True,
            )
            emit(
                {
                    "type": "approval_resolved",
                    "approval_id": approval_id,
                    "task_id": task_id,
                    "status": status,
                    "message": message,
                }
            )
            return _reject_decisions(count, message)
        normalized = []
        for decision in decisions:
            if not isinstance(decision, dict):
                normalized.append({"type": "reject", "message": "Invalid decision."})
                continue
            kind = decision.get("type", "reject")
            if kind not in ("approve", "reject"):
                kind = "reject"
            item = {"type": kind}
            if decision.get("message"):
                item["message"] = str(decision["message"])[:1000]
            normalized.append(item)
        status = (
            "approved"
            if normalized and all(item["type"] == "approve" for item in normalized)
            else "rejected"
        )
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Approval] {status} "
            f"task={task_id[:8]} id={approval_id[:8]} decisions={len(normalized)}",
            flush=True,
        )
        emit(
            {
                "type": "approval_resolved",
                "approval_id": approval_id,
                "task_id": task_id,
                "status": status,
            }
        )
        return normalized
    finally:
        with _APPROVALS_LOCK:
            if _APPROVALS.get(task_id) is gate:
                _APPROVALS.pop(task_id, None)


class DashboardHandler(_SuppressBrokenPipe, BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── Unified inbox: agent approvals + experiment approvals + job runs ──

    @staticmethod
    def _orch_artifact_root() -> Path:
        env = os.environ.get("CONTEXTCUT_ORCH_ARTIFACTS_DIR", "").strip()
        if env:
            return Path(env).expanduser()
        return Path.home() / ".contextcut" / "orchestrations"

    def _inbox_run_artifact(self, started) -> dict | None:
        root = self._orch_artifact_root()
        if started is None or not root.is_dir():
            return None
        try:
            started_f = float(started)
        except (TypeError, ValueError):
            return None
        best = None
        best_gap = None
        try:
            entries = list(root.iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime < started_f - 300:
                continue
            gap = abs(mtime - started_f)
            if best_gap is None or gap < best_gap:
                best, best_gap = entry, gap
        if best is None:
            return None
        files = []
        try:
            for f in sorted(best.iterdir()):
                if f.is_file():
                    files.append({"name": f.name, "size": f.stat().st_size})
        except OSError:
            pass
        audio_url = None
        try:
            audio_root = Path(tts_client.OUTPUT_DIR)
            cand = audio_root / f"handoff-{best.name}.wav"
            if cand.is_file():
                audio_url = f"/outputs/audio/handoff-{best.name}.wav"
        except Exception:
            pass
        return {
            "dir": best.name,
            "files": files[:50],
            "audio_url": audio_url,
            "report_preview": self._inbox_report_preview(best),
        }

    @staticmethod
    def _inbox_report_preview(artifact_dir: Path) -> str | None:
        for candidate in ("report.md", "report.txt"):
            path = artifact_dir / candidate
            if path.is_file():
                try:
                    if path.stat().st_size > 60000:
                        return path.read_text(encoding="utf-8", errors="replace")[:60000]
                    return path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return None
        return None

    def _inbox_agent_items(self, now: float) -> list[dict]:
        items: list[dict] = []
        with _APPROVALS_LOCK:
            for task_id, gate in list(_APPROVALS.items()):
                if gate.get("decisions") is not None:
                    continue
                preview = []
                for action in gate.get("actions") or []:
                    args = action.get("args") or {}
                    try:
                        args_text = json.dumps(args, ensure_ascii=False)
                    except Exception:
                        args_text = str(args)
                    preview.append(
                        {
                            "name": str(action.get("name", "")),
                            "args_preview": args_text[:300],
                        }
                    )
                items.append(
                    {
                        "kind": "agent_approval",
                        "task_id": task_id,
                        "approval_id": str(gate.get("approval_id", "")),
                        "created": gate.get("created"),
                        "age_seconds": int(now - float(gate.get("created") or now)),
                        "actions": preview,
                    }
                )
        return items

    def _handle_inbox_get(self):
        now = time.time()
        items: list[dict] = []
        errors: list[str] = []
        try:
            items.extend(self._inbox_agent_items(now))
        except Exception as exc:
            errors.append(f"agent approvals: {exc}")
        try:
            supervisor = self._experiment_supervisor()
            for approval in supervisor.approvals.list(status="pending", limit=50):
                items.append(
                    {
                        "kind": "experiment_approval",
                        "id": approval.get("id"),
                        "experiment_id": approval.get("experiment_id"),
                        "action": approval.get("action"),
                        "requested_at": approval.get("requested_at"),
                        "payload": approval.get("payload") or {},
                    }
                )
        except Exception as exc:
            errors.append(f"experiment approvals: {exc}")
        try:
            from scheduler import get_scheduler

            for run in get_scheduler().pending_review_runs():
                run["kind"] = "scheduled_run"
                run["failed"] = (run.get("exit_code") or 0) != 0
                run["artifact"] = self._inbox_run_artifact(run.get("started"))
                items.append(run)
        except Exception as exc:
            errors.append(f"scheduled runs: {exc}")
        counts = {
            "agent_approvals": sum(1 for i in items if i["kind"] == "agent_approval"),
            "experiment_approvals": sum(
                1 for i in items if i["kind"] == "experiment_approval"
            ),
            "scheduled_runs": sum(1 for i in items if i["kind"] == "scheduled_run"),
        }
        self._send_json(
            {
                "ok": True,
                "items": items,
                "counts": counts,
                "unread": len(items),
                "errors": errors,
            }
        )

    def _handle_inbox_artifacts_get(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            run_id = int((qs.get("run_id") or [""])[0])
        except Exception:
            self._send_json({"ok": False, "error": "run_id is required"}, 400)
            return
        try:
            from scheduler import get_scheduler

            run = get_scheduler().get_run(run_id)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        if run is None:
            self._send_json({"ok": False, "error": f"run not found: {run_id}"}, 404)
            return
        self._send_json(
            {
                "ok": True,
                "run": {
                    "run_id": run.get("run_id"),
                    "job_id": run.get("job_id"),
                    "started": run.get("started"),
                    "finished": run.get("finished"),
                    "exit_code": run.get("exit_code"),
                    "log": run.get("log"),
                },
                "artifact": self._inbox_run_artifact(run.get("started")),
            }
        )

    def _handle_inbox_post(self, raw_body):
        try:
            body = json.loads(raw_body or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            action = str(body.get("action", "")).strip()
            decision = str(body.get("decision", "")).strip().lower()
            if action == "agent_decision":
                task_id = str(body.get("task_id", "")).strip()
                approval_id = str(body.get("approval_id", "")).strip()
                if task_id and decision not in ("approve", "reject"):
                    raise ValueError("decision must be approve or reject")
                decisions = (
                    [{"type": "approve"}]
                    if decision == "approve"
                    else [
                        {
                            "type": "reject",
                            "message": str(body.get("message", "") or "Rejected from inbox."),
                        }
                    ]
                )
                gate = None
                stale = False
                with _APPROVALS_LOCK:
                    gate = _APPROVALS.get(task_id)
                    if gate:
                        gate_id = str(gate.get("approval_id", "") or "")
                        if approval_id and gate_id and approval_id != gate_id:
                            stale = True
                        else:
                            count = max(1, len(gate.get("actions") or []))
                            gate["decisions"] = decisions * count
                            gate["event"].set()
                if stale:
                    self._send_json(
                        {"ok": False, "error": "approval expired or superseded"}, 409
                    )
                elif not gate:
                    self._send_json(
                        {"ok": False, "error": "no pending approval for task_id"}, 404
                    )
                else:
                    self._send_json({"ok": True})
                return
            if action == "experiment_decision":
                approval_id = str(body.get("approval_id", "")).strip()
                if not approval_id or decision not in ("approve", "reject"):
                    raise ValueError("approval_id and decision are required")
                supervisor = self._experiment_supervisor()
                approval = supervisor.approvals.resolve(
                    approval_id,
                    decision=decision,
                    message=str(body.get("message", "")),
                    resolved_by="inbox",
                )
                self._send_json({"ok": True, "approval": approval})
                return
            if action == "ack_run":
                run_id = int(body.get("run_id", 0))
                from scheduler import get_scheduler

                if not run_id or not get_scheduler().mark_run_reviewed(run_id):
                    self._send_json({"ok": False, "error": "run not found"}, 404)
                else:
                    self._send_json({"ok": True})
                return
            raise ValueError(f"unknown inbox action: {action!r}")
        except (ValueError, TypeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def _handle_schedules_get(self):
        from scheduler import get_scheduler

        sched = get_scheduler()
        self._send_json(
            {
                "jobs": sched.list_jobs(),
                "runs": sched.recent_runs(25),
                "webhook_secret_configured": bool(
                    os.environ.get("CONTEXTCUT_WEBHOOK_SECRET", "").strip()
                ),
            }
        )

    def _handle_schedules_post(self, raw_body):
        from scheduler import get_scheduler

        try:
            body = json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return
        sched = get_scheduler()
        action = str(body.get("action", "create")).strip().lower()
        job_id = str(body.get("job_id", "")).strip()
        try:
            if action == "toggle":
                enabled = body.get("enabled")
                job = sched.toggle_job(
                    job_id, enabled=enabled if isinstance(enabled, bool) else None
                )
                if job is None:
                    self._send_json(
                        {"error": f"job '{job_id}' not found"}, status=404
                    )
                    return
                self._send_json({"ok": True, "job": job})
            elif action == "delete":
                if not sched.delete_job(job_id):
                    self._send_json(
                        {"error": f"job '{job_id}' not found"}, status=404
                    )
                    return
                self._send_json({"ok": True})
            else:
                job = sched.upsert_job(
                    job_id=job_id or uuid.uuid4().hex[:8],
                    name=str(body.get("name", "")),
                    workspace=str(body.get("workspace", "")),
                    prompt=str(body.get("prompt", "")),
                    interval_seconds=body.get("interval_seconds", 0),
                    enabled=bool(body.get("enabled", True)),
                    trigger=str(body.get("trigger", "cron")),
                )
                self._send_json({"ok": True, "job": job})
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _handle_webhook_trigger(self, raw_body):
        from scheduler import get_scheduler, webhook_secret_ok

        supplied = self.headers.get("X-Webhook-Token", "")
        if not supplied:
            try:
                supplied = str(json.loads(raw_body or b"{}").get("secret", ""))
            except Exception:
                supplied = ""
        if not webhook_secret_ok(supplied):
            self._send_json({"error": "invalid webhook secret"}, status=401)
            return
        try:
            body = json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return
        job_id = str(body.get("job_id", "")).strip()
        if not job_id:
            self._send_json({"error": "job_id is required"}, status=400)
            return
        sched = get_scheduler()
        result = sched.trigger_run(
            job_id, event_payload=body.get("event_payload") or None
        )
        if result is None:
            self._send_json({"error": f"job '{job_id}' not found"}, status=404)
            return
        self._send_json({"ok": True, "run": result})

    def _handle_diffusion_test(self):
        started = time.monotonic()
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip() or DIFFUSION_WORKER_URL
        result = {
            "ok": False,
            "enabled": DIFFUSION_ENABLED,
            "url": url,
            "latency_ms": 0,
        }
        try:
            with urllib.request.urlopen(
                url.rstrip("/") + "/health", timeout=5
            ) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            result.update(
                {
                    "ok": payload.get("status") == "ok",
                    "status": payload.get("status", ""),
                    "models": payload.get("models", []),
                    "active_model": payload.get("active_model"),
                    "vram_allocated_bytes": payload.get("vram_allocated_bytes", 0),
                }
            )
            if not result["ok"]:
                result["error"] = "worker returned a non-ok status"
        except Exception as exc:
            result["error"] = str(exc)[:300]
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        self._send_json(result)

    def _default_strata_metrics_url(self) -> str:
        if STRATA_METRICS_URL:
            return STRATA_METRICS_URL
        base = (get_current_upstream() or UPSTREAM or "http://127.0.0.1:8080").rstrip("/")
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        return f"http://{host}:8081/metrics"

    def _handle_strata_metrics(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip() or self._default_strata_metrics_url()
        requested_model = (qs.get("model") or [""])[0].strip()
        strata_backend = _is_strata_request(
            requested_model or _selected_model,
            get_current_upstream(),
            _provider_name,
        )
        if not url:
            self._send_json({"ok": False, "error": "no strata metrics URL configured", "strata": strata_backend}, 200)
            return
        if not is_local_lan_upstream(url):
            self._send_json({"ok": False, "error": "strata metrics URL must be local/LAN", "strata": strata_backend}, 400)
            return
        req = urllib.request.Request(url, method="GET")
        _metrics_key = STRATA_METRICS_API_KEY or (get_current_api_key() or "")
        if _metrics_key:
            req.add_header("Authorization", f"Bearer {_metrics_key}")
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:200], "url": url, "strata": strata_backend}, 200)
            return
        live = raw.get("live") if isinstance(raw.get("live"), dict) else {}
        if not strata_backend and live.get("state") in ("generating", "prefilling"):
            strata_backend = True
        totals = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
        requests = raw.get("requests") if isinstance(raw.get("requests"), list) else []
        last = requests[0] if requests and isinstance(requests[0], dict) else {}
        decode_ms = totals.get("decode_ms")
        out_tok = totals.get("output_tokens")
        avg_decode = None
        try:
            if decode_ms and float(decode_ms) > 0 and out_tok is not None:
                avg_decode = round(float(out_tok) / (float(decode_ms) / 1000.0), 1)
        except Exception:
            avg_decode = None
        self._send_json(
            {
                "ok": True,
                "url": url,
                "strata": strata_backend,
                "state": live.get("state"),
                "live_tok_s": live.get("tok_s"),
                "last_decode_tok_s": last.get("decode_tok_s"),
                "avg_decode_tok_s": avg_decode,
                "output_tokens": out_tok,
            }
        )

    def _handle_diffusion_status(self):
        if not DIFFUSION_ENABLED:
            self._send_json({"ok": False, "enabled": False,
                             "error": "local image diffusion is disabled"}, 200)
            return
        try:
            payload = diffusion_client._get_json(
                DIFFUSION_WORKER_URL + "/health", timeout=5
            )
        except Exception as exc:
            print(f"[diffusion] status error: {exc}", flush=True)
            self._send_json({"ok": False, "enabled": True,
                             "error": str(exc)[:300]}, 200)
            return
        result = {"ok": payload.get("status") == "ok", "enabled": True}
        result.update(payload)
        self._send_json(result)

    def _serve_output_audio(self):
        name = urllib.parse.unquote(self.path.split("?", 1)[0].rsplit("/", 1)[-1])
        target = (
            tts_client.OUTPUT_DIR / name if name else tts_client.OUTPUT_DIR
        ).resolve()
        if (
            not name
            or name != os.path.basename(name)
            or not target.is_relative_to(tts_client.OUTPUT_DIR)
            or target.suffix.lower() not in (
                ".wav",
                ".pcm",
                ".mp3",
                ".flac",
                ".opus",
                ".aac",
            )
            or not target.is_file()
        ):
            self._send_json({"error": "not found"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type", tts_client.content_type(target.suffix.lstrip("."))
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_tts_events(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            since = max(0, int((qs.get("since") or ["0"])[0]))
        except (TypeError, ValueError):
            since = 0
        if not TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "since": since,
                    "latest": latest_tts_event_seq(),
                    "events": [],
                    "error": "local text-to-speech is disabled",
                }
            )
            return
        self._send_json(
            {
                "ok": True,
                "since": since,
                "latest": latest_tts_event_seq(),
                "events": get_tts_events(since),
                "role_voices": tts_client.ROLE_VOICES,
            }
        )

    def _handle_tts_announce(self, raw_body):
        if not TTS_ENABLED:
            self._send_json(
                {"ok": False, "error": "local text-to-speech is disabled"}, 503
            )
            return
        try:
            body = json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        try:
            result = announce_tts_event(body)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        self._send_json(result)

    def _handle_context_mode_stats(self):
        try:
            import context_mode_store as _cms

            payload = _cms.get_session_savings()
            if isinstance(payload, dict):
                payload["fast_routed"] = _ROUTE_STATS.get("fast_routed", 0)
                payload["deep_routed"] = _ROUTE_STATS.get("deep_routed", 0)
                payload["last_route_reason"] = _ROUTE_STATS.get("last_route_reason", "")
            self._send_json(payload)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:200]}, 200)

    def _handle_jepa_stats(self):
        jp = _get_jepa()
        if jp is None:
            self._send_json({
                "ok": True,
                "enabled": False,
                "reason": "jepa module unavailable",
                "filtered_duplicates": 0,
                "indexed_latents": 0,
                "lazy_decodes_triggered": 0,
                "cache_hits": 0,
                "jepa_sidecar_healthy": False,
            })
            return
        try:
            self._send_json({"ok": True, **jp.get_stats()})
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:300]}, 500)

    def _handle_tts_status(self):
        if not TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "error": "local text-to-speech is disabled",
                }
            )
            return
        self._send_json(tts_client.health())

    def _handle_tts_voices(self):
        if not TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "error": "local text-to-speech is disabled",
                },
                503,
            )
            return
        self._send_json(
            {
                "ok": True,
                "voices": list(tts_client.voices()),
                "models": list(tts_client.models()),
                "default_voice": tts_client.normalize_voice(),
                "aliases": tts_client.VOICE_ALIASES,
                "role_voices": tts_client.ROLE_VOICES,
            }
        )

    def _handle_tts_test(self):
        started = time.monotonic()
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip().rstrip("/") or TTS_BASE_URL
        root = url[:-3].rstrip("/") if url.endswith("/v1") else url
        result = {
            "ok": False,
            "enabled": TTS_ENABLED,
            "url": url,
            "latency_ms": 0,
        }
        try:
            with urllib.request.urlopen(root + "/health", timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            status_code = int(resp.status)
            result.update(
                {
                    "ok": status_code == 200,
                    "status_code": status_code,
                    "status": payload.get("status", "")
                    if isinstance(payload, dict)
                    else "",
                }
            )
            if not result["ok"]:
                result["error"] = "service returned a non-200 status"
        except Exception as exc:
            result["error"] = str(exc)[:300]
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        self._send_json(result)

    def _handle_tts_speak(self, raw_body):
        if not TTS_ENABLED:
            self._send_json(
                {"ok": False, "error": "local text-to-speech is disabled"}, 503
            )
            return
        try:
            body = json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        voice = str(body.get("voice") or "").strip()
        role = str(body.get("role") or "").strip().lower()
        segments = body.get("segments")
        if segments:
            text = tts_client.compose_briefing(segments)
        else:
            text = tts_client.strip_markdown(body.get("text") or "")
            if text and not voice and role in tts_client.ROLE_VOICES:
                selected = tts_client.normalize_voice(tts_client.ROLE_VOICES[role])
                label = tts_client.ROLE_LABELS.get(role, "")
                marker = re.match(r"^(\[[a-z]+\]\s*)", text)
                if marker:
                    prefix = marker.group(1)
                    remainder = text[marker.end():]
                    if label and not remainder.startswith(label + ". "):
                        text = f"{prefix}{label}. {remainder}"
                else:
                    text = f"[{selected}] {label}. {text}" if label else f"[{selected}] {text}"
        if not text:
            self._send_json({"ok": False, "error": "no speakable text"}, 400)
            return
        try:
            result = tts_client.save_speech(
                text,
                voice=voice or None,
                response_format=str(body.get("response_format") or "") or None,
                speed=body.get("speed", 1.0),
            )
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:300]}, 502)
            return
        result["text"] = text[:500]
        self._send_json(result)

    def _experiment_supervisor(self):
        from supervisor import Supervisor

        return Supervisor()

    def _handle_experiment_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            supervisor = self._experiment_supervisor()
            if path == "/api/experiments":
                status = (qs.get("status") or [None])[0]
                limit = int((qs.get("limit") or ["50"])[0])
                self._send_json(
                    {
                        "ok": True,
                        "experiments": supervisor.store.list(
                            status=status, limit=limit
                        ),
                    }
                )
                return
            if path.startswith("/api/experiments/"):
                experiment_id = path.rsplit("/", 1)[-1]
                detail = supervisor.store.detail(experiment_id)
                if detail.get("approval_id"):
                    try:
                        detail["approval"] = supervisor.approvals.get(
                            detail["approval_id"]
                        )
                    except KeyError:
                        detail["approval"] = None
                self._send_json({"ok": True, "experiment": detail})
                return
            if path == "/api/approvals":
                status = (qs.get("status") or ["pending"])[0]
                if status == "all":
                    status = None
                limit = int((qs.get("limit") or ["50"])[0])
                approvals = supervisor.approvals.list(status=status, limit=limit)
                try:
                    tool_approvals = [
                        a
                        for a in list_hitl_approvals(limit=limit)
                        if status is None or a.get("status") == status
                    ]
                except Exception:
                    tool_approvals = []
                self._send_json(
                    {
                        "ok": True,
                        "approvals": approvals,
                        "tool_approvals": tool_approvals,
                    }
                )
                return
            self._send_json({"ok": False, "error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def _handle_experiment_post(self, raw_body):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        try:
            body = json.loads(raw_body or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except Exception as exc:
            self._send_json({"ok": False, "error": f"invalid JSON: {exc}"}, 400)
            return
        try:
            supervisor = self._experiment_supervisor()
            if path == "/api/experiments":
                queries = body.get("queries", [])
                if isinstance(queries, str):
                    queries = re.split(r"[,\n]", queries)
                if not isinstance(queries, list):
                    raise ValueError("queries must be a list or comma-separated string")
                content_root = str(body.get("content_root") or "").strip()
                if not content_root:
                    raise ValueError("content_root is required")
                agent_mode = str(body.get("agent_mode") or "rule").strip().lower()
                if agent_mode not in {"rule", "llm"}:
                    raise ValueError("agent_mode must be rule or llm")
                max_steps = max(1, int(body.get("max_steps", 12)))
                experiment = supervisor.create(
                    objective=str(body.get("objective") or "").strip(),
                    site=str(body.get("site") or "").strip(),
                    page=str(body.get("page") or "").strip(),
                    queries=queries,
                    target_metric=str(
                        body.get("target_metric") or "aeo_citation_rate"
                    ).strip(),
                    content_root=content_root,
                    publish_root=body.get("publish_root") or None,
                    variant_scenario=str(
                        body.get("scenario")
                        or body.get("variant_scenario")
                        or "improved"
                    ).strip(),
                    min_lift=float(body.get("min_lift", 0.05)),
                    agent_mode=agent_mode,
                    budget={"max_steps": max_steps},
                )
                self._send_json({"ok": True, "experiment": experiment}, 201)
                return
            if path.startswith("/api/experiments/") and path.endswith("/approve"):
                parts = path.split("/")
                experiment_id = parts[-2] if len(parts) >= 2 else ""
                if not experiment_id:
                    raise ValueError("experiment id is required")
                decision = str(body.get("decision") or "approve").strip().lower()
                message = str(body.get("message") or "")
                resolved_by = str(body.get("resolved_by") or "dashboard")
                if decision == "approve":
                    experiment = supervisor.approve(
                        experiment_id,
                        message=message,
                        resolved_by=resolved_by,
                    )
                elif decision == "reject":
                    experiment = supervisor.reject(
                        experiment_id,
                        message=message,
                        resolved_by=resolved_by,
                    )
                else:
                    raise ValueError("decision must be approve or reject")
                self._send_json({"ok": True, "experiment": experiment})
                return
            self._send_json({"ok": False, "error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/diffusion/test":
            self._handle_diffusion_test()
            return
        if path == "/api/diffusion/status":
            self._handle_diffusion_status()
            return
        if path == "/api/strata/metrics":
            self._handle_strata_metrics()
            return
        if path == "/api/context-mode/stats":
            self._handle_context_mode_stats()
            return
        if path == "/api/watches":
            try:
                from proactive_daemon import list_watches
                self._send_json({"ok": True, "watches": list_watches()})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/alerts":
            try:
                from proactive_daemon import list_alerts
                alerts = list_alerts(limit=100)
                unread = sum(1 for a in alerts if not a.get("read"))
                self._send_json({"ok": True, "alerts": alerts, "unread": unread})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/preferences":
            try:
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    prefs = _ps.list_preferences(limit=200)
                self._send_json({"ok": True, "preferences": prefs})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/router/stats":
            try:
                hitl_raw = os.environ.get("CONTEXTCUT_HITL_GATE_ENABLED", "").strip().lower()
                hitl_gate_enabled = hitl_raw in ("1","true","yes","on") if hitl_raw else False
                self._send_json({
                    "ok": True,
                    "enabled": bool(FAST_ROUTER_ENABLED),
                    "fast_model": FAST_MODEL,
                    "fast_max_tokens": int(FAST_MAX_TOKENS),
                    "fast_routed": int(_ROUTE_STATS.get("fast_routed", 0)),
                    "deep_routed": int(_ROUTE_STATS.get("deep_routed", 0)),
                    "last_route_reason": str(_ROUTE_STATS.get("last_route_reason", "")),
                    "hitl_gate_enabled": bool(hitl_gate_enabled),
                    "header": "X-ContextCut-Model-Lock: 1",
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/approvals":
            # Preserve existing experiment approvals API as-is.
            self._handle_experiment_get()
            return
        if path == "/api/jepa/stats":
            self._handle_jepa_stats()
            return
        if path == "/api/jepa/points":
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll",
                    data=json.dumps({"limit": limit, "with_payload": True, "with_vector": False}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=15) as resp:
                    raw_pts = json.loads(resp.read().decode()).get("result", {}).get("points", [])
                pts = []
                for pt in raw_pts:
                    pl = pt.get("payload") or {}
                    pts.append({
                        "id": str(pt.get("id")),
                        "artifact_path": pl.get("artifact_path"),
                        "decoded": bool(pl.get("decoded") and pl.get("decoded_text")),
                        "decoded_text": pl.get("decoded_text"),
                        "decoded_at": pl.get("decoded_at"),
                        "created_at": pl.get("created_at"),
                    })
                pts.sort(key=lambda x: x.get("decoded_at") or x.get("created_at") or 0.0, reverse=True)
                body = json.dumps({"ok": True, "points": pts}).encode()
                self.send_response(200)
            except Exception as _je:
                body = json.dumps({"ok": False, "error": str(_je), "points": []}).encode()
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/jepa/artifact/"):
            import mimetypes
            point_id = urllib.parse.unquote(path.split("/api/jepa/artifact/", 1)[1].strip("/"))
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                q_url = f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{urllib.parse.quote(point_id)}"
                with opener.open(q_url, timeout=10) as resp:
                    pl = (json.loads(resp.read().decode()).get("result") or {}).get("payload") or {}
                ap = (pl.get("artifact_path") or pl.get("image_path") or pl.get("path") or "").strip()
                roots = [
                    Path("~/contextcut/artifacts/mm").expanduser().resolve(),
                    Path("~/dev/ContextCut-PRO/artifacts/mm").expanduser().resolve(),
                ]
                target = None
                if ap:
                    cand = Path(ap).expanduser()
                    if not cand.is_absolute():
                        cand = Path("~/contextcut").expanduser() / cand
                    cand = cand.resolve()
                    for root in roots:
                        if cand.is_relative_to(root) and cand.is_file():
                            target = cand
                            break
                if target is None:
                    for root in roots:
                        for ext in (".png", ".jpg", ".jpeg", ".webp"):
                            alt = (root / f"{point_id.replace('-', '')}{ext}").resolve()
                            if alt.is_file():
                                target = alt
                                break
                        if target is not None:
                            break
                if target is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = target.read_bytes()
                mime = mimetypes.guess_type(str(target))[0] or "image/png"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.send_response(404)
                self.end_headers()
            return
        if path == "/api/tts/events":
            self._handle_tts_events()
            return
        if path == "/api/tts/status":
            self._handle_tts_status()
            return
        if path == "/api/tts/test":
            self._handle_tts_test()
            return
        if path == "/api/tts/voices":
            self._handle_tts_voices()
            return
        if path == "/api/schedules":
            self._handle_schedules_get()
            return
        if path == "/api/inbox":
            self._handle_inbox_get()
            return
        if path == "/api/inbox/artifacts":
            self._handle_inbox_artifacts_get()
            return
        if path.startswith("/outputs/audio/"):
            self._serve_output_audio()
            return
        if self.path.startswith("/api/experiments") or self.path.startswith(
            "/api/approvals"
        ):
            self._handle_experiment_get()
            return
        if self.path.startswith("/api/security/alerts"):
            try:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["50"])[0])
            except Exception:
                limit = 50
            body = json.dumps(
                {
                    "alerts": get_recent_alerts(limit),
                    "latest_seq": latest_seq(),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/log":
            with _lock:
                rows = list(_log)
            body = json.dumps(rows).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/session/recall/"):
            sid = self.path.split("/api/session/recall/")[-1]
            data = {"ok": False, "error": "Session not found"}
            with _lock:
                if sid in _sessions:
                    s = _sessions[sid]
                    total_tok = sum(count_tokens(m["content"]) for m in s["history"])
                    safe_history = []
                    for m in s["history"]:
                        entry = dict(m)
                        if entry.get("scan_html"):
                            entry["scan_html"] = sanitize_scan_html(entry["scan_html"])
                        safe_history.append(entry)
                    data = {
                        "ok": True,
                        "session": {
                            "id": sid,
                            "history": safe_history,
                            "msg_count": s["msg_count"],
                            "created": s["created"],
                            "total_tokens": total_tok,
                            "ctx_limit_reached": s.get("ctx_limit_reached", False),
                            "task_id": s.get("task_id", ""),
                        },
                    }
                else:
                    try:
                        db = _get_db()
                        cur = db.execute(
                            "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview, task_id FROM sessions WHERE id=?",
                            (sid,),
                        )
                        row = cur.fetchone()
                        if row:
                            mcur = db.execute(
                                "SELECT role, content, scan_html FROM messages WHERE session_id=? ORDER BY position",
                                (sid,),
                            )
                            history = []
                            for row in mcur.fetchall():
                                entry = {"role": row[0], "content": row[1]}
                                if row[2]:
                                    entry["scan_html"] = sanitize_scan_html(row[2])
                                history.append(entry)
                            global _current_sid
                            _current_sid = sid
                            _sessions[sid] = {
                                "history": list(history),
                                "msg_count": row[3] or len(history),
                                "created": row[2],
                                "ctx_limit_reached": bool(row[5]),
                                "task_id": row[7] or "",
                                "_db_inserted": True,
                            }
                            data = {
                                "ok": True,
                                "session": {
                                    "id": row[0],
                                    "title": row[1],
                                    "created": row[2],
                                    "msg_count": row[3] or len(history),
                                    "total_tokens": row[4],
                                    "ctx_limit_reached": bool(row[5]),
                                    "preview": row[6],
                                    "task_id": row[7] or "",
                                    "history": history,
                                },
                            }
                        db.close()
                    except Exception as e:
                        print(f"[contextcut] Recall DB error: {e}")
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/logs/export":
            with _lock:
                rows = list(_log)
            lines = ["ts,query,tokens_before,tokens_after,pct,hits"]
            for r in rows:
                if r.get("type") == "provider_switch":
                    continue
                hits = "; ".join(
                    f"{h['source'].replace('.md', '')} ({h['score']})"
                    for h in r.get("hits", [])
                )
                q = r["query"].replace('"', '""')
                lines.append(
                    f'{r["ts"]},"{q}",{r["tokens_before"]},{r["tokens_after"]},{r["pct"]},"{hits}"'
                )
            body = "\n".join(lines).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="contextcut-audit-{datetime.now().strftime("%Y%m%d")}.csv"',
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/tags":
            try:
                upstream = get_current_upstream()
                api_key = get_current_api_key()

                if _provider_name == "Ollama":
                    req = urllib.request.Request(f"{upstream}/api/tags", method="GET")
                    with urllib.request.urlopen(req, timeout=5) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        if _local_only:
                            models = [
                                {"name": m["name"]}
                                for m in data.get("models", [])
                                if "cloud" not in m["name"].lower()
                            ]
                        else:
                            models = [
                                {"name": m["name"]} for m in data.get("models", [])
                            ]
                        body = json.dumps({"models": models, "model": _selected_model}, ensure_ascii=True).encode(
                            "utf-8"
                        )
                else:
                    url = f"{upstream}/v1/models"
                    req = urllib.request.Request(url, method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with urllib.request.urlopen(req, timeout=10) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = json.loads(raw.decode("utf-8"))
                        raw_models = data.get("data", [])
                        if _free_only:

                            def _is_free(m):
                                p = m.get("pricing", {})
                                return (
                                    p.get("prompt", "0") == "0"
                                    and p.get("completion", "0") == "0"
                                )

                            models = [
                                {"name": m.get("id", str(m))}
                                for m in raw_models
                                if _is_free(m)
                            ]
                        else:
                            models = [{"name": m.get("id", str(m))} for m in raw_models]
                        models.sort(key=lambda x: x["name"])
                        body = json.dumps({"models": models, "model": _selected_model}, ensure_ascii=True).encode(
                            "utf-8"
                        )

                if DIFFUSION_ENABLED:
                    known = {m["name"] for m in models}
                    models.extend(
                        {"name": name}
                        for name in diffusion_model_names()
                        if name not in known
                    )
                    body = json.dumps({"models": models, "model": _selected_model}, ensure_ascii=True).encode(
                        "utf-8"
                    )

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                safe_msg = (
                    str(e)[:100].encode("ascii", errors="replace").decode("ascii")
                )
                err_body = json.dumps(
                    {"models": [], "error": safe_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            return

        if self.path == "/api/settings/models":
            # POST only — handled below in do_POST
            self.send_response(405)
            self.end_headers()
            self.wfile.write(b"Method Not Allowed")
            return
        if self.path == "/api/session/new":
            sid = new_session()
            body = json.dumps({"session_id": sid}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/session/history":
            with _lock:
                sessions = {
                    sid: {"msg_count": s["msg_count"], "created": s["created"]}
                    for sid, s in _sessions.items()
                }
            body = json.dumps({"sessions": sessions}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/sessions/archive" or self.path.startswith(
            "/api/sessions/archive?"
        ):
            from urllib.parse import urlparse, parse_qs

            q = (
                (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
                .strip()
                .lower()
            )
            archive = []
            try:
                db = _get_db()
                if q:
                    cur = db.execute(
                        "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview FROM sessions WHERE LOWER(title) LIKE ? OR LOWER(preview) LIKE ? OR id IN (SELECT DISTINCT session_id FROM messages WHERE LOWER(content) LIKE ?) ORDER BY created DESC LIMIT 50",
                        (f"%{q}%", f"%{q}%", f"%{q}%"),
                    )
                else:
                    cur = db.execute(
                        "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview FROM sessions ORDER BY created DESC LIMIT 50"
                    )
                for row in cur.fetchall():
                    archive.append(
                        {
                            "id": row[0],
                            "title": row[1] or "",
                            "created": row[2],
                            "msg_count": row[3],
                            "total_tokens": row[4],
                            "ctx_limit_reached": bool(row[5]),
                            "preview": row[6] or "",
                        }
                    )
                db.close()
            except Exception as e:
                print(f"[contextcut] Archive query error: {e}")
            body = json.dumps(archive).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/context/clear":
            global _response_cache, _stats
            with _lock:
                _response_cache.clear()
                _stats = {
                    "total_requests": 0,
                    "total_saved": 0,
                    "max_tokens_seen": 0,
                    "last_seen": None,
                    "start_time": datetime.now().isoformat(),
                    "cache_hits": 0,
                }
                _log.clear()
                _sessions.clear()
            print("[contextcut] Context cache, sessions, and monitor history cleared")
            resp = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        if self.path == "/api/embed/config":
            cfg = {
                "mode": _EMBED_MODE,
                "voyage_key": _VK[:8] + "..."
                if _VK and _EMBED_MODE == "voyage"
                else "",
                "ollama_model": _LOCAL_EMBED if _EMBED_MODE == "ollama" else "",
                "ollama_url": UPSTREAM,
                "kb_dir": str(KB_DIR),
            }
            body = json.dumps(cfg).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/glossary":
            body = json.dumps(load_glossary()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/curations":
            body = json.dumps(load_curations()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/files":
            import glob as _glob

            all_files = sorted(
                f
                for f in KB_DIR.iterdir()
                if f.is_file() and f.suffix.lower() in ALLOWED_EXT
            )
            files = []
            for f in all_files:
                files.append(
                    {
                        "name": f.name,
                        "path": str(f),
                        "size": f.stat().st_size,
                        "modified": datetime.fromtimestamp(
                            f.stat().st_mtime
                        ).isoformat(),
                    }
                )
            body = json.dumps({"files": files, "kb_dir": str(KB_DIR)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/knowledge/read"):
            from urllib.parse import urlparse, parse_qs

            qs = parse_qs(urlparse(self.path).query)
            fp = qs.get("path", [None])[0]
            if not fp:
                body = json.dumps({"error": "path required"}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            fpath = Path(fp)
            if (
                not fpath.suffix.lower() in ALLOWED_EXT
                or not fpath.resolve()
                .absolute()
                .as_posix()
                .startswith(KB_DIR.resolve().absolute().as_posix())
            ):
                body = json.dumps({"error": "Forbidden"}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not fpath.exists():
                body = json.dumps({"error": "Not found"}).encode()
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            BINARY_EXTS = {".pdf", ".docx", ".xlsx"}
            if fpath.suffix.lower() in BINARY_EXTS:
                body = json.dumps(
                    {"name": fpath.name, "content": None, "binary": True}
                ).encode()
            else:
                content = fpath.read_text(encoding="utf-8", errors="replace")
                body = json.dumps({"name": fpath.name, "content": content}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/license":
            body = json.dumps(check_license_status()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/stats":
            body = json.dumps(make_stats_json()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/demo/seed":
            demo_queries = [
                (
                    "What are the key terms in this non-compete clause?",
                    142,
                    2870,
                    [
                        {"source": "lawyer-smb-CONTRACT.md", "score": 0.81},
                        {"source": "lawyer-smb-EMPLOYMENT.md", "score": 0.67},
                    ],
                ),
                (
                    "Summarize the discovery deadline for the Johnson case",
                    98,
                    3240,
                    [
                        {"source": "lawyer-lit-DISCOVERY.md", "score": 0.88},
                        {"source": "lawyer-lit-MOTIONS.md", "score": 0.62},
                    ],
                ),
                (
                    "What is the QBI deduction limit for 2025?",
                    72,
                    1810,
                    [
                        {"source": "cpa-smb-QBI.md", "score": 0.91},
                        {"source": "cpa-smb-SELFEMPLOYED.md", "score": 0.73},
                    ],
                ),
                (
                    "Draft a motion to compel based on these facts",
                    185,
                    4620,
                    [
                        {"source": "lawyer-lit-MOTIONS.md", "score": 0.85},
                        {"source": "lawyer-lit-DISCOVERY.md", "score": 0.71},
                        {"source": "base-DRAFTING.md", "score": 0.59},
                    ],
                ),
                (
                    "Explain the HIPAA privacy rule for patient records",
                    108,
                    2980,
                    [
                        {"source": "doctor-PATIENT.md", "score": 0.87},
                        {"source": "doctor-PRACTICE.md", "score": 0.69},
                        {"source": "base-COMPLIANCE.md", "score": 0.55},
                    ],
                ),
                (
                    "What are the earnest money requirements in Texas?",
                    64,
                    1430,
                    [
                        {"source": "realtor-CONTRACT.md", "score": 0.83},
                        {"source": "realtor-DISCLOSURE.md", "score": 0.74},
                    ],
                ),
                (
                    "Calculate the capital gains on this property sale",
                    125,
                    3950,
                    [
                        {"source": "cpa-personal-INVESTMENT.md", "score": 0.78},
                        {"source": "cpa-personal-INCOME.md", "score": 0.65},
                    ],
                ),
                (
                    "What are the zoning restrictions for mixed-use development?",
                    88,
                    2110,
                    [
                        {"source": "architect-REGULATORY.md", "score": 0.86},
                        {"source": "lawyer-re-ZONING.md", "score": 0.72},
                    ],
                ),
                (
                    "Summarize the engagement letter for the Smith consulting project",
                    112,
                    2560,
                    [
                        {"source": "consultant-ENGAGEMENT.md", "score": 0.89},
                        {"source": "consultant-DELIVERABLE.md", "score": 0.61},
                    ],
                ),
                (
                    "Draft a closing statement for the Oakwood property transfer",
                    156,
                    4780,
                    [
                        {"source": "lawyer-re-CLOSING.md", "score": 0.82},
                        {"source": "lawyer-re-PURCHASE.md", "score": 0.68},
                        {"source": "realtor-CONTRACT.md", "score": 0.56},
                    ],
                ),
                (
                    "What are the encryption requirements for client data under GDPR?",
                    95,
                    1690,
                    [
                        {"source": "tech-PRIVACY.md", "score": 0.84},
                        {"source": "base-COMPLIANCE.md", "score": 0.70},
                        {"source": "base-ETHICS.md", "score": 0.52},
                    ],
                ),
                (
                    "Review this trust distribution schedule for compliance",
                    134,
                    3170,
                    [
                        {"source": "advisor-ESTATE.md", "score": 0.90},
                        {"source": "cpa-personal-ESTATE.md", "score": 0.77},
                    ],
                ),
            ]
            now = time.time()
            with _lock:
                _log.clear()
                total_before = total_after = 0
                for i, (q, b, a, hits) in enumerate(demo_queries):
                    ts = datetime.fromtimestamp(
                        now - (len(demo_queries) - i) * 120
                    ).strftime("%H:%M:%S")
                    pct = round(a / 32768 * 100, 1)
                    _log.appendleft(
                        {
                            "ts": ts,
                            "query": q,
                            "tokens_before": b,
                            "tokens_after": a,
                            "ctx_limit": 32768,
                            "pct": pct,
                            "hits": hits,
                        }
                    )
                    total_before += b
                    total_after += a
                _stats = {
                    "total_requests": len(demo_queries),
                    "total_saved": max(0, total_before - total_after),
                    "max_tokens_seen": max(e[2] for e in demo_queries),
                    "last_seen": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
                    "start_time": datetime.fromtimestamp(
                        now - len(demo_queries) * 120
                    ).isoformat(),
                    "cache_hits": 3,
                }
            body = json.dumps({"ok": True, "count": len(demo_queries)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/agent/tools":
            from agent_handler import TOOL_DESCRIPTIONS, ALL_TOOLS

            tools_list = []
            for t in ALL_TOOLS:
                tools_list.append(
                    {
                        "name": t.name,
                        "description": t.description,
                        "summary": TOOL_DESCRIPTIONS.get(t.name, ""),
                    }
                )
            body = json.dumps({"tools": tools_list}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/checkpoints/"):
            from agent_handler import CheckpointManager
            ckpt_mgr = CheckpointManager()
            tid = self.path.split("/api/checkpoints/")[-1]
            if not tid or not ckpt_mgr.exists(tid):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "task_id not found"}).encode())
                return
            checkpoints = ckpt_mgr.list_all(tid)
            last = checkpoints[-1] if checkpoints else {}
            estimated_tokens = sum(
                len(json.dumps(cp.get("tool_input", {})))
                + len(cp.get("tool_output", ""))
                for cp in checkpoints
            )
            body = json.dumps({
                "task_id": tid,
                "steps": checkpoints,
                "step_count": len(checkpoints),
                "latest_step": last.get("step_number", 0),
                "goal": last.get("goal", ""),
                "model_used": last.get("model_used", ""),
                "estimated_resume_tokens": estimated_tokens,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/checkpoints":
            from agent_handler import CheckpointManager
            ckpt_mgr = CheckpointManager()
            ckpt_dir = Path(ckpt_mgr.base_dir)
            task_ids = []
            if ckpt_dir.exists():
                for d in sorted(ckpt_dir.iterdir()):
                    if d.is_dir() and ckpt_mgr.exists(d.name):
                        cp = ckpt_mgr.load(d.name)
                        task_ids.append({
                            "task_id": d.name,
                            "steps": ckpt_mgr.latest_step_number(d.name),
                            "goal": cp.get("goal", "") if cp else "",
                            "model_used": cp.get("model_used", "") if cp else "",
                        })
            body = json.dumps({"tasks": task_ids}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/ollama-ps":
            upstream = get_current_upstream()
            req = urllib.request.Request(f"{upstream}/api/ps", method="GET")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    raw = json.loads(r.read().decode("utf-8"))
                body = json.dumps(raw, indent=2).encode("utf-8")
            except Exception as e:
                body = json.dumps({"error": str(e)[:200]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/knowledge/"):
            filename = self.path.split("/knowledge/")[-1]
            fpath = (KB_DIR / filename).resolve()
            kb_resolved = KB_DIR.resolve()
            ext = fpath.suffix.lower()
            if not str(fpath).startswith(str(kb_resolved)) or ext not in ALLOWED_EXT:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            if not fpath.exists():
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found")
                return
            TEXT_EXTS = {".md",".txt",".py",".js",".ts",".html",".css",".csv",".json",".xml",".yaml",".yml",
                         ".go",".rs",".rb",".java",".c",".cpp",".h",".sh",".sql",".log"}
            if ext in TEXT_EXTS:
                raw = fpath.read_text(encoding="utf-8", errors="replace")
                escaped = raw.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
                body = self._md_to_html(escaped, filename)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                data = fpath.read_bytes()
                ct = {"pdf":"application/pdf","docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document","xlsx":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}.get(ext.lstrip("."), "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Disposition", f'inline; filename="{filename}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            return
        if self.path == "/experiments":
            page = make_experiments_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        if self.path == "/settings":
            page = make_settings_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        if self.path == "/swarm":
            page = make_swarm_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        else:
            page = make_dashboard().encode('utf-8', errors='replace')
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(page)

    def _md_to_html(self, text, filename):
        lines = text.split("\n")
        out = []
        in_code_block = False
        in_list = False

        def _inline(s):
            s = s.replace("&amp;", "\x00a").replace("&lt;", "\x00l").replace("&gt;", "\x00g")
            s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
            s = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', s)
            s = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', s)
            s = s.replace("\x00a", "&amp;").replace("\x00l", "&lt;").replace("\x00g", "&gt;")
            return s

        for line in lines:
            if line.startswith("```"):
                if in_code_block:
                    out.append("</pre>")
                    in_code_block = False
                else:
                    out.append("<pre>")
                    in_code_block = True
                continue
            if in_code_block:
                out.append(line)
                continue
            if line.startswith("### "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h3>{line[4:]}</h3>")
            elif line.startswith("## "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h2>{line[3:]}</h2>")
            elif line.startswith("# "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h2>{line[2:]}</h2>")
            elif line.strip() == "---":
                if in_list: out.append("</ul>"); in_list = False
                out.append("<hr>")
            elif line.strip().startswith("- "):
                if not in_list: out.append("<ul>"); in_list = True
                out.append(f"<li>{_inline(line.strip()[2:])}</li>")
            elif line.strip() == "":
                if in_list: out.append("</ul>"); in_list = False
                out.append("")
            else:
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<p>{_inline(line)}</p>")
        if in_list: out.append("</ul>")
        html_body = "\n".join(out)
        return ("<html><head><meta charset='utf-8'>"
                "<style>body{background:#0f172a;color:#e2e8f0;font-family:system-ui;padding:24px;max-width:720px;margin:0 auto;line-height:1.7}"
                "pre{background:#1e293b;padding:12px;border-radius:6px;overflow-x:auto;white-space:pre-wrap;word-wrap:break-word}"
                "code{font-size:13px;background:#1e293b;padding:2px 6px;border-radius:3px}"
                "h1{color:#0ea5e9}h2{color:#38bdf8;border-bottom:1px solid #334155;padding-bottom:4px}h3{color:#7dd3fc}"
                "a{color:#0ea5e9}ul{padding-left:20px}li{margin:4px 0}p{margin:8px 0}"
                "</style>"
                f"<title>{filename}</title></head>"
                f"<body><h1>{filename}</h1><hr>"
                f"{html_body}"
                "<hr><p style='color:#64748b;font-size:12px'><a href='/'>Back to dashboard</a></p></body></html>").encode("utf-8")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/api/jepa/points/delete":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                ids = [str(x).strip() for x in (payload.get("ids") or []) if str(x).strip()]
                if not ids:
                    self._send_json({"ok": True, "deleted": [], "count": 0}, 200)
                    return
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                allowed = Path("~/contextcut/artifacts/mm").expanduser().resolve()
                deleted = []
                for pid in ids:
                    try:
                        q_url = f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{urllib.parse.quote(pid)}"
                        with opener.open(q_url, timeout=10) as resp:
                            pl = (json.loads(resp.read().decode()).get("result") or {}).get("payload") or {}
                        ap = (pl.get("artifact_path") or "").strip()
                        if ap:
                            cand = Path(ap).expanduser().resolve()
                            if cand.is_relative_to(allowed) and cand.is_file():
                                cand.unlink(missing_ok=True)
                    except Exception:
                        pass
                    del_req = urllib.request.Request(
                        "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/delete",
                        data=json.dumps({"points": [pid]}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(del_req, timeout=10) as dresp:
                        dresp.read()
                    deleted.append(pid)
                self._send_json({"ok": True, "deleted": deleted, "count": len(deleted)}, 200)
            except Exception as _del_e:
                self._send_json({"ok": False, "error": str(_del_e)}, 500)
            return
        if urllib.parse.urlparse(self.path).path == "/api/jepa/decode-pending":
            try:
                _jepa = globals().get("_get_jepa")() if callable(globals().get("_get_jepa")) else globals().get("jp")
                if _jepa is None or not hasattr(_jepa, "_decode_with_ollama"):
                    self._send_json({"ok": False, "error": "jepa_decoder_unavailable"}, 503)
                    return
                upstream = (
                    globals().get("UPSTREAM_URL")
                    or globals().get("OLLAMA_URL")
                    or os.environ.get("CONTEXTCUT_UPSTREAM")
                    or os.environ.get("OLLAMA_HOST")
                    or None
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll",
                    data=json.dumps({"limit": 100, "with_payload": True, "with_vector": False}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=15) as resp:
                    raw_pts = json.loads(resp.read().decode()).get("result", {}).get("points", [])
                decoded_ids = []
                skipped_no_path = []
                empty_decodes = []
                for pt in raw_pts:
                    pl = pt.get("payload") or {}
                    if pl.get("decoded") and pl.get("decoded_text"):
                        continue
                    pid = str(pt.get("id"))
                    ap = (pl.get("artifact_path") or pl.get("image_path") or "").strip()
                    if not ap or not os.path.isfile(ap):
                        skipped_no_path.append({"id": pid, "artifact_path": ap})
                        continue
                    txt = _jepa._decode_with_ollama(ap, upstream=upstream)
                    if isinstance(txt, str) and txt.strip():
                        txt = txt.strip()
                        if hasattr(_jepa, "_qdrant_payload_update"):
                            _jepa._qdrant_payload_update(
                                pid,
                                {"decoded": True, "decoded_text": txt, "decoded_at": time.time()},
                            )
                        decoded_ids.append(pid)
                    else:
                        empty_decodes.append(pid)
                self._send_json(
                    {
                        "ok": True,
                        "decoded": decoded_ids,
                        "count": len(decoded_ids),
                        "skipped_no_path": skipped_no_path,
                        "empty_decodes": empty_decodes,
                    },
                    200,
                )
            except Exception as _de:
                self._send_json({"ok": False, "error": str(_de)}, 500)
            return
        if urllib.parse.urlparse(self.path).path == "/api/jepa/ingest":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                data_url = payload.get("data_url") or ""
                fname = payload.get("filename") or "upload.png"
                sid = payload.get("session_id") or ""
                if not data_url:
                    self._send_json({"ok": False, "error": "Missing data_url"}, 400)
                    return
                msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_url}}]}]
                _jepa = globals().get("_get_jepa")() if callable(globals().get("_get_jepa")) else globals().get("jp")
                report = _jepa.process_messages_for_jepa(msgs, session_id=sid) if _jepa is not None else {"error": "jepa_unavailable"}
                self._send_json({"ok": True, "filename": fname, "report": report}, 200)
            except Exception as _ie:
                self._send_json({"ok": False, "error": str(_ie)}, 500)
            return
        global _selected_model
        try:
            length = int(self.headers.get("Content-Length", 0))
        except Exception:
            length = 0
        if length < 0 or length > MAX_BODY_BYTES:
            resp = json.dumps(
                {"error": f"request body too large (max {MAX_BODY_BYTES} bytes)"}
            ).encode()
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            self.close_connection = True
            return
        raw_body = self.rfile.read(length)

        if self.path == "/api/tts/announce":
            self._handle_tts_announce(raw_body)
            return
        if self.path == "/api/tts/speak":
            self._handle_tts_speak(raw_body)
            return

        if self.path.startswith("/api/experiments"):
            self._handle_experiment_post(raw_body)
            return

        if self.path == "/api/schedules":
            self._handle_schedules_post(raw_body)
            return
        if self.path == "/api/webhooks/trigger":
            self._handle_webhook_trigger(raw_body)
            return

        # ── Settings endpoints ──
        if self.path == "/api/settings/provider":
            try:
                body = json.loads(raw_body)
                global \
                    _provider_name, \
                    _custom_base_url, \
                    _ollama_url, \
                    _api_key, \
                    _free_only, \
                    _local_only, \
                    _selected_model, \
                    UPSTREAM, \
                    DIFFUSION_WORKER_URL, \
                    DIFFUSION_ENABLED, \
                    TTS_BASE_URL, \
                    TTS_API_KEY, \
                    TTS_DEFAULT_VOICE, \
                    TTS_FORMAT, \
                    TTS_ENABLED
                _provider_name = body.get("provider", "Ollama")
                _custom_base_url = normalize_custom_base(body.get("custom_url", ""))
                incoming_key = body.get("api_key", "").strip()
                ollama_url = body.get("ollama_url", "").strip()
                diffusion_worker_url = body.get("diffusion_worker_url", "").strip()
                tts_base_url = body.get("tts_base_url", "").strip()
                tts_api_key = body.get("tts_api_key", "").strip()
                tts_voice = body.get("tts_default_voice", "").strip()
                tts_format = body.get("tts_format", "").strip()
                _free_only = body.get("free_only", False)
                _local_only = body.get("local_only", False)
                incoming_model = str(body.get("model") or "").strip()
                if incoming_model:
                    _selected_model = incoming_model
                if diffusion_worker_url:
                    DIFFUSION_WORKER_URL = diffusion_worker_url
                if "diffusion_enabled" in body:
                    DIFFUSION_ENABLED = bool(body["diffusion_enabled"])
                diffusion_client.configure(DIFFUSION_WORKER_URL, DIFFUSION_ENABLED)
                if tts_base_url:
                    TTS_BASE_URL = tts_base_url
                if tts_api_key:
                    TTS_API_KEY = tts_api_key
                if tts_voice:
                    TTS_DEFAULT_VOICE = tts_voice
                if tts_format:
                    TTS_FORMAT = tts_format
                if "tts_enabled" in body:
                    TTS_ENABLED = bool(body["tts_enabled"])
                tts_client.configure(
                    base_url=TTS_BASE_URL,
                    api_key=TTS_API_KEY,
                    voice=TTS_DEFAULT_VOICE,
                    response_format=TTS_FORMAT,
                    enabled=TTS_ENABLED,
                )

                # If frontend sent masked value, keep server-side key
                if incoming_key and incoming_key != "••••••••••••••••":
                    _api_key = incoming_key

                if _provider_name == "Ollama" and ollama_url:
                    _ollama_url = ollama_url

                # Save securely to disk
                CredentialManager.save("provider", _provider_name)
                CredentialManager.save("custom_url", _custom_base_url)
                CredentialManager.save("ollama_url", ollama_url)
                CredentialManager.save("diffusion_worker_url", DIFFUSION_WORKER_URL)
                CredentialManager.save("diffusion_enabled", DIFFUSION_ENABLED)
                CredentialManager.save("tts_base_url", TTS_BASE_URL)
                CredentialManager.save("tts_api_key", TTS_API_KEY)
                CredentialManager.save("tts_default_voice", TTS_DEFAULT_VOICE)
                CredentialManager.save("tts_format", TTS_FORMAT)
                CredentialManager.save("tts_enabled", TTS_ENABLED)
                CredentialManager.save("free_only", _free_only)
                CredentialManager.save("local_only", _local_only)
                CredentialManager.save("model", _selected_model)
                if _api_key:
                    CredentialManager.save("api_key", _api_key)

                upstream_now = get_current_upstream()
                local_lan_now = is_local_lan_upstream(upstream_now)
                is_cloud = is_cloud_provider(_provider_name, upstream_now)
                print(
                    f"[contextcut] Provider switched to {_provider_name} | upstream: {upstream_now}"
                )
                switch_label = (
                    f"⚠ Provider switched to ☁ {_provider_name}"
                    if is_cloud
                    else f"✓ Provider switched to {_provider_name} ({'local/LAN' if local_lan_now else 'local'})"
                )
                _log.appendleft(
                    {
                        "ts": datetime.now().strftime("%H:%M:%S"),
                        "query": switch_label,
                        "tokens_before": "—",
                        "tokens_after": "—",
                        "pct": 0,
                        "hits": [],
                        "type": "provider_switch",
                        "is_cloud": is_cloud,
                    }
                )
                resp = json.dumps(
                    {"ok": True, "upstream": get_current_upstream(), "has_key": bool(_api_key)}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/settings/models":
            try:
                body = json.loads(raw_body)
                provider = body.get("provider", "Ollama")
                api_key = body.get("api_key", "").strip()
                custom_url = body.get("custom_url", "").strip()
                ollama_url = body.get("ollama_url", "").strip()
                free_only = body.get("free_only", False)
                local_only = body.get("local_only", False)

                # If frontend sent masked value, use server-side stored key
                if not api_key or api_key == "••••••••••••••••":
                    api_key = _api_key

                if provider == "Ollama":
                    # Ollama uses /api/tags, NOT /v1/models
                    base = (
                        ollama_url
                        if ollama_url
                        else (_ollama_url or UPSTREAM or "http://localhost:11434")
                    )
                    req = urllib.request.Request(f"{base}/api/tags", method="GET")
                    with urllib.request.urlopen(req, timeout=5) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        models = sorted(
                            [
                                m["name"]
                                for m in data.get("models", [])
                                if not (local_only and "cloud" in m["name"].lower())
                            ]
                        )
                elif provider == "Custom" and custom_url:
                    base = normalize_custom_base(custom_url)
                    req = urllib.request.Request(f"{base}/v1/models", method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with urllib.request.urlopen(req, timeout=15) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = json.loads(raw.decode("utf-8"))
                        models = sorted(
                            [m.get("id", str(m)) for m in data.get("data", [])]
                        )
                else:
                    base = PROVIDERS.get(provider, {}).get("url", "")
                    url = f"{base}/v1/models"
                    req = urllib.request.Request(url, method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with urllib.request.urlopen(req, timeout=15) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = json.loads(raw.decode("utf-8"))
                        if free_only:

                            def is_free(m):
                                p = m.get("pricing", {})
                                return (
                                    p.get("prompt", "0") == "0"
                                    and p.get("completion", "0") == "0"
                                )

                            models = sorted(
                                [
                                    m.get("id", str(m))
                                    for m in data.get("data", [])
                                    if is_free(m)
                                ]
                            )
                        else:
                            models = sorted(
                                [m.get("id", str(m)) for m in data.get("data", [])]
                            )

                if DIFFUSION_ENABLED:
                    known = set(models)
                    models.extend(
                        name for name in diffusion_model_names() if name not in known
                    )

                # Ensure ASCII-safe response
                resp = json.dumps({"models": models, "model": _selected_model}, ensure_ascii=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except (ConnectionRefusedError, OSError) as e:
                err_msg = "Connection refused - is the service running?"
                resp = json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except urllib.error.HTTPError as e:
                raw_err = e.read()
                err_text = raw_err.decode("utf-8", errors="replace")[:200]
                err_text = err_text.encode("ascii", errors="replace").decode("ascii")
                err_msg = "HTTP %d: %s" % (e.code, err_text)
                resp = json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err_msg = str(e)[:200].encode("ascii", errors="replace").decode("ascii")
                resp = json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

        # ── Settings endpoint: update global MIN_SCORE / TOP_K live ──
        if self.path == "/api/settings":
            try:
                body = json.loads(raw_body)
                if "model" in body:
                    incoming_model = str(body.get("model") or "").strip()
                    if incoming_model and incoming_model != _selected_model:
                        _selected_model = incoming_model
                        CredentialManager.save("model", _selected_model)
                        print(f"[contextcut] Model updated live: {_selected_model}")
                    resp = json.dumps({"ok": True, "model": _selected_model}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "min_score" in body:
                    global MIN_SCORE
                    with _lock:
                        MIN_SCORE = float(body["min_score"])
                    print(f"[contextcut] Min score updated live: {MIN_SCORE}")
                    resp = json.dumps({"ok": True, "min_score": MIN_SCORE}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "top_k" in body:
                    global TOP_K
                    with _lock:
                        TOP_K = int(body["top_k"])
                    print(f"[contextcut] Top-K updated live: {TOP_K}")
                    resp = json.dumps({"ok": True, "top_k": TOP_K}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "agent_timeout" in body:
                    global AGENT_TIMEOUT, CLIENT_TIMEOUT_MS
                    try:
                        secs = int(float(body["agent_timeout"]))
                    except (TypeError, ValueError):
                        raise ValueError("agent_timeout must be a number")
                    secs = max(30, min(7200, secs))
                    with _lock:
                        AGENT_TIMEOUT = secs
                        CLIENT_TIMEOUT_MS = secs * 1000
                    os.environ["CONTEXTCUT_AGENT_TIMEOUT"] = str(secs)
                    os.environ["CONTEXTCUT_CLIENT_TIMEOUT"] = str(secs)
                    _persist_env_key("CONTEXTCUT_AGENT_TIMEOUT", str(secs))
                    _persist_env_key("CONTEXTCUT_CLIENT_TIMEOUT", str(secs))
                    print(f"[contextcut] Agent timeout updated live: {AGENT_TIMEOUT}s")
                    resp = json.dumps({
                        "ok": True,
                        "agent_timeout": AGENT_TIMEOUT,
                        "client_timeout_ms": CLIENT_TIMEOUT_MS,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "workspace" in body:
                    global AGENT_WORKSPACE, OPENCODE_WORKSPACE
                    raw_workspace = str(body.get("workspace") or "").strip()
                    if not raw_workspace:
                        raise ValueError("workspace is required")
                    try:
                        workspace_path = Path(raw_workspace).expanduser().resolve()
                    except OSError as exc:
                        raise ValueError(f"invalid workspace: {exc}")
                    if not workspace_path.is_dir():
                        raise ValueError(
                            f"workspace is not a directory: {workspace_path}"
                        )
                    with _lock:
                        AGENT_WORKSPACE = str(workspace_path)
                        OPENCODE_WORKSPACE = str(workspace_path)
                    os.environ["CONTEXTCUT_AGENT_WORKSPACE"] = str(workspace_path)
                    os.environ["CONTEXTCUT_OPENCODE_WORKSPACE"] = str(workspace_path)
                    _persist_env_key(
                        "CONTEXTCUT_AGENT_WORKSPACE", str(workspace_path)
                    )
                    _persist_env_key(
                        "CONTEXTCUT_OPENCODE_WORKSPACE", str(workspace_path)
                    )
                    try:
                        import agent_handler as _agent_handler

                        _agent_handler.set_agent_workspace(str(workspace_path))
                    except Exception as exc:
                        print(
                            f"[contextcut] Agent workspace update warning: {exc}",
                            flush=True,
                        )
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Settings] "
                        f"Workspace = {workspace_path}",
                        flush=True,
                    )
                    resp = json.dumps({
                        "ok": True,
                        "workspace": str(workspace_path),
                        "agent_workspace": str(workspace_path),
                        "opencode_workspace": str(workspace_path),
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if (
                    "use_opencode" in body
                    or "opencode_cache" in body
                    or "opencode_auto" in body
                ):
                    global USE_OPENCODE, OPENCODE_CACHE, OPENCODE_AUTO
                    if "use_opencode" in body:
                        val = body.get("use_opencode")
                        USE_OPENCODE = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        os.environ["CONTEXTCUT_USE_OPENCODE"] = (
                            "1" if USE_OPENCODE else "0"
                        )
                        _persist_env_key(
                            "CONTEXTCUT_USE_OPENCODE",
                            "1" if USE_OPENCODE else "0",
                        )
                    if "opencode_cache" in body:
                        val = body.get("opencode_cache")
                        OPENCODE_CACHE = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        os.environ["CONTEXTCUT_OPENCODE_CACHE"] = (
                            "1" if OPENCODE_CACHE else "0"
                        )
                        _persist_env_key(
                            "CONTEXTCUT_OPENCODE_CACHE",
                            "1" if OPENCODE_CACHE else "0",
                        )
                    if "opencode_auto" in body:
                        val = body.get("opencode_auto")
                        OPENCODE_AUTO = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        os.environ["CONTEXTCUT_OPENCODE_AUTO"] = (
                            "1" if OPENCODE_AUTO else "0"
                        )
                        _persist_env_key(
                            "CONTEXTCUT_OPENCODE_AUTO",
                            "1" if OPENCODE_AUTO else "0",
                        )
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Settings] "
                        f"OpenCode use={USE_OPENCODE} cache={OPENCODE_CACHE} "
                        f"auto={OPENCODE_AUTO} workspace={OPENCODE_WORKSPACE}",
                        flush=True,
                    )
                    resp = json.dumps({
                        "ok": True,
                        "use_opencode": USE_OPENCODE,
                        "opencode_cache": OPENCODE_CACHE,
                        "opencode_auto": OPENCODE_AUTO,
                        "workspace": OPENCODE_WORKSPACE,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "hybrid" in body:
                    val = body.get("hybrid")
                    if isinstance(val, bool):
                        os.environ["CONTEXTCUT_HYBRID"] = "1" if val else "0"
                    else:
                        os.environ["CONTEXTCUT_HYBRID"] = "1" if str(val).strip().lower() in ("1","true","yes","on") else "0"
                    print(f"[contextcut] Hybrid search set to {os.environ.get('CONTEXTCUT_HYBRID')}")
                    resp = json.dumps({"ok": True, "hybrid": os.environ.get("CONTEXTCUT_HYBRID") == "1"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "typesafe" in body:
                    val = body.get("typesafe")
                    enable = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
                    key_present = bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
                    if enable and not key_present:
                        resp = json.dumps({
                            "ok": False,
                            "error": "TYPESAFE_API_KEY not set in .env",
                            "typesafe": False,
                            "key_present": False,
                        }).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                        return
                    backend = "typesafe" if enable else "llm"
                    os.environ["CONTEXTCUT_SCAN_BACKEND"] = backend
                    _persist_env_key("CONTEXTCUT_SCAN_BACKEND", backend)
                    print(f"[contextcut] Scan backend set to {backend} (typesafe requested={enable})")
                    resp = json.dumps({
                        "ok": True,
                        "typesafe": enable,
                        "backend": backend,
                        "key_present": key_present,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Embed model config ──
        if self.path == "/api/embed/config":
            try:
                body = json.loads(raw_body)
                global _EMBED_MODE, _VK, _LOCAL_EMBED, _VOYAGE_AVAILABLE, _voyage_mod
                proposed_mode = body.get("mode", "voyage")

                if proposed_mode == "voyage" and not _VOYAGE_AVAILABLE:
                    print(
                        "[contextcut] voyageai not installed — attempting auto-install..."
                    )
                    import subprocess

                    pip_path = str(Path(sys.executable).parent / "pip")
                    result = subprocess.run(
                        [pip_path, "install", "voyageai", "-q"],
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if result.returncode == 0:
                        import importlib

                        _voyage_mod = importlib.import_module("voyageai")
                        globals()["_voyage_mod"] = _voyage_mod
                        _VOYAGE_AVAILABLE = True
                        print("[contextcut] voyageai installed successfully")
                    else:
                        raise RuntimeError(f"pip install failed: {result.stderr[:200]}")

                old_mode = _EMBED_MODE
                old_model = _LOCAL_EMBED
                _EMBED_MODE = proposed_mode
                incoming_key = body.get("voyage_key", "").strip()
                if incoming_key and incoming_key != "••••••••••••••••":
                    _VK = incoming_key
                _LOCAL_EMBED = body.get("ollama_model", "").strip()

                CredentialManager.save("embed_mode", _EMBED_MODE)
                if _VK:
                    CredentialManager.save("voyage_key", _VK)
                if _LOCAL_EMBED:
                    CredentialManager.save("embed_model", _LOCAL_EMBED)

                # Also update .env so ingest.py picks up the change on restart
                try:
                    env_path = Path(__file__).parent / ".env"
                    env_lines = {}
                    if env_path.exists():
                        for line in env_path.read_text().splitlines():
                            if "=" in line and not line.startswith("#"):
                                k, v = line.split("=", 1)
                                env_lines[k.strip()] = v.strip()
                    env_lines["CONTEXTCUT_EMBED_MODE"] = _EMBED_MODE
                    if _EMBED_MODE == "ollama":
                        env_lines["CONTEXTCUT_EMBED_MODEL"] = _LOCAL_EMBED
                    elif "CONTEXTCUT_EMBED_MODEL" in env_lines:
                        del env_lines["CONTEXTCUT_EMBED_MODEL"]
                    if _VK:
                        env_lines["VOYAGE_API_KEY"] = _VK
                    with open(env_path, "w") as f:
                        for k, v in env_lines.items():
                            f.write(f"{k}={v}\n")
                except Exception as e:
                    print(f"[contextcut] .env update warning: {e}")

                # Recreate collection whenever embed mode/model changes (different dimensions = mixed embedding spaces = broken retrieval)
                if old_mode != _EMBED_MODE or old_model != _LOCAL_EMBED:
                    try:
                        expected_dim = _get_embed_dim(_LOCAL_EMBED)
                        qclient = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
                        qclient.delete_collection(COLLECTION)
                        time.sleep(2)
                        qclient.create_collection(
                            collection_name=COLLECTION,
                            vectors_config=VectorParams(
                                size=expected_dim, distance=Distance.COSINE
                            ),
                        )
                        print(
                            f"[contextcut] Collection recreated with dim={expected_dim}"
                        )
                        # Auto trigger re-ingest
                        print(
                            f"[contextcut] Triggering re-ingest with new embedding config..."
                        )
                        try:
                            import subprocess

                            ingest_path = Path(__file__).parent / "ingest.py"
                            if ingest_path.exists():
                                env = os.environ.copy()
                                env["CONTEXTCUT_EMBED_MODE"] = _EMBED_MODE
                                if _EMBED_MODE == "voyage" and _VK:
                                    env["VOYAGE_API_KEY"] = _VK
                                if _EMBED_MODE == "ollama" and _LOCAL_EMBED:
                                    env["CONTEXTCUT_EMBED_MODEL"] = _LOCAL_EMBED
                                env["CONTEXTCUT_QDRANT_HOST"] = QDRANT_HOST
                                env["CONTEXTCUT_QDRANT_PORT"] = str(QDRANT_PORT)
                                env["CONTEXTCUT_KB_DIR"] = str(KB_DIR)
                                env["CONTEXTCUT_COLLECTION"] = COLLECTION
                                result = subprocess.run(
                                    [sys.executable, str(ingest_path)],
                                    env=env,
                                    capture_output=True,
                                    text=True,
                                    timeout=300,
                                )
                                for line in result.stdout.strip().split("\n"):
                                    print(f"  [re-ingest] {line}")
                                if result.stderr.strip():
                                    for line in result.stderr.strip().split("\n"):
                                        print(f"  [re-ingest:err] {line}")
                            else:
                                print(
                                    f"[contextcut] ingest.py not found at {ingest_path}"
                                )
                        except subprocess.TimeoutExpired:
                            print(f"[contextcut] Re-ingest timed out after 5 minutes")
                        except Exception as e:
                            print(f"[contextcut] Re-ingest error: {e}")
                    except Exception as e:
                        print(f"[contextcut] Dimension check warning: {e}")

                print(
                    f"[contextcut] Embed mode: {_EMBED_MODE} | model: {_LOCAL_EMBED or 'voyage-3'}"
                )
                resp = json.dumps({"ok": True, "mode": _EMBED_MODE}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Re-ingest endpoint ──
        if self.path == "/api/embed/reingest":
            try:
                import subprocess

                ingest_path = Path(__file__).parent / "ingest.py"
                if not ingest_path.exists():
                    raise FileNotFoundError(f"ingest.py not found at {ingest_path}")

                env = os.environ.copy()
                env["CONTEXTCUT_EMBED_MODE"] = _EMBED_MODE
                if _EMBED_MODE == "voyage" and _VK:
                    env["VOYAGE_API_KEY"] = _VK
                if _EMBED_MODE == "ollama" and _LOCAL_EMBED:
                    env["CONTEXTCUT_EMBED_MODEL"] = _LOCAL_EMBED
                env["CONTEXTCUT_QDRANT_HOST"] = QDRANT_HOST
                env["CONTEXTCUT_QDRANT_PORT"] = str(QDRANT_PORT)
                env["CONTEXTCUT_KB_DIR"] = str(KB_DIR)
                env["CONTEXTCUT_COLLECTION"] = COLLECTION
                env["CONTEXTCUT_UPSTREAM"] = UPSTREAM

                result = subprocess.run(
                    [sys.executable, str(ingest_path)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                lines = (
                    result.stdout.strip().split("\n") if result.stdout.strip() else []
                )
                tts_audio_url = None
                if TTS_ENABLED:
                    try:
                        tts_audio_url = tts_client.save_speech(
                            "[david] Knowledge ingestion complete. "
                            f"[noa] {len(lines)} status lines reported.",
                            filename="ingest-complete.wav",
                        )["url"]
                    except Exception as tts_exc:
                        print(f"[tts] ingestion alert skipped: {tts_exc}", flush=True)
                resp = json.dumps(
                    {
                        "ok": True,
                        "output": lines[-10:] if lines else ["No output"],
                        "tts_audio_url": tts_audio_url,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except subprocess.TimeoutExpired:
                err = json.dumps({"error": "Ingest timed out after 5 minutes"}).encode()
                self.send_response(504)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            except Exception as e:
                err = json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: save file ──
        if self.path == "/api/knowledge/save":
            try:
                body = json.loads(raw_body)
                fp = body.get("path", "")
                content = body.get("content", "")
                fpath = Path(fp)
                if (
                    not fpath.suffix.lower() in ALLOWED_EXT
                    or not fpath.resolve()
                    .absolute()
                    .as_posix()
                    .startswith(KB_DIR.resolve().absolute().as_posix())
                ):
                    resp = json.dumps({"error": "Forbidden"}).encode()
                    self.send_response(403)
                elif fpath.suffix.lower() in (".pdf", ".docx", ".xlsx"):
                    resp = json.dumps({"error": "Cannot edit binary files"}).encode()
                    self.send_response(400)
                else:
                    fpath.write_text(content, encoding="utf-8")
                    print(f"[contextcut] File saved: {fpath.name}")
                    resp = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: glossary save ──
        if self.path == "/api/knowledge/glossary":
            try:
                body = json.loads(raw_body)
                if not _glossary_valid(body):
                    resp = json.dumps(
                        {"error": "glossary must be an object mapping terms to lists of strings"}
                    ).encode()
                    self.send_response(400)
                else:
                    save_glossary(body)
                    print(f"[contextcut] Glossary saved ({len(body)} entries)")
                    resp = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: curations save ──
        if self.path == "/api/knowledge/curations":
            try:
                body = json.loads(raw_body)
                if not _curations_valid(body):
                    resp = json.dumps(
                        {"error": "curations must be a dict with domains, pinned, excluded, and authority"}
                    ).encode()
                    self.send_response(400)
                else:
                    save_curations(body)
                    print(f"[contextcut] Curations saved ({len(body)} entries)")
                    resp = json.dumps({"ok": True, "curations": body}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: upload new file ──
        if self.path == "/api/knowledge/upload":
            try:
                body = json.loads(raw_body)
                name = body.get("name", "").strip()
                ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if ext not in ALLOWED_EXT:
                    resp = json.dumps({"error": "File type not supported"}).encode()
                    self.send_response(400)
                elif "/" in name or "\\" in name:
                    resp = json.dumps({"error": "Invalid filename"}).encode()
                    self.send_response(400)
                else:
                    fpath = KB_DIR / name
                    content_b64 = body.get("content_b64", "")
                    content = body.get("content", "")
                    if content_b64:
                        import base64

                        raw_bytes = base64.b64decode(content_b64)
                        if len(raw_bytes) > 10 * 1024 * 1024:
                            resp = json.dumps(
                                {"error": "Too large (max 10MB)"}
                            ).encode()
                            self.send_response(400)
                        else:
                            fpath.write_bytes(raw_bytes)
                            print(f"[contextcut] File created: {fpath.name}")
                            resp = json.dumps({"ok": True, "path": str(fpath)}).encode()
                            self.send_response(200)
                    else:
                        if len(content) > 10 * 1024 * 1024:
                            resp = json.dumps(
                                {"error": "Too large (max 10MB)"}
                            ).encode()
                            self.send_response(400)
                        else:
                            fpath.write_text(content, encoding="utf-8")
                            print(f"[contextcut] File created: {fpath.name}")
                            resp = json.dumps({"ok": True, "path": str(fpath)}).encode()
                            self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: delete file + Qdrant vector ──
        if self.path == "/api/knowledge/delete":
            try:
                body = json.loads(raw_body)
                fp = body.get("path", "")
                fpath = Path(fp)
                if (
                    not fpath.suffix.lower() in ALLOWED_EXT
                    or not fpath.resolve()
                    .absolute()
                    .as_posix()
                    .startswith(KB_DIR.resolve().absolute().as_posix())
                ):
                    resp = json.dumps({"error": "Forbidden"}).encode()
                    self.send_response(403)
                elif not fpath.exists():
                    resp = json.dumps({"error": "Not found"}).encode()
                    self.send_response(404)
                else:
                    _remove_qdrant_point(fpath)
                    fpath.unlink()
                    print(f"[contextcut] File deleted: {fpath.name}")
                    resp = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Agent endpoints ──
        if self.path == "/api/inbox":
            self._handle_inbox_post(raw_body)
            return

        # Proactive watches
        if urllib.parse.urlparse(self.path).path == "/api/watches":
            try:
                body = json.loads(raw_body) if raw_body else {}
                from proactive_daemon import create_watch
                watch = create_watch(body)
                self._send_json({"ok": True, "watch": watch})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return
        if urllib.parse.urlparse(self.path).path.startswith("/api/watches/"):
            self._send_json({"ok": False, "error": "use DELETE"}, 405)
            return
        if urllib.parse.urlparse(self.path).path == "/api/alerts/read":
            try:
                from proactive_daemon import mark_alerts_read
                n = mark_alerts_read()
                self._send_json({"ok": True, "marked_read": int(n)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 500)
            return
        if urllib.parse.urlparse(self.path).path == "/api/preferences":
            try:
                body = json.loads(raw_body) if raw_body else {}
                rule_text = str(body.get("rule_text") or "").strip()
                if not rule_text:
                    raise ValueError("rule_text is required")
                category = str(body.get("category") or "style").strip() or "style"
                confidence = float(body.get("confidence", 1.0))
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    pref = _ps.add_preference(rule_text, category=category, source="explicit", confidence=confidence)
                self._send_json({"ok": True, "preference": pref})
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 500)
            return
        if urllib.parse.urlparse(self.path).path == "/api/router/config":
            try:
                body = json.loads(raw_body) if raw_body else {}
                global FAST_ROUTER_ENABLED, FAST_MODEL, FAST_MAX_TOKENS
                if "enabled" in body:
                    FAST_ROUTER_ENABLED = bool(body.get("enabled"))
                    os.environ["CONTEXTCUT_FAST_ROUTER_ENABLED"] = "true" if FAST_ROUTER_ENABLED else "false"
                    _persist_env_key("CONTEXTCUT_FAST_ROUTER_ENABLED", "true" if FAST_ROUTER_ENABLED else "false")
                if "fast_model" in body:
                    FAST_MODEL = str(body.get("fast_model") or "").strip()
                    os.environ["CONTEXTCUT_FAST_MODEL"] = FAST_MODEL
                    _persist_env_key("CONTEXTCUT_FAST_MODEL", FAST_MODEL)
                if "fast_max_tokens" in body:
                    FAST_MAX_TOKENS = max(1, min(32768, int(body.get("fast_max_tokens") or FAST_MAX_TOKENS)))
                    os.environ["CONTEXTCUT_FAST_MAX_TOKENS"] = str(FAST_MAX_TOKENS)
                    _persist_env_key("CONTEXTCUT_FAST_MAX_TOKENS", str(FAST_MAX_TOKENS))
                self._send_json({
                    "ok": True,
                    "enabled": bool(FAST_ROUTER_ENABLED),
                    "fast_model": FAST_MODEL,
                    "fast_max_tokens": int(FAST_MAX_TOKENS),
                    "fast_routed": int(_ROUTE_STATS.get("fast_routed", 0)),
                    "deep_routed": int(_ROUTE_STATS.get("deep_routed", 0)),
                    "last_route_reason": str(_ROUTE_STATS.get("last_route_reason", "")),
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return

        # HITL approvals resolve
        if urllib.parse.urlparse(self.path).path.startswith("/api/approvals/") and urllib.parse.urlparse(self.path).path.endswith("/resolve"):
            try:
                approval_id = int(urllib.parse.urlparse(self.path).path.split("/")[-2])
                body = json.loads(raw_body) if raw_body else {}
                decision = str(body.get("decision","")).strip().lower()
                note = str(body.get("note","") or "")
                if decision not in ("approve","reject"):
                    raise ValueError("decision must be approve or reject")
                status = "approved" if decision == "approve" else "rejected"
                db = _get_db()
                try:
                    db.execute("UPDATE hitl_approvals SET status=?, resolved_at=?, note=? WHERE id=?",
                               (status, time.time(), note, approval_id))
                    db.commit()
                    row = db.execute("SELECT * FROM hitl_approvals WHERE id=?", (approval_id,)).fetchone()
                    cols = [d[1] for d in db.execute("PRAGMA table_info(hitl_approvals)").fetchall()]
                finally:
                    db.close()
                item = dict(zip(cols, row)) if row else None
                self._send_json({"ok": True, "approval": item, "id": approval_id, "status": status, "decision": decision})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return

        if self.path == "/api/agent/approve":
            try:
                body = json.loads(raw_body)
                task_id = str(body.get("task_id", "")).strip()
                approval_id = str(body.get("approval_id", "")).strip()
                decisions = body.get("decisions")
                if not task_id or not isinstance(decisions, list):
                    raise ValueError("task_id and decisions[] are required")
                gate = None
                stale = False
                with _APPROVALS_LOCK:
                    gate = _APPROVALS.get(task_id)
                    if gate:
                        gate_id = str(gate.get("approval_id", "") or "")
                        if approval_id and gate_id and approval_id != gate_id:
                            stale = True
                        else:
                            gate["decisions"] = decisions
                            gate["event"].set()
                if stale:
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Approval] stale "
                        f"task={task_id[:8]} id={approval_id[:8]}",
                        flush=True,
                    )
                    resp = json.dumps(
                        {"ok": False, "error": "approval expired or superseded"}
                    ).encode()
                    self.send_response(409)
                elif not gate:
                    resp = json.dumps(
                        {"ok": False, "error": "no pending approval for task_id"}
                    ).encode()
                    self.send_response(404)
                else:
                    resp = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/agent/shell-mode":
            try:
                body = json.loads(raw_body)
                sid = body.get("session_id", _current_sid)
                mode = body.get("mode", "ask")
                if mode not in ("ask", "always", "reject"):
                    raise ValueError("mode must be ask/always/reject")
                if sid and sid in _sessions:
                    _sessions[sid]["shell_confirm_mode"] = mode
                resp = json.dumps({"ok": True, "mode": mode}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/agent/confidence-scan":
            try:
                body = json.loads(raw_body)
                text = body.get("text", "")
                if not text.strip():
                    resp = json.dumps({"error": "text is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                deep = body.get("deep", False)
                query = body.get("query", "")
                sid = body.get("session_id", "")
                evidence_in = body.get("evidence")
                kb_context = ""
                evidence = "none"
                if sid and sid in _sessions:
                    kb_context = _sessions[sid].get("_kb_context", "")
                    if kb_context:
                        evidence = "kb"
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Using saved KB context ({len(kb_context)} chars)", flush=True)
                if isinstance(evidence_in, str) and evidence_in.strip():
                    kb_context = evidence_in
                    evidence = "supplied"
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Using supplied evidence ({len(kb_context)} chars)", flush=True)
                elif not kb_context and deep:
                    evidence = "prefetch"
                from agent_handler import _confidence_scan, _SCAN_MODEL
                try:
                    from typesafe_scan import is_enabled as _typesafe_enabled
                    ts_enabled = _typesafe_enabled()
                except Exception:
                    ts_enabled = False
                backend = "typesafe" if ts_enabled else "llm"

                if ts_enabled:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] 🔍 Confidence scan (backend=typesafe, verifier=typesafe, local_llm=skipped, deep={deep})", flush=True)
                else:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] 🔍 Confidence scan (backend=llm, model={_SCAN_MODEL!r}, deep={deep})", flush=True)
                result = _confidence_scan(
                    text,
                    upstream=get_current_upstream(),
                    api_key=get_current_api_key(),
                    detailed=True,
                    model=None if deep else DEFAULT_MODEL,
                    deep=deep,
                    query=query,
                    kb_context=kb_context,
                )
                if ts_enabled and result and all(
                    "no evidence" in str(p.get("reason", "")).lower() for p in result
                ):
                    evidence = "none"
                body_resp = json.dumps({
                    "passages": result,
                    "self_eval": not bool(_SCAN_MODEL) and not ts_enabled,
                    "backend": backend,
                    "evidence": evidence,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_resp)))
                self.end_headers()
                self.wfile.write(body_resp)
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path.startswith("/api/session/delete/"):
            sid = self.path.split("/api/session/delete/")[-1].split("?")[0]
            if sid:
                with _lock:
                    clear_session(sid)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if self.path.startswith("/api/session/scan/"):
            try:
                body = json.loads(raw_body)
                sid = self.path.split("/api/session/scan/")[-1].split("?")[0]
                msg_pos = body.get("index", -1)
                raw_html = body.get("html", "")
                scan_html = sanitize_scan_html(raw_html)
                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Persist sid={sid!r} pos={msg_pos} html_len={len(raw_html)}->{len(scan_html)}", flush=True)
                if msg_pos >= 0 and scan_html:
                    with _lock:
                        s = _sessions.get(sid)
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Session found={s is not None} history_len={len(s['history']) if s else 0}", flush=True)
                        if s and 0 <= msg_pos < len(s["history"]):
                            s["history"][msg_pos]["scan_html"] = scan_html
                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Stored in-memory", flush=True)
                    try:
                        db = _get_db()
                        db.execute(
                            "UPDATE messages SET scan_html=? WHERE session_id=? AND position=?",
                            (scan_html, sid, msg_pos),
                        )
                        db.commit()
                        db.close()
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Persisted to DB", flush=True)
                    except Exception as e:
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] DB error: {e}", flush=True)
                resp = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/swarm/research":
            try:
                body = json.loads(raw_body)
                topic = body.get("topic", "").strip()
                if not topic:
                    resp = json.dumps({"error": "topic is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                count = int(body.get("count", 100))
                parallel = int(body.get("parallel", 5))
                max_retries = int(body.get("max_retries", 3))
                timeout = int(body.get("timeout", 60))

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                upstream = get_current_upstream()
                api_key = get_current_api_key()
                from agent_handler import _SCAN_MODEL
                model = body.get("model") or _SCAN_MODEL or DEFAULT_MODEL

                import traceback as _tb
                from swarm_handler import run_swarm

                def emit(data):
                    try:
                        event_type = data.get("type", "message")
                        self.wfile.write(f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode())
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        raise SystemExit()

                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Swarm] Starting: topic={topic!r}, count={count}, parallel={parallel}, retries={max_retries}", flush=True)
                try:
                    run_swarm(
                        topic=topic,
                        count=count,
                        parallel=parallel,
                        max_retries=max_retries,
                        timeout=timeout,
                        upstream=upstream,
                        api_key=api_key,
                        model=model,
                        emit=emit,
                    )
                except SystemExit:
                    pass
                except Exception as e:
                    try:
                        emit({"type": "error", "message": str(e), "traceback": _tb.format_exc()})
                    except Exception:
                        pass
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            except Exception as e:
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        if self.path == "/api/agent":
            try:
                body = json.loads(raw_body)
                message = body.get("message", "")
                sid = body.get("session_id", _current_sid)
                model_name = body.get("model") or _selected_model or DEFAULT_MODEL
                is_stream = body.get("stream", True)
                deep = body.get("deep", False)
                task_id = body.get("task_id", "").strip()
                scan = body.get("scan", True)
                agent_kb = agent_kb_enabled(body)
                try:
                    loop_retries = max(0, min(int(body.get("loop_retries", 0)), MAX_LOOP_RETRIES))
                except Exception:
                    loop_retries = 0
                reasoning_effort = body.get("reasoning_effort", "")
                reasoning_budget_tokens = body.get("reasoning_budget_tokens")
                if reasoning_budget_tokens is not None:
                    try:
                        reasoning_budget_tokens = int(reasoning_budget_tokens)
                    except Exception:
                        reasoning_budget_tokens = None
                try:
                    max_tokens = min(max(0, int(body.get("max_tokens", 0) or 0)), MAX_OUTPUT_TOKENS)
                except Exception:
                    max_tokens = 0
                if len(message) > 200_000:
                    resp = json.dumps({"error": "message too large"}).encode()
                    self.send_response(413)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                if not sid or sid not in _sessions:
                    sid = new_session()
                if not message.strip():
                    resp = json.dumps({"error": "message is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                from agent_handler import (
                    build_agent,
                    build_messages_from_history,
                    _check_tool_usage,
                    extract_textual_tool_calls,
                    strip_textual_tool_calls,
                    textual_tool_call_retry_message,
                    malformed_tool_call_message,
                    _shell_is_safe,
                    CheckpointManager,
                    SystemMessage,
                    set_active_session_id,
                )
                from langchain_core.messages import AIMessage, HumanMessage

                # Live agent tool execution loop: record the session id so
                # clamp_tool_output_message routes large tool outputs through
                # context_mode_sandbox.intercept_tool_output.
                set_active_session_id(sid)

                # ── Task ID & Resume ────────────────────────────────────────────
                ckpt_mgr = CheckpointManager()
                goal = message[:200]
                if not task_id:
                    task_id = str(uuid.uuid4())
                resume_context = None
                if ckpt_mgr.exists(task_id):
                    resume_context = ckpt_mgr.build_resume_context(task_id)
                else:
                    ckpt_mgr.save_task_meta(
                        task_id,
                        {"goal": goal, "model_used": model_name},
                    )
                _sessions[sid]["task_id"] = task_id

                add_to_history(sid, "user", message)
                session = _sessions[sid]

                if USE_OPENCODE:
                    oc_model = _opencode_chat_model(model_name)
                    oc_session_id = (
                        _opencode_sessions.get(task_id)
                        or _opencode_sessions.get(sid)
                        or ((ckpt_mgr.load_task_meta(task_id) if hasattr(ckpt_mgr, "load_task_meta") else None) or {}).get("opencode_session_id")
                    )
                    # Strip leading `/resume <task_id>` prefix if triggered from the UI Resume button
                    oc_prompt = message
                    if oc_prompt.lower().startswith("/resume"):
                        parts = oc_prompt.split(None, 2)
                        if len(parts) >= 3:
                            oc_prompt = parts[2]
                        else:
                            oc_prompt = "Continue from where you left off."

                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ⌨ OpenCode run "
                        f"(model={oc_model or 'default'}, cache={OPENCODE_CACHE}, "
                        f"session={oc_session_id or 'new'}, auto={OPENCODE_AUTO})",
                        flush=True,
                    )

                    def _oc_emit(data):
                        payload = _clean_font_tags(dict(data))
                        evt = payload.get("type", "message")
                        try:
                            self.wfile.write(
                                f"event: {evt}\ndata: {json.dumps(payload)}\n\n".encode()
                            )
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass

                    if not is_stream:
                        output, _oc_err = "", ""
                        try:
                            output, _oc_err = asyncio.run(
                                _run_opencode_chat(
                                    oc_prompt,
                                    model=oc_model,
                                    cache=OPENCODE_CACHE,
                                    session_id=oc_session_id,
                                    cc_session_id=sid,
                                )
                            )
                        except asyncio.TimeoutError:
                            output = (
                                f"Agent timed out ({AGENT_TIMEOUT}s wall-clock). "
                                "Try simplifying the prompt."
                            )
                        except Exception as opencode_exc:
                            output = f"❌ OpenCode failed: {opencode_exc}"
                        if _opencode_sessions.get(sid):
                            _opencode_sessions[task_id] = _opencode_sessions[sid]
                            ckpt_mgr.save_task_meta(task_id, {"opencode_session_id": _opencode_sessions[sid]})
                        if not output.strip():
                            output = (
                                _oc_err
                                or "✅ OpenCode finished but returned no textual response."
                            )
                        output = _strip_font_tags(output)
                        add_to_history(sid, "assistant", output)
                        record(
                            {
                                "ts": datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": count_tokens(message),
                                "tokens_after": count_tokens(message)
                                + count_tokens(output),
                                "ctx_limit": CTX_LIMIT,
                                "pct": round(
                                    (count_tokens(message) + count_tokens(output))
                                    / CTX_LIMIT
                                    * 100,
                                    1,
                                ),
                                "hits": [],
                                "type": "agent",
                            }
                        )
                        resp = json.dumps(
                            {
                                "response": output,
                                "task_id": task_id,
                                "opencode_session_id": _opencode_sessions.get(sid, ""),
                            }
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        output, _oc_err = "", ""
                        try:
                            output, _oc_err = asyncio.run(
                                _run_opencode_chat(
                                    oc_prompt,
                                    model=oc_model,
                                    cache=OPENCODE_CACHE,
                                    session_id=oc_session_id,
                                    cc_session_id=sid,
                                    emit=_oc_emit,
                                )
                            )
                        except asyncio.TimeoutError:
                            output = (
                                f"Agent timed out ({AGENT_TIMEOUT}s wall-clock). "
                                "Try simplifying the prompt."
                            )
                            _oc_emit({"type": "error", "error": output})
                        except Exception as opencode_exc:
                            output = f"❌ OpenCode failed: {opencode_exc}"
                            _oc_err = output
                            _oc_emit({"type": "error", "error": output})
                        if _opencode_sessions.get(sid):
                            _opencode_sessions[task_id] = _opencode_sessions[sid]
                            ckpt_mgr.save_task_meta(task_id, {"opencode_session_id": _opencode_sessions[sid]})
                        if not output.strip():
                            output = (
                                _oc_err
                                or "✅ OpenCode finished but returned no textual response."
                            )
                        output = _strip_font_tags(output)
                        _oc_emit({"type": "done", "response": output})
                        try:
                            self.wfile.write(
                                f"event: checkpoint\ndata: {json.dumps({'task_id': task_id})}\n\n".encode()
                            )
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        add_to_history(sid, "assistant", output)
                        record(
                            {
                                "ts": datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": count_tokens(message),
                                "tokens_after": count_tokens(message)
                                + count_tokens(output),
                                "ctx_limit": CTX_LIMIT,
                                "pct": round(
                                    (count_tokens(message) + count_tokens(output))
                                    / CTX_LIMIT
                                    * 100,
                                    1,
                                ),
                                "hits": [],
                                "type": "agent",
                            }
                        )
                    return

                chat_history = build_messages_from_history(session["history"][:-1])
                image_followup = session.pop("last_image_tool_content", None)
                if image_followup:
                    chat_history.append(AIMessage(content=image_followup))
                agent_warning = model_tool_template_warning(
                    model_name, get_current_upstream(), _provider_name
                )
                if agent_warning:
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ {agent_warning}",
                        flush=True,
                    )
                try:
                    agent = build_agent(
                        model_name,
                        upstream=get_current_upstream(),
                        api_key=get_current_api_key(),
                        task_id=task_id,
                        goal=goal,
                        user_message=message,
                        provider=_provider_name,
                        reasoning_effort=reasoning_effort,
                        reasoning_budget_tokens=reasoning_budget_tokens,
                        max_tokens=max_tokens,
                        extra_tools=(
                            (
                                make_image_tools(
                                    ollama_url=get_current_upstream()
                                    if _provider_name == "Ollama"
                                    else None,
                                    provider=_provider_name,
                                )
                                if DIFFUSION_ENABLED
                                else []
                            )
                            + (make_tts_tools() if TTS_ENABLED else [])
                        ),
                    )
                except Exception as e:
                    err_str = str(e)
                    if "does not support tools" in err_str:
                        msg = (
                            f"Model '{model_name}' does not support tool calling. "
                            "Agent mode requires a model with tool-use capability "
                            "(e.g. qwen3, llama3, deepseek-v3). "
                            "Switch to a compatible model or disable Agent ON."
                        )
                    else:
                        msg = f"Failed to initialize agent: {err_str}"
                    resp = json.dumps({"error": msg}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                # JEPA front-door for multimodal content in agent chat history
                jp = _get_jepa()
                if jp is not None:
                    # sanitize image payloads in prior history (dict-shaped messages)
                    sanitized_hist = []
                    for m in chat_history:
                        if isinstance(m, dict):
                            mm, _jr = jp.process_messages_for_jepa([m], session_id=session_id or "_default", source="agent")
                            sanitized_hist.extend(mm)
                        else:
                            # LangChain message objects: only sanitize dict content payloads
                            try:
                                content = getattr(m, "content", None)
                                if isinstance(content, list):
                                    mm, _jr = jp.process_messages_for_jepa([{"role": getattr(m, "type", "user"), "content": content}], session_id=session_id or "_default", source="agent")
                                    if mm and mm[0].get("content") != content:
                                        m = m.__class__(content=mm[0]["content"])  # preserve type
                            except Exception:
                                pass
                            sanitized_hist.append(m)
                    chat_history = sanitized_hist

                input_messages = chat_history + [HumanMessage(content=message)]
                if resume_context:
                    input_messages.insert(0, SystemMessage(content=resume_context))

                tok_before = count_message_tokens(input_messages)
                kb_lookup_done = False
                if is_image_request(message, chat_history):
                    ctx, hits_meta = "", []
                elif agent_kb:
                    ctx, hits_meta = _timed_qdrant_context(message, "agent")
                    kb_lookup_done = True
                else:
                    ctx, hits_meta = "", []
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] "
                        "KB auto-retrieval skipped (kb=false)",
                        flush=True,
                    )
                # Lazy visual recall (decoder runs only on high-similarity hits)
                if jp is not None and not is_image_request(message, chat_history):
                    try:
                        visual_hits = jp.retrieve_and_lazy_decode(
                            message,
                            session_id=session_id,
                            top_k=3,
                            score_threshold=JEPA_DECODE_SCORE_THRESHOLD,
                            upstream=get_current_upstream(),
                            decode_model=JEPA_LAZY_VLM_MODEL,
                        )
                        vctx = jp.format_visual_recall_block(visual_hits)
                        if vctx:
                            ctx = (ctx + "\n\n---\n\n" + vctx) if ctx else vctx
                            hits_meta = list(hits_meta) + [
                                {"source": f"jepa:{h.get('artifact_id','?')[:12]}", "score": h.get("score", 0.0), "chars": len(h.get("decoded_text") or ""), "src": "jepa"}
                                for h in visual_hits if h.get("decoded_text")
                            ]
                    except Exception as _je:
                        _slog(f"[jepa] agent recall error: {_je}")
                session["_kb_context"] = ctx
                if ctx:
                    safe_ctx = wrap_untrusted(
                        ctx,
                        source="knowledge-base",
                        kind="retrieved-context",
                    )
                    input_messages.insert(0, SystemMessage(
                        content=(
                            "## Relevant context (semantic search, untrusted):\n\n"
                            + safe_ctx
                            + "\n\n---"
                        )
                    ))

                if is_meta_question(message):
                    input_messages.insert(0, SystemMessage(
                        content=capabilities_block()
                    ))

                if kb_lookup_done:
                    record_kb_lookup(
                        message,
                        tok_before,
                        count_message_tokens(input_messages),
                        hits_meta,
                    )

                shell_mode = session.get("shell_confirm_mode", "ask")

                def _content_text(content) -> str:
                    if isinstance(content, str):
                        return content
                    if isinstance(content, list):
                        parts = []
                        for item in content:
                            if isinstance(item, str):
                                parts.append(item)
                            elif isinstance(item, dict) and item.get("type") == "text":
                                parts.append(item.get("text", ""))
                        return "".join(parts)
                    return str(content or "")

                async def _invoke_agent_once(msgs, config) -> str:
                    from langgraph.types import Command

                    llm_started = time.monotonic()
                    result = await asyncio.wait_for(
                        agent.with_config(
                            {"recursion_limit": AGENT_RECURSION_LIMIT}
                        ).ainvoke(
                            msgs, config=config
                        ),
                        timeout=AGENT_TIMEOUT,
                    )
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] [timing] agent LLM call "
                        f"{time.monotonic() - llm_started:.2f}s",
                        flush=True,
                    )
                    for _ in range(10):
                        try:
                            state = await agent.aget_state(config)
                        except Exception:
                            break
                        reqs = _extract_interrupt_requests(state)
                        if not reqs:
                            break
                        decisions = await _resolve_approval_requests(
                            reqs,
                            mode=shell_mode,
                            task_id=task_id,
                            sid=sid,
                            emit=None,
                        )
                        result = await asyncio.wait_for(
                            agent.with_config(
                                {"recursion_limit": AGENT_RECURSION_LIMIT}
                            ).ainvoke(
                                Command(resume={"decisions": decisions}),
                                config=config,
                            ),
                            timeout=AGENT_TIMEOUT,
                        )
                    final_msgs = result.get("messages", [])
                    return _content_text(final_msgs[-1].content) if final_msgs else ""

                async def _run_agent() -> str:
                    config = _agent_config(task_id)
                    output = await _invoke_agent_once(
                        {"messages": input_messages}, config
                    )
                    raw_calls = extract_textual_tool_calls(output)
                    for attempt in range(2):
                        if not raw_calls:
                            break
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ Raw textual tool call detected; retrying ({attempt + 1}/2)",
                            flush=True,
                        )
                        retry_msgs = input_messages + [
                            AIMessage(content=output),
                            HumanMessage(content=textual_tool_call_retry_message(raw_calls)),
                        ]
                        output = await _invoke_agent_once(
                            {"messages": retry_msgs}, config
                        )
                        raw_calls = extract_textual_tool_calls(output)
                    if raw_calls:
                        output = malformed_tool_call_message(raw_calls)
                    else:
                        output = strip_textual_tool_calls(output)
                    return output

                class _AgentAbort(Exception):
                    pass

                async def _run_agent_stream(write):
                    from langgraph.types import Command

                    called_tools = set()
                    full_output = ""
                    best_text = ""
                    text_after_last_tool = ""
                    tool_records = []
                    done_emitted = False
                    raw_repair_failed = False
                    step_counter = ckpt_mgr.latest_step_number(task_id)
                    config = _agent_config(task_id)
                    alert_seq = latest_seq()

                    def emit(data):
                        try:
                            write(data)
                            sys.stdout.flush()
                        except Exception:
                            raise _AgentAbort()

                    def emit_alerts():
                        nonlocal alert_seq
                        for alert in get_alerts_since(alert_seq):
                            alert_seq = max(alert_seq, int(alert.get("seq", 0)))
                            emit({"type": "security_alert", "alert": alert})

                    if agent_warning:
                        emit({"type": "warning", "warning": agent_warning})

                    async def _invoke_and_stream(msgs, capture_only=False):
                        nonlocal full_output, step_counter, best_text, text_after_last_tool
                        local_tools = set()
                        collected = []
                        timeline = []
                        llm_started = time.monotonic()
                        first_chunk_logged = False
                        tool_started = {}
                        phase_sent = set()
                        try:
                            async with asyncio.timeout(AGENT_TIMEOUT):
                                    stream_input = (
                                        msgs
                                        if isinstance(msgs, Command)
                                        else {"messages": msgs}
                                    )
                                    async for event in agent.astream_events(
                                        stream_input,
                                        config=config,
                                        version="v2",
                                    ):
                                        kind = event.get("event", "")
                                        if kind == "on_chat_model_stream":
                                            chunk = event.get("data", {}).get("chunk", None)
                                            if chunk and not first_chunk_logged:
                                                first_chunk_logged = True
                                                print(
                                                    f"[{datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                    f"first stream event {time.monotonic() - llm_started:.2f}s",
                                                    flush=True,
                                                )
                                            if chunk and not capture_only:
                                                call_chunks = getattr(chunk, "tool_call_chunks", None) or []
                                                for call_chunk in call_chunks:
                                                    call_name = (
                                                        call_chunk.get("name")
                                                        if isinstance(call_chunk, dict)
                                                        else getattr(call_chunk, "name", None)
                                                    )
                                                    if call_name and (call_name, "write") not in phase_sent:
                                                        phase_sent.add((call_name, "write"))
                                                        emit({'type': 'phase', 'phase': f'writing a tool call: {call_name}'})
                                                        print(
                                                            f"[{datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                            f"tool call streamed {time.monotonic() - llm_started:.2f}s ({call_name})",
                                                            flush=True,
                                                        )
                                                        break
                                            if chunk:
                                                reasoning = extract_reasoning(chunk)
                                                if reasoning and not capture_only:
                                                    emit({'reasoning': reasoning})
                                            if (
                                                chunk
                                                and hasattr(chunk, "content")
                                                and chunk.content
                                            ):
                                                text = chunk.content
                                                if isinstance(text, list):
                                                    text = "".join(
                                                        block.get("text", "")
                                                        if isinstance(block, dict)
                                                        else str(block)
                                                        for block in text
                                                    )
                                                elif isinstance(text, dict):
                                                    text = text.get("text", "")
                                                if isinstance(text, str) and text:
                                                    collected.append(text)
                                                    timeline.append(("text", text))
                                                    raw_markers = (
                                                        "<function=",
                                                        "<parameter=",
                                                        "<tool_call",
                                                        "</function>",
                                                        "</parameter>",
                                                    )
                                                    is_raw = any(
                                                        marker in text.lower()
                                                        for marker in raw_markers
                                                    )
                                                    if not capture_only and not is_raw:
                                                        emit({'token': text})
                                        elif kind == "on_tool_start":
                                            tool_name = event.get("name", "unknown")
                                            tool_run_id = str(event.get("run_id", "") or "")
                                            local_tools.add(tool_name)
                                            tool_input = event.get("data", {}).get("input", {})
                                            if isinstance(tool_input, dict):
                                                cmd = tool_input.get(
                                                    "command",
                                                    tool_input.get(
                                                        "path", json.dumps(tool_input)
                                                    ),
                                                )
                                            else:
                                                cmd = str(tool_input)[:200]
                                            timeline.append(("tool", tool_name))
                                            tool_records.append({
                                                "name": tool_name,
                                                "run_id": tool_run_id,
                                                "input": str(cmd)[:400],
                                                "result": "",
                                            })
                                            tool_started[tool_run_id] = time.monotonic()
                                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f9e0 {tool_name}({cmd[:120]})", flush=True)
                                            print(
                                                f"[{datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                f"tool {tool_name} started at {time.monotonic() - llm_started:.2f}s",
                                                flush=True,
                                            )
                                            if not capture_only:
                                                emit({'type': 'phase', 'phase': f'running {tool_name}'})
                                            if tool_name == "shell_exec" and not _shell_is_safe(cmd):
                                                emit({'name': tool_name, 'input': cmd, 'shell_mode': shell_mode, 'run_id': tool_run_id})
                                                emit({'name': tool_name, 'result': 'Blocked by safety policy (dangerous pattern).', 'type': 'tool_result', 'run_id': tool_run_id})
                                            else:
                                                emit({'name': tool_name, 'input': cmd, 'shell_mode': shell_mode, 'run_id': tool_run_id})
                                                if (
                                                    tool_name == "shell_exec"
                                                    and shell_mode == "reject"
                                                ):
                                                    emit({'name': tool_name, 'result': 'Rejected by policy.', 'type': 'tool_result', 'run_id': tool_run_id})
                                        elif kind == "on_tool_end":
                                            tool_name = event.get("name", "unknown")
                                            tool_run_id = str(event.get("run_id", "") or "")
                                            output_data = event.get("data", {}).get(
                                                "output", ""
                                            )
                                            output_str = tool_output_for_display(
                                                output_data, limit=2000
                                            )
                                            for record in reversed(tool_records):
                                                if record.get("run_id") == tool_run_id:
                                                    record["result"] = output_str
                                                    break
                                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u2705 {tool_name} -> {output_str[:80]}", flush=True)
                                            started_at = tool_started.pop(tool_run_id, None)
                                            if started_at is not None:
                                                print(
                                                    f"[{datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                    f"tool {tool_name} completed in {time.monotonic() - started_at:.2f}s",
                                                    flush=True,
                                                )
                                            if not capture_only:
                                                emit({'type': 'phase', 'phase': f'finished {tool_name}'})
                                            emit({'name': tool_name, 'result': output_str, 'type': 'tool_result', 'run_id': tool_run_id})
                                            image_done_response = ""
                                            if (
                                                tool_name in ("generate_image", "edit_image")
                                                and "/outputs/images/" in output_str
                                            ):
                                                session["last_image_tool_content"] = output_str
                                                image_done_response = image_reply_from_tool_output(output_str)
                                            emit_alerts()
                                            # Save streaming checkpoint
                                            try:
                                                step_counter += 1
                                                ckpt_mgr.save(task_id, {
                                                    "step_number": step_counter,
                                                    "goal": goal,
                                                    "tool_name": tool_name,
                                                    "tool_input": event.get("data", {}).get("input", {}),
                                                    "tool_output": tool_output_for_display(output_data, limit=5000),
                                                    "reasoning": "",
                                                    "context_injected": "",
                                                    "model_used": model_name,
                                                    "status": "success",
                                                })
                                            except Exception as cp_err:
                                                print(f"[{datetime.now().strftime('%H:%M:%S')}] [checkpoint] save error: {cp_err}", flush=True)
                                            if image_done_response:
                                                full_output = image_done_response
                                                best_text = image_done_response
                                                text_after_last_tool = image_done_response
                                                print(
                                                    f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] 🖼 Image ready; stopping after one generation",
                                                    flush=True,
                                                )
                                                raise _AgentAbort()
                            candidate = "".join(collected)
                            segment = agent_text_after_last_tool(timeline)
                            full_output, best_text, text_after_last_tool = (
                                agent_merge_text_state(
                                    full_output,
                                    best_text,
                                    text_after_last_tool,
                                    candidate,
                                    segment,
                                )
                            )
                            print(
                                f"[{datetime.now().strftime('%H:%M:%S')}] [timing] agent LLM stream "
                                f"{time.monotonic() - llm_started:.2f}s tools={len(local_tools)}",
                                flush=True,
                            )
                        except _AgentAbort:
                            raise
                        except StreamChunkTimeoutError as e:
                            err_msg = _stream_chunk_timeout_message(e)
                            emit({'error': err_msg})
                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u274c {err_msg}", flush=True)
                            raise _AgentAbort()
                        except asyncio.TimeoutError:
                            emit({'error': f'Agent timed out ({AGENT_TIMEOUT}s wall-clock). Try simplifying the prompt.'})
                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u23f0 Timeout", flush=True)
                            raise _AgentAbort()
                        except Exception as e:
                            try:
                                from langgraph.errors import GraphRecursionError
                            except Exception:
                                GraphRecursionError = ()  # type: ignore[assignment]
                            if GraphRecursionError and isinstance(e, GraphRecursionError):
                                err_msg = (
                                    f"Agent stopped at the step limit "
                                    f"({AGENT_RECURSION_LIMIT}). Increase "
                                    f"CONTEXTCUT_AGENT_RECURSION_LIMIT or split the "
                                    f"task into smaller steps."
                                )
                            else:
                                err_msg = f"Agent error: {e}"
                            emit({'error': err_msg})
                            full_output = err_msg
                            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u274c {err_msg[:200]}", flush=True)
                            raise _AgentAbort()
                        return local_tools

                    def _clean_final_text(text):
                        text = _strip_font_tags((text or "").strip())
                        if not text:
                            return ""
                        if extract_textual_tool_calls(text):
                            cleaned = strip_textual_tool_calls(text)
                            text = cleaned if _has_substantive_text(cleaned) else ""
                        return text.strip()

                    async def _request_final_summary():
                        emit({'type': 'phase', 'phase': 'finalizing answer'})
                        try:
                            from langchain_openai import ChatOpenAI
                            from agent_handler import chat_client_kwargs
                        except Exception:
                            return ""
                        digest = agent_tool_digest(tool_records)
                        prompt = (
                            "Write the final user-facing answer for this run. "
                            "Do not call tools. Be concise and factual: summarize "
                            "what was completed, including key values, file paths, "
                            "and image URLs from the tool results.\n\n"
                            f"User request: {goal}\n\nTool results:\n{digest}"
                        )
                        messages = [
                            SystemMessage(
                                content="You are writing the final user-facing summary. Never call tools."
                            ),
                            HumanMessage(content=prompt),
                        ]
                        try:
                            llm = ChatOpenAI(
                                model=model_name or DEFAULT_MODEL,
                                openai_api_base=get_current_upstream() + "/v1",
                                openai_api_key=get_current_api_key() or "not-needed",
                                temperature=0.2,
                                streaming=False,
                                max_tokens=1024,
                                **chat_client_kwargs(),
                            )
                            result = await asyncio.to_thread(llm.invoke, messages)
                            return _clean_final_text(_content_text(result.content))
                        except Exception as exc:
                            print(
                                f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] summary failed: {exc}",
                                flush=True,
                            )
                            return ""

                    def _finalize_and_emit():
                        nonlocal done_emitted, full_output
                        if done_emitted:
                            return full_output
                        final_output = _clean_final_text(
                            text_after_last_tool or best_text or full_output
                        )
                        if not final_output:
                            final_output = agent_completion_text(
                                len(called_tools), goal=goal, tool_records=tool_records
                            )
                        full_output = final_output
                        emit_alerts()
                        tok_count = len(final_output.split())
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f3af Done "
                            f"({tok_count} words, {len(called_tools)} tools)",
                            flush=True,
                        )
                        try:
                            emit({"response": final_output, "type": "done"})
                        except _AgentAbort:
                            pass
                        done_emitted = True
                        return final_output

                    # First pass: stream + track tools
                    try:
                        called_tools = await _invoke_and_stream(input_messages)
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Human-in-the-loop approvals: the agent graph pauses at
                    # high-impact tool calls; resolve decisions and resume.
                    try:
                        for _ in range(10):
                            try:
                                state = await agent.aget_state(config)
                            except Exception:
                                break
                            reqs = _extract_interrupt_requests(state)
                            if not reqs:
                                break
                            decisions = await _resolve_approval_requests(
                                reqs,
                                mode=shell_mode,
                                task_id=task_id,
                                sid=sid,
                                emit=emit,
                            )
                            called_tools |= await _invoke_and_stream(
                                Command(resume={"decisions": decisions})
                            )
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 1a: Repair raw textual tool calls
                    try:
                        raw_calls = (
                            extract_textual_tool_calls(full_output)
                            if not called_tools
                            else []
                        )
                        repair_attempts = 0
                        while raw_calls and repair_attempts < 2:
                            details = ", ".join(
                                c.get("name", "unknown") for c in raw_calls
                            )
                            print(
                                f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ Raw textual tool call detected ({details}); retrying ({repair_attempts + 1}/2)",
                                flush=True,
                            )
                            emit({
                                "type": "malformed_tool_call",
                                "message": (
                                    "Model printed raw tool-call text instead of using "
                                    "the native tool interface. Retrying…"
                                ),
                                "calls": [
                                    {
                                        "name": c.get("name", "unknown"),
                                        "input": c.get("input", {}),
                                    }
                                    for c in raw_calls
                                ],
                            })
                            emit({"type": "reset"})
                            retry_msgs = input_messages + [
                                AIMessage(content=full_output),
                                HumanMessage(
                                    content=textual_tool_call_retry_message(raw_calls)
                                ),
                            ]
                            retry_tools = await _invoke_and_stream(retry_msgs)
                            called_tools |= retry_tools
                            raw_calls = (
                                []
                                if called_tools
                                else extract_textual_tool_calls(full_output)
                            )
                            repair_attempts += 1
                        if raw_calls:
                            raw_repair_failed = True
                            full_output = malformed_tool_call_message(raw_calls)
                            best_text = full_output
                            text_after_last_tool = full_output
                            emit({"type": "warning", "warning": full_output})
                        else:
                            full_output = strip_textual_tool_calls(full_output)
                            best_text = full_output
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 1: Check tool usage and re-run if needed
                    try:
                        blocked, reason = (
                            (False, "")
                            if raw_repair_failed
                            else _check_tool_usage(message, called_tools)
                        )
                        max_retries = 2
                        retry_count = 0
                        while blocked and retry_count < max_retries:
                            emit({'blocked': True, 'reason': reason, 'type': 'enforcer'})
                            retry_msgs = input_messages + [
                                HumanMessage(content=f"IMPORTANT: {reason}")
                            ]
                            retry_tools = await _invoke_and_stream(retry_msgs)
                            called_tools |= retry_tools
                            blocked, reason = _check_tool_usage(message, called_tools)
                            retry_count += 1
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 2: Self-correction loop (skip for trivial responses, no-op for deep scans)
                    final_output = full_output
                    if (
                        scan
                        and loop_retries > 0
                        and full_output
                        and len(full_output) > 80
                        and not deep
                        and not raw_repair_failed
                    ):
                        try:
                            from agent_handler import _confidence_scan
                            _kb_ctx = _sessions.get(sid, {}).get("_kb_context", "")
                            loop = asyncio.get_event_loop()
                            scan_result = await loop.run_in_executor(
                                None,
                                lambda ctx=_kb_ctx: _confidence_scan(
                                    full_output,
                                    upstream=get_current_upstream(),
                                    api_key=get_current_api_key(),
                                    detailed=True,
                                    deep=deep,
                                    kb_context=ctx,
                                ),
                            )
                            if scan_result is None:
                                scan_result = []
                            flagged = [
                                p for p in (scan_result or [])
                                if isinstance(p, dict) and p.get("factual") in ("incorrect", "uncertain")
                            ]
                            correction_retries = 0
                            max_corrections = min(loop_retries, 5)
                            while flagged and correction_retries < max_corrections:
                                reasons = "; ".join(
                                    f"{p.get('text','')[:80]} ({p.get('factual','?')}: {p.get('reason','')})"
                                    for p in flagged if isinstance(p, dict)
                                )
                                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f504 Correction attempt {correction_retries + 1}: {reasons[:200]}", flush=True)
                                emit({'type': 'correction', 'reasons': reasons, 'count': len(flagged), 'attempt': correction_retries + 1})
                                prev_output = full_output
                                flagged_text = "\n".join(
                                    f'- "{p.get("text","")}" — {p.get("factual","?")}: {p.get("reason","")}'
                                    for p in flagged if isinstance(p, dict)
                                )
                                correction_msg = (
                                    f"Your previous response contained these potentially incorrect statements:\n{flagged_text}\n\n"
                                    f"Please provide a corrected version of your entire response fixing these specific claims. "
                                    f"Keep all factual parts unchanged."
                                )
                                retry_msgs = input_messages + [
                                    AIMessage(content=full_output),
                                    HumanMessage(content=correction_msg),
                                ]
                                await _invoke_and_stream(retry_msgs, capture_only=True)
                                correction_retries += 1
                                if full_output and full_output != prev_output and len(full_output) > 80:
                                    scan_result = await loop.run_in_executor(
                                        None,
                                        lambda ctx=_kb_ctx: _confidence_scan(
                                            full_output,
                                            upstream=get_current_upstream(),
                                            api_key=get_current_api_key(),
                                            detailed=True,
                                            deep=deep,
                                            kb_context=ctx,
                                        ),
                                    )
                                    flagged = [
                                        p for p in (scan_result or [])
                                        if isinstance(p, dict) and p.get("factual") in ("incorrect", "uncertain")
                                    ]
                                else:
                                    flagged = []
                            if not flagged and correction_retries > 0:
                                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u2705 All issues resolved after {correction_retries} correction(s)", flush=True)
                            final_output = full_output
                        except _AgentAbort:
                            return _finalize_and_emit()
                        except ImportError:
                            pass
                        except Exception as scan_e:
                            emit({'error': str(scan_e), 'type': 'correction'})

                    if called_tools and not raw_repair_failed:
                        final_candidate = _clean_final_text(
                            text_after_last_tool or best_text or full_output
                        )
                        if not _has_substantive_text(final_candidate):
                            summary = await _request_final_summary()
                            if summary:
                                best_text = summary
                                text_after_last_tool = summary
                    return _finalize_and_emit()

                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] 🤖 Agent session started for model '{model_name}'", flush=True)
                if not is_stream:
                    try:
                        output = asyncio.run(_run_agent())
                    except StreamChunkTimeoutError as e:
                        output = _stream_chunk_timeout_message(e)
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ❌ {output}", flush=True)
                    except asyncio.TimeoutError:
                        output = (
                            f"Agent timed out ({AGENT_TIMEOUT}s wall-clock). "
                            "Try simplifying the prompt."
                        )
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ⏰ Timeout", flush=True)
                    except Exception as agent_exc:
                        try:
                            from langgraph.errors import GraphRecursionError
                        except Exception:
                            GraphRecursionError = ()  # type: ignore[assignment]
                        if GraphRecursionError and isinstance(
                            agent_exc, GraphRecursionError
                        ):
                            output = (
                                f"Agent stopped at the step limit "
                                f"({AGENT_RECURSION_LIMIT}). Increase "
                                f"CONTEXTCUT_AGENT_RECURSION_LIMIT or split the "
                                f"task into smaller steps."
                            )
                        else:
                            output = f"Agent error: {agent_exc}"
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] ❌ {output[:200]}", flush=True)
                    output = _strip_font_tags(output)
                    add_to_history(sid, "assistant", output)
                    if not kb_lookup_done:
                        tok = count_tokens(message) + count_tokens(output)
                        record(
                            {
                                "ts": datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": count_tokens(message),
                                "tokens_after": tok,
                                "ctx_limit": CTX_LIMIT,
                                "pct": round(tok / CTX_LIMIT * 100, 1),
                                "hits": hits_meta,
                                "type": "agent",
                            }
                        )
                    payload = {"response": output, "task_id": task_id}
                    if agent_warning:
                        payload["warning"] = agent_warning
                    resp = json.dumps(_clean_font_tags(payload)).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def _agent_sse(data):
                        payload = _clean_font_tags(dict(data))
                        evt = payload.get("type", "message")
                        self.wfile.write(
                            f"event: {evt}\ndata: {json.dumps(payload)}\n\n".encode()
                        )
                        self.wfile.flush()

                    if not agent_kb and not is_image_request(message, chat_history):
                        _agent_sse({"type": "phase", "phase": "knowledge base skipped"})
                    try:
                        full_output = asyncio.run(_run_agent_stream(_agent_sse))
                    except Exception as stream_exc:
                        import traceback
                        traceback.print_exc()
                        full_output = f"❌ Agent stream failed: {stream_exc}"
                        try:
                            _agent_sse({"type": "error", "error": full_output})
                            _agent_sse({"type": "done", "response": full_output})
                        except Exception:
                            pass

                    try:
                        self.wfile.write(f"event: checkpoint\ndata: {json.dumps({'task_id': task_id})}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                    add_to_history(sid, "assistant", _strip_font_tags(full_output))
                    if not kb_lookup_done:
                        tok = count_tokens(message) + count_tokens(full_output)
                        record(
                            {
                                "ts": datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": count_tokens(message),
                                "tokens_after": tok,
                                "ctx_limit": CTX_LIMIT,
                                "pct": round(tok / CTX_LIMIT * 100, 1),
                                "hits": hits_meta,
                                "type": "agent",
                            }
                        )
                return
            except Exception as e:
                import traceback

                traceback.print_exc()
                err = json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        try:
            parsed_body = json.loads(raw_body)
        except Exception:
            parsed_body = None
        safe_prefixes = (
            "/v1/chat/completions",
            "/api/chat",
            "/api/generate",
            "/v1/completions",
            "/v1/images/generations",
            "/v1/images/edits",
            "/v1/audio/speech",
            "/v1/audio/voices",
        )
        if not self.path.startswith(safe_prefixes):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"Not found"}')
            return
        is_streaming = isinstance(parsed_body, dict) and parsed_body.get(
            "stream", False
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{LISTEN_PORT}{self.path}", data=raw_body, method="POST"
        )
        for k, v in self.headers.items():
            if k.lower() not in ("host", "accept-encoding"):
                req.add_header(k, v)
        req.add_header("Accept-Encoding", "identity")
        started = False
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
                self.send_response(resp.status)
                started = True
                for k, v in resp.getheaders():
                    if k.lower() not in ("transfer-encoding", "content-length"):
                        self.send_header(k, v)
                if is_streaming:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    read_chunk = getattr(resp, "read1", resp.read)
                    while True:
                        chunk = read_chunk(4096)
                        if not chunk:
                            self.wfile.write(b"0\r\n\r\n")
                            break
                        size = f"{len(chunk):X}\r\n".encode()
                        self.wfile.write(size + chunk + b"\r\n")
                        self.wfile.flush()
                else:
                    rb = resp.read()
                    self.send_header("Content-Length", str(len(rb)))
                    self.end_headers()
                    self.wfile.write(rb)
        except urllib.error.HTTPError as e:
            err_body = e.read()
            self.send_response(e.code)
            self.send_header(
                "Content-Type", e.headers.get("Content-Type", "application/json")
            )
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
        except Exception as e:
            if started:
                if is_streaming:
                    try:
                        err_payload = json.dumps(
                            {"error": (str(e) or "upstream connection lost")[:500]}
                        ).encode()
                        self.wfile.write(b"data: " + err_payload + b"\n\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
            else:
                try:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(str(e).encode())
                except Exception:
                    pass

    def do_DELETE(self):
        if self.path.startswith("/api/session/"):
            sid = self.path.split("/api/session/")[-1].split("?")[0]
            if sid:
                with _lock:
                    clear_session(sid)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
        if self.path.startswith("/api/watches/"):
            try:
                wid = int(self.path.rsplit("/",1)[-1])
                from proactive_daemon import delete_watch
                ok = delete_watch(wid)
                resp = json.dumps({"ok": bool(ok)}).encode()
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                resp = json.dumps({"ok": False, "error": str(e)[:200]}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
        if self.path.startswith("/api/preferences/"):
            try:
                pid = int(self.path.rsplit("/",1)[-1])
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    ok = _ps.delete_preference(pid)
                resp = json.dumps({"ok": bool(ok)}).encode()
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                resp = json.dumps({"ok": False, "error": str(e)[:200]}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
        self.send_response(404)
        self.end_headers()
        self.wfile.write(b'{"error":"Not found"}')


# ── Doctor preflight (``--doctor``) ──────────────────────────────────────────
def _doctor_http_reachable(url: str, timeout: float = 2.0):
    """Return ``(ok, detail)`` for a quick HTTP reachability probe of *url*."""
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        # A 4xx/5xx still proves the endpoint is reachable.
        return True, f"reachable (HTTP {e.code})"
    except Exception as e:
        return False, str(e)[:100] or e.__class__.__name__


def _doctor_fts5_support():
    """Probe SQLite FTS5 tokenizer support.

    Returns ``{"porter": bool, "trigram": bool}`` — both must be True for
    full ContextCut retrieval (porter for stemmed recall, trigram for exact
    file-path lookups).
    """
    import sqlite3
    support = {"porter": False, "trigram": False}
    for name, tokenize in (("porter", "porter unicode61"), ("trigram", "trigram")):
        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute(
                    f"CREATE VIRTUAL TABLE t USING fts5(body, tokenize='{tokenize}')"
                )
                conn.execute("INSERT INTO t(body) VALUES ('running quickly')")
                rows = conn.execute(
                    "SELECT body FROM t WHERE t MATCH 'run'"
                ).fetchall()
                support[name] = bool(rows)
            finally:
                conn.close()
        except Exception:
            support[name] = False
    return support


def run_doctor(http_check=None):
    """Pre-flight diagnostics for the ``--doctor`` CLI flag.

    Verifies:
      * upstream LLM URL reachability (``CONTEXTCUT_UPSTREAM``)
      * Qdrant reachability (``CONTEXTCUT_QDRANT_HOST`` / ``_PORT``)
      * SQLite FTS5 support (``porter`` + ``trigram`` tokenizers)

    and prints a ready-to-copy OpenAI-compatible client snippet. The exit
    code is driven by the *local* checks (FTS5); remote reachability is
    reported informationally. Returns 0 when the local checks pass.
    """
    http_check = http_check or _doctor_http_reachable

    print("[doctor] ContextCut-PRO preflight diagnostics")

    upstream_ok, upstream_detail = http_check(UPSTREAM)
    print(f"[doctor] upstream LLM  : {'OK' if upstream_ok else 'UNREACHABLE'}"
          f" — {UPSTREAM} ({upstream_detail})")

    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}/"
    qdrant_ok, qdrant_detail = http_check(qdrant_url)
    print(f"[doctor] qdrant        : {'OK' if qdrant_ok else 'UNREACHABLE'}"
          f" — {qdrant_url} ({qdrant_detail})")

    fts5 = _doctor_fts5_support()
    porter_ok = fts5["porter"]
    trigram_ok = fts5["trigram"]
    print(f"[doctor] sqlite fts5   : porter={'OK' if porter_ok else 'MISSING'}"
          f" trigram={'OK' if trigram_ok else 'MISSING'}")

    base_url = f"http://localhost:{DASHBOARD_PORT}/v1"
    print("[doctor] client snippet (copy-paste):")
    print(f"  OPENAI_BASE_URL={base_url}")
    print('  # e.g.  from openai import OpenAI;'
          f' client = OpenAI(base_url="{base_url}", api_key="sk-local")')

    local_ok = porter_ok and trigram_ok
    if local_ok:
        print("[doctor] local checks passed — exit 0")
        return 0
    print("[doctor] local checks FAILED (FTS5 porter/trigram unavailable) — exit 1")
    return 1


# ── Main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if "--doctor" in sys.argv:
        raise SystemExit(run_doctor())

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    load_saved_credentials()

    # Sync .env first so ingest.py reads correct settings
    _sync_env_on_startup()

    if _EMBED_MODE == "voyage" and _VK and _VOYAGE_AVAILABLE:
        print(f"[contextcut] Embedding: Voyage AI (voyage-3)")
    elif _EMBED_MODE == "ollama" and _LOCAL_EMBED:
        print(f"[contextcut] Embedding: Ollama local ({_LOCAL_EMBED})")
    elif _VK and _VOYAGE_AVAILABLE:
        _EMBED_MODE = "voyage"
        print(f"[contextcut] Embedding: Voyage AI (voyage-3)")
    elif _LOCAL_EMBED:
        _EMBED_MODE = "ollama"
        print(f"[contextcut] Embedding: Ollama local ({_LOCAL_EMBED})")
    else:
        print("[contextcut] ERROR: No embedding backend configured")
        raise SystemExit(1)

    ensure_collection_dim()

    _init_db()
    _migrate_json_to_sqlite()
    load_sessions()

    from agent_handler import startup_cleanup as _startup_cleanup
    _startup_cleanup()

    try:
        from scheduler import get_scheduler as _get_scheduler

        _get_scheduler().start()
        print("[contextcut] Scheduler   → SQLite job runner (poll every 15s)")
    except Exception as _sched_exc:
        print(f"[contextcut] Scheduler: failed to start: {_sched_exc}")

    start_proactive_watcher()

    if LICENSE_KEY:
        print("[contextcut] Validating license key...")
        if not validate_license():
            msg = _license_state["message"]
            print(f"ERROR: {msg}")
            if "limit reached" in msg.lower() or "seats" in msg.lower():
                try:
                    if sys.stdin.isatty():
                        answer = (
                            input("\n  Release all license seats and retry? [y/N]: ")
                            .strip()
                            .lower()
                        )
                        should_release = answer in ("y", "yes")
                    else:
                        print(
                            "[contextcut] Non-interactive mode — auto-releasing stale seats..."
                        )
                        should_release = True
                    if should_release:
                        payload = json.dumps({"license_key": LICENSE_KEY}).encode()
                        req = urllib.request.Request(
                            f"{LICENSE_SERVER}/v1/license/reset",
                            data=payload,
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            result = json.loads(resp.read().decode())
                        print(f"[contextcut] {result.get('message', 'Seats reset')}")
                        print("[contextcut] Retrying license validation...")
                        time.sleep(1)
                        if validate_license():
                            print(
                                f"[contextcut] License: {_license_state.get('license_type', '?')} | {_license_state['message']}"
                            )
                            threading.Thread(target=heartbeat_loop, daemon=True).start()
                            print(
                                f"[contextcut] Heartbeat: every {HEARTBEAT_INTERVAL}s | grace: {GRACE_PERIOD}s"
                            )
                        else:
                            print(f"ERROR: {_license_state['message']}")
                            raise SystemExit(1)
                    else:
                        print("Exiting. Release seats manually or wait 30 minutes.")
                        raise SystemExit(1)
                except Exception as e:
                    print(f"ERROR: Failed to release seats: {e}")
                    raise SystemExit(1)
            else:
                raise SystemExit(1)
        else:
            print(
                f"[contextcut] License: {_license_state.get('license_type', '?')} | {_license_state['message']}"
            )
            threading.Thread(target=heartbeat_loop, daemon=True).start()
            print(
                f"[contextcut] Heartbeat: every {HEARTBEAT_INTERVAL}s | grace: {GRACE_PERIOD}s"
            )
    else:
        print("[contextcut] WARNING: No license key set. Set CONTEXTCUT_LICENSE_KEY.")

    # Purge stale Context Mode session databases (> 24h old) on startup.
    try:
        _removed_cm_dbs = cleanup_stale_context_mode_dbs()
        if _removed_cm_dbs:
            print(
                f"[contextcut] Context Mode: removed {_removed_cm_dbs} stale session db(s)"
            )
    except Exception:
        pass

    # Write ready marker so start.sh knows we're initialized
    _READY_FILE = Path(__file__).parent / ".proxy_ready"
    _READY_FILE.write_text("ready\n")

    dash = ReusableHTTPServer((BIND_HOST, DASHBOARD_PORT), DashboardHandler)
    threading.Thread(target=dash.serve_forever, daemon=True).start()

    print(
        f"[contextcut] Dashboard  → http://localhost:{DASHBOARD_PORT}  (Chat + Monitor tabs)"
    )
    print(f"[contextcut] Proxy      → http://127.0.0.1:{LISTEN_PORT} → {UPSTREAM}")
    print(f"[contextcut] Qdrant     → {QDRANT_HOST}:{QDRANT_PORT} / {COLLECTION}")
    print(f"[contextcut] Min score  → {MIN_SCORE}  Top-K → {TOP_K}  CTX → {CTX_LIMIT}")
    print(f"[contextcut] Retries    → {PROXY_RETRIES} (POST, {PROXY_RETRY_BACKOFF}s backoff)")
    print(f"[contextcut] Tokens     → {TOKEN_METHOD}")
    print(
        f"[contextcut] Params     → temp={DEFAULT_TEMP} top_p={DEFAULT_TOP_P} max_tokens={DEFAULT_MAX_TK}"
    )
    if _selected_model:
        print(f"[contextcut] Model      → {_selected_model}")

    ReusableHTTPServer((BIND_HOST, LISTEN_PORT), ProxyHandler).serve_forever()


# ============================================================================
# Ticker resolution (added fix)
# ----------------------------------------------------------------------------
# Deterministic company-name -> stock-ticker resolver. Returns the ticker for
# publicly listed companies and None for private companies (so callers never
# fabricate a symbol). Of the 10-company reference list, exactly 7 are public:
#   FANUC, Epson, ABB Robotics, Intuitive Surgical, Symbotic, Yaskawa, UiPath
# The 3 private ones (KUKA, Automation Anywhere, Anduril) resolve to None.
# ============================================================================

# Canonical primary tickers (public companies). Aliases map to these.
_TICKER_ALIASES = {
    # FANUC - Tokyo Stock Exchange 6954; US OTC ADR FANUY
    "fanuc": "6954.T",
    "fanuc ltd": "6954.T",
    "fanuc corporation": "6954.T",
    "fanuy": "6954.T",
    # Epson (Seiko Epson) - TSE 6724; US OTC ADR SEEPY
    "epson": "6724.T",
    "seiko epson": "6724.T",
    "seiko epson corporation": "6724.T",
    "seepy": "6724.T",
    # ABB Robotics is a division of ABB Ltd - SIX ABBN; NYSE ADR ABBNY
    "abb robotics": "ABBN.SW",
    "abb": "ABBN.SW",
    "abb ltd": "ABBN.SW",
    "abbn": "ABBN.SW",
    "abbn y": "ABBN.SW",
    "abbn y": "ABBN.SW",
    # Intuitive Surgical - NASDAQ ISRG
    "intuitive surgical": "ISRG",
    "isrg": "ISRG",
    # Symbotic - NASDAQ SYM
    "symbotic": "SYM",
    "sym": "SYM",
    # Yaskawa (Yaskawa Electric) - TSE 6501; US OTC ADR YASKY
    "yaskawa": "6501.T",
    "yaskawa electric": "6501.T",
    "yaskawa electric corporation": "6501.T",
    "yasky": "6501.T",
    # UiPath - NYSE PATH
    "uipath": "PATH",
    "path": "PATH",
}

# Explicitly private / unlisted companies -> resolve to None (never a ticker).
_PRIVATE_COMPANIES = {
    "kuka": None,
    "kuka ag": None,
    "kuka robotics": None,
    "automation anywhere": None,
    "automation anywhere inc": None,
    "anduril": None,
    "anduril industries": None,
}


def _normalize_company_name(name):
    """Lowercase, strip punctuation/whitespace for alias lookup."""
    if not name:
        return ""
    s = str(name).strip().lower()
    for ch in (".", ",", "(", ")", "'", '"'):
        s = s.replace(ch, " ")
    return " ".join(s.split())


def resolve_ticker(company_name):
    """Return the stock ticker for a company name, or None if private/unknown.

    Public reference companies resolve to their primary ticker; private
    companies (KUKA, Automation Anywhere, Anduril) resolve to None so callers
    never invent a symbol.
    """
    key = _normalize_company_name(company_name)
    if not key:
        return None
    if key in _TICKER_ALIASES:
        return _TICKER_ALIASES[key]
    if key in _PRIVATE_COMPANIES:
        return None
    # Substring fallback for names like "ABB Robotics Corporation".
    for alias, ticker in _TICKER_ALIASES.items():
        if alias and alias in key:
            return ticker
    for alias in _PRIVATE_COMPANIES:
        if alias and alias in key:
            return None
    return None


def find_tickers(company_names):
    """Resolve a list of company names to (name, ticker) pairs.

    Returns a dict {name: ticker_or_None}. Ticker is None for private or
    unrecognized companies.
    """
    return {name: resolve_ticker(name) for name in company_names}
