"""
jepa_protocol.py — JEPA-inspired multimodal front-door filter and cross-modal latent index.

Decoder-free by default:
- images are encoded into a shared latent space via a sidecar (JEPA_EMBED_URL)
- near-duplicate visual state is collapsed at the front door (no VLM, no Qdrant write)
- novel images are indexed into a dedicated Qdrant collection (decoded=False)
- VLM/OCR decoding runs lazily, only for high-similarity query hits

All heavy operations degrade safely when the sidecar/Qdrant/Ollama are unavailable so
existing text-only flows remain unaffected.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Config (env-overridable, safe defaults)
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


JEPA_ENABLED = _env_bool("JEPA_ENABLED", True)
JEPA_EMBED_URL = os.getenv("JEPA_EMBED_URL", "http://192.168.137.1:8190/v1/embed").strip()
JEPA_QDRANT_COLLECTION = os.getenv("JEPA_QDRANT_COLLECTION", "contextcut_mm_latent").strip() or "contextcut_mm_latent"
JEPA_VECTOR_DIM = _env_int("JEPA_VECTOR_DIM", 768)
JEPA_DELTA_THRESHOLD = _env_float("JEPA_DELTA_THRESHOLD", 0.06)
JEPA_DECODE_SCORE_THRESHOLD = _env_float("JEPA_DECODE_SCORE_THRESHOLD", 0.15)
JEPA_LAZY_VLM_MODEL = os.getenv("JEPA_LAZY_VLM_MODEL", "qwen3.5:27b").strip() or "qwen3.5:27b"

# Minimum raw image payload size (bytes) before JEPA front-door applies.
JEPA_MIN_IMAGE_BYTES = _env_int("JEPA_MIN_IMAGE_BYTES", 2048)

# Artifact storage (raw bytes on disk, never in prompt/SQLite).
JEPA_ARTIFACT_DIR = Path(
    os.getenv("JEPA_ARTIFACT_DIR", str(Path.home() / "contextcut" / "artifacts" / "mm"))
).expanduser()

# Sidecar timeout (seconds). Keep short so a missing sidecar fails open fast.
JEPA_EMBED_TIMEOUT = _env_float("JEPA_EMBED_TIMEOUT", 8.0)
JEPA_DECODE_TIMEOUT = _env_float("JEPA_DECODE_TIMEOUT", 120.0)

# ---------------------------------------------------------------------------
# Runtime state / stats
# ---------------------------------------------------------------------------

_stats_lock = threading.Lock()
_stats = {
    "filtered_duplicates": 0,
    "indexed_latents": 0,
    "lazy_decodes_triggered": 0,
    "cache_hits": 0,
    "decode_failures": 0,
    "sidecar_errors": 0,
    "last_sidecar_ok_ts": None,
    "last_sidecar_error": None,
    "embed_calls_ok": 0,
    "embed_latency_ms_total": 0.0,
    "avg_embed_latency_ms": None,
}

# Per-session previous visual latent for delta filtering.
_session_last_vector: dict[str, list[float]] = {}
_session_lock = threading.Lock()

_collection_ready = False
_collection_lock = threading.Lock()


def _stat_inc(key: str, n: int = 1) -> None:
    with _stats_lock:
        _stats[key] = int(_stats.get(key, 0)) + n


def _stat_set(key: str, value: Any) -> None:
    with _stats_lock:
        _stats[key] = value


def _record_embed_latency(elapsed_ms: float) -> None:
    """Track a rolling average embed latency in milliseconds."""
    with _stats_lock:
        _stats["embed_calls_ok"] = int(_stats.get("embed_calls_ok", 0)) + 1
        _stats["embed_latency_ms_total"] = float(_stats.get("embed_latency_ms_total", 0.0)) + elapsed_ms
        n = int(_stats["embed_calls_ok"])
        _stats["avg_embed_latency_ms"] = round(float(_stats["embed_latency_ms_total"]) / n, 2)


def get_stats() -> dict[str, Any]:
    with _stats_lock:
        out = dict(_stats)
    out.update(
        {
            "enabled": JEPA_ENABLED,
            "embed_url": JEPA_EMBED_URL,
            "collection": JEPA_QDRANT_COLLECTION,
            "vector_dim": JEPA_VECTOR_DIM,
            "delta_threshold": JEPA_DELTA_THRESHOLD,
            "decode_score_threshold": JEPA_DECODE_SCORE_THRESHOLD,
            "lazy_vlm_model": JEPA_LAZY_VLM_MODEL,
            "artifact_dir": str(JEPA_ARTIFACT_DIR),
            "sidecar_healthy": sidecar_healthy(),
        }
    )
    return out


def reset_runtime_state() -> None:
    """Test/helper: reset in-memory stats and session vectors."""
    global _collection_ready
    with _stats_lock:
        _stats.update(
            {
                "filtered_duplicates": 0,
                "indexed_latents": 0,
                "lazy_decodes_triggered": 0,
                "cache_hits": 0,
                "decode_failures": 0,
                "sidecar_errors": 0,
                "last_sidecar_ok_ts": None,
                "last_sidecar_error": None,
                "embed_calls_ok": 0,
                "embed_latency_ms_total": 0.0,
                "avg_embed_latency_ms": None,
            }
        )
    with _session_lock:
        _session_last_vector.clear()
    with _collection_lock:
        _collection_ready = False


# ---------------------------------------------------------------------------
# Math / helpers
# ---------------------------------------------------------------------------

def _l2_normalize(vec: list[float]) -> list[float]:
    norm = sum(x * x for x in vec) ** 0.5
    if norm <= 0:
        return vec
    return [x / norm for x in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    # assume normalized, but be defensive
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _guess_ext(mime: str | None, raw: bytes) -> str:
    m = (mime or "").lower().strip()
    if "png" in m:
        return "png"
    if "jpeg" in m or "jpg" in m:
        return "jpg"
    if "gif" in m:
        return "gif"
    if "webp" in m:
        return "webp"
    if "bmp" in m:
        return "bmp"
    # magic sniff
    if raw.startswith(b"\x89PNG"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw.startswith(b"GIF8"):
        return "gif"
    if raw.startswith(b"RIFF") and b"WEBP" in raw[:16]:
        return "webp"
    return "bin"


_DATA_URL_RE = re.compile(
    r"^data:(?P<mime>[-\w.+/]+)?(?:;(?P<params>[^,]*))?,(?P<data>.*)$",
    re.DOTALL,
)


def decode_image_payload(value: Any) -> tuple[bytes | None, str | None]:
    """Return (raw_bytes, mime) from a data URL, raw base64, or bytes."""
    if value is None:
        return None, None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return (raw, None) if raw else (None, None)
    if not isinstance(value, str):
        return None, None
    s = value.strip()
    if not s:
        return None, None
    m = _DATA_URL_RE.match(s)
    if m:
        mime = m.group("mime") or "application/octet-stream"
        params = (m.group("params") or "").lower()
        data = m.group("data") or ""
        if "base64" in params:
            try:
                return base64.b64decode(data, validate=False), mime
            except Exception:
                return None, mime
        # URL-encoded data URL payload (rare for images)
        try:
            return urllib.request.unquote_to_bytes(data), mime
        except Exception:
            return None, mime
    # Heuristic: plain base64 blob (no data: prefix)
    if len(s) >= 256 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", s):
        try:
            raw = base64.b64decode(s, validate=False)
            if len(raw) >= 64:
                return raw, None
        except Exception:
            return None, None
    return None, None

# ---------------------------------------------------------------------------
# Sidecar client (decoder-free latent encoder)
# ---------------------------------------------------------------------------

class JepaSidecarUnavailable(RuntimeError):
    pass


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("sidecar response was not a JSON object")
    return data


def _sidecar_embed(payload: dict[str, Any]) -> list[float] | None:
    if not JEPA_ENABLED:
        return None
    _t0 = time.monotonic()
    try:
        data = _post_json(JEPA_EMBED_URL, payload, timeout=JEPA_EMBED_TIMEOUT)
    except Exception as e:
        _stat_inc("sidecar_errors")
        _stat_set("last_sidecar_error", f"{type(e).__name__}: {e}")
        return None
    vec = data.get("vector") or data.get("embedding")
    if not isinstance(vec, list) or not vec:
        _stat_inc("sidecar_errors")
        _stat_set("last_sidecar_error", "missing vector")
        return None
    try:
        out = [float(x) for x in vec]
    except Exception:
        _stat_inc("sidecar_errors")
        _stat_set("last_sidecar_error", "non-numeric vector")
        return None
    if JEPA_VECTOR_DIM > 0 and len(out) != JEPA_VECTOR_DIM:
        # Accept but warn via stat; keep going so config mismatch is observable.
        _stat_set("last_sidecar_error", f"dim mismatch: got {len(out)} expected {JEPA_VECTOR_DIM}")
        # don't hard-fail; normalize what we got
    out = _l2_normalize(out)
    _record_embed_latency((time.monotonic() - _t0) * 1000.0)
    _stat_set("last_sidecar_ok_ts", time.time())
    _stat_set("last_sidecar_error", None)
    return out


def encode_image_latent(image_b64: str | bytes, *, mime: str | None = None) -> list[float] | None:
    """Return an L2-normalized latent vector for an image, or None on failure."""
    if isinstance(image_b64, (bytes, bytearray)):
        b64 = base64.b64encode(bytes(image_b64)).decode("ascii")
    else:
        b64 = str(image_b64)
        # accept data URLs by stripping prefix
        m = _DATA_URL_RE.match(b64.strip())
        if m:
            mime = mime or m.group("mime")
            b64 = (m.group("data") or "").strip()
    payload: dict[str, Any] = {"image_b64": b64}
    if mime:
        payload["mime"] = mime
    return _sidecar_embed(payload)


def encode_text_latent(text: str) -> list[float] | None:
    """Return an L2-normalized latent vector for text, or None on failure."""
    t = (text or "").strip()
    if not t:
        return None
    return _sidecar_embed({"text": t})


def sidecar_healthy(timeout: float = 2.0) -> bool:
    """Cheap health probe; does not mutate stats except on success timestamp."""
    if not JEPA_ENABLED:
        return False
    # Derive health URL from embed URL.
    base = JEPA_EMBED_URL
    if base.endswith("/v1/embed"):
        health = base[: -len("/v1/embed")] + "/health"
    else:
        health = base.rsplit("/", 1)[0] + "/health"
    try:
        req = urllib.request.Request(health, method="GET")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
        if ok:
            _stat_set("last_sidecar_ok_ts", time.time())
        return ok
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Front-door semantic delta filter
# ---------------------------------------------------------------------------

def check_semantic_delta(image_bytes: bytes, session_id: str, *, mime: str | None = None) -> dict[str, Any]:
    """Compare image to previous visual state for *session_id*.

    Returns dict: {changed, delta, vector, reason}.
    Fails open (changed=True) when sidecar unavailable.
    """
    if not JEPA_ENABLED:
        return {"changed": True, "delta": None, "vector": None, "reason": "disabled"}
    if not image_bytes:
        return {"changed": True, "delta": None, "vector": None, "reason": "empty"}
    vec = encode_image_latent(image_bytes, mime=mime)
    if vec is None:
        return {"changed": True, "delta": None, "vector": None, "reason": "sidecar_unavailable"}
    sid = session_id or "_default"
    with _session_lock:
        prev = _session_last_vector.get(sid)
        if prev is None:
            _session_last_vector[sid] = vec
            return {"changed": True, "delta": None, "vector": vec, "reason": "no_previous"}
        sim = cosine_similarity(vec, prev)
        delta = 1.0 - sim
        changed = delta >= JEPA_DELTA_THRESHOLD
        if changed:
            _session_last_vector[sid] = vec
    if not changed:
        _stat_inc("filtered_duplicates")
    return {"changed": changed, "delta": round(delta, 6), "vector": vec, "reason": "ok"}

# ---------------------------------------------------------------------------
# Qdrant cross-modal latent index
# ---------------------------------------------------------------------------

def _get_qdrant_client():
    # Local import to avoid hard dependency at module import time in odd contexts.
    from qdrant_client import QdrantClient

    host = os.getenv("CONTEXTCUT_QDRANT_HOST", "localhost")
    port = int(os.getenv("CONTEXTCUT_QDRANT_PORT", "6333"))
    return QdrantClient(host=host, port=port)


def ensure_collection(client=None) -> bool:
    """Ensure the JEPA latent collection exists. Returns True on success."""
    global _collection_ready
    if not JEPA_ENABLED:
        return False
    with _collection_lock:
        if _collection_ready and client is None:
            return True
        try:
            from qdrant_client.models import Distance, VectorParams

            qc = client or _get_qdrant_client()
            existing = {c.name for c in qc.get_collections().collections}
            if JEPA_QDRANT_COLLECTION not in existing:
                qc.create_collection(
                    collection_name=JEPA_QDRANT_COLLECTION,
                    vectors_config=VectorParams(size=JEPA_VECTOR_DIM, distance=Distance.COSINE),
                )
            _collection_ready = True
            return True
        except Exception as e:
            _stat_set("last_sidecar_error", f"qdrant_collection: {type(e).__name__}: {e}")
            return False


def _artifact_path_for(artifact_id: str, ext: str) -> Path:
    safe_ext = re.sub(r"[^a-zA-Z0-9]", "", ext)[:8] or "bin"
    return JEPA_ARTIFACT_DIR / f"{artifact_id}.{safe_ext}"


def save_artifact(image_bytes: bytes, *, mime: str | None = None) -> dict[str, str]:
    """Persist raw bytes to disk. Returns {artifact_id, artifact_path, ext, sha256}."""
    JEPA_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    sha = _sha256_bytes(image_bytes)
    ext = _guess_ext(mime, image_bytes)
    artifact_id = sha  # content-addressed
    path = _artifact_path_for(artifact_id, ext)
    if not path.exists():
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(image_bytes)
        tmp.replace(path)
    return {"artifact_id": artifact_id, "artifact_path": str(path), "ext": ext, "sha256": sha}


def index_visual_artifact(
    image_bytes: bytes,
    *,
    session_id: str = "",
    source_tool: str = "",
    mime: str | None = None,
    vector: list[float] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Save artifact + upsert latent into Qdrant. Returns index record or None.

    The stored Qdrant payload never contains raw image bytes/base64.
    """
    if not JEPA_ENABLED:
        return None
    if not image_bytes:
        return None
    vec = vector or encode_image_latent(image_bytes, mime=mime)
    if vec is None:
        return None
    artifact = save_artifact(image_bytes, mime=mime)
    if not ensure_collection():
        # Still saved artifact to disk; return record so caller can replace prompt.
        return {**artifact, "indexed": False, "reason": "qdrant_unavailable", "vector": None}

    point_id = artifact["artifact_id"][:32]  # stable, valid UUID-less point id via unsigned int fallback
    # Qdrant accepts unsigned ints or UUIDs; use a deterministic UUID from sha256.
    point_uuid = _sha256_to_uuid(artifact["sha256"])
    payload = {
        "artifact_id": artifact["artifact_id"],
        "artifact_path": artifact["artifact_path"],
        "session_id": session_id or "",
        "source_tool": source_tool or "",
        "timestamp": time.time(),
        "mime": mime or "",
        "byte_len": len(image_bytes),
        "decoded_text": None,
        "decoded": False,
    }
    if metadata:
        # Only JSON-safe scalar metadata
        for k, v in metadata.items():
            if k in payload:
                continue
            if isinstance(v, (str, int, float, bool)) or v is None:
                payload[k] = v

    try:
        from qdrant_client.models import PointStruct

        qc = _get_qdrant_client()
        qc.upsert(
            collection_name=JEPA_QDRANT_COLLECTION,
            points=[PointStruct(id=point_uuid, vector=vec, payload=payload)],
            wait=True,
        )
        _stat_inc("indexed_latents")
        return {**artifact, "indexed": True, "point_id": point_uuid, "decoded": False}
    except Exception as e:
        _stat_set("last_sidecar_error", f"qdrant_upsert: {type(e).__name__}: {e}")
        return {**artifact, "indexed": False, "reason": f"qdrant_upsert_error:{type(e).__name__}"}


def _sha256_to_uuid(sha256_hex: str) -> str:
    # Format first 32 hex chars as UUID (stable, deterministic).
    h = (sha256_hex or "0" * 64).lower().ljust(32, "0")[:32]
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


_JEPA_ARTIFACT_PATH_RE = re.compile(
    r"(?:https?://[^\s'\"<>]+)?/api/jepa/artifact/[a-zA-Z0-9_-]+"
)


def artifact_link(artifact_id: str) -> str:
    """Canonical same-origin relative link for a JEPA artifact."""
    return f"/api/jepa/artifact/{_sha256_to_uuid(artifact_id)}"


def canonical_jepa_artifact_url(raw: str) -> str:
    """Normalize any artifact URL (relative or full-origin) to a same-origin
    relative /api/jepa/artifact/<id> path so browser cookies attach reliably."""
    m = _JEPA_ARTIFACT_PATH_RE.search(str(raw or ""))
    if not m:
        return ""
    tail = m.group(0).split("/api/jepa/artifact/", 1)[1].strip("/")
    return f"/api/jepa/artifact/{tail}" if tail else ""


def strip_jepa_visual_brackets(text: str) -> str:
    """Remove stray ``jepa_visual]`` bracket artifacts from displayed text."""
    return re.sub(r"jepa_visual[\]\[]*", "", str(text or ""))

# ---------------------------------------------------------------------------
# Lazy on-demand VLM/OCR decode
# ---------------------------------------------------------------------------

def _qdrant_payload_update(point_id: str, payload: dict[str, Any]) -> bool:
    try:
        qc = _get_qdrant_client()
        qc.set_payload(collection_name=JEPA_QDRANT_COLLECTION, payload=payload, points=[point_id], wait=True)
        return True
    except Exception:
        return False


def _read_image_as_data_url(path: str) -> str | None:
    try:
        raw = Path(path).read_bytes()
    except Exception:
        return None
    mime = "image/png"
    ext = Path(path).suffix.lower().lstrip(".")
    if ext in {"jpg", "jpeg"}:
        mime = "image/jpeg"
    elif ext == "webp":
        mime = "image/webp"
    elif ext == "gif":
        mime = "image/gif"
    elif ext == "bmp":
        mime = "image/bmp"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _decode_with_ollama(image_path: str, *, model: str | None = None, upstream: str | None = None) -> str | None:
    """Run a single lazy VLM/OCR pass via Ollama chat/generate-compatible endpoint."""
    model = (model or JEPA_LAZY_VLM_MODEL).strip()
    upstream = (upstream or os.getenv("CONTEXTCUT_UPSTREAM", "http://localhost:11434")).rstrip("/")
    data_url = _read_image_as_data_url(image_path)
    if not data_url:
        return None

    prompt = (
        "Extract the useful visual state from this screenshot/image for later retrieval. "
        "Return concise plain text only. Include: UI/screen type, key visible labels, "
        "errors/warnings, numeric values, and any actionable state. No speculation."
    )
    # Prefer /api/chat (Ollama native) for multimodal; fall back to /api/generate.
    chat_body = {
        "model": model,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": prompt,
                "images": [data_url.split(",", 1)[1] if "," in data_url else data_url],
            }
        ],
    }
    try:
        raw = json.dumps(chat_body).encode("utf-8")
        req = urllib.request.Request(f"{upstream}/api/chat", data=raw, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=JEPA_DECODE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        msg = (data.get("message") or {})
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    except Exception:
        pass

    # Fallback: /api/generate
    gen_body = {
        "model": model,
        "stream": False,
        "prompt": prompt,
        "images": [data_url.split(",", 1)[1] if "," in data_url else data_url],
    }
    try:
        raw = json.dumps(gen_body).encode("utf-8")
        req = urllib.request.Request(f"{upstream}/api/generate", data=raw, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=JEPA_DECODE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = data.get("response")
        if isinstance(content, str) and content.strip():
            return content.strip()
    except Exception:
        return None
    return None


def retrieve_and_lazy_decode(
    query: str,
    *,
    session_id: str | None = None,
    top_k: int = 3,
    score_threshold: float | None = None,
    upstream: str | None = None,
    decode_model: str | None = None,
    qdrant_client=None,
) -> list[dict[str, Any]]:
    """Search latent index by query; lazily decode high-scoring hits.

    Returns list of hit dicts: {artifact_id, score, decoded_text, decoded, cache_hit, artifact_path}.
    Only hits >= threshold are decoded/returned as decoded context.
    """
    if not JEPA_ENABLED:
        return []
    q = (query or "").strip()
    if not q:
        return []
    threshold = JEPA_DECODE_SCORE_THRESHOLD if score_threshold is None else float(score_threshold)
    qvec = encode_text_latent(q)
    if qvec is None:
        return []
    if not ensure_collection(qdrant_client):
        return []
    try:
        qc = qdrant_client or _get_qdrant_client()
        # Prefer query_points (qdrant-client >=1.10); fallback to search.
        hits = []
        if hasattr(qc, "query_points"):
            resp = qc.query_points(
                collection_name=JEPA_QDRANT_COLLECTION,
                query=qvec,
                limit=max(1, top_k),
                with_payload=True,
                with_vectors=False,
            )
            hits = list(getattr(resp, "points", []) or [])
        else:
            hits = list(
                qc.search(
                    collection_name=JEPA_QDRANT_COLLECTION,
                    query_vector=qvec,
                    limit=max(1, top_k),
                    with_payload=True,
                    with_vectors=False,
                )
                or []
            )
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for h in hits:
        score = float(getattr(h, "score", 0.0) or 0.0)
        payload = dict(getattr(h, "payload", None) or {})
        if session_id and payload.get("session_id") and payload.get("session_id") != session_id:
            # keep cross-session hits? No: prefer session isolation by default.
            # Still allow if caller passed no session.
            pass
        if score < threshold:
            continue
        artifact_id = str(payload.get("artifact_id") or "")
        artifact_path = str(payload.get("artifact_path") or "")
        decoded = bool(payload.get("decoded"))
        decoded_text = payload.get("decoded_text")
        cache_hit = False
        if decoded and isinstance(decoded_text, str) and decoded_text.strip():
            cache_hit = True
            _stat_inc("cache_hits")
        else:
            _stat_inc("lazy_decodes_triggered")
            decoded_text = _decode_with_ollama(
                artifact_path,
                model=decode_model,
                upstream=upstream,
            )
            if decoded_text:
                decoded = True
                point_id = str(getattr(h, "id", "") or "")
                if point_id:
                    _qdrant_payload_update(point_id, {"decoded": True, "decoded_text": decoded_text, "decoded_at": time.time()})
            else:
                _stat_inc("decode_failures")
                decoded = False
                decoded_text = None
        out.append(
            {
                "artifact_id": artifact_id,
                "artifact_path": artifact_path,
                "score": round(score, 4),
                "decoded": decoded,
                "decoded_text": decoded_text,
                "cache_hit": cache_hit,
                "source_tool": payload.get("source_tool", ""),
                "timestamp": payload.get("timestamp"),
            }
        )
    return out


def format_visual_recall_block(hits: list[dict[str, Any]]) -> str:
    """Format decoded visual hits for injection into prompt context."""
    lines: list[str] = []
    for hit in hits or []:
        aid = hit.get("artifact_id", "?")
        score = hit.get("score", 0.0)
        cached = "cache" if hit.get("cache_hit") else "lazy-decoded"
        text = hit.get("decoded_text")
        link = artifact_link(aid)
        if isinstance(text, str) and text.strip():
            # keep each block bounded
            body = text.strip()
            if len(body) > 1200:
                body = body[:1200] + "\n[...truncated...]"
            lines.append(f"[Visual recall {aid[:12]} score={score} {cached}]\n{body}\nImage: {link}")
        else:
            lines.append(f"[Visual recall {aid[:12]} score={score} {cached}]\n(no decoded text)\nImage: {link}")
    if not lines:
        return ""
    inner = (
        "## Visual memory recall (JEPA, lazy-decoded)\n"
        "When referencing a recalled image, include its exact `Image: /api/jepa/artifact/...` line in your reply.\n\n"
        + "\n\n---\n\n".join(lines)
    )
    return "<session_recall source=\"jepa_visual\">\n" + inner + "\n</session_recall>"

# ---------------------------------------------------------------------------
# Message interception (proxy front door)
# ---------------------------------------------------------------------------

_IMAGE_B64_KEYS = {"b64_json", "image_b64", "image_base64", "base64"}
_IMAGE_URL_KEYS = {"image_url", "url"}
_TOOL_IMAGE_KEYS = {"screenshot", "image", "image_data", "image_bytes"}


def _looks_like_image_data_url(value: str) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith("data:image/")


def _extract_image_from_part(part: Any) -> tuple[bytes | None, str | None]:
    """Extract image bytes from an OpenAI/Ollama-style message part."""
    if not isinstance(part, dict):
        # plain data URL string?
        if isinstance(part, str) and _looks_like_image_data_url(part):
            return decode_image_payload(part)
        return None, None
    ptype = str(part.get("type") or "").lower()

    # OpenAI: {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}
    if ptype in {"image_url", "input_image"}:
        iu = part.get("image_url")
        if isinstance(iu, dict):
            url = iu.get("url")
            if isinstance(url, str):
                b, m = decode_image_payload(url)
                if b:
                    return b, m
        if isinstance(iu, str):
            b, m = decode_image_payload(iu)
            if b:
                return b, m

    # OpenAI: {"type":"image","image":{"b64_json":"..."}}
    if ptype in {"image", "input_image"}:
        img = part.get("image")
        if isinstance(img, dict):
            for k in ("b64_json", "base64", "data"):
                v = img.get(k)
                if isinstance(v, str) and v.strip():
                    # may be raw b64 or data URL
                    b, m = decode_image_payload(v)
                    if b:
                        return b, m or img.get("mime")
        for k in ("b64_json", "image_b64", "data"):
            v = part.get(k)
            if isinstance(v, str) and v.strip():
                b, m = decode_image_payload(v)
                if b:
                    return b, m

    # Generic dict with data URL-ish value
    for k in ("url", "data", "image", "image_data"):
        v = part.get(k)
        if isinstance(v, str) and _looks_like_image_data_url(v):
            b, m = decode_image_payload(v)
            if b:
                return b, m

    # Tool-result-ish: raw base64 field
    for k in ("screenshot_b64", "image_b64", "image_base64"):
        v = part.get(k)
        if isinstance(v, str) and len(v) > 256:
            b, m = decode_image_payload(v)
            if b:
                return b, m

    return None, None


def _extract_image_from_message_content(content: Any) -> list[tuple[int | None, bytes, str | None]]:
    """Return list of (index, bytes, mime) for images inside message content."""
    found: list[tuple[int | None, bytes, str | None]] = []
    if isinstance(content, str):
        # Whole content is a data URL (rare)
        if _looks_like_image_data_url(content):
            b, m = decode_image_payload(content)
            if b:
                found.append((None, b, m))
        return found
    if isinstance(content, list):
        for i, part in enumerate(content):
            b, m = _extract_image_from_part(part)
            if b:
                found.append((i, b, m))
    return found


def _make_stub(delta: float | None, artifact_id: str | None = None) -> str:
    if artifact_id:
        return f"[Visual Artifact indexed: {artifact_id} | lazy-decode armed]"
    d = 0.0 if delta is None else float(delta)
    return f"[JEPA Filter: No semantic state change from prior turn (delta={d:.4f})]"


def _replace_image_in_content(content: Any, index: int | None, stub: str) -> Any:
    """Replace an image-bearing part with a compact text stub."""
    if index is None:
        return stub
    if not isinstance(content, list):
        return stub
    new_content = list(content)
    if 0 <= index < len(new_content):
        part = new_content[index]
        # Preserve any adjacent text in the same part when possible.
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                new_content[index] = {"type": "text", "text": text + "\n" + stub}
            else:
                new_content[index] = {"type": "text", "text": stub}
        else:
            new_content[index] = {"type": "text", "text": stub}
    # drop empty text parts
    compact: list[Any] = []
    for p in new_content:
        if isinstance(p, dict) and p.get("type") == "text":
            t = p.get("text", "")
            if isinstance(t, str) and not t.strip():
                continue
        compact.append(p)
    return compact if compact else stub


def process_messages_for_jepa(
    messages: list[dict[str, Any]],
    *,
    session_id: str = "",
    source: str = "chat",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Front-door interception for multimodal image payloads.

    Returns (new_messages, report).
    Never raises; on errors it leaves the original message unchanged.
    """
    report = {"enabled": JEPA_ENABLED, "images_seen": 0, "filtered": 0, "indexed": 0, "errors": 0}
    if not JEPA_ENABLED or not isinstance(messages, list):
        return messages, report

    out: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        role = str(msg.get("role") or "")
        if role not in {"user", "tool"}:
            out.append(msg)
            continue
        content = msg.get("content")
        images = _extract_image_from_message_content(content)
        if not images:
            out.append(msg)
            continue

        new_msg = dict(msg)
        new_content = content
        # process in reverse order so indices remain valid
        for idx, img_bytes, mime in sorted(images, key=lambda x: (-1 if x[0] is None else x[0]), reverse=True):
            report["images_seen"] += 1
            if len(img_bytes) < JEPA_MIN_IMAGE_BYTES:
                continue
            try:
                delta_res = check_semantic_delta(img_bytes, session_id, mime=mime)
                if not delta_res.get("changed", True) and delta_res.get("reason") == "ok":
                    report["filtered"] += 1
                    new_content = _replace_image_in_content(new_content, idx, _make_stub(delta_res.get("delta")))
                    continue
                rec = index_visual_artifact(
                    img_bytes,
                    session_id=session_id,
                    source_tool=f"{source}:{role}",
                    mime=mime,
                    vector=delta_res.get("vector"),
                )
                if rec and rec.get("artifact_id"):
                    report["indexed"] += 1
                    new_content = _replace_image_in_content(new_content, idx, _make_stub(None, artifact_id=rec["artifact_id"]))
                else:
                    # sidecar/index unavailable: fail open by leaving original content
                    report["errors"] += 1
            except Exception:
                report["errors"] += 1
                # fail open for this image
        new_msg["content"] = new_content
        out.append(new_msg)
    return out, report
