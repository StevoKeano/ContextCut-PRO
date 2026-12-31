#!/usr/bin/env python3
"""Phone camera web app: capture -> Ollama vision -> BlueTTS speech.

Standalone, no external deps beyond fastapi/uvicorn (already installed).
Binds 0.0.0.0:8787. Frontend served at /, API at /api/*.
"""
import asyncio
import base64
import io
import os
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request, UploadFile
from fastapi.responses import JSONResponse, Response

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://192.168.137.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen4-cc:latest")
TTS_URL = os.getenv("TTS_URL", "http://192.168.137.1:8000/v1")
TTS_VOICE = os.getenv("TTS_VOICE", "noa")
JEPA_EMBED_URL = os.getenv("JEPA_EMBED_URL", "http://192.168.137.1:8190/v1/embed")

MAX_UPLOAD_BYTES = 12 * 1024 * 1024  # 12 MB
AUDIO_CACHE: dict[str, bytes] = {}
AUDIO_CACHE_ORDER: list[str] = []

app = FastAPI(title="Phone Camera Eyes")

FRONTEND_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Camera Eyes</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px; font-family: -apple-system, system-ui, sans-serif;
    background: #111; color: #eee; display: flex; flex-direction: column;
    align-items: center; gap: 14px; min-height: 100dvh;
  }
  h1 { font-size: 1.1rem; margin: 4px 0; font-weight: 600; }
  #status {
    font-size: 0.9rem; padding: 6px 14px; border-radius: 999px;
    background: #2a2a2a; color: #8f8;
  }
  #status.busy { background: #333; color: #fc6; }
  #status.err { background: #400; color: #f88; }
  #captureBtn {
    font-size: 1.05rem; padding: 16px 28px; border-radius: 14px; border: 0;
    background: #2563eb; color: #fff; font-weight: 600; cursor: pointer;
    width: 100%; max-width: 420px;
  }
  #captureBtn:disabled { background: #333; color: #777; }
  #preview { max-width: 100%; border-radius: 12px; display: none; }
  #result {
    display: none; width: 100%; max-width: 420px; background: #1d1d1d;
    border-radius: 12px; padding: 14px; font-size: 0.95rem; line-height: 1.5;
    white-space: pre-wrap;
  }
  #audioRow { display: none; gap: 10px; }
  #audioRow button {
    padding: 10px 20px; border-radius: 10px; border: 0; background: #333;
    color: #eee; font-size: 0.95rem; cursor: pointer;
  }
  audio { width: 100%; max-width: 420px; display: none; }
</style>
</head>
<body>
<h1>Camera Eyes</h1>
<div id="status">Ready</div>
<input id="fileInput" type="file" accept="image/*" capture="environment" hidden>
<button id="captureBtn">Take Photo</button>
<img id="preview" alt="">
<div id="result"></div>
<div id="audioRow">
  <button id="replayBtn">Replay</button>
  <button id="muteBtn">Mute</button>
</div>
<audio id="player"></audio>
<script>
const $ = (id) => document.getElementById(id);
const statusEl = $("status"), fileInput = $("fileInput"), captureBtn = $("captureBtn");
const preview = $("preview"), result = $("result"), player = $("player");
const audioRow = $("audioRow");
let muted = false;

function setStatus(text, cls) {
  statusEl.textContent = text;
  statusEl.className = cls || "";
}

captureBtn.addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", onFile);
$("replayBtn").addEventListener("click", () => { player.currentTime = 0; player.play().catch(() => {}); });
$("muteBtn").addEventListener("click", () => {
  muted = !muted;
  player.muted = muted;
  $("muteBtn").textContent = muted ? "Unmute" : "Mute";
});

async function compress(file) {
  const bitmap = await createImageBitmap(file);
  const max = 1024;
  let { width, height } = bitmap;
  const scale = Math.min(1, max / Math.max(width, height));
  width = Math.round(width * scale); height = Math.round(height * scale);
  const canvas = document.createElement("canvas");
  canvas.width = width; canvas.height = height;
  canvas.getContext("2d").drawImage(bitmap, 0, 0, width, height);
  const blob = await new Promise((res) =>
    canvas.toBlob(res, "image/jpeg", 0.75));
  return blob;
}

