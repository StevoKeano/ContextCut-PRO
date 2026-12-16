# JEPA Multimodal Lazy VLM Decode (`contextcut_mm_latent`)

## Architecture & Endpoints
- **Proxy / Ingest Front Door:** `http://127.0.0.1:18788/v1/chat/completions` (`openclaw`)
- **OpenCLIP Latent Embedder:** `http://192.168.137.1:8190/v1/embed` (`ViT-L-14`, 768-dim)
- **Vector Store:** Qdrant `contextcut_mm_latent` (`http://127.0.0.1:6333`)
- **Artifact Store:** `~/contextcut/artifacts/mm/<sha256>.<ext>` (UUID derived from first 32 hex chars of SHA-256)
- **Vision-Language Decoder:** `qwen4-cc:latest` (`qwen3vl_merger` projector) on `http://192.168.137.1:11434/api/chat`

## Key Implementation Rules
1. **Disable Reasoning Tokens (`"think": false`):** `qwen4-cc:latest` defaults to emitting `message.thinking` before `message.content`. Passing `"think": false` in the `/api/chat` payload prevents token-budget exhaustion and empty `content` responses.
2. **Use a General Visual + UI Extraction Prompt:** Restricting the prompt to UI screenshots causes non-UI photographs to return sparse or refused outputs. Prompting for both scene details (subjects, clothing, setting, objects, colors) and visible text/UI state works across photos and screenshots.
3. **Explicit Upstream & Timeout:** Always pass `CONTEXTCUT_UPSTREAM=http://192.168.137.1:11434` (standalone scripts default to `localhost:11434`) and `timeout=180` to accommodate cold-loading the 37.3 GB GGUF vision model.
4. **Content-Addressed Deduplication:** Re-ingesting identical file bytes upserts the same Qdrant point UUID and resets `decoded: false` and `decoded_text: null`.

## 1. Submit / Ingest a New Image File Path
Pass the target image path as the trailing argument (`~/contextcut/image.png`):

```bash
python3 -c 'import sys,base64,mimetypes,json,urllib.request; p=sys.argv[1]; m=mimetypes.guess_type(p)[0] or "image/png"; b=base64.b64encode(open(p,"rb").read()).decode(); req=urllib.request.Request("[http://127.0.0.1:18788/v1/chat/completions](http://127.0.0.1:18788/v1/chat/completions)", data=json.dumps({"model":"qwen4-cc:latest","stream":False,"think":False,"max_tokens":128,"messages":[{"role":"user","content":[{"type":"text","text":"Index this image."},{"type":"image_url","image_url":{"url":f"data:{m};base64,{b}"}}]}]}).encode(), headers={"Content-Type":"application/json"}); print(json.loads(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=90).read())["choices"][0]["message"]["content"])' ~/contextcut/image.png
```

## 2. Verified Batch Decode / Backfill Command
Run on `openclaw` to decode any unpopulated points in `contextcut_mm_latent` and persist `decoded_text` to Qdrant:

```bash
python3 -c '
import sys, time, json, base64, urllib.request
sys.path.insert(0, "/home/steve/contextcut")
import jepa_protocol as jp
qc = jp._get_qdrant_client()
pts, _ = qc.scroll(collection_name=jp.JEPA_QDRANT_COLLECTION, limit=10, with_payload=True, with_vectors=False)
prompt = "Describe this image in concise, factual detail for later memory retrieval: main subjects, clothing, setting, objects, colors, and any visible text or UI elements."
for p in pts:
    if p.payload.get("decoded_text"):
        continue
    b64 = base64.b64encode(open(p.payload["artifact_path"], "rb").read()).decode("ascii")
    body = json.dumps({
        "model": "qwen4-cc:latest",
        "stream": False,
        "think": False,
        "options": {"temperature": 0},
        "messages": [{"role": "user", "content": prompt, "images": [b64]}],
    }).encode()
    req = urllib.request.Request("[http://192.168.137.1:11434/api/chat](http://192.168.137.1:11434/api/chat)", data=body, headers={"Content-Type": "application/json"})
    txt = json.loads(urllib.request.urlopen(req, timeout=180).read())["message"]["content"].strip()
    jp._qdrant_payload_update(str(p.id), {"decoded": True, "decoded_text": txt, "decoded_at": time.time()})
    print(p.id, "->", txt)
'
```

## 3. Verify Stored Payloads
```bash
curl -s --noproxy '*' -X POST "[http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll](http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll)" \
  -H "Content-Type: application/json" \
  -d '{"limit": 10, "with_payload": true, "with_vector": false}' | jq '.result.points[] | {id, decoded: .payload.decoded, decoded_text: .payload.decoded_text}'
```

## 4. Bake `"think": False` & General Prompt into `jepa_protocol.py`
Run this on `openclaw` so automatic lazy decodes inside `jepa_protocol.py` match the batch script:

```bash
python3 -c '
from pathlib import Path
p = Path("/home/steve/contextcut/jepa_protocol.py")
s = p.read_text()
old_prompt = """    prompt = (
        "Extract the useful visual state from this screenshot/image for later retrieval. "
        "Return concise plain text only. Include: UI/screen type, key visible labels, "
        "errors/warnings, numeric values, and any actionable state. No speculation."
    )"""
new_prompt = """    prompt = (
        "Describe this image in concise, factual detail for later memory retrieval: "
        "main subjects, clothing, setting, objects, colors, and any visible text or UI elements."
    )"""
old_body = """    chat_body = {
        "model": model,
        "stream": False,"""
new_body = """    chat_body = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0},"""
assert old_prompt in s and old_body in s, "Anchor mismatch"
p.write_text(s.replace(old_prompt, new_prompt, 1).replace(old_body, new_body, 1))
print("Updated jepa_protocol.py")
'
sed -i 's/^JEPA_LAZY_VLM_MODEL=.*/JEPA_LAZY_VLM_MODEL=qwen4-cc:latest/' ~/contextcut/.env
cd ~/contextcut && ./stop.sh && ./start.sh
```
