#!/usr/bin/env python3
r'''
JEPA / joint-embedding sidecar for ContextCut-PRO (RTX 4090 host).

Runs on the Windows RTX4090 host (192.168.137.1) and serves normalized vectors
for BOTH images and text in a shared latent space. ContextCut's proxy (openclaw)
calls this endpoint; it never runs the heavy model itself.

Endpoints:
  POST /v1/embed  {"image_b64":"...","mime":"image/png"} -> {"vector":[...], "dim":768, "backend":"..."}
  POST /v1/embed  {"text":"..."}                        -> {"vector":[...], "dim":768, "backend":"..."}
  GET  /health    -> {"ok":true,"backend":"...","dim":768,"device":"cuda"}

Run (Windows PowerShell, on RTX4090 host):
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  pip install fastapi uvicorn pillow torch torchvision --index-url https://download.pytorch.org/whl/cu126
  pip install open_clip_torch transformers sentencepiece
  $env:JEPA_BACKEND="openclip"   # openclip|siglip|mock
  $env:JEPA_MODEL="ViT-L-14"     # openclip model name (default)
  $env:JEPA_PRETRAINED="laion2b_s32b_b82k"
  python tools/jepa_embed_server.py --host 0.0.0.0 --port 8190

Notes:
- Default backend tries openclip (ViT-L-14, 768-d) then siglip, then mock.
- "mock" returns deterministic hash-based vectors (for wiring tests only).
- Output vectors are L2-normalized.
'''

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="ContextCut JEPA Embed Sidecar", version="0.1.0")

BACKEND_NAME = "uninitialized"
MODEL_NAME = ""
DEVICE = "cpu"
DIM = 0
_model = None
_preprocess = None
_tokenizer = None
_siglip = None
_siglip_proc = None


class EmbedRequest(BaseModel):
    text: Optional[str] = None
    image_b64: Optional[str] = None
    mime: Optional[str] = None


def _l2(vec: list[float]) -> list[float]:
    norm = sum(x * x for x in vec) ** 0.5
    if norm <= 0:
        return vec
    return [float(x / norm) for x in vec]


def _mock_vec(text: str = "", image_bytes: bytes = b"") -> list[float]:
    # Deterministic 768-d pseudo-vector for wiring tests only.
    h = hashlib.sha256()
    if image_bytes:
        h.update(b"img:")
        h.update(image_bytes[:65536])
        h.update(str(len(image_bytes)).encode())
    else:
        h.update(b"txt:")
        h.update((text or "").strip().lower().encode("utf-8", errors="ignore"))
    seed = h.digest()
    # expand deterministically
    out = []
    buf = seed
    while len(out) < 768:
        buf = hashlib.sha256(buf).digest()
        for b in buf:
            out.append((b / 127.5) - 1.0)
            if len(out) >= 768:
                break
    return _l2(out[:768])


def _decode_image(image_b64: str) -> "Image.Image":
    from PIL import Image

    s = (image_b64 or "").strip()
    if s.startswith("data:"):
        s = s.split(",", 1)[1]
    raw = base64.b64decode(s, validate=False)
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    return img


def _load_openclip() -> bool:
    global _model, _preprocess, _tokenizer, BACKEND_NAME, MODEL_NAME, DEVICE, DIM
    try:
        import torch
        import open_clip

        model_name = os.getenv("JEPA_MODEL", "ViT-L-14")
        pretrained = os.getenv("JEPA_PRETRAINED", "laion2b_s32b_b82k")
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model, _, preprocess = open_clip.create_model_and_transforms(model_name, pretrained=pretrained, device=device)
        model.eval()
        tokenizer = open_clip.get_tokenizer(model_name)
        # infer dim
        with torch.no_grad():
            t = tokenizer(["dim probe"])
            t = t.to(device)
            v = model.encode_text(t)
            dim = int(v.shape[-1])
        _model, _preprocess, _tokenizer = model, preprocess, tokenizer
        BACKEND_NAME = f"openclip:{model_name}:{pretrained}"
        MODEL_NAME = model_name
        DEVICE = device
        DIM = dim
        return True
    except Exception as e:
        print(f"[jepa-sidecar] openclip unavailable: {e}")
        return False


def _load_siglip() -> bool:
    global _siglip, _siglip_proc, BACKEND_NAME, MODEL_NAME, DEVICE, DIM
    try:
        import torch
        from transformers import AutoModel, AutoProcessor

        model_name = os.getenv("JEPA_SIGLIP_MODEL", "google/siglip-base-patch16-224")
        device = "cuda" if torch.cuda.is_available() else "cpu"
        proc = AutoProcessor.from_pretrained(model_name)
        model = AutoModel.from_pretrained(model_name).to(device)
        model.eval()
        # infer dim
        with torch.no_grad():
            inputs = proc(text=["dim probe"], padding="max_length", return_tensors="pt")
            inputs = {k: v.to(device) for k, v in inputs.items()}
            feats = model.get_text_features(**inputs)
            dim = int(feats.shape[-1])
        _siglip, _siglip_proc = model, proc
        BACKEND_NAME = f"siglip:{model_name}"
        MODEL_NAME = model_name
        DEVICE = device
        DIM = dim
        return True
    except Exception as e:
        print(f"[jepa-sidecar] siglip unavailable: {e}")
        return False