async function onFile() {
  const file = fileInput.files[0];
  if (!file) return;
  fileInput.value = "";
  captureBtn.disabled = true;
  result.style.display = "none";
  audioRow.style.display = "none";
  player.pause(); player.removeAttribute("src"); player.load();

  try {
    setStatus("Uploading", "busy");
    const blob = await compress(file);
    preview.src = URL.createObjectURL(blob);
    preview.style.display = "block";

    const form = new FormData();
    form.append("photo", blob, "photo.jpg");
    setStatus("Interpreting", "busy");
    const resp = await fetch("/api/interpret", { method: "POST", body: form });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));

    result.textContent = data.text;
    result.style.display = "block";
    setStatus("Done");

    if (data.audio_url) {
      player.src = data.audio_url;
      player.play().catch(() => { audioRow.style.display = "flex"; });
      player.onended = () => {};
      audioRow.style.display = "flex";
    } else if ("speechSynthesis" in window && data.speech) {
      const u = new SpeechSynthesisUtterance(data.speech);
      speechSynthesis.cancel();
      speechSynthesis.speak(u);
    }
  } catch (err) {
    setStatus("Error: " + err.message, "err");
  } finally {
    captureBtn.disabled = false;
  }
}
</script>
</body>
</html>"""


@app.get("/")
async def index():
    return Response(content=FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/api/health")
async def health():
    ollama_ok = False
    tts_ok = False
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(OLLAMA_URL + "/api/tags")
            ollama_ok = r.status_code == 200
    except Exception:
        pass
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(TTS_URL + "/models")
            tts_ok = r.status_code == 200
    except Exception:
        pass
    return {"ollama": ollama_ok, "tts": tts_ok}


@app.post("/api/interpret")
async def interpret(request: Request):
    form = await request.form()
    upload: UploadFile | None = form.get("photo")
    if upload is None:
        return JSONResponse({"error": "no photo uploaded"}, status_code=400)

    t0 = time.perf_counter()
    data = await upload.read()
    t_body = time.perf_counter()
    if len(data) > MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "photo too large (max 12 MB)"}, status_code=413)
    if not data:
        return JSONResponse({"error": "empty photo"}, status_code=400)

    image_b64 = base64.b64encode(data).decode()

    prompt = (
        "Describe this photo clearly and concisely in 2-3 sentences. "
        "Focus on what is most notable. Be direct."
    )

    t_vlm0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(
                OLLAMA_URL + "/api/generate",
                json={
                    "model": OLLAMA_MODEL,
                    "prompt": prompt,
                    "images": [image_b64],
                    "stream": False,
                },
            )
            r.raise_for_status()
            text = r.json().get("response", "").strip()
    except Exception as exc:
        return JSONResponse({"error": f"vision failed: {exc}"}, status_code=502)
    t_vlm1 = time.perf_counter()

    if not text:
        return JSONResponse({"error": "vision returned empty response"}, status_code=502)
    print(f"[INTERPRET] ({len(data) // 1024} KB) {text}", flush=True)

    async def _run_tts():
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.5, read=20.0)) as client:
                r = await client.post(
                    TTS_URL + "/audio/speech",
                    json={
                        "model": "bluev3",
                        "input": text,
                        "voice": TTS_VOICE,
                        "response_format": "wav",
                        "speed": 1.0,
                    },
                )
                if r.status_code == 200 and r.content:
                    audio_id = uuid.uuid4().hex
                    AUDIO_CACHE[audio_id] = r.content
                    AUDIO_CACHE_ORDER.append(audio_id)
                    while len(AUDIO_CACHE_ORDER) > 8:
                        AUDIO_CACHE.pop(AUDIO_CACHE_ORDER.pop(0), None)
                    return f"/api/audio/{audio_id}"
        except Exception:
            pass  # frontend falls back to speechSynthesis
        return ""

    async def _run_jepa():
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(JEPA_EMBED_URL, json={"image_b64": image_b64})
        except Exception:
            pass

    t_par0 = time.perf_counter()
    audio_url, _ = await asyncio.gather(_run_tts(), _run_jepa())
    t_par1 = time.perf_counter()
    print(f"[TIMING] body_ms={(t_body - t0) * 1000:.0f} vlm_ms={(t_vlm1 - t_vlm0) * 1000:.0f} tts_and_jepa_ms={(t_par1 - t_par0) * 1000:.0f} total_ms={(t_par1 - t0) * 1000:.0f}", flush=True)

    return {"text": text, "speech": text, "audio_url": audio_url}


@app.get("/api/audio/{audio_id}")
async def get_audio(audio_id: str):
    audio = AUDIO_CACHE.get(audio_id)
    if audio is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(content=audio, media_type="audio/wav")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8787, log_level="info")