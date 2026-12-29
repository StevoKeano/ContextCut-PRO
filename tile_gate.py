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
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw, ImageFont

LEASE_TTL = 15
TILE_PX = 512
TILE_DPI = 150
WATERMARK_ALPHA = 41  # ~16% of 255

app = FastAPI(title="tile_gate")

_REVOKED_SIDS: set[str] = set()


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


def _secret() -> bytes:
    s = os.environ.get("CC_LEASE_SECRET")
    if not s:
        s = secrets.token_hex(32)
    return s.encode()


def _audit(event: str, session_id: str, user_id: str, doc_id: str, tile_ref: str = "") -> None:
    con = sqlite3.connect(_audit_db())
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS lease_log("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, session_id TEXT, "
            "user_id TEXT, doc_id TEXT, tile_ref TEXT, ts_utc TEXT)"
        )
        con.execute(
            "INSERT INTO lease_log(event, session_id, user_id, doc_id, tile_ref, ts_utc) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (event, session_id, user_id, doc_id, tile_ref,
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


def _issue_token(user_id: str, doc_id: str, session_id: str) -> str:
    now = int(time.time())
    payload = {
        "sub": user_id,
        "doc": doc_id,
        "sid": session_id,
        "iat": now,
        "exp": now + LEASE_TTL,
    }
    return jwt.encode(payload, _secret(), algorithm="HS256")


def _decode_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, _secret(), algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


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


@app.post("/api/vault/lease")
async def lease(request: Request):
    body = await request.json()
    user_id = str(body.get("user_id", ""))
    doc_id = str(body.get("doc_id", ""))
    if not user_id or not doc_id:
        return JSONResponse({"error": "user_id and doc_id required"}, status_code=400)

    doc_path = _resolve_doc(doc_id)
    if doc_path is None:
        return JSONResponse({"error": "doc not found or path traversal rejected"},
                            status_code=400)

    session_id = uuid.uuid4().hex
    _audit("LEASE_ISSUED", session_id, user_id, doc_id)

    doc = fitz.open(doc_path)
    try:
        page_count = doc.page_count
    finally:
        doc.close()

    return {
        "lease_token": _issue_token(user_id, doc_id, session_id),
        "session_id": session_id,
        "expires_in": LEASE_TTL,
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
    if session_id in _REVOKED_SIDS:
        return JSONResponse({"error": "lease revoked"}, status_code=401)

    _audit("LEASE_RENEWED", session_id, payload["sub"], payload["doc"])
    return {
        "lease_token": _issue_token(payload["sub"], payload["doc"], session_id),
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
    _REVOKED_SIDS.add(session_id)
    _audit("LEASE_CLOSED", session_id, payload["sub"], payload["doc"])
    return {"status": "closed", "session_id": session_id}


@app.get("/api/vault/tile/{doc_id}/{page_idx}")
async def tile(doc_id: str, page_idx: int, request: Request,
               row: int = 0, col: int = 0):
    token = _bearer(request)
    if token is None:
        return JSONResponse({"error": "missing bearer token"}, status_code=401)
    payload = _decode_token(token)
    if payload is None:
        return JSONResponse({"error": "invalid or expired lease"}, status_code=401)
    if payload["sid"] in _REVOKED_SIDS:
        return JSONResponse({"error": "lease revoked"}, status_code=401)
    if payload["doc"] != doc_id:
        return JSONResponse({"error": "lease not valid for this document"},
                            status_code=403)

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
    _audit("TILE_SERVED", payload["sid"], payload["sub"], doc_id, tile_ref)

    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "X-Tile-Ref": tile_ref,
        },
    )


def main() -> None:
    import uvicorn
    port = int(os.environ.get("CC_TILE_GATE_PORT", "8790"))
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()