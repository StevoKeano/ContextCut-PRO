"""
tile_gate.py — server-side document tiling + per-session forensic watermarking.

Renders 512x512 PDF tile clips (150 DPI) on demand, burns a diagonal
low-opacity forensic watermark into each tile, and gates every request
behind short-lived (15s) HS256 JWT leases with an append-only SQLite
audit trail.

Env vars:
    CC_VAULT_DIR       document vault root (default /var/lib/contextcut/vault)
    CC_AUDIT_DB         SQLite audit log path (default /var/lib/contextcut/lease_audit.db)
    CC_LEASE_SECRET     JWT signing secret (random per-process if unset)
    CC_TILE_GATE_PORT   bind port (default 8790, host pinned to 127.0.0.1)
"""

from __future__ import annotations
from contextlib import asynccontextmanager

import hashlib
import os
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import fitz  # PyMuPDF
import jwt
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image, ImageDraw, ImageFont

import ownership_ledger

LEASE_TTL = 15
MAX_LEASE_TTL = 3600
LEASE_READ_SCOPES = frozenset({"read", "lease"})
TILE_PX = 512
TILE_DPI = 150
WATERMARK_ALPHA = 41  # ~16% of 255


@asynccontextmanager
async def _tile_gate_lifespan(_app: FastAPI):
    _REVOKED_SIDS.clear()
    _REVOKED_SIDS.update(_load_active_revoked_sessions(_revoked_db_path()))
    yield

app = FastAPI(title="tile_gate", lifespan=_tile_gate_lifespan)

_REVOKED_SIDS: set[str] = set()
import datetime as _rev_dt
REVOCATION_GRACE_SECONDS = 300

def _revoked_db_path() -> str:
    return os.environ.get("CC_AUDIT_DB", "/var/lib/contextcut/lease_audit.db")