def _load_backend() -> None:
    global BACKEND_NAME, DIM, DEVICE
    choice = os.getenv("JEPA_BACKEND", "auto").strip().lower()
    if choice == "mock":
        BACKEND_NAME, DIM, DEVICE = "mock", 768, "cpu"
        return
    if choice == "openclip":
        if not _load_openclip():
            raise RuntimeError("JEPA_BACKEND=openclip but openclip failed to load")
        return
    if choice == "siglip":
        if not _load_siglip():
            raise RuntimeError("JEPA_BACKEND=siglip but siglip failed to load")
        return
    # auto
    if _load_openclip():
        return
    if _load_siglip():
        return
    BACKEND_NAME, DIM, DEVICE = "mock", 768, "cpu"
    print("[jepa-sidecar] WARNING: falling back to mock backend (no real encoder loaded)")


def _embed_text(text: str) -> list[float]:
    if BACKEND_NAME == "mock" or _model is None and _siglip is None:
        return _mock_vec(text=text)
    if BACKEND_NAME.startswith("openclip:"):
        import torch

        with torch.no_grad():
            tokens = _tokenizer([text]).to(DEVICE)
            feat = _model.encode_text(tokens)
            feat = feat / feat.norm(dim=-1, keepdim=True)
            return [float(x) for x in feat[0].detach().cpu().tolist()]
    if BACKEND_NAME.startswith("siglip:"):
        import torch

        with torch.no_grad():
            inputs = _siglip_proc(text=[text], padding="max_length", return_tensors="pt")
            inputs = {k: v.to(DEVICE) for k, v in inputs.items()}
            feat = _siglip.get_text_features(**inputs)
            feat = feat / feat.norm(dim=-1, keepdim=True)
            return [float(x) for x in feat[0].detach().cpu().tolist()]
    return _mock_vec(text=text)


def _embed_image(image_b64: str) -> list[float]:
    if BACKEND_NAME == "mock" or _model is None and _siglip is None:
        # decode bytes for deterministic mock
        try:
            s = image_b64.strip()
            if s.startswith("data:"):
                s = s.split(",", 1)[1]
            raw = base64.b64decode(s, validate=False)
        except Exception:
            raw = image_b64.encode("utf-8", errors="ignore")
        return _mock_vec(image_bytes=raw)
    img = _decode_image(image_b64)
    if BACKEND_NAME.startswith("openclip:"):
        import torch

        with torch.no_grad():
            image = _preprocess(img).unsqueeze(0).to(DEVICE)
            feat = _model.encode_image(image)
            feat = feat / feat.norm(dim=-1, keepdim=True)
            return [float(x) for x in feat[0].detach().cpu().tolist()]
    if BACKEND_NAME.startswith("siglip:"):
        import torch

        with torch.no_grad():
            inputs = _siglip_proc(images=img, return_tensors="pt")
            inputs = {k: v.to(DEVICE) for k, v in inputs.items()}
            feat = _siglip.get_image_features(**inputs)
            feat = feat / feat.norm(dim=-1, keepdim=True)
            return [float(x) for x in feat[0].detach().cpu().tolist()]
    return _mock_vec(image_bytes=image_b64.encode("utf-8", errors="ignore"))


@app.on_event("startup")
def _startup() -> None:
    _load_backend()
    print(f"[jepa-sidecar] ready backend={BACKEND_NAME} dim={DIM} device={DEVICE}")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "backend": BACKEND_NAME, "model": MODEL_NAME, "dim": DIM, "device": DEVICE}


@app.post("/v1/embed")
def embed(req: EmbedRequest) -> dict[str, Any]:
    has_text = bool((req.text or "").strip())
    has_img = bool((req.image_b64 or "").strip())
    if has_text == has_img:
        raise HTTPException(status_code=400, detail="provide exactly one of 'text' or 'image_b64'")
    try:
        if has_img:
            vec = _embed_image(req.image_b64 or "")
            modality = "image"
        else:
            vec = _embed_text((req.text or "").strip())
            modality = "text"
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"embed failed: {type(e).__name__}: {e}")
    if not vec:
        raise HTTPException(status_code=500, detail="empty vector")
    return {"vector": vec, "dim": len(vec), "backend": BACKEND_NAME, "modality": modality}


def main() -> None:
    parser = argparse.ArgumentParser(description="ContextCut JEPA embed sidecar")
    parser.add_argument("--host", default=os.getenv("JEPA_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("JEPA_PORT", "8190")))
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
