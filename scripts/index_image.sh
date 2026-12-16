#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: $0 <image_path>" >&2
  exit 1
fi

IMG_PATH="$1"
if [ ! -f "$IMG_PATH" ]; then
  echo "Error: file not found: $IMG_PATH" >&2
  exit 1
fi

python3 - "$IMG_PATH" << 'PY'
import base64
import hashlib
import json
import mimetypes
import sys
import time
import urllib.request
import uuid

img_path = sys.argv[1]
raw = open(img_path, "rb").read()
point_id = str(uuid.UUID(hashlib.sha256(raw).hexdigest()[:32]))
mime = mimetypes.guess_type(img_path)[0] or "image/jpeg"
b64 = base64.b64encode(raw).decode("ascii")

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def post_json(url, payload, timeout=180):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def get_json(url, timeout=30):
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

# 1. Ingest image via ContextCut proxy (embeds via OpenCLIP & upserts Qdrant point)
post_json(
    "http://127.0.0.1:18788/v1/chat/completions",
    {
        "model": "qwen4-cc:latest",
        "stream": False,
        "max_tokens": 64,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Index this image."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
    },
    timeout=90,
)

# 2. Check if Qdrant already has decoded_text for this point
pt = get_json(f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{point_id}")
payload = pt.get("result", {}).get("payload", {})
decoded_text = payload.get("decoded_text")

# 3. Decode with qwen4-cc:latest (think=False, temp=0) if not yet populated
if not decoded_text:
    prompt = (
        "Describe this image in concise, factual detail for later memory retrieval: "
        "main subjects, clothing, setting, objects, colors, and any visible text or UI elements."
    )
    vlm_resp = post_json(
        "http://192.168.137.1:11434/api/chat",
        {
            "model": "qwen4-cc:latest",
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
            "messages": [{"role": "user", "content": prompt, "images": [b64]}],
        },
        timeout=180,
    )
    decoded_text = vlm_resp["message"]["content"].strip()

    post_json(
        "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/payload",
        {
            "payload": {
                "decoded": True,
                "decoded_text": decoded_text,
                "decoded_at": time.time(),
            },
            "points": [point_id],
        },
        timeout=30,
    )

print(json.dumps({"id": point_id, "decoded": True, "decoded_text": decoded_text}, indent=2))
PY