def _init_revoked_sessions_db(db_path: str) -> None:
    with sqlite3.connect(db_path, timeout=5.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS revoked_sessions (
                session_id      TEXT PRIMARY KEY,
                doc_id          TEXT NOT NULL,
                sub             TEXT NOT NULL,
                revoked_at      TEXT NOT NULL,
                expires_at_utc  TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_revoked_sessions_exp
            ON revoked_sessions(expires_at_utc)
        """)

def _prune_expired_revocations(db_path: str) -> int:
    now_iso = _rev_dt.datetime.now(_rev_dt.timezone.utc).isoformat()
    with sqlite3.connect(db_path, timeout=5.0) as conn:
        cur = conn.execute(
            "DELETE FROM revoked_sessions WHERE expires_at_utc <= ?",
            (now_iso,),
        )
        return cur.rowcount

def _load_active_revoked_sessions(db_path: str) -> set[str]:
    _init_revoked_sessions_db(db_path)
    _prune_expired_revocations(db_path)
    now_iso = _rev_dt.datetime.now(_rev_dt.timezone.utc).isoformat()
    with sqlite3.connect(db_path, timeout=5.0) as conn:
        rows = conn.execute(
            "SELECT session_id FROM revoked_sessions WHERE expires_at_utc > ?",
            (now_iso,),
        ).fetchall()
    return {r[0] for r in rows if r and r[0]}

def _persist_revoked_session(session_id: str, doc_id: str, sub: str, exp_unix: int) -> None:
    db_path = _revoked_db_path()
    _init_revoked_sessions_db(db_path)
    now_dt = _rev_dt.datetime.now(_rev_dt.timezone.utc)
    exp_dt = (
        _rev_dt.datetime.fromtimestamp(exp_unix + REVOCATION_GRACE_SECONDS, tz=_rev_dt.timezone.utc)
        if exp_unix > 0
        else now_dt + _rev_dt.timedelta(seconds=REVOCATION_GRACE_SECONDS)
    )
    with sqlite3.connect(db_path, timeout=5.0) as conn:
        conn.execute("""
            INSERT OR IGNORE INTO revoked_sessions
                (session_id, doc_id, sub, revoked_at, expires_at_utc)
            VALUES (?, ?, ?, ?, ?)
        """, (session_id, doc_id, sub, now_dt.isoformat(), exp_dt.isoformat()))
    _REVOKED_SIDS.add(session_id)


def _vault_dir() -> Path:
    p = Path(os.environ.get("CC_VAULT_DIR", "/var/lib/contextcut/vault"))
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def _audit_db() -> Path:
    p = Path(os.environ.get("CC_AUDIT_DB", "/var/lib/contextcut/lease_audit.db"))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


_DEFAULT_SECRET = secrets.token_hex(32)

def _secret() -> str:
    return os.environ.get("CC_LEASE_SECRET") or _DEFAULT_SECRET


def _audit(event: str, session_id: str, user_id: str, doc_id: str,
           tile_ref: str = "", auth_mode: str | None = None) -> None:
    con = sqlite3.connect(_audit_db())
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS lease_log("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, session_id TEXT, "
            "user_id TEXT, doc_id TEXT, tile_ref TEXT, ts_utc TEXT)"
        )
        try:
            con.execute("ALTER TABLE lease_log ADD COLUMN auth_mode TEXT")
        except sqlite3.OperationalError:
            pass
        con.execute(
            "INSERT INTO lease_log(event, session_id, user_id, doc_id, tile_ref, "
            "auth_mode, ts_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (event, session_id, user_id, doc_id, tile_ref, auth_mode,
             datetime.now(timezone.utc).isoformat()),
        )
        con.commit()
    finally:
        con.close()


def _audit_events(session_id: str | None = None) -> list[tuple]:
    con = sqlite3.connect(_audit_db())
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS lease_log("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, session_id TEXT, "
            "user_id TEXT, doc_id TEXT, tile_ref TEXT, ts_utc TEXT)"
        )
        if session_id is None:
            cur = con.execute("SELECT event, session_id, user_id, doc_id, tile_ref, ts_utc FROM lease_log")
        else:
            cur = con.execute(
                "SELECT event, session_id, user_id, doc_id, tile_ref, ts_utc "
                "FROM lease_log WHERE session_id = ?",
                (session_id,),
            )
        return cur.fetchall()
    finally:
        con.close()


def _resolve_doc(doc_id: str) -> Path | None:
    """Containment-checked vault lookup. Returns None on traversal or missing file."""
    vault = _vault_dir().resolve()
    candidate = (vault / doc_id).resolve()
    if candidate.parent != vault and vault not in candidate.parents:
        return None
    if not candidate.is_file():
        return None
    return candidate


# ---------------------------------------------------------------------------
# UUID-based flat vault storage (vault_docs metadata in the audit DB)
# ---------------------------------------------------------------------------

def _vault_docs_connect() -> sqlite3.Connection:
    con = sqlite3.connect(_audit_db())
    con.execute(
        "CREATE TABLE IF NOT EXISTS vault_docs("
        "doc_id TEXT PRIMARY KEY, owner_pubkey TEXT NOT NULL, "
        "original_name TEXT NOT NULL, sha256 TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL, page_count INTEGER NOT NULL, "
        "created_at_utc TEXT NOT NULL)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_vault_docs_owner_name "
        "ON vault_docs(owner_pubkey, original_name)"
    )
    return con


def _vault_doc_insert(doc_id: str, owner_pubkey: str, original_name: str,
                      sha256: str, size_bytes: int, page_count: int) -> None:
    con = _vault_docs_connect()
    try:
        con.execute(
            "INSERT INTO vault_docs(doc_id, owner_pubkey, original_name, sha256, "
            "size_bytes, page_count, created_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc_id, owner_pubkey, original_name, sha256, size_bytes, page_count,
             datetime.now(timezone.utc).isoformat()),
        )
        con.commit()
    finally:
        con.close()


def _vault_doc_lookup(doc_id: str) -> dict | None:
    con = _vault_docs_connect()
    try:
        cur = con.execute(
            "SELECT doc_id, owner_pubkey, original_name, sha256, size_bytes, "
            "page_count, created_at_utc FROM vault_docs WHERE doc_id = ?",
            (doc_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = ("doc_id", "owner_pubkey", "original_name", "sha256",
                "size_bytes", "page_count", "created_at_utc")
        return dict(zip(cols, row))
    finally:
        con.close()


def _vault_doc_lookup_by_name(owner_pubkey: str, original_name: str) -> dict | None:
    try:
        owner_pubkey = _normalize_ed25519_pubkey_hex(owner_pubkey)
    except ValueError:
        return None
    con = _vault_docs_connect()
    try:
        cur = con.execute(
            "SELECT doc_id, owner_pubkey, original_name, sha256, size_bytes, "
            "page_count, created_at_utc FROM vault_docs "
            "WHERE owner_pubkey = ? AND original_name = ? LIMIT 1",
            (owner_pubkey, original_name),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = ("doc_id", "owner_pubkey", "original_name", "sha256",
                "size_bytes", "page_count", "created_at_utc")
        return dict(zip(cols, row))
    finally:
        con.close()


def _vault_docs_list(owner_pubkey: str) -> list[dict]:
    try:
        owner_pubkey = _normalize_ed25519_pubkey_hex(owner_pubkey)
    except ValueError:
        return []
    con = _vault_docs_connect()
    try:
        cur = con.execute(
            "SELECT doc_id, owner_pubkey, original_name, sha256, size_bytes, "
            "page_count, created_at_utc FROM vault_docs "
            "WHERE owner_pubkey = ? ORDER BY created_at_utc ASC",
            (owner_pubkey,),
        )
        cols = ("doc_id", "owner_pubkey", "original_name", "sha256",
                "size_bytes", "page_count", "created_at_utc")
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        con.close()


def _normalize_ed25519_pubkey_hex(value: str) -> str:
    """Normalize an Ed25519 public key given as 64-char hex (any case) or
    standard/URL-safe base64 (with or without '=' padding) to lowercase
    64-char hex. Raises ValueError on empty, non-string, or invalid input."""
    if not isinstance(value, str):
        raise ValueError("owner_pubkey must be a string")
    value = value.strip()
    if not value:
        raise ValueError("owner_pubkey must not be empty")
    if len(value) == 64:
        try:
            return bytes.fromhex(value).hex()
        except ValueError:
            pass
    import base64 as _b64
    padded = value + "=" * (-len(value) % 4)
    try:
        raw = _b64.b64decode(padded, validate=True)
    except (ValueError, TypeError):
        raise ValueError("invalid owner_pubkey encoding")
    if len(raw) != 32:
        raise ValueError("owner_pubkey must decode to 32 bytes")
    return raw.hex()


def _verify_upload_signature(owner_pubkey_hex: str, signature_hex: str,
                             content_sha256_hex: str) -> bool:
    """Verify an Ed25519 signature over the hex SHA-256 digest of the upload."""
    try:
        pubkey_hex = _normalize_ed25519_pubkey_hex(owner_pubkey_hex)
        pubkey = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
        pubkey.verify(bytes.fromhex(signature_hex),
                      content_sha256_hex.encode("ascii"))
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


def _resolve_lease_doc(doc_id: str, owner_pubkey: str) -> Path | None:
    """Resolve a lease doc_id: UUID via vault_docs, owner-scoped original_name,
    or legacy flat filename fallback."""
    row = _vault_doc_lookup(doc_id)
    if row is not None:
        return _resolve_doc(row["doc_id"] + ".pdf")
    if owner_pubkey:
        row = _vault_doc_lookup_by_name(owner_pubkey, doc_id)
        if row is not None:
            return _resolve_doc(row["doc_id"] + ".pdf")
    return _resolve_doc(doc_id)


def _max_lease_ttl() -> int:
    """Explicit cap for lease TTLs; falls back to MAX_LEASE_TTL on bad env."""
    try:
        cap = int(os.environ.get("CC_MAX_LEASE_TTL", str(MAX_LEASE_TTL)))
    except ValueError:
        cap = MAX_LEASE_TTL
    return cap if cap > 0 else MAX_LEASE_TTL


def _clamp_lease_ttl(requested: object) -> int:
    """Clamp a requested lease TTL to a safe positive bound. Raises ValueError
    on zero/negative/non-numeric TTLs; caps at the explicit maximum."""
    try:
        ttl = int(requested)
    except (TypeError, ValueError):
        raise ValueError("ttl must be a positive integer")
    if ttl <= 0:
        raise ValueError("ttl must be positive")
    return min(ttl, _max_lease_ttl())


def _issue_token(user_id: str, doc_id: str, session_id: str,
                 ttl: int = LEASE_TTL,
                 device_id: str | None = None,
                 key_epoch: int | None = None) -> str:
    now = int(time.time())
    payload = {
        "sub": user_id,
        "doc": doc_id,
        "sid": session_id,
        "scope": "lease",
        "iat": now,
        "exp": now + ttl,
    }
    if device_id:
        payload["device_id"] = device_id
    if key_epoch is not None:
        payload["key_epoch"] = int(key_epoch)
    return jwt.encode(payload, _secret(), algorithm="HS256")


def _validate_lease_payload(payload: object) -> dict | None:
    """Shared lease payload validation: requires a dict payload with a
    non-empty doc and an explicit read/lease scope. Tokens missing scope or
    carrying write/transfer/freeze/mint authority are rejected."""
    if not isinstance(payload, dict):
        return None
    doc = payload.get("doc")
    if not isinstance(doc, str) or not doc.strip():
        return None
    scope = payload.get("scope")
    if not isinstance(scope, str) or scope.strip().lower() not in LEASE_READ_SCOPES:
        return None
    sid = payload.get("sid")
    sub = payload.get("sub")
    if not isinstance(sid, str) or not sid.strip():
        return None
    if not isinstance(sub, str) or not sub.strip():
        return None
    return payload


def _record_expired_lease(token: str) -> None:
    """Audit-trail parity for silent JWT expiry: re-decode the expired token
    without exp enforcement and record a LEASE_EXPIRED audit event once per
    session. Never raises."""
    try:
        payload = jwt.decode(
            token, _secret(), algorithms=["HS256"],
            options={"require_exp": True, "require_iat": True,
                     "verify_exp": False, "verify_nbf": True},
        )
    except jwt.InvalidTokenError:
        return
    payload = _validate_lease_payload(payload)
    if payload is None:
        return
    sid = payload["sid"]
    try:
        if any(row[0] == "LEASE_EXPIRED" for row in _audit_events(sid)):
            return
        _audit("LEASE_EXPIRED", sid, payload["sub"], payload["doc"],
               auth_mode="lease_token")
    except sqlite3.Error:
        return


def _decode_token(token: str) -> dict | None:
    """Strict lease decode: requires a dict payload with explicit exp, a
    non-empty doc, and an explicit read/lease scope. Tokens missing scope or
    carrying write/transfer/freeze/mint authority are rejected."""
    try:
        payload = jwt.decode(
            token, _secret(), algorithms=["HS256"],
            options={"require_exp": True, "require_iat": True,
                     "verify_exp": True, "verify_nbf": True},
        )
    except jwt.ExpiredSignatureError:
        _record_expired_lease(token)
        return None
    except jwt.InvalidTokenError:
        return None
    return _validate_lease_payload(payload)


def _bearer(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):]
    return None


def _load_font(size: int = 20):
    try:
        return ImageFont.truetype("DejaVuSansMono.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _burn_watermark(img: Image.Image, text: str) -> Image.Image:
    """Tile a diagonal, low-opacity repeating watermark strip across the image."""
    font = _load_font(20)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bbox = probe.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0] + 4, bbox[3] - bbox[1] + 4

    strip = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    ImageDraw.Draw(strip).text((-bbox[0], -bbox[1]), text, font=font,
                               fill=(255, 255, 255, WATERMARK_ALPHA))
    strip = strip.rotate(30, expand=True)

    out = img.convert("RGBA")
    for y in range(0, out.height + strip.height, strip.height):
        for x in range(0, out.width + strip.width, strip.width):
            out.paste(strip, (x, y), strip)
    return out


def render_tile(doc_path: Path, page_idx: int, row: int, col: int,
                watermark_text: str | None = None) -> bytes | None:
    """Render one 512x512 tile clip at 150 DPI. Never writes full-page images."""
    doc = fitz.open(doc_path)
    try:
        if page_idx < 0 or page_idx >= doc.page_count:
            return None
        page = doc[page_idx]
        tile_pts = TILE_PX * 72.0 / TILE_DPI
        clip = fitz.Rect(
            page.rect.x0 + col * tile_pts,
            page.rect.y0 + row * tile_pts,
            page.rect.x0 + (col + 1) * tile_pts,
            page.rect.y0 + (row + 1) * tile_pts,
        )
        if clip.x0 >= page.rect.x1 or clip.y0 >= page.rect.y1:
            return None
        pix = page.get_pixmap(matrix=fitz.Matrix(TILE_DPI / 72.0, TILE_DPI / 72.0),
                              clip=clip)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        if watermark_text is not None:
            img = _burn_watermark(img, watermark_text)
        import io
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    finally:
        doc.close()


def _doc_sha8(doc_path: Path) -> str:
    return hashlib.sha256(doc_path.read_bytes()).hexdigest()[:8]


def _doc_sha256(doc_path: Path) -> str:
    return hashlib.sha256(doc_path.read_bytes()).hexdigest()


def _ledger_enabled() -> bool:
    return os.environ.get("CC_REQUIRE_LEDGER") == "1"


def _revoke_lease_log_for_owner(doc_id: str, owner_pubkey: str) -> None:
    """Persist lease revocation for the previous owner across restarts."""
    try:
        owner_pubkey = _normalize_ed25519_pubkey_hex(owner_pubkey)
    except ValueError:
        return
    con = sqlite3.connect(_audit_db())
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS revoked_owners("
            "doc_id TEXT, owner_pubkey TEXT, revoked_at TEXT, "
            "PRIMARY KEY(doc_id, owner_pubkey))"
        )
        con.execute(
            "INSERT OR REPLACE INTO revoked_owners(doc_id, owner_pubkey, revoked_at) "
            "VALUES (?, ?, ?)",
            (doc_id, owner_pubkey, datetime.now(timezone.utc).isoformat()),
        )
        con.commit()
    finally:
        con.close()


def _owner_revoked(doc_id: str, owner_pubkey: str) -> bool:
    try:
        owner_pubkey = _normalize_ed25519_pubkey_hex(owner_pubkey)
    except ValueError:
        return False
    con = sqlite3.connect(_audit_db())
    try:
        cur = con.execute(
            "SELECT 1 FROM revoked_owners WHERE doc_id = ? AND owner_pubkey = ?",
            (doc_id, owner_pubkey),
        )
        return cur.fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


def _ownership_gate(doc_id: str, requester: str) -> JSONResponse | None:
    """Return a 403 response if the doc has an ownership record and the
    requester is not the current ACTIVE owner. None means access allowed."""
    state = ownership_ledger.get_asset_state(doc_id)
    if state is None:
        return None
    try:
        requester_norm = _normalize_ed25519_pubkey_hex(requester)
        owner_norm = _normalize_ed25519_pubkey_hex(state["owner_pubkey"])
    except ValueError:
        return JSONResponse({"error": "ownership frozen or transferred"},
                            status_code=403)
    if requester_norm == owner_norm and state["status"] == "ACTIVE":
        return None
    return JSONResponse({"error": "ownership frozen or transferred"}, status_code=403)


def _tier0_proof_ok(body: dict) -> bool:
    """Tier 0 attestation requires an explicit invite/lease/session/webhook
    proof plus a non-empty actor_label. Tier 1 stays strict on signatures."""
    proof = body.get("proof")
    if not isinstance(proof, dict):
        return False
    kind = str(proof.get("kind", ""))
    if kind not in ("invite", "lease", "session", "webhook"):
        return False
    if not str(proof.get("token", "")).strip():
        return False
    return bool(str(body.get("actor_label", "")).strip())


def _build_receipt(tx: dict, proof: object = None) -> dict:
    """Private, self-contained receipt for one ownership transaction.
    Deliberately omits seal_digest and never includes proof.token."""
    proof_kind = None
    if isinstance(proof, dict):
        kind = proof.get("kind")
        if kind in ("invite", "lease", "session", "webhook"):
            proof_kind = kind
    batch = None
    batch_id = tx.get("batch_id")
    if batch_id is not None:
        batch = {
            "batch_id": batch_id,
            "version": "v2",
            "merkle_root": tx.get("merkle_root"),
            "anchor_txid": tx.get("anchor_txid"),
        }
    elif isinstance(tx.get("batch"), dict):
        batch = tx["batch"]
    merkle_proof = tx.get("merkle_proof")
    if isinstance(merkle_proof, str):
        try:
            import json as _json
            merkle_proof = _json.loads(merkle_proof)
        except ValueError:
            merkle_proof = None
    return {
        "receipt_version": "cc-receipt-v1",
        "commit_version": tx.get("commit_version"),
        "doc_id": tx.get("doc_id"),
        "doc_sha256": tx.get("doc_sha256"),
        "action": tx.get("action"),
        "from_pubkey": tx.get("from_pubkey"),
        "to_pubkey": tx.get("to_pubkey"),
        "prev_tx_hash": tx.get("prev_tx_hash"),
        "tx_hash": tx.get("tx_hash"),
        "ts_utc": tx.get("ts_utc"),
        "attestation_mode": tx.get("attestation_mode"),
        "actor_label": tx.get("actor_label"),
        "signature": tx.get("signature"),
        "salt": tx.get("salt"),
        "commitment_hash": tx.get("commitment_hash"),
        "anchor_txid": tx.get("anchor_txid"),
        "anchor_status": tx.get("anchor_status"),
        "proof_kind": proof_kind,
        "batch": batch,
        "merkle_proof": merkle_proof,
    }


def _ownership_tx(doc_id: str, action: str, body: dict) -> JSONResponse:
    """Shared handler for mint/freeze/transfer POST bodies."""
    doc_path = _resolve_doc(doc_id)
    if doc_path is None:
        return JSONResponse({"error": "doc not found or path traversal rejected"},
                            status_code=400)
    doc_sha256 = str(body.get("doc_sha256") or _doc_sha256(doc_path))
    signature = str(body.get("signature", ""))
    actor_label = str(body.get("actor_label", ""))
    attestation_mode = str(body.get("attestation_mode", "tier1_ed25519"))
    if attestation_mode == "tier0_attested" and not _tier0_proof_ok(body):
        return JSONResponse(
            {"error": "tier0_attested requires an explicit invite/lease/session/"
                      "webhook proof and actor_label"},
            status_code=403)
    try:
        if action == "MINT":
            tx = ownership_ledger.mint(doc_id, doc_sha256,
                                       str(body.get("owner_pubkey", "")),
                                       signature, actor_label, attestation_mode)
        elif action == "FREEZE":
            tx = ownership_ledger.freeze(doc_id, str(body.get("owner_pubkey", "")),
                                         signature, actor_label, attestation_mode)
            _revoke_lease_log_for_owner(doc_id, str(body.get("owner_pubkey", "")))
        else:  # TRANSFER
            tx = ownership_ledger.transfer(
                doc_id, str(body.get("from_pubkey", "")),
                str(body.get("to_pubkey", "")), signature, actor_label, attestation_mode)
            _revoke_lease_log_for_owner(doc_id, str(body.get("from_pubkey", "")))
    except PermissionError:
        return JSONResponse({"error": "invalid signature or unauthorized actor"},
                            status_code=403)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"status": "ok", "tx": tx, "receipt": _build_receipt(tx, body.get("proof"))}


def _lease_identity_ok(payload: dict, doc_id: str) -> JSONResponse | None:
    """Shared lease resolution checks: revoked session, revoked owner, and
    doc binding. Returns a clean 401/403 JSONResponse or None if allowed."""
    sid = payload.get("sid")
    sub = payload.get("sub")
    if sid in _REVOKED_SIDS:
        return JSONResponse({"error": "lease revoked"}, status_code=401)
    if _owner_revoked(doc_id, sub):
        return JSONResponse({"error": "lease revoked"}, status_code=401)
    if payload.get("doc") != doc_id:
        return JSONResponse({"error": "lease not valid for this document"},
                            status_code=403)
    epoch_store_path = os.getenv("CC_EPOCH_STORE_PATH", "").strip()
    if epoch_store_path:
        try:
            from epoch_store import EpochStore
            state = EpochStore(epoch_store_path).load(doc_id)
            if state is not None:
                device_id = payload.get("device_id") or payload.get("did")
                if device_id and device_id in state.retired_devices:
                    return JSONResponse({"error": "DEVICE_RETIRED"}, status_code=403)
                token_epoch = payload.get("key_epoch")
                if token_epoch is not None and int(token_epoch) < state.key_epoch:
                    return JSONResponse({"error": "STALE_EPOCH"}, status_code=403)
        except Exception:
            return JSONResponse({"error": "epoch store check failed"}, status_code=503)
    return None


@app.post("/api/vault/ownership/mint")
async def ownership_mint(request: Request):
    body = await request.json()
    return _ownership_tx(str(body.get("doc_id", "")), "MINT", body)


@app.post("/api/vault/ownership/freeze")
async def ownership_freeze(request: Request):
    body = await request.json()
    return _ownership_tx(str(body.get("doc_id", "")), "FREEZE", body)


@app.post("/api/vault/ownership/transfer")
async def ownership_transfer(request: Request):
    body = await request.json()
    return _ownership_tx(str(body.get("doc_id", "")), "TRANSFER", body)


@app.get("/api/vault/ownership/{doc_id}")
async def ownership_state(doc_id: str):
    state = ownership_ledger.get_asset_state(doc_id)
    if state is None:
        return JSONResponse({"error": "no ownership record"}, status_code=404)
    custody_tier = ("tier0_attested"
                    if state.get("attestation_mode") == "tier0_attested"
                    else "tier1_ed25519")
    return {**state, "chain_valid": ownership_ledger.verify_chain(doc_id),
            "custody_tier": custody_tier}


@app.get("/api/vault/ownership/{doc_id}/receipt/{tx_hash}")
async def ownership_receipt(doc_id: str, tx_hash: str, request: Request):
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing bearer token"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "invalid or expired lease"}, status_code=401)
    err = _lease_identity_ok(payload, doc_id)
    if err is not None:
        return err
    tx = ownership_ledger.get_tx(doc_id, tx_hash)
    if tx is None:
        return JSONResponse({"error": "no such transaction"}, status_code=404)
    # A valid lease whose subject is any current or historical owner of the
    # doc may download the receipt (frozen/former owners keep their closing
    # receipt); the ownership gate is intentionally not applied here.
    owners = set()
    for row in ownership_ledger._tx_rows(doc_id):
        for k in (row.get("from_pubkey"), row.get("to_pubkey")):
            if k:
                try:
                    owners.add(_normalize_ed25519_pubkey_hex(k))
                except ValueError:
                    pass
    state_owner = ownership_ledger.get_asset_state(doc_id).get("owner_pubkey")
    if state_owner:
        try:
            owners.add(_normalize_ed25519_pubkey_hex(state_owner))
        except ValueError:
            pass
    try:
        sub_norm = _normalize_ed25519_pubkey_hex(payload["sub"])
    except ValueError:
        sub_norm = payload["sub"]
    if sub_norm not in owners:
        return JSONResponse({"error": "lease subject is not an owner of this doc"},
                            status_code=403)
    _audit("RECEIPT_DOWNLOADED", payload["sid"], payload["sub"], doc_id,
           tx_hash, auth_mode="lease_token")
    return {"status": "ok", "receipt": _build_receipt(tx)}


@app.post("/api/vault/upload")
async def vault_upload(request: Request):
    form = await request.form()
    upload = form.get("file")
    owner_pubkey = str(form.get("owner_pubkey", ""))
    signature = str(form.get("signature", ""))

    if upload is None or not hasattr(upload, "read"):
        return JSONResponse({"error": "file field required"}, status_code=400)
    if not owner_pubkey or not signature:
        return JSONResponse({"error": "owner_pubkey and signature required"},
                            status_code=400)

    content = await upload.read()
    if not content.startswith(b"%PDF-"):
        return JSONResponse({"error": "only PDF uploads are accepted"},
                            status_code=400)

    content_sha256 = hashlib.sha256(content).hexdigest()
    if not _verify_upload_signature(owner_pubkey, signature, content_sha256):
        return JSONResponse({"error": "invalid signature"}, status_code=401)

    doc_id = str(uuid.uuid4())
    vault = _vault_dir()
    doc_path = vault / f"{doc_id}.pdf"
    doc_path.write_bytes(content)

    doc = fitz.open(doc_path)
    try:
        page_count = doc.page_count
    finally:
        doc.close()

    original_name = str(getattr(upload, "filename", "") or f"{doc_id}.pdf")
    _vault_doc_insert(doc_id, owner_pubkey, original_name, content_sha256,
                      len(content), page_count)
    _audit("DOC_UPLOADED", "", owner_pubkey, doc_id)

    return {
        "doc_id": doc_id,
        "original_name": original_name,
        "sha256": content_sha256,
        "page_count": page_count,
        "owner_pubkey": owner_pubkey,
    }


@app.get("/api/vault/docs")
async def vault_docs(request: Request):
    owner_pubkey = request.query_params.get("owner_pubkey", "")
    if not owner_pubkey:
        return JSONResponse({"error": "owner_pubkey required"}, status_code=400)
    return {"docs": _vault_docs_list(owner_pubkey)}


@app.post("/api/vault/lease")
async def lease(request: Request):
    body = await request.json()
    user_id = str(body.get("user_id", ""))
    doc_id = str(body.get("doc_id", ""))
    owner_pubkey = str(body.get("owner_pubkey", ""))
    if not user_id or not doc_id:
        return JSONResponse({"error": "user_id and doc_id required"}, status_code=400)
    try:
        ttl = _clamp_lease_ttl(body["ttl"]) if "ttl" in body else LEASE_TTL
    except (ValueError, KeyError):
        return JSONResponse({"error": "ttl must be a positive integer"},
                            status_code=400)

    doc_path = _resolve_lease_doc(doc_id, owner_pubkey)
    if doc_path is None:
        return JSONResponse({"error": "doc not found or path traversal rejected"},
                            status_code=400)

    gate = _ownership_gate(doc_id, user_id)
    if gate is not None:
        return gate

    session_id = uuid.uuid4().hex
    _audit("LEASE_ISSUED", session_id, user_id, doc_id, auth_mode="lease_token")

    doc = fitz.open(doc_path)
    try:
        page_count = doc.page_count
    finally:
        doc.close()

    device_id = str(body.get("device_id") or body.get("did") or "").strip() or None
    key_epoch = None
    try:
        from epoch_store import EpochStore
        epoch_path = os.environ.get("CC_EPOCH_STORE_PATH", "/var/lib/contextcut/key_epochs.sqlite3")
        state = EpochStore(epoch_path).load(doc_id)
        if state is not None:
            key_epoch = int(state.key_epoch)
    except Exception:
        key_epoch = None

    return {
        "lease_token": _issue_token(
            user_id, doc_id, session_id, ttl=ttl,
            device_id=device_id, key_epoch=key_epoch,
        ),
        "session_id": session_id,
        "expires_in": ttl,
        "page_count": page_count,
    }


@app.post("/api/vault/lease/renew")
async def renew(request: Request):
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing bearer token"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "invalid or expired lease"}, status_code=401)

    session_id = payload["sid"]
    err = _lease_identity_ok(payload, payload["doc"])
    if err is not None:
        return err

    gate = _ownership_gate(payload["doc"], payload["sub"])
    if gate is not None:
        return gate

    _audit("LEASE_RENEWED", session_id, payload["sub"], payload["doc"],
           auth_mode="lease_token")
    return {
        "lease_token": _issue_token(
            payload["sub"], payload["doc"], session_id,
            device_id=payload.get("device_id") or payload.get("did"),
            key_epoch=payload.get("key_epoch"),
        ),
        "session_id": session_id,
        "expires_in": LEASE_TTL,
    }


@app.post("/api/vault/lease/close")
async def close(request: Request):
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing bearer token"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "invalid or expired lease"}, status_code=401)

    session_id = payload["sid"]
    if session_id in _REVOKED_SIDS:
        return JSONResponse({"error": "lease revoked"}, status_code=401)
    _persist_revoked_session(
        session_id,
        payload.get("doc") or payload.get("doc_id") or "",
        payload.get("sub") or payload.get("user_id") or "",
        int(payload.get("exp") or 0),
    )
    _audit("LEASE_CLOSED", session_id, payload["sub"], payload["doc"],
           auth_mode="lease_token")
    return {"status": "closed", "session_id": session_id}


def _ledger_db_path() -> Path:
    return Path(os.environ.get("CC_LEDGER_DB", "/var/lib/contextcut/ownership_ledger.db"))


def _parse_tile_ref(tile_ref: str) -> dict:
    """Split a 'p<page>:r<row>c<col>' tile_ref into safe integer fields."""
    try:
        page_part, rest = tile_ref.split(":r", 1)
        row_part, col_part = rest.split("c", 1)
        return {"page": int(page_part[1:]), "row": int(row_part),
                "col": int(col_part)}
    except (ValueError, IndexError):
        return {"page": None, "row": None, "col": None}


def _session_proof_rows(session_id: str) -> tuple[dict, list[dict]]:
    """Lease-log counts by event type plus the last 10 events with only
    safe fields (event, ts_utc, page, row, col)."""
    con = sqlite3.connect(_audit_db())
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS lease_log("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, session_id TEXT, "
            "user_id TEXT, doc_id TEXT, tile_ref TEXT, ts_utc TEXT)"
        )
        counts = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT event, COUNT(*) FROM lease_log WHERE session_id = ? "
                "GROUP BY event",
                (session_id,),
            )
        }
        events = []
        for event, tile_ref, ts_utc in con.execute(
            "SELECT event, tile_ref, ts_utc FROM lease_log "
            "WHERE session_id = ? ORDER BY id DESC LIMIT 10",
            (session_id,),
        ):
            safe = {"event": event, "ts_utc": ts_utc}
            safe.update(_parse_tile_ref(tile_ref or ""))
            events.append(safe)
        return counts, events
    finally:
        con.close()


def _revoked_session_row(session_id: str) -> tuple[bool, str | None, str | None]:
    """Look up a revoked-session row read-only. Returns (revoked, revoked_at,
    expires_at_utc); never raises."""
    db_path = _revoked_db_path()
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return False, None, None
    try:
        cur = con.execute(
            "SELECT revoked_at, expires_at_utc FROM revoked_sessions "
            "WHERE session_id = ?",
            (session_id,),
        )
        row = cur.fetchone()
    except sqlite3.Error:
        return False, None, None
    finally:
        con.close()
    if row is None:
        return False, None, None
    return True, row[0], row[1]


def _ledger_anchor_for_doc(doc_id: str) -> dict | None:
    """Latest anchor_batch row for a doc, with only safe fields. Returns None
    when the ledger DB, table, or row is missing; never raises."""
    db_path = _ledger_db_path()
    if not db_path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        cur = con.execute(
            "SELECT b.batch_id, b.merkle_root, b.anchor_txid, "
            "b.anchored_at_utc, t.anchor_network "
            "FROM ownership_tx t "
            "JOIN anchor_batch b ON b.batch_id = t.batch_id "
            "WHERE t.doc_id = ? "
            "ORDER BY b.batch_id DESC LIMIT 1",
            (doc_id,),
        )
        row = cur.fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if row is None:
        return None
    batch_id, merkle_root, anchor_txid, anchored_at_utc, anchor_network = row
    verified = False
    observer_status = "STATE_UNCERTAIN"
    observer_state = "observer_unavailable"
    observer_allow_access = False
    observer_b_configured = False
    min_conf = 0
    try:
        import chain_observer
        observer_b_configured = bool(chain_observer.observer_b_configured())
    except Exception:
        observer_b_configured = False
    if anchor_txid:
        try:
            import os
            import bsv_anchor
            import chain_observer
            raw_min_conf = os.getenv("CC_ANCHOR_MIN_CONFIRMATIONS", "0").strip()
            try:
                min_conf = max(0, int(raw_min_conf))
            except ValueError:
                min_conf = 0
            obs_a = bsv_anchor.BsvTestnetAnchor().observe_anchor_v2(
                anchor_txid, merkle_root, min_confirmations=min_conf)
            confs = obs_a.get("confirmations")
            verified = (obs_a.get("error") is None
                        and bool(obs_a.get("op_return_contains_root"))
                        and (min_conf == 0 or (
                            isinstance(confs, int)
                            and not isinstance(confs, bool)
                            and confs >= min_conf
                            and bool(obs_a.get("blockhash")))))
            obs_b = chain_observer.fetch_observer_b(anchor_txid, merkle_root)
            gate = chain_observer.evaluate_observers(
                obs_a, obs_b, min_confirmations=max(1, min_conf))
            observer_status = gate["status"]
            observer_state = gate["state"]
            observer_allow_access = bool(gate["allow_access"])
        except Exception:
            verified = False
            observer_status = "STATE_UNCERTAIN"
            observer_state = "observer_unavailable"
            observer_allow_access = False
    return {
        "batch_id": batch_id,
        "merkle_root": merkle_root,
        "anchor_txid": anchor_txid,
        "anchor_backend": anchor_network,
        "anchored_at_utc": anchored_at_utc,
        "verified": verified,
        "observer_status": observer_status,
        "observer_state": observer_state,
        "observer_allow_access": observer_allow_access,
        "observer_b_configured": observer_b_configured,
        "min_confirmations": min_conf,
    }


@app.get("/api/vault/session/{session_id}/proof")
async def session_proof(session_id: str, request: Request):
    """Read-only session proof. Deliberately succeeds even for revoked
    sessions so the recipient popup can live-display revoked=true."""
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing or invalid lease"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "missing or invalid lease"}, status_code=401)
    if payload.get("sid") != session_id:
        return JSONResponse({"error": "session mismatch"}, status_code=403)

    doc_id = payload.get("doc") or payload.get("doc_id") or ""
    revoked, revoked_at, expires_at_utc = _revoked_session_row(session_id)
    counts, events = _session_proof_rows(session_id)
    anchor = _ledger_anchor_for_doc(doc_id) if doc_id else None
    return {
        "session_id": session_id,
        "doc_id": doc_id,
        "revoked": revoked,
        "revoked_at": revoked_at,
        "expires_at_utc": expires_at_utc,
        "counts": counts,
        "events": events,
        "anchor": anchor,
    }


@app.get("/api/vault/tile/{doc_id}/{page_idx}")
async def tile(doc_id: str, page_idx: int, request: Request,
               row: int = 0, col: int = 0):
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing bearer token"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "invalid or expired lease"}, status_code=401)
    err = _lease_identity_ok(payload, doc_id)
    if err is not None:
        return err

    gate = _ownership_gate(doc_id, payload["sub"])
    if gate is not None:
        return gate

    doc_row = _vault_doc_lookup(doc_id)
    if doc_row is not None:
        doc_path = _resolve_doc(f"{doc_id}.pdf")
    else:
        doc_path = _resolve_doc(doc_id)
    if doc_path is None:
        return JSONResponse({"error": "doc not found"}, status_code=404)

    utc_iso = datetime.now(timezone.utc).isoformat()
    watermark_text = (f"{payload['sub']} | {payload['sid'][:6]} | "
                      f"{_doc_sha8(doc_path)} | {utc_iso}")

    png = render_tile(doc_path, page_idx, row, col, watermark_text=watermark_text)
    if png is None:
        return JSONResponse({"error": "tile out of bounds"}, status_code=404)

    tile_ref = f"p{page_idx}:r{row}c{col}"
    _audit("TILE_SERVED", payload["sid"], payload["sub"], doc_id, tile_ref,
           auth_mode="lease_token")

    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "X-Tile-Ref": tile_ref,
        },
    )


@app.get("/api/health")
async def health():
    vault_ok = _vault_dir().is_dir()
    audit_ok = _audit_db().parent.is_dir()
    return {"ok": True, "service": "tile_gate", "vault": vault_ok, "audit_db": audit_ok}


@app.get("/")
async def viewer():
    html = Path(__file__).with_name("tile_viewer.html")
    if html.is_file():
        return Response(content=html.read_text(encoding="utf-8"),
                        media_type="text/html")
    return JSONResponse({"error": "tile_viewer.html not found"}, status_code=404)


@app.get("/tile_viewer.html")
async def viewer_html():
    html = Path(__file__).resolve().parent / "tile_viewer.html"
    if not html.is_file():
        return JSONResponse({"error": "tile_viewer.html not found"}, status_code=404)
    return Response(
        content=html.read_text(encoding="utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ---------------------------------------------------------------------------
# KEANGAUSS Voting preview (additive; existing routes untouched)
# ---------------------------------------------------------------------------

import bsv_script_state as _kg_state
import ballot_crypto as _kg_ballot
import unlinkable_token as _kg_token

_KG_ELECTION_ID = "keangauss-preview-001"
_KG_PARAMS, _KG_PRIV_X, _KG_PUB_H = _kg_ballot.generate_keypair()
_KG_SIGNER_SECRET = b"keangauss-preview-secret"
_KG_SIGNER_PUBKEY_HEX = "00" * 32
_KG_NULLIFIER_DB = _vault_dir() / "keangauss_nullifiers.sqlite3"


def _kg_election_state(phase: str, version: int) -> _kg_state.ElectionState:
    state = _kg_state.ElectionState(
        election_id=_KG_ELECTION_ID, phase=phase, state_hash="", version=version)
    return _kg_state.ElectionState(
        election_id=state.election_id, phase=state.phase,
        state_hash=_kg_state.hash_state(state), version=state.version)


def _kg_state_json(state: _kg_state.ElectionState) -> dict:
    return {"election_id": state.election_id, "phase": state.phase,
            "state_hash": state.state_hash, "version": state.version}


@app.get("/keangauss-preview")
async def keangauss_preview():
    html = Path(__file__).resolve().parent / "tile_viewer_keangauss_preview.html"
    if not html.is_file():
        return JSONResponse({"error": "tile_viewer_keangauss_preview.html not found"},
                            status_code=404)
    return Response(
        content=html.read_text(encoding="utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.get("/keangauss-admin")
async def keangauss_admin():
    html = Path(__file__).resolve().parent / "keangauss_admin.html"
    if not html.is_file():
        return JSONResponse({"error": "keangauss_admin.html not found"},
                            status_code=404)
    return Response(
        content=html.read_text(encoding="utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.get("/api/keangauss/state")
async def keangauss_state():
    return _kg_state_json(_kg_election_state("OPEN", 1))


@app.post("/api/keangauss/transition")
async def keangauss_transition(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    current_phase = str(body.get("phase", "OPEN"))
    current_version = int(body.get("version", 1))
    prev = _kg_election_state(current_phase, current_version)
    allowed = _kg_state.VALID_TRANSITIONS.get(prev.phase, ())
    if not allowed:
        return JSONResponse({"ok": False, "reason": "no further transitions",
                             **_kg_state_json(prev)}, status_code=409)
    next_phase = allowed[0]
    nxt = _kg_election_state(next_phase, prev.version + 1)
    sig = _kg_state.sign_transition(_KG_SIGNER_SECRET, prev, nxt)
    locking = _kg_state.build_locking_script(prev, _KG_SIGNER_PUBKEY_HEX)
    unlocking = _kg_state.build_unlocking_script(nxt, _KG_SIGNER_PUBKEY_HEX, sig)
    ok, reason = _kg_state.eval_state_transition(locking, unlocking,
                                                  _KG_SIGNER_SECRET)
    return {"ok": ok, "reason": reason, **_kg_state_json(nxt)}


_KG_ISSUER_KEY_FILE = _vault_dir() / "keangauss_issuer_key.json"


def _kg_issuer_key() -> _kg_token.IssuerKeypair:
    if _KG_ISSUER_KEY_FILE.is_file():
        import json as _kg_json
        data = _kg_json.loads(_KG_ISSUER_KEY_FILE.read_text(encoding="utf-8"))
        return _kg_token.IssuerKeypair(n=int(data["n"], 16),
                                        e=int(data["e"], 16),
                                        d=int(data["d"], 16))
    key = _kg_token.generate_issuer_keypair()
    import json as _kg_json
    _KG_ISSUER_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    _KG_ISSUER_KEY_FILE.write_text(_kg_json.dumps(
        {"n": format(key.n, "x"), "e": format(key.e, "x"),
         "d": format(key.d, "x")}), encoding="utf-8")
    return key


@app.post("/api/keangauss/token/issue")
async def keangauss_token_issue():
    key = _kg_issuer_key()
    token_bytes = secrets.token_bytes(16)
    blinded, r = _kg_token.blind(key, _KG_ELECTION_ID, token_bytes)
    blinded_sig = _kg_token.issue_blind_signature(key, blinded)
    token = _kg_token.unblind(key, blinded_sig, r, token_bytes)
    return {"token_hex": token.token_bytes.hex(),
            "signature_hex": format(token.signature, "x"),
            "verified": _kg_token.verify_token(key, _KG_ELECTION_ID, token)}


@app.post("/api/keangauss/token/redeem")
async def keangauss_token_redeem(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    token_hex = str(body.get("token_hex", ""))
    signature_hex = str(body.get("signature_hex", ""))
    if not token_hex or not signature_hex:
        return JSONResponse({"error": "token_hex and signature_hex required"},
                            status_code=400)
    key = _kg_issuer_key()
    token = _kg_token.UnblindedToken(
        token_bytes=bytes.fromhex(token_hex),
        signature=int(signature_hex, 16))
    with _kg_token.TokenNullifierStore(_KG_NULLIFIER_DB) as store:
        ok, detail = store.redeem(key, _KG_ELECTION_ID, token)
    return {"ok": ok, "nullifier_hex": detail if ok else "",
            "reason": "" if ok else detail}


@app.post("/api/keangauss/ballot/cast")
async def keangauss_ballot_cast(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    bit = int(body.get("bit", 1))
    ct, r = _kg_ballot.encrypt_bit(_KG_PARAMS, _KG_PUB_H, bit)
    proof = _kg_ballot.prove_bit(_KG_PARAMS, _KG_PUB_H, ct, bit, r, _KG_ELECTION_ID)
    return {"bit": bit, "c1": str(ct.c1), "c2": str(ct.c2),
            "proof": {"a0": str(proof.a0), "b0": str(proof.b0),
                      "c0": str(proof.c0), "z0": str(proof.z0),
                      "a1": str(proof.a1), "b1": str(proof.b1),
                      "c1": str(proof.c1), "z1": str(proof.z1)}}


@app.post("/api/keangauss/ballot/verify")
async def keangauss_ballot_verify(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    try:
        ct = _kg_ballot.ElGamalCiphertext(
            c1=int(body.get("c1", "0")), c2=int(body.get("c2", "0")))
        p = body.get("proof") or {}
        proof = _kg_ballot.ChaumPedersenORProof(
            a0=int(p.get("a0", 0)), b0=int(p.get("b0", 0)),
            c0=int(p.get("c0", 0)), z0=int(p.get("z0", 0)),
            a1=int(p.get("a1", 0)), b1=int(p.get("b1", 0)),
            c1=int(p.get("c1", 0)), z1=int(p.get("z1", 0)))
        valid = _kg_ballot.verify_bit_proof(_KG_PARAMS, _KG_PUB_H, ct, proof,
                                            _KG_ELECTION_ID)
    except (ValueError, TypeError):
        valid = False
    return {"valid": valid}


@app.post("/api/keangauss/tally")
async def keangauss_tally(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    raw = body.get("ciphertexts") or []
    cts = []
    excluded = 0
    for item in raw:
        try:
            cts.append(_kg_ballot.ElGamalCiphertext(
                c1=int(item.get("c1", "0")), c2=int(item.get("c2", "0"))))
        except (ValueError, TypeError):
            excluded += 1
    if not cts:
        return JSONResponse({"error": "no valid ciphertexts"}, status_code=400)
    agg = _kg_ballot.homomorphic_add(_KG_PARAMS, cts)
    tally = _kg_ballot.decrypt_tally(_KG_PARAMS, _KG_PRIV_X, agg, len(cts))
    proof = _kg_ballot.prove_tally(_KG_PARAMS, _KG_PRIV_X, _KG_PUB_H, agg, tally, _KG_ELECTION_ID)
    proof_valid = _kg_ballot.verify_tally_proof(_KG_PARAMS, _KG_PUB_H, agg, proof,
                                                 _KG_ELECTION_ID)
    return {"tally": tally, "valid_count": len(cts), "excluded_count": excluded,
            "proof_valid": proof_valid}


def main() -> None:
    import uvicorn
    port = int(os.environ.get("CC_TILE_GATE_PORT", "8790"))
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()


@app.get("/keangauss-tests")
async def keangauss_tests():
    html = Path(__file__).resolve().parent / "keangauss_tests.html"
    if not html.is_file():
        return JSONResponse({"error": "keangauss_tests.html not found"}, status_code=404)
    return FileResponse(html)
