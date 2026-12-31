"""HTML page builders extracted from qdrant_proxy_final/legacy.py."""
from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path
from typing import Any




class _LegacyProxy:
    def __getattr__(self, name: str):
        from . import legacy
        return getattr(legacy, name)

_legacy = _LegacyProxy()

def make_settings_page():
    current_provider = _legacy._provider_name
    current_url = (
        _legacy._custom_base_url
        if current_provider == "Custom"
        else _legacy.PROVIDERS.get(current_provider, {}).get("url", "")
    )
    custom_url_value = _legacy._custom_base_url
    selected_model_value = _legacy._selected_model or _legacy.DEFAULT_MODEL
    selected_model_js = json.dumps(selected_model_value)
    ollama_input_url = _legacy._ollama_url if _legacy._ollama_url else _legacy.UPSTREAM
    diffusion_input_url = _legacy.DIFFUSION_WORKER_URL
    diffusion_checked = " checked" if _legacy.DIFFUSION_ENABLED else ""
    tts_input_url = _legacy.TTS_BASE_URL
    tts_voice = _legacy.tts_client.normalize_voice(_legacy.TTS_DEFAULT_VOICE)
    tts_format = _legacy.tts_client.normalize_format(_legacy.TTS_FORMAT)
    tts_checked = " checked" if _legacy.TTS_ENABLED else ""
    tts_voice_options = "".join(
        f'<option value="{v}" {"selected" if v == tts_voice else ""}>{v}</option>'
        for v in _legacy.tts_client.NATIVE_VOICES
    )
    tts_format_options = "".join(
        f'<option value="{f}" {"selected" if f == tts_format else ""}>{f}</option>'
        for f in ("wav", "pcm", "mp3", "flac", "opus", "aac")
    )
    has_key = bool(_legacy._api_key)
    masked_key = "••••••••••••••••" if has_key else ""
    provider_opts = "".join(
        f'<option value="{k}" {"selected" if k == current_provider else ""}>{k}</option>'
        for k in _legacy.PROVIDERS.keys()
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ContextCut-PRO — Settings</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Syne:wght@400;700;800&display=swap" rel="stylesheet">
<style>
:root{{--bg:#0d111e;--surf:#131a2b;--surf2:#182233;--border:#1e2d42;--text:#d1dce8;--muted:#5a7a9a;--accent:#00d4ff;--green:#22c55e;--yellow:#f59e0b;--red:#ef4444;--th-bg:#0a1628;--hit-bg:#0a1a2e;--hover-bg:#1e293b;--active-bg:#0f172a;--r:6px}}
.light{{--bg:#f4f7fb;--surf:#fff;--surf2:#edf2f7;--border:#cbd5e1;--text:#0f172a;--muted:#475569;--accent:#0284c7;--th-bg:#e2e8f0;--hit-bg:#f1f5f9;--hover-bg:#f1f5f9;--active-bg:#e2e8f0}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--text);font-family:'JetBrains Mono',monospace;font-size:13px;display:flex;flex-direction:column;height:100vh;transition:background .3s,color .3s}}
.header{{background:var(--surf);border-bottom:1px solid var(--border);padding:0 20px;display:flex;align-items:center;gap:14px;height:48px;flex-shrink:0}}
.logo{{font-family:'Syne',sans-serif;font-size:20px;font-weight:800;color:var(--accent);letter-spacing:-.5px}}
.logo span{{color:var(--text)}}
.logo-info{{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;margin-left:6px;border:1px solid var(--border);border-radius:50%;color:var(--muted);font-size:10px;font-weight:600;line-height:1;text-decoration:none;vertical-align:middle}}
.logo-info:hover{{color:var(--accent);border-color:var(--accent);background:var(--surf2)}}
.back-btn{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 10px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace;margin-left:auto;text-decoration:none}}
.back-btn:hover{{color:var(--text);border-color:var(--accent)}}
.tog{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:13px;cursor:pointer;line-height:1;flex-shrink:0}}
.tog:hover{{color:var(--text);border-color:var(--accent)}}
.container{{flex:1;overflow-y:auto;padding:20px;display:flex;justify-content:center;align-items:flex-start}}
.card{{background:var(--surf);border:1px solid var(--border);border-radius:var(--r);padding:20px;width:100%;max-width:500px}}
.card h2{{font-family:'Syne',sans-serif;font-size:18px;margin-bottom:16px;color:var(--accent)}}
.form-group{{margin-bottom:16px}}
.form-group label{{display:block;font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.1em;margin-bottom:6px}}
.form-group select,.form-group input{{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:13px;outline:none}}
.form-group select:focus,.form-group input:focus{{border-color:var(--accent)}}
.form-group select{{cursor:pointer}}
.form-group select option{{background:var(--surf);color:var(--text)}}
.btn{{background:var(--accent);color:#000;border:none;border-radius:var(--r);padding:8px 16px;font-family:'Syne',sans-serif;font-weight:700;font-size:13px;cursor:pointer}}
.btn:hover{{opacity:.85}}
.btn:disabled{{opacity:.4;cursor:not-allowed}}
.btn-secondary{{background:transparent;border:1px solid var(--border);color:var(--muted)}}
.btn-secondary:hover{{color:var(--text);border-color:var(--accent)}}
.btn-row{{display:flex;gap:8px;margin-top:8px}}
#modelList{{max-height:200px;overflow-y:auto;background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:8px;margin-top:8px;display:none}}
#modelList.show{{display:block}}
#modelList div{{padding:6px 8px;cursor:pointer;border-radius:3px;font-size:12px}}
#modelList div:hover{{background:var(--surf2);color:var(--accent)}}
.status{{font-size:11px;margin-top:8px;min-height:16px}}
.status.ok{{color:var(--green)}}
.status.err{{color:var(--red)}}
.hidden{{display:none}}
</style>
</head>
<body>
<div class="header">
  <div class="logo">ContextCut<span>-PRO</span><a class="logo-info" href="https://github.com/StevoKeano/ContextCut-PRO/blob/main/README.md" target="_blank" rel="noopener noreferrer" title="README / documentation" aria-label="Open README on GitHub">i</a></div>
  <button class="tog" id="togBtn" title="Toggle day/night">☀</button>
  <a href="/" class="back-btn">← Back to Dashboard</a>
</div>
<div class="container">
  <div class="card">
    <h2>LLM Provider Settings</h2>
    
    <div class="form-group">
      <label>Provider</label>
      <select id="providerSelect" onchange="onProviderChange()">
        {provider_opts}
      </select>
    </div>

    <div id="cloudWarning" style="display:none;background:#2a0a0a;border:1px solid #dc2626;border-radius:6px;padding:12px;margin-bottom:16px">
      <div style="color:#ef4444;font-weight:700;font-size:13px;margin-bottom:4px">&#9888; DATA LEAVES YOUR MACHINE</div>
      <div style="color:#fca5a5;font-size:11px;line-height:1.5">This provider runs on remote servers. Your queries, context from your knowledge base, and conversation history will be sent to a third party. Review their privacy policy and terms of service before use. Only local/LAN endpoints keep your data on your network.</div>
    </div>
    <div id="localLanNotice" style="display:none;background:#052e16;border:1px solid #166534;border-radius:6px;padding:12px;margin-bottom:16px">
      <div style="color:#4ade80;font-weight:700;font-size:13px;margin-bottom:4px">&#9989; LOCAL/LAN ENDPOINT</div>
      <div style="color:#bbf7d0;font-size:11px;line-height:1.5">This endpoint resolves to localhost or a private LAN address. Data stays on your machine/network, not a third-party cloud.</div>
    </div>

    <div class="form-group hidden" id="ollamaUrlGroup">
      <label>Ollama URL</label>
      <input type="text" id="ollamaUrl" list="llmEndpointList" value="{ollama_input_url}" placeholder="http://localhost:11434">
    </div>

    <div class="form-group hidden" id="customUrlGroup">
      <label>Base URL</label>
      <input type="text" id="customUrl" list="llmEndpointList" value="{html.escape(custom_url_value)}" placeholder="http://localhost:8080">
    </div>

    <datalist id="llmEndpointList"></datalist>
    <datalist id="diffusionEndpointList"></datalist>
    <datalist id="ttsEndpointList"></datalist>
    <div class="btn-row" style="margin-bottom:12px">
      <button type="button" class="btn btn-secondary" id="scanPortsBtn" onclick="scanLocalEndpoints()">🔍 Scan Local Ports</button>
      <span class="status" id="scanPortsStatus"></span>
    </div>

    <div class="form-group">
      <label>API Key</label>
      <input type="password" id="apiKey" value="{masked_key}" placeholder="Enter your API key">
      <div style="font-size:10px;color:var(--muted);margin-top:4px">{'A key is saved (shown masked). Leave the field unchanged to keep it.' if has_key else 'Stored encrypted on disk. Only your machine can decrypt it.'}</div>
    </div>

    <div class="form-group hidden" id="freeOnlyGroup">
      <label style="cursor:pointer;display:flex;align-items:center;gap:8px">
        <input type="checkbox" id="freeOnly" style="width:auto;accent-color:var(--accent)"{" checked" if _legacy._free_only else ""}>
        Only free models (OpenRouter)
      </label>
    </div>

    <div class="form-group hidden" id="ollamaLocalGroup">
      <label style="cursor:pointer;display:flex;align-items:center;gap:8px">
        <input type="checkbox" id="ollamaLocalOnly" style="width:auto;accent-color:var(--accent)"{" checked" if _legacy._local_only else ""}>
        Local models only (exclude cloud)
      </label>
    </div>

    <div class="form-group">
      <label>Available Models</label>
      <div class="btn-row">
        <button class="btn" id="fetchBtn" onclick="fetchModels()">Fetch Models</button>
        <span class="status" id="fetchStatus"></span>
      </div>
      <div id="modelList"></div>
      <div id="selectedModel" style="font-size:12px;color:var(--accent);margin-top:6px"></div>
    </div>

    <div class="btn-row">
      <button class="btn" id="saveBtn" onclick="saveSettings()">Save & Switch</button>
      <span class="status" id="saveStatus"></span>
    </div>

    <div class="form-group">
      <label>Diffusion Worker URL</label>
      <input type="text" id="diffusionWorkerUrl" list="diffusionEndpointList" value="{diffusion_input_url}" placeholder="http://127.0.0.1:8189">
      <label style="cursor:pointer;display:flex;align-items:center;gap:8px;margin-top:8px">
        <input type="checkbox" id="diffusionEnabled" style="width:auto;accent-color:var(--accent)"{diffusion_checked}>
        Enable local image generation / editing
      </label>
      <div style="font-size:10px;color:var(--muted);margin-top:4px">Requires a separate diffusion worker and venv. Ollama weights are unloaded before generation.</div>
      <div class="btn-row">
        <button type="button" class="btn btn-secondary" id="testDiffusionBtn" onclick="testDiffusionWorker()">🔌 Test Worker</button>
        <span class="status" id="diffusionTestStatus"></span>
      </div>
    </div>

    <div class="form-group">
      <label>Text-to-Speech (BlueTTS)</label>
      <input type="text" id="ttsBaseUrl" list="ttsEndpointList" value="{tts_input_url}" placeholder="http://localhost:8000/v1">
      <div class="btn-row" style="margin-top:6px">
        <select id="ttsVoice" style="width:48%" title="Default voice">{tts_voice_options}</select>
        <select id="ttsFormat" style="width:48%" title="Audio format">{tts_format_options}</select>
      </div>
      <label style="cursor:pointer;display:flex;align-items:center;gap:8px;margin-top:8px">
        <input type="checkbox" id="ttsEnabled" style="width:auto;accent-color:var(--accent)"{tts_checked}>
        Enable local speech (speak / audio_briefing tools)
      </label>
      <div style="font-size:10px;color:var(--muted);margin-top:4px">Always-on BlueV3 ONNX service; ContextCut only connects over HTTP. Prefer wav or pcm for lowest latency.</div>
      <div class="btn-row">
        <button type="button" class="btn btn-secondary" id="testTtsBtn" onclick="testTtsService()">🔊 Test Speech</button>
        <span class="status" id="ttsTestStatus"></span>
      </div>
    </div>

    <div class="form-group">
      <label>Glossary (JSON)</label>
      <textarea id="glossaryJson" rows="6" style="width:100%;background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:12px;outline:none;resize:vertical" placeholder='{{"term": ["alias1", "alias2"]}}'></textarea>
      <div style="font-size:10px;color:var(--muted);margin-top:4px">Canonical term → list of aliases. Used to expand vector-search queries with synonyms.</div>
      <div class="btn-row">
        <button type="button" class="btn btn-secondary" id="glossarySaveBtn" onclick="saveGlossary()">Save Glossary</button>
        <span class="status" id="glossaryStatus"></span>
      </div>
    </div>

    <div class="form-group">
      <label>Curations (.curations.json)</label>
      <textarea id="curationsJson" rows="6" style="width:100%;background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:12px;outline:none;resize:vertical" placeholder='{{"query": ["path/to/file.ext", ...]}}'></textarea>
      <div style="font-size:10px;color:var(--muted);margin-top:4px">Curated query → file mappings used to pin authoritative sources for vector search.</div>
      <div class="btn-row">
        <button type="button" class="btn btn-secondary" id="curationsSaveBtn" onclick="saveCurations()">Save Curations</button>
        <span class="status" id="curationsStatus"></span>
      </div>
    </div>

  </div>
</div>

<script>
const savedModelFromServer = {selected_model_js};
let selectedModelName = savedModelFromServer;

function renderSelectedModel() {{
  const el = document.getElementById('selectedModel');
  if (el) el.textContent = selectedModelName ? ('Selected: ' + selectedModelName) : '';
}}

function esc(s) {{
  return (s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}}

function escAttr(s) {{ return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/'/g,'&#39;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }}

function isLocalLanUrl(url) {{
  if (!url) return false;
  let u;
  try {{ u = new URL(url); }} catch(e) {{ return false; }}
  const host = (u.hostname || '').toLowerCase();
  if (!host) return false;
  if (host === 'localhost' || host === 'localhost.localdomain' || host.endsWith('.localhost') ||
      host.endsWith('.local') || host.endsWith('.internal') || host.endsWith('.lan') || host.endsWith('.home')) return true;
  if (/^127\\./.test(host) || host === '::1' || host === '0.0.0.0') return true;
  const m = host.match(/^(\\d+)\\.(\\d+)\\.(\\d+)\\.(\\d+)$/);
  if (!m) return false;
  const a = +m[1], b = +m[2];
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  if (a === 169 && b === 254) return true;
  return false;
}}

function updateEndpointWarning() {{
  const p = document.getElementById('providerSelect').value;
  const w = document.getElementById('cloudWarning');
  const n = document.getElementById('localLanNotice');
  let url = '';
  if (p === 'Ollama') url = document.getElementById('ollamaUrl').value;
  else if (p === 'Custom') url = document.getElementById('customUrl').value;
  const localLan = isLocalLanUrl(url);
  if (p === 'Ollama') {{
    w.style.display = 'none';
    n.style.display = localLan ? 'block' : 'none';
  }} else {{
    w.style.display = localLan ? 'none' : 'block';
    n.style.display = localLan ? 'block' : 'none';
  }}
}}

function scanLocalEndpoints() {{
  const status = document.getElementById('scanPortsStatus');
  if (status) {{ status.textContent = 'Scanning...'; status.className = 'status'; }}
  fetch('/api/endpoints/discover')
    .then(r => r.json())
    .then(data => {{
      const eps = data.endpoints || [];
      const fill = (listId, role) => {{
        const dl = document.getElementById(listId);
        if (!dl) return;
        const urls = [...new Set(eps.filter(e => e.role === role).map(e => e.url.replace(/(\\/api\\/tags|\\/health|\\/v1\\/models|\\/system_stats|\\/)\\/?$/, '').replace(/\\/$/, '')))];
        dl.innerHTML = urls.map(u => '<option value="' + u + '">').join('');
      }};
      fill('llmEndpointList', 'llm');
      fill('diffusionEndpointList', 'diffusion');
      fill('ttsEndpointList', 'tts');
      const ollama = document.getElementById('ollamaUrl');
      const custom = document.getElementById('customUrl');
      if (ollama && !ollama.value) {{
        const first = eps.find(e => e.role === 'llm');
        if (first) ollama.value = first.url.replace(/\\/api\\/tags$/, '');
      }}
      if (status) status.textContent = eps.length ? eps.length + ' live endpoint(s)' : 'None found';
    }})
    .catch(e => {{
      if (status) {{ status.textContent = 'Scan failed: ' + e.message; status.className = 'status err'; }}
    }});
}}

function onProviderChange() {{
  const p = document.getElementById('providerSelect').value;
  const o = document.getElementById('ollamaUrlGroup');
  const l = document.getElementById('ollamaLocalGroup');
  const c = document.getElementById('customUrlGroup');
  const f = document.getElementById('freeOnlyGroup');
  const k = document.getElementById('apiKey');
  if (p === 'Ollama') {{
    o.classList.remove('hidden');
    l.classList.remove('hidden');
    c.classList.add('hidden');
    f.classList.add('hidden');
    k.placeholder = 'Not required for local Ollama';
  }} else {{
    o.classList.add('hidden');
    l.classList.add('hidden');
    if (p === 'Custom') c.classList.remove('hidden');
    else c.classList.add('hidden');
    if (p === 'OpenRouter') f.classList.remove('hidden');
    else f.classList.add('hidden');
    k.placeholder = 'Enter your API key';
  }}
  updateEndpointWarning();
  hideModelList();
}}

function hideModelList() {{
  document.getElementById('modelList').classList.remove('show');
  document.getElementById('modelList').innerHTML = '';
  document.getElementById('fetchStatus').textContent = '';
  document.getElementById('selectedModel').textContent = '';
  selectedModelName = null;
}}

async function fetchModels() {{
  const status = document.getElementById('fetchStatus');
  status.textContent = 'Fetching...';
  status.className = 'status';
  try {{
    const provider = document.getElementById('providerSelect').value;
    const apiKey = document.getElementById('apiKey').value;
    const customUrl = document.getElementById('customUrl').value;
    const ollamaUrl = document.getElementById('ollamaUrl').value;
    const freeOnly = document.getElementById('freeOnly').checked;
    const localOnly = document.getElementById('ollamaLocalOnly').checked;
    const resp = await fetch('/api/settings/models', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{provider, api_key: apiKey, custom_url: customUrl, ollama_url: ollamaUrl, free_only: freeOnly, local_only: localOnly}})
    }});
    const data = await resp.json();
    if (data.error) {{
      status.textContent = 'Error: ' + data.error;
      status.className = 'status err';
      return;
    }}
    const list = document.getElementById('modelList');
    if (data.models && data.models.length) {{
      list.innerHTML = data.models.map(m => `<div onclick="selectModel('${{escAttr(m)}}')">${{esc(m)}}</div>`).join('');
      list.classList.add('show');
      status.textContent = `${{data.models.length}} models found`;
      status.className = 'status ok';
    }} else {{
      list.innerHTML = '<div style="color:var(--muted)">No models found</div>';
      list.classList.add('show');
    }}
  }} catch(e) {{
    status.textContent = 'Failed: ' + e.message;
    status.className = 'status err';
  }}
}}

function selectModel(name) {{
  selectedModelName = name;
  document.getElementById('modelList').classList.remove('show');
  document.getElementById('selectedModel').textContent = 'Selected: ' + name;
}}

async function saveSettings() {{
  const btn = document.getElementById('saveBtn');
  const status = document.getElementById('saveStatus');
  btn.disabled = true;
  status.textContent = 'Saving...';
  status.className = 'status';
  try {{
    const provider = document.getElementById('providerSelect').value;
    const apiKey = document.getElementById('apiKey').value;
    const customUrl = document.getElementById('customUrl').value;
    const ollamaUrl = document.getElementById('ollamaUrl').value;
    const diffusionWorkerUrl = document.getElementById('diffusionWorkerUrl').value;
    const diffusionEnabled = document.getElementById('diffusionEnabled').checked;
    const ttsBaseUrl = document.getElementById('ttsBaseUrl').value;
    const ttsVoice = document.getElementById('ttsVoice').value;
    const ttsFormat = document.getElementById('ttsFormat').value;
    const ttsEnabled = document.getElementById('ttsEnabled').checked;
    const freeOnly = document.getElementById('freeOnly').checked;
    const localOnly = document.getElementById('ollamaLocalOnly').checked;
    const resp = await fetch('/api/settings/provider', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{provider, api_key: apiKey, custom_url: customUrl, ollama_url: ollamaUrl, diffusion_worker_url: diffusionWorkerUrl, diffusion_enabled: diffusionEnabled, tts_base_url: ttsBaseUrl, tts_default_voice: ttsVoice, tts_format: ttsFormat, tts_enabled: ttsEnabled, free_only: freeOnly, local_only: localOnly, model: selectedModelName}})
    }});
    const data = await resp.json();
    if (data.ok) {{
      if (selectedModelName) {{
        localStorage.setItem('contextcut_model', selectedModelName);
        localStorage.setItem('cc_model', selectedModelName);
      }}
      if (typeof sessionId !== 'undefined' && sessionId) localStorage.setItem('contextcut_session', sessionId);
      const msgs = document.getElementById('messages');
      if (msgs) localStorage.setItem('contextcut_msgs', msgs.innerHTML);
      status.textContent = 'Saved! Switching to dashboard...';
      status.className = 'status ok';
      setTimeout(() => {{ window.location.href = '/'; }}, 500);
    }} else {{
      status.textContent = 'Error saving';
      status.className = 'status err';
    }}
  }} catch(e) {{
    status.textContent = 'Failed: ' + e.message;
    status.className = 'status err';
  }} finally {{
    btn.disabled = false;
  }}
}}

async function testDiffusionWorker() {{
  const btn = document.getElementById('testDiffusionBtn');
  const status = document.getElementById('diffusionTestStatus');
  const url = document.getElementById('diffusionWorkerUrl').value.trim();
  btn.disabled = true;
  status.className = 'status';
  status.textContent = 'Testing ' + url + ' ...';
  try {{
    const resp = await fetch('/api/diffusion/test?url=' + encodeURIComponent(url));
    const data = await resp.json();
    if (data.ok) {{
      status.className = 'status ok';
      status.textContent = 'OK (' + data.latency_ms + 'ms) ' + (data.models || []).length + ' models' + (data.enabled ? '' : ' — disabled');
    }} else {{
      status.className = 'status err';
      status.textContent = 'Failed: ' + (data.error || 'unknown error');
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Failed: ' + e.message;
  }} finally {{
    btn.disabled = false;
  }}
}}

async function testTtsService() {{
  const btn = document.getElementById('testTtsBtn');
  const status = document.getElementById('ttsTestStatus');
  const url = document.getElementById('ttsBaseUrl').value.trim();
  btn.disabled = true;
  status.className = 'status';
  status.textContent = 'Testing ' + url + ' ...';
  try {{
    const resp = await fetch('/api/tts/test?url=' + encodeURIComponent(url));
    const data = await resp.json();
    if (data.ok) {{
      status.className = 'status ok';
      status.textContent = 'Ready (' + data.latency_ms + 'ms)' + (data.enabled ? '' : ' — disabled');
    }} else {{
      status.className = 'status err';
      status.textContent = 'Failed: ' + (data.error || 'unknown error');
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Failed: ' + e.message;
  }} finally {{
    btn.disabled = false;
  }}
}}

(function(){{
  var t=localStorage.getItem('ccTheme');
  if(!t)t=window.matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light';
  if(t==='light')document.body.classList.add('light');
  var b=document.getElementById('togBtn');
  if(b)b.textContent=t==='light'?'☽':'☀';
}})();
function togTheme(){{
  document.body.classList.toggle('light');
  var l=document.body.classList.contains('light');
  localStorage.setItem('ccTheme',l?'light':'dark');
  document.getElementById('togBtn').textContent=l?'☽':'☀';
}}
document.getElementById('ollamaUrl').addEventListener('input', updateEndpointWarning);
document.getElementById('customUrl').addEventListener('input', updateEndpointWarning);
onProviderChange();
scanLocalEndpoints();
selectedModelName = savedModelFromServer || selectedModelName;
renderSelectedModel();
document.getElementById('togBtn').addEventListener('click',togTheme);
loadGlossary();
loadCurations();

async function loadGlossary() {{
  const status = document.getElementById('glossaryStatus');
  const ta = document.getElementById('glossaryJson');
  try {{
    const resp = await fetch('/api/knowledge/glossary');
    const data = await resp.json();
    if (resp.ok) {{
      ta.value = JSON.stringify(data, null, 2);
      status.className = 'status';
      status.textContent = '';
    }} else {{
      status.className = 'status err';
      status.textContent = 'Load failed: ' + (data.error || resp.status);
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Load failed: ' + e.message;
  }}
}}

async function saveGlossary() {{
  const btn = document.getElementById('glossarySaveBtn');
  const status = document.getElementById('glossaryStatus');
  const ta = document.getElementById('glossaryJson');
  let data;
  try {{
    data = JSON.parse(ta.value || '{{}}');
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Invalid JSON: ' + e.message;
    return;
  }}
  btn.disabled = true;
  status.className = 'status';
  status.textContent = 'Saving...';
  try {{
    const resp = await fetch('/api/knowledge/glossary', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify(data)
    }});
    const result = await resp.json();
    if (resp.ok) {{
      status.className = 'status ok';
      status.textContent = 'Saved ✓';
      setTimeout(() => {{ status.textContent = ''; }}, 3000);
    }} else {{
      status.className = 'status err';
      status.textContent = 'Save failed: ' + (result.error || resp.status);
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Save failed: ' + e.message;
  }} finally {{
    btn.disabled = false;
  }}
}}

async function loadCurations() {{
  const status = document.getElementById('curationsStatus');
  const ta = document.getElementById('curationsJson');
  try {{
    const resp = await fetch('/api/knowledge/curations');
    const data = await resp.json();
    if (resp.ok) {{
      ta.value = JSON.stringify(data, null, 2);
      status.className = 'status';
      status.textContent = '';
    }} else {{
      status.className = 'status err';
      status.textContent = 'Load failed: ' + (data.error || resp.status);
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Load failed: ' + e.message;
  }}
}}

async function saveCurations() {{
  const btn = document.getElementById('curationsSaveBtn');
  const status = document.getElementById('curationsStatus');
  const ta = document.getElementById('curationsJson');
  let data;
  try {{
    data = JSON.parse(ta.value || '{{}}');
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Invalid JSON: ' + e.message;
    return;
  }}
  btn.disabled = true;
  status.className = 'status';
  status.textContent = 'Saving...';
  try {{
    const resp = await fetch('/api/knowledge/curations', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify(data)
    }});
    const result = await resp.json();
    if (resp.ok) {{
      status.className = 'status ok';
      status.textContent = 'Saved ✓';
      setTimeout(() => {{ status.textContent = ''; }}, 3000);
    }} else {{
      status.className = 'status err';
      status.textContent = 'Save failed: ' + (result.error || resp.status);
    }}
  }} catch(e) {{
    status.className = 'status err';
    status.textContent = 'Save failed: ' + e.message;
  }} finally {{
    btn.disabled = false;
  }}
}}
</script>
</body>
</html>"""


def make_swarm_page():
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        '<title>Swarm Research - ContextCut-PRO</title>\n'
        '<style>\n'
        '*{margin:0;padding:0;box-sizing:border-box}\n'
        ':root{--bg:#1a1a2e;--surf:#16213e;--surf2:#1e2a4a;--text:#e0e0e0;--muted:#888;--accent:#8b5cf6;--green:#22c55e;--yellow:#f59e0b;--red:#ef4444;--border:#2a2a4a;--r:6px;font-family:\'Inter\',\'Segoe UI\',sans-serif;font-size:14px;color:var(--text);background:var(--bg)}\n'
        'body{display:flex;flex-direction:column;height:100vh}\n'
        'header{background:var(--surf);border-bottom:1px solid var(--border);padding:10px 16px;display:flex;align-items:center;gap:12px}\n'
        'header h1{font-size:15px;font-weight:600;color:var(--accent)}\n'
        'header a{color:var(--muted);font-size:12px;text-decoration:none;margin-left:auto}\n'
        'header a:hover{color:var(--accent)}\n'
        '.main{display:flex;flex:1;overflow:hidden}\n'
        '.left{width:55%;display:flex;flex-direction:column;border-right:1px solid var(--border);min-width:0}\n'
        '.right{flex:1;display:flex;flex-direction:column;min-width:0}\n'
        '.panel{padding:12px;overflow-y:auto}\n'
        '.form-row{display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap}\n'
        '.form-row label{font-size:11px;color:var(--muted);white-space:nowrap}\n'
        '.form-row input,.form-row select{background:var(--surf2);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:4px 6px;font-size:11px;font-family:\'JetBrains Mono\',monospace;width:60px}\n'
        '.form-row input[type=text]{width:200px}\n'
        '.btn{background:var(--accent);color:#000;border:none;border-radius:3px;padding:6px 14px;font-size:11px;font-weight:600;cursor:pointer;font-family:\'JetBrains Mono\',monospace}\n'
        '.btn:disabled{opacity:.5;cursor:not-allowed}\n'
        '.btn-danger{background:var(--red);color:#fff;margin-left:4px}\n'
        '.log{background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);padding:8px;font-size:10px;font-family:\'JetBrains Mono\',monospace;height:220px;overflow-y:auto;white-space:pre-wrap;word-break:break-word;line-height:1.6}\n'
        '.log .info{color:var(--muted)}.log .done{color:var(--green)}.log .fail{color:var(--red)}.log .retry{color:var(--yellow)}.log .result{color:var(--accent)}\n'
        '#matrix-container{margin-top:8px;overflow-x:auto}\n'
        '#report-container{margin-top:8px}\n'
        'details.report-details{background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);padding:8px}\n'
        'details.report-details summary{cursor:pointer;color:var(--accent);font-size:11px;font-weight:600}\n'
        'details.report-details pre{margin-top:6px;font-size:10px;line-height:1.5;max-height:400px;overflow-y:auto;background:var(--bg);padding:8px;border-radius:3px}\n'
        '.stats{display:flex;gap:12px;margin:6px 0;font-size:11px;flex-wrap:wrap}\n'
        '.stats span{background:var(--surf2);padding:3px 8px;border-radius:3px;border:1px solid var(--border)}\n'
        '@media(max-width:900px){.main{flex-direction:column}.left{width:100%;border-right:none;border-bottom:1px solid var(--border)}}\n'
        '</style>\n</head>\n<body>\n<header>\n'
        '  <h1>\U0001f41d Swarm Research</h1>\n'
        '  <span style="font-size:11px;color:var(--muted)">Parallel company research with verification</span>\n'
        '  <a href="/">\u2190 Dashboard</a>\n'
        '</header>\n<div class="main">\n<div class="left panel">\n'
        '  <div class="form-row">\n'
        '    <label>Topic:</label>\n'
        '    <input type="text" id="topicInput" value="EV-market companies" style="width:200px">\n'
        '    <label>Count:</label>\n'
        '    <input type="number" id="countInput" value="100" min="1" max="500">\n'
        '    <label>Parallel:</label>\n'
        '    <input type="number" id="parallelInput" value="5" min="1" max="20">\n'
        '    <label>Retries:</label>\n'
        '    <input type="number" id="retryInput" value="3" min="0" max="10">\n'
        '    <button class="btn" id="startBtn" onclick="startSwarm()">\u25b6 Start</button>\n'
        '    <button class="btn btn-danger" id="stopBtn" onclick="stopSwarm()" disabled>\u25a0 Stop</button>\n'
        '  </div>\n'
        '  <div class="stats" id="stats"></div>\n'
        '  <div class="log" id="log">Ready. Enter a topic and click Start.</div>\n'
        '</div>\n<div class="right panel" id="resultsPanel" style="display:none">\n'
        '  <div style="font-size:11px;font-weight:600;color:var(--accent);margin-bottom:6px">Comparison Matrix</div>\n'
        '  <div id="matrix-container"></div>\n'
        '  <details class="report-details" style="margin-top:8px">\n'
        '    <summary>\U0001f4dd Full Research Report</summary>\n'
        '    <pre id="report-container"></pre>\n'
        '  </details>\n</div>\n</div>\n'
        '<script>\n'
        'let abortController = null;\n'
        'function log(msg, cls) {\n'
        '  const el = document.getElementById(\'log\');\n'
        '  if (!el) return;\n'
        '  const d = document.createElement(\'div\');\n'
        '  d.className = cls;\n'
        '  d.textContent = msg;\n'
        '  el.appendChild(d);\n'
        '  el.scrollTop = el.scrollHeight;\n'
        '}\n'
        'function setStats(summary) {\n'
        '  const el = document.getElementById(\'stats\');\n'
        '  if (!el) return;\n'
        '  if (!summary) { el.innerHTML = \'\'; return; }\n'
        '  el.innerHTML =\n'
        '    \'<span>\u2705 Passed: \' + (summary.passed||0) + \'</span>\' +\n'
        '    \'<span>\u274c Failed: \' + (summary.failed||0) + \'</span>\' +\n'
        '    \'<span>\u23f1 Time: \' + (summary.elapsed||\'\') + \'</span>\';\n'
        '}\n'
        'async function startSwarm() {\n'
        '  if (abortController) return;\n'
        '  abortController = new AbortController();\n'
        '  document.getElementById(\'startBtn\').disabled = true;\n'
        '  document.getElementById(\'stopBtn\').disabled = false;\n'
        '  document.getElementById(\'resultsPanel\').style.display = \'none\';\n'
        '  document.getElementById(\'matrix-container\').innerHTML = \'\';\n'
        '  document.getElementById(\'report-container\').textContent = \'\';\n'
        '  document.getElementById(\'log\').innerHTML = \'\';\n'
        '  setStats(null);\n'
        '  const topic = document.getElementById(\'topicInput\').value.trim();\n'
        '  const count = parseInt(document.getElementById(\'countInput\').value) || 100;\n'
        '  const parallel = parseInt(document.getElementById(\'parallelInput\').value) || 5;\n'
        '  const maxRetries = parseInt(document.getElementById(\'retryInput\').value) || 3;\n'
        '  if (!topic) { log(\'Topic is required\', \'fail\'); reset(); return; }\n'
        '  log(\'Starting swarm: topic=\' + topic + \', count=\' + count + \', parallel=\' + parallel + \', retries=\' + maxRetries, \'info\');\n'
        '  try {\n'
        '    const resp = await fetch(\'/api/swarm/research\', {\n'
        '      method: \'POST\',\n'
        '      headers: {\'Content-Type\':\'application/json\'},\n'
        '      signal: abortController.signal,\n'
        '      body: JSON.stringify({topic, count, parallel, max_retries: maxRetries})\n'
        '    });\n'
        '    if (!resp.ok) {\n'
        '      const err = await resp.text();\n'
        '      log(\'HTTP \' + resp.status + \': \' + err, \'fail\');\n'
        '      reset();\n'
        '      return;\n'
        '    }\n'
        '    const reader = resp.body.getReader();\n'
        '    const decoder = new TextDecoder();\n'
        '    let buf = \'\';\n'
        '    while (true) {\n'
        '      const {done, value} = await reader.read();\n'
        '      if (done) break;\n'
        '      buf += decoder.decode(value, {stream: true});\n'
        '      const lines = buf.split(\'\\n\');\n'
        '      buf = lines.pop();\n'
        '      for (const line of lines) {\n'
        '        const trimmed = line.trim();\n'
        '        if (!trimmed) continue;\n'
        '        if (trimmed.startsWith(\'event: \')) continue;\n'
        '        if (trimmed === \'data: [DONE]\') { log(\'Research complete.\', \'done\'); continue; }\n'
        '        if (!trimmed.startsWith(\'data: \')) continue;\n'
        '        try {\n'
        '          const data = JSON.parse(trimmed.slice(6));\n'
        '          const t = data.type || \'message\';\n'
        '          if (t === \'progress\') {\n'
        '            log(data.message || data.phase, \'info\');\n'
        '          } else if (t === \'company_result\') {\n'
        '            log(data.company + \': \u2705 passed (rev=\' + (data.revenue||\'?\') + \', margin=\' + (data.margin||\'?\') + \')\', \'done\');\n'
        '          } else if (t === \'company_failed\') {\n'
        '            log(data.company + \': \u274c failed (\' + (data.errors||[]).join(\'; \') + \')\', \'fail\');\n'
        '          } else if (t === \'company_retry\') {\n'
        '            log(data.company + \': \\ud83d\\udd04 retry \' + data.retry + \'/\' + data.max, \'retry\');\n'
        '          } else if (t === \'company_exhausted\') {\n'
        '            log(data.company + \': \u274c exhausted (\' + (data.errors||[]).join(\'; \') + \')\', \'fail\');\n'
        '          } else if (t === \'done\') {\n'
        '            log(\'Swarm complete!\', \'done\');\n'
        '            if (data.matrix) {\n'
        '              document.getElementById(\'matrix-container\').innerHTML = data.matrix;\n'
        '            }\n'
        '            if (data.report) {\n'
        '              document.getElementById(\'report-container\').textContent = data.report;\n'
        '            }\n'
        '            if (data.summary) {\n'
        '              setStats(data.summary);\n'
        '              log(\'Summary: \' + data.summary.passed + \'/\' + data.summary.total + \' passed in \' + data.summary.elapsed, \'done\');\n'
        '            }\n'
        '            document.getElementById(\'resultsPanel\').style.display = \'block\';\n'
        '            document.getElementById(\'resultsPanel\').scrollIntoView({behavior:\'smooth\', block:\'start\'});\n'
        '          } else if (t === \'error\') {\n'
        '            log(\'Error: \' + (data.message||\'unknown\'), \'fail\');\n'
        '          }\n'
        '        } catch(e) {}\n'
        '      }\n'
        '    }\n'
        '  } catch(e) {\n'
        '    if (e.name === \'AbortError\') {\n'
        '      log(\'Stopped by user\', \'fail\');\n'
        '    } else {\n'
        '      log(\'Network error: \' + e.message, \'fail\');\n'
        '    }\n'
        '  }\n'
        '  reset();\n'
        '}\n'
        'function stopSwarm() {\n'
        '  if (abortController) {\n'
        '    abortController.abort();\n'
        '    abortController = null;\n'
        '  }\n'
        '}\n'
        'function reset() {\n'
        '  abortController = null;\n'
        '  document.getElementById(\'startBtn\').disabled = false;\n'
        '  document.getElementById(\'stopBtn\').disabled = true;\n'
        '}\n'
        '</script>\n</body>\n</html>'
    )


def make_experiments_page():
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        '<title>AEO Experiments - ContextCut-PRO</title>\n'
        '<style>\n'
        '*{margin:0;padding:0;box-sizing:border-box}\n'
        ':root{--bg:#1a1a2e;--surf:#16213e;--surf2:#1e2a4a;--text:#e0e0e0;--muted:#888;--accent:#22c55e;--blue:#38bdf8;--yellow:#f59e0b;--red:#ef4444;--border:#2a2a4a;--r:6px;font-family:\'Inter\',\'Segoe UI\',sans-serif;font-size:14px;color:var(--text);background:var(--bg)}\n'
        'body{display:flex;flex-direction:column;height:100vh}\n'
        'header{background:var(--surf);border-bottom:1px solid var(--border);padding:10px 16px;display:flex;align-items:center;gap:12px}\n'
        'header h1{font-size:15px;font-weight:600;color:var(--accent)}\n'
        'header .sub{font-size:11px;color:var(--muted)}\n'
        'header a{color:var(--muted);font-size:12px;text-decoration:none;margin-left:auto}\n'
        'header a:hover{color:var(--accent)}\n'
        '.main{display:flex;flex:1;overflow:hidden}\n'
        '.left{width:44%;display:flex;flex-direction:column;border-right:1px solid var(--border);min-width:0}\n'
        '.right{flex:1;display:flex;flex-direction:column;min-width:0}\n'
        '.panel{padding:12px;overflow-y:auto}\n'
        '.card{background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);padding:10px;margin-bottom:10px}\n'
        '.card h3{font-size:12px;color:var(--blue);margin-bottom:8px}\n'
        '.form-row{display:flex;flex-direction:column;gap:3px;margin-bottom:8px}\n'
        '.form-row label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}\n'
        '.form-row input,.form-row select,.form-row textarea{background:var(--bg);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:6px;font-size:11px;font-family:\'JetBrains Mono\',monospace;width:100%}\n'
        '.form-row textarea{min-height:62px;resize:vertical}\n'
        '.grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}\n'
        '.btn{background:var(--accent);color:#000;border:none;border-radius:3px;padding:7px 14px;font-size:11px;font-weight:600;cursor:pointer;font-family:\'JetBrains Mono\',monospace}\n'
        '.btn:disabled{opacity:.5;cursor:not-allowed}\n'
        '.btn-sm{padding:4px 9px;font-size:10px}\n'
        '.btn-danger{background:var(--red);color:#fff;margin-left:4px}\n'
        '.btn-muted{background:transparent;border:1px solid var(--border);color:var(--muted)}\n'
        '.log{background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);padding:8px;font-size:10px;font-family:\'JetBrains Mono\',monospace;height:120px;overflow-y:auto;white-space:pre-wrap;word-break:break-word;line-height:1.6}\n'
        '.log .info{color:var(--muted)}.log .done{color:var(--accent)}.log .fail{color:var(--red)}\n'
        '.toolbar{display:flex;align-items:center;gap:8px;margin-bottom:8px}\n'
        '.toolbar .title{font-size:12px;font-weight:600;color:var(--accent);flex:1}\n'
        '.exp{border-left:3px solid var(--border)}\n'
        '.exp.pending{border-left-color:var(--yellow)}\n'
        '.exp.completed{border-left-color:var(--accent)}\n'
        '.exp.failed{border-left-color:var(--red)}\n'
        '.meta{display:flex;gap:8px;flex-wrap:wrap;font-size:10px;color:var(--muted);margin:4px 0 6px}\n'
        '.badge{background:var(--bg);border:1px solid var(--border);border-radius:99px;padding:1px 7px}\n'
        '.badge.win{color:var(--accent);border-color:var(--accent)}.badge.loss,.badge.invalid{color:var(--red);border-color:var(--red)}.badge.inconclusive{color:var(--yellow);border-color:var(--yellow)}\n'
        'details{margin-top:6px}summary{cursor:pointer;font-size:10px;color:var(--blue)}\n'
        'pre{background:var(--bg);padding:8px;border-radius:3px;font-size:10px;overflow:auto;max-height:260px;margin-top:5px;white-space:pre-wrap;word-break:break-word}\n'
        '.empty{color:var(--muted);font-size:12px;padding:20px;text-align:center}\n'
        '@media(max-width:900px){.main{flex-direction:column}.left{width:100%;border-right:none;border-bottom:1px solid var(--border)}}\n'
        '</style>\n</head>\n<body>\n<header>\n'
        '  <h1>AEO Experiments</h1>\n'
        '  <span class="sub">Deterministic supervisor with human approval</span>\n'
        '  <a href="/">\u2190 Dashboard</a>\n'
        '</header>\n<div class="main">\n'
        '<div class="left panel">\n'
        '  <div class="card">\n'
        '    <h3>New Experiment</h3>\n'
        '    <div class="form-row"><label>Objective</label><input id="objective" value="Improve AEO citation coverage"></div>\n'
        '    <div class="grid2">\n'
        '      <div class="form-row"><label>Site</label><input id="site" value="example.com"></div>\n'
        '      <div class="form-row"><label>Page</label><input id="page" value="index.md"></div>\n'
        '    </div>\n'
        '    <div class="form-row"><label>Content root</label><input id="content_root" value="~/aeo-content"></div>\n'
        '    <div class="form-row"><label>Publish root (optional)</label><input id="publish_root" placeholder="defaults to sibling published/"></div>\n'
        '    <div class="form-row"><label>Queries (one per line)</label><textarea id="queries">what is contextcut\nhow does contextcut work</textarea></div>\n'
        '    <div class="grid2">\n'
        '      <div class="form-row"><label>Scenario</label><select id="scenario"><option>improved</option><option>baseline</option><option>regressed</option><option>no_change</option><option>invalid</option></select></div>\n'
        '      <div class="form-row"><label>Agent mode</label><select id="agent_mode"><option>rule</option><option>llm</option></select></div>\n'
        '    </div>\n'
        '    <div class="grid2">\n'
        '      <div class="form-row"><label>Min lift</label><input id="min_lift" type="number" step="0.01" value="0.05"></div>\n'
        '      <div class="form-row"><label>Max steps</label><input id="max_steps" type="number" min="1" value="12"></div>\n'
        '    </div>\n'
        '    <button class="btn" id="createBtn" onclick="createExperiment()">Create Experiment</button>\n'
        '  </div>\n'
        '  <div class="log" id="log">Ready. Create an experiment to request approval.</div>\n'
        '</div>\n'
        '<div class="right panel">\n'
        '  <div class="toolbar"><span class="title">Experiments</span><button class="btn btn-sm btn-muted" onclick="loadExperiments()">Refresh</button></div>\n'
        '  <div id="list"><div class="empty">Loading...</div></div>\n'
        '</div>\n</div>\n'
        '<script>\n'
        'function esc(value) {\n'
        '  return String(value == null ? "" : value).replace(/[&<>"\']/g, function(ch) {\n'
        '    return {"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","\\\'":"&#39;"}[ch];\n'
        '  });\n'
        '}\n'
        'function log(msg, cls) {\n'
        '  const el = document.getElementById("log");\n'
        '  if (!el) return;\n'
        '  const d = document.createElement("div");\n'
        '  d.className = cls || "info";\n'
        '  d.textContent = msg;\n'
        '  el.appendChild(d);\n'
        '  el.scrollTop = el.scrollHeight;\n'
        '}\n'
        'async function api(path, options) {\n'
        '  const resp = await fetch(path, options || {});\n'
        '  const data = await resp.json();\n'
        '  if (!resp.ok || data.ok === false) throw new Error(data.error || ("HTTP " + resp.status));\n'
        '  return data;\n'
        '}\n'
        'function renderExperiment(exp) {\n'
        '  const evaluation = (exp.result && exp.result.evaluation) || {};\n'
        '  const decision = exp.decision || "";\n'
        '  const cls = exp.state === "PENDING_APPROVAL" ? "pending" : (exp.status === "completed" ? "completed" : (exp.status === "failed" ? "failed" : ""));\n'
        '  const approval = exp.approval || {};\n'
        '  const payload = approval.payload || {};\n'
        '  let actions = "";\n'
        '  if (exp.state === "PENDING_APPROVAL") {\n'
        '    actions = \'<button class="btn btn-sm" onclick="resolveExperiment(\\\'\' + esc(exp.id) + \'\\\',\\\'approve\\\')">Approve</button>\' +\n'
        '      \'<button class="btn btn-sm btn-danger" onclick="resolveExperiment(\\\'\' + esc(exp.id) + \'\\\',\\\'reject\\\')">Reject</button>\';\n'
        '  }\n'
        '  const diff = payload.diff ? \'<details><summary>Proposed diff</summary><pre>\' + esc(payload.diff) + \'</pre></details>\' : "";\n'
        '  const delta = evaluation.delta == null ? "" : \'<span class="badge">delta \' + esc(evaluation.delta.toFixed(3)) + \'</span>\';\n'
        '  return \'<div class="card exp \' + cls + \'">\' +\n'
        '    \'<div style="display:flex;gap:8px;align-items:center"><strong style="font-size:12px">\' + esc(exp.page) + \'</strong>\' +\n'
        '    \'<span class="badge">\' + esc(exp.state) + \'</span>\' +\n'
        '    (decision ? \'<span class="badge \' + esc(decision) + \'">\' + esc(decision) + \'</span>\' : "") + delta + \'</div>\' +\n'
        '    \'<div class="meta"><span>\' + esc(exp.site) + \'</span><span>\' + esc(exp.id) + \'</span><span>\' + esc((exp.queries || []).length) + \' queries</span></div>\' +\n'
        '    \'<div style="font-size:11px;color:var(--muted)">\' + esc(exp.objective) + \'</div>\' +\n'
        '    (exp.error ? \'<div style="font-size:11px;color:var(--red);margin-top:5px">\' + esc(exp.error) + \'</div>\' : "") +\n'
        '    diff + (actions ? \'<div style="margin-top:8px">\' + actions + \'</div>\' : "") + \'</div>\';\n'
        '}\n'
        'async function loadExperiments() {\n'
        '  const list = document.getElementById("list");\n'
        '  try {\n'
        '    const [expData, approvalData] = await Promise.all([\n'
        '      api("/api/experiments?limit=50"),\n'
        '      api("/api/approvals?status=pending&limit=50")\n'
        '    ]);\n'
        '    const byExperiment = {};\n'
        '    (approvalData.approvals || []).forEach(function(a) { byExperiment[a.experiment_id] = a; });\n'
        '    const experiments = expData.experiments || [];\n'
        '    if (!experiments.length) { list.innerHTML = \'<div class="empty">No experiments yet.</div>\'; return; }\n'
        '    list.innerHTML = experiments.map(function(exp) {\n'
        '      exp.approval = byExperiment[exp.id] || null;\n'
        '      return renderExperiment(exp);\n'
        '    }).join("");\n'
        '  } catch (e) {\n'
        '    list.innerHTML = \'<div class="empty" style="color:var(--red)">\' + esc(e.message) + \'</div>\';\n'
        '  }\n'
        '}\n'
        'async function createExperiment() {\n'
        '  const btn = document.getElementById("createBtn");\n'
        '  btn.disabled = true;\n'
        '  const body = {\n'
        '    objective: document.getElementById("objective").value.trim(),\n'
        '    site: document.getElementById("site").value.trim(),\n'
        '    page: document.getElementById("page").value.trim(),\n'
        '    content_root: document.getElementById("content_root").value.trim(),\n'
        '    publish_root: document.getElementById("publish_root").value.trim(),\n'
        '    queries: document.getElementById("queries").value.split(/\\n|,/).map(function(q){return q.trim();}).filter(Boolean),\n'
        '    scenario: document.getElementById("scenario").value,\n'
        '    agent_mode: document.getElementById("agent_mode").value,\n'
        '    min_lift: parseFloat(document.getElementById("min_lift").value) || 0.05,\n'
        '    max_steps: parseInt(document.getElementById("max_steps").value) || 12\n'
        '  };\n'
        '  try {\n'
        '    const data = await api("/api/experiments", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});\n'
        '    log("Created " + data.experiment.id + " -> " + data.experiment.state, "done");\n'
        '    await loadExperiments();\n'
        '  } catch (e) { log("Create failed: " + e.message, "fail"); }\n'
        '  finally { btn.disabled = false; }\n'
        '}\n'
        'async function resolveExperiment(id, decision) {\n'
        '  try {\n'
        '    const data = await api("/api/experiments/" + encodeURIComponent(id) + "/approve", {\n'
        '      method:"POST",headers:{"Content-Type":"application/json"},\n'
        '      body:JSON.stringify({decision: decision, message: "dashboard " + decision})\n'
        '    });\n'
        '    log(decision + " " + id + " -> " + data.experiment.state, "done");\n'
        '    await loadExperiments();\n'
        '  } catch (e) { log(decision + " failed: " + e.message, "fail"); }\n'
        '}\n'
        'loadExperiments();\n'
        'setInterval(loadExperiments, 5000);\n'
        '</script>\n</body>\n</html>'
    )


def make_dashboard():
    with _legacy._lock:
        rows = list(_legacy._log)
        s = dict(_legacy._stats)

    last_pct = (
        rows[0]["pct"] if rows and rows[0].get("type") != "provider_switch" else 0
    )
    last_tok = (
        rows[0]["tokens_after"]
        if rows and rows[0].get("type") != "provider_switch"
        else 0
    )
    bc = _legacy.pct_color(last_pct)

    ts_key_present = bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
    ts_backend = os.environ.get("CONTEXTCUT_SCAN_BACKEND", "llm").strip().lower()
    ts_on = ts_backend == "typesafe" and ts_key_present
    diffusion_parsed = _legacy.urllib.parse.urlparse(_legacy.diffusion_client._image_base_url())
    diffusion_origin = (
        f"{diffusion_parsed.scheme}://{diffusion_parsed.netloc}"
        if diffusion_parsed.scheme and diffusion_parsed.netloc
        else ""
    )

    upstream = _legacy.get_current_upstream()
    local_lan = _legacy.is_local_lan_upstream(upstream)
    is_cloud = _legacy.is_cloud_provider(_legacy._provider_name, upstream)

    cloud_banner = ""
    if is_cloud:
        cloud_banner = f"""<div class="cloud-banner">
  <span style="font-size:18px;margin-right:10px">&#9888;</span>
  <div style="flex:1">
    <strong>DATA LEAVES YOUR MACHINE</strong> &mdash; Using <b>{html.escape(_legacy._provider_name)}</b>
    <div style="font-size:12px;opacity:.9;margin-top:2px">Your queries and context from your knowledge base are sent to a third-party server. Switch back to <b>Ollama</b> with <b>Local models only</b> checked for 100% local processing.</div>
  </div>
  <a href="/settings" style="background:#dc2626;color:#fff;border:none;border-radius:4px;padding:6px 14px;font-size:12px;font-weight:600;text-decoration:none;white-space:nowrap">Settings &rarr;</a>
</div>"""
    elif local_lan and _legacy._provider_name != "Ollama":
        cloud_banner = f"""<div class="cloud-banner" style="background:#052e16;border-color:#166534;color:#dcfce7">
  <span style="font-size:18px;margin-right:10px">&#9989;</span>
  <div style="flex:1">
    <strong>LOCAL/LAN PROVIDER</strong> &mdash; Using <b>{html.escape(_legacy._provider_name)}</b>
    <div style="font-size:12px;opacity:.9;margin-top:2px">Endpoint <code>{html.escape(upstream)}</code> is on your local machine or private LAN. Data is not sent to a third-party cloud by this provider setting.</div>
  </div>
</div>"""

    rows_html = ""
    for r in rows:
        if r.get("type") == "provider_switch":
            cloud_cls = "cloud-on" if r.get("is_cloud") else "cloud-off"
            rows_html += f"""<tr class="{cloud_cls}">
              <td class="ts">{r["ts"]}</td>
              <td class="qcell" colspan="5" style="font-weight:600">{html.escape(r["query"])}</td>
            </tr>"""
            continue
        p = r["pct"]
        col = _legacy.pct_color(p)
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

    _timeout_choices = [120, 300, 600, 900, 1200, 1800, 2400, 3600, 5400, 7200]
    if _legacy.AGENT_TIMEOUT not in _timeout_choices:
        _timeout_choices.append(_legacy.AGENT_TIMEOUT)
        _timeout_choices.sort()
    timeout_options = "".join(
        '<option value="{t}"{sel}>{label}</option>'.format(
            t=t,
            sel=" selected" if t == _legacy.AGENT_TIMEOUT else "",
            label=(f"{t // 60} min ({t}s)" if t >= 60 and t % 60 == 0 else f"{t}s"),
        )
        for t in _timeout_choices
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ContextCut-PRO</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Syne:wght@400;700;800&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.css" crossorigin="anonymous">
<script src="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.js" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/contrib/auto-render.min.js" crossorigin="anonymous"></script>
<style>
:root{{--bg:#0d111e;--surf:#131a2b;--surf2:#182233;--border:#1e2d42;--text:#d1dce8;--muted:#5a7a9a;--accent:#00d4ff;--green:#22c55e;--yellow:#f59e0b;--red:#ef4444;--th-bg:#0a1628;--hit-bg:#0a1a2e;--hover:#1e293b;--active:#0f172a;--r:6px}}
.light{{--bg:#f4f7fb;--surf:#fff;--surf2:#edf2f7;--border:#cbd5e1;--text:#0f172a;--muted:#475569;--accent:#0284c7;--th-bg:#e2e8f0;--hit-bg:#f1f5f9;--hover:#f1f5f9;--active:#e2e8f0}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--text);font-family:'JetBrains Mono',monospace;font-size:13px;display:flex;flex-direction:column;height:100vh;overflow:hidden;transition:background .3s,color .3s}}
/* ── header ── */
.header{{background:var(--surf);border-bottom:1px solid var(--border);padding:0 20px;display:flex;align-items:center;gap:14px;height:48px;flex-shrink:0}}
.logo{{font-family:'Syne',sans-serif;font-size:20px;font-weight:800;color:var(--accent);letter-spacing:-.5px}}
.logo span{{color:var(--text)}}
.logo-info{{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;margin-left:6px;border:1px solid var(--border);border-radius:50%;color:var(--muted);font-size:10px;font-weight:600;line-height:1;text-decoration:none;vertical-align:middle}}
.logo-info:hover{{color:var(--accent);border-color:var(--accent);background:var(--surf2)}}
.hinfo{{color:var(--muted);font-size:11px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.live{{display:flex;align-items:center;gap:5px;color:var(--muted);font-size:11px;flex-shrink:0}}
.dot{{width:7px;height:7px;border-radius:50%;background:var(--green);animation:pulse 2s infinite}}
@keyframes pulse{{0%,100%{{opacity:1}}50%{{opacity:.3}}}}
/* ── main two-column layout ── */
.main{{display:flex;flex:1;overflow:hidden;gap:0}}
/* ── LEFT: stats + table (scrollable) ── */
.left{{width:55%;border-right:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden}}
.left-scroll{{flex:1;overflow-y:auto;padding:14px}}
.left-scroll::-webkit-scrollbar{{width:4px}}.left-scroll::-webkit-scrollbar-thumb{{background:var(--border);border-radius:2px}}
/* ── RIGHT: chat ── */
.right{{flex:1;display:flex;flex-direction:column;overflow:hidden}}
/* cards */
.cards{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}}
.card{{background:var(--surf);border:1px solid var(--border);border-radius:var(--r);padding:11px}}
.card-label{{color:var(--muted);font-size:9px;text-transform:uppercase;letter-spacing:.1em;margin-bottom:5px}}
.card-val{{font-size:20px;font-weight:600;font-family:'Syne',sans-serif}}
.green{{color:var(--green)}}.yellow{{color:var(--yellow)}}.red{{color:var(--red)}}
/* ctx bar */
.ctx-wrap{{background:var(--surf);border:1px solid var(--border);border-radius:var(--r);padding:11px;margin-bottom:12px}}
.ctx-label{{color:var(--muted);font-size:9px;text-transform:uppercase;letter-spacing:.1em;margin-bottom:7px}}
.ctx-track{{background:var(--bg);border-radius:3px;height:14px;overflow:hidden}}
.ctx-fill{{height:100%;border-radius:3px;transition:width .5s;background:{bc};width:{min(last_pct, 100)}%}}
.ctx-info{{display:flex;justify-content:space-between;margin-top:4px;font-size:10px;color:var(--muted)}}
/* table */
.tbl-wrap{{background:var(--surf);border:1px solid var(--border);border-radius:var(--r);overflow:hidden}}
table{{width:100%;border-collapse:collapse}}
th{{background:var(--th-bg);color:var(--muted);text-align:left;padding:8px 10px;font-size:9px;text-transform:uppercase;letter-spacing:.1em;border-bottom:1px solid var(--border)}}
td{{padding:7px 10px;border-top:1px solid var(--border);vertical-align:middle;font-size:12px}}
tr:hover td{{background:var(--surf2)}}
.ts{{color:var(--muted);white-space:nowrap;font-size:10px}}
.qcell{{max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.num{{text-align:right;white-space:nowrap}}
.hitcell{{max-width:180px}}
.hit{{display:inline-block;background:var(--hit-bg);border:1px solid var(--border);border-radius:3px;padding:1px 4px;margin:1px;font-size:10px;color:var(--muted)}}
.hit em{{color:var(--accent);font-style:normal}}
.mini-bar{{height:3px;background:var(--border);border-radius:2px;margin-top:3px;overflow:hidden}}
.mini-fill{{height:100%;border-radius:2px}}
.empty{{text-align:center;padding:28px;color:var(--muted);font-size:12px}}
.tbl-footer{{font-size:10px;color:var(--muted);text-align:right;padding:6px 10px;border-top:1px solid var(--border)}}
/* ── CHAT ── */
.chat-header{{display:flex;align-items:center;justify-content:space-between;padding:8px 14px;border-bottom:1px solid var(--border);background:var(--surf);flex-shrink:0}}
.session-badge{{font-size:11px;color:var(--muted);background:var(--surf2);border:1px solid var(--border);border-radius:3px;padding:3px 8px;font-family:'JetBrains Mono',monospace}}
.clear-btn{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 10px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace}}
.clear-btn:hover{{color:var(--text);border-color:var(--accent)}}
.tog{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:13px;cursor:pointer;line-height:1;flex-shrink:0}}
.tog:hover{{color:var(--text);border-color:var(--accent)}}
.badge{{font-size:11px;padding:3px 8px;border-radius:4px;color:var(--muted);background:var(--hit-bg)}}
.nh{{color:var(--muted)}}
.fb-file:hover{{background:var(--hover,#f1f5f9)}}
.fb-file:active{{background:var(--active,#e2e8f0)}}
.fb-file.selected{{background:var(--active,#1e293b)}}
.chat-messages{{flex:0 1 auto;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:10px;min-height:0}}
.chat-messages::-webkit-scrollbar{{width:4px}}.chat-messages::-webkit-scrollbar-thumb{{background:var(--border);border-radius:2px}}
.msg{{max-width:88%}}
.msg.user{{align-self:flex-end}}.msg.assistant{{align-self:flex-start}}
.bubble{{padding:9px 13px;border-radius:var(--r);line-height:1.6;white-space:pre-wrap;word-break:break-word;font-size:13px}}
.bubble:empty{{display:none}}
.code-block{{position:relative;margin:8px 0;border:1px solid var(--border);border-radius:6px;background:var(--bg);overflow:hidden}}
.code-block pre{{margin:0;padding:14px 12px 12px;overflow-x:auto;white-space:pre;font-family:JetBrains Mono,monospace;font-size:12px;line-height:1.5}}
.code-block code{{white-space:pre}}
.code-copy{{position:absolute;top:6px;right:6px;background:var(--surf2);border:1px solid var(--border);color:var(--muted);font-size:10px;padding:3px 8px;border-radius:4px;cursor:pointer}}
.code-copy:hover{{color:var(--text);border-color:var(--accent)}}
.msg-actions{{display:flex;justify-content:flex-start;margin-top:3px;padding:0 4px}}
.raw-copy{{background:transparent;border:1px solid var(--border);color:var(--muted);font-size:9px;padding:2px 7px;border-radius:4px;cursor:pointer}}
.raw-copy:hover{{color:var(--text);border-color:var(--accent)}}
.msg.user .bubble{{background:var(--accent);color:#000;font-weight:500}}
.msg.assistant .bubble{{background:var(--surf2);border:1px solid var(--border)}}
.generated-images{{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}}
.generated-image{{max-width:100%;max-height:360px;border:1px solid var(--border);border-radius:6px;display:block;cursor:zoom-in}}
.jepa-recall-row{{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:8px}}
.jepa-recall-badge{{font-size:10px;color:var(--muted);border:1px solid var(--border);border-radius:999px;padding:2px 8px;background:var(--surf);white-space:nowrap}}
.jepa-recall-img{{max-width:220px;max-height:220px;object-fit:cover;border:1px solid var(--border);border-radius:6px;cursor:zoom-in;background:#000}}
.gen-progress{{border-left:3px solid var(--yellow);padding:10px 13px;background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);max-width:min(620px,90%);margin:6px 0}}
.gen-progress.done{{border-left-color:var(--green)}}
.gen-head{{display:flex;align-items:center;gap:8px;font-size:12px}}
.gen-spinner{{width:11px;height:11px;border:2px solid var(--border);border-top-color:var(--yellow);border-radius:50%;display:inline-block;animation:cc-spin .8s linear infinite}}
.gen-check{{color:var(--green);font-weight:bold}}
.gen-elapsed{{margin-left:auto;color:var(--muted);font-variant-numeric:tabular-nums}}
.gen-bar{{height:5px;background:var(--border);border-radius:3px;overflow:hidden;margin:8px 0 6px}}
.gen-bar-fill{{height:100%;width:35%;background:linear-gradient(90deg,transparent,var(--yellow),transparent);animation:cc-indeterminate 1.4s ease-in-out infinite}}
.gen-progress.done .gen-bar-fill{{animation:none;background:var(--green);width:100%}}
.gen-meta{{font-size:10px;color:var(--muted);word-break:break-word}}
.gen-note{{font-size:10px;color:var(--muted);margin-top:4px;opacity:.85}}
.gen-gpu{{font-size:10px;color:var(--muted);margin-top:3px;font-variant-numeric:tabular-nums}}
@keyframes cc-spin{{to{{transform:rotate(360deg)}}}}
@keyframes cc-indeterminate{{0%{{transform:translateX(-100%)}}100%{{transform:translateX(300%)}}}}
.msg-meta{{font-size:10px;color:var(--muted);margin-top:3px;padding:0 4px}}
.msg.user .msg-meta{{text-align:right}}
.msg-stat{{display:inline-flex;gap:6px;align-items:center;flex-wrap:wrap}}
.stat-pill{{background:var(--surf);border:1px solid var(--border);border-radius:3px;padding:1px 6px;font-size:10px}}
.stat-pill.ctx{{color:var(--accent)}}.stat-pill.save{{color:var(--green)}}.stat-pill.hit{{color:var(--muted)}}
/* reasoning / thinking */
.thinking-block{{margin:4px 0 6px;border:1px solid var(--border);border-radius:6px;background:rgba(99,102,241,.06);max-width:100%}}
.thinking-block summary{{cursor:pointer;padding:5px 8px;font-size:10px;color:var(--muted);font-family:'JetBrains Mono',monospace;user-select:none;list-style:none}}
.thinking-block summary::-webkit-details-marker{{display:none}}
.thinking-block summary::before{{content:'▸ ';color:var(--accent)}}
.thinking-block[open] summary::before{{content:'▾ '}}
.thinking-content{{max-height:220px;overflow:auto;padding:6px 10px 8px;font-size:10.5px;line-height:1.5;color:var(--muted);white-space:pre-wrap;word-break:break-word;border-top:1px solid var(--border)}}
/* typing */
.typing{{display:flex;gap:4px;padding:9px 13px;background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);width:fit-content}}
.typing span{{width:6px;height:6px;border-radius:50%;background:var(--muted);animation:blink 1.2s infinite}}
.typing span:nth-child(2){{animation-delay:.2s}}.typing span:nth-child(3){{animation-delay:.4s}}
.typing span.typing-status{{width:auto;height:auto;border-radius:0;background:transparent;animation:none;margin-left:7px;color:var(--muted);font-size:12px}}
@keyframes blink{{0%,100%{{opacity:.2}}50%{{opacity:1}}}}
/* input bar */
.chat-input-bar{{border-top:1px solid var(--border);padding:10px;display:flex;flex-direction:column;gap:8px;flex-shrink:0;background:var(--surf)}}
.model-row{{display:flex;align-items:center;gap:8px}}
.model-label{{font-size:10px;color:var(--muted);white-space:nowrap}}
.model-combo{{flex:1;display:flex;gap:4px;min-width:0;overflow:hidden}}
.model-input{{flex:1;background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:5px 9px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:12px;outline:none;min-width:0;width:60px}}
.model-input:focus{{border-color:var(--accent)}}
.model-select{{background:var(--bg);border:1px solid var(--border);border-radius:var(--r);padding:4px 6px;color:var(--muted);font-size:11px;cursor:pointer;outline:none;font-family:'JetBrains Mono',monospace;max-width:100%;overflow:hidden}}
.model-select:focus{{border-color:var(--accent)}}
.model-select option{{background:var(--surf);color:var(--text)}}
.input-row{{display:flex;gap:8px;align-items:flex-end}}
.chat-input{{flex:1;background:#182233;border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;color:#fff;font-family:'JetBrains Mono',monospace;font-size:13px;resize:none;outline:none;line-height:1.5;max-height:120px}}
.light .chat-input{{background:var(--bg);color:var(--text)}}
.chat-input:focus{{border-color:var(--accent)}}
.send-btn{{background:var(--accent);color:#000;border:none;border-radius:var(--r);padding:8px 16px;font-family:'Syne',sans-serif;font-weight:700;font-size:13px;cursor:pointer;white-space:nowrap;height:38px}}
.send-btn:hover{{opacity:.85}}.send-btn:disabled{{opacity:.4;cursor:not-allowed}}
.att-btn{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:var(--r);padding:8px 10px;font-size:14px;cursor:pointer;line-height:1;flex-shrink:0}}
.direct-image-lbl{{display:inline-flex;align-items:center;gap:4px;font-size:10px;color:var(--muted);cursor:pointer;padding:5px 7px;border:1px solid var(--border);border-radius:var(--r);white-space:nowrap;font-family:'JetBrains Mono',monospace}}
.direct-image-lbl:hover{{border-color:var(--accent);color:var(--accent)}}
.direct-image-lbl input{{accent-color:var(--green);cursor:pointer}}
.agent-toggle.agent-on{{background:var(--accent);color:#000;border-color:var(--accent);font-weight:600}}
.unattended-lbl{{display:none;margin-left:8px;font-size:11px;color:var(--muted);cursor:pointer;font-family:'JetBrains Mono',monospace;white-space:nowrap;align-items:center;gap:4px}}
.unattended-lbl.show{{display:inline-flex}}
.unattended-lbl input{{accent-color:var(--accent);cursor:pointer}}
 .scan-toggle{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:8px 10px;font-size:11px;cursor:pointer;line-height:1;flex-shrink:0;font-family:'JetBrains Mono',monospace}}
 .scan-toggle.scan-on{{background:#f59e0b;color:#000;border-color:#f59e0b;font-weight:600}}
 .kb-toggle{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:4px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace}}
 .kb-toggle.kb-on{{background:var(--accent);color:#000;border-color:var(--accent);font-weight:600}}

.scan-test{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:8px 10px;font-size:11px;cursor:pointer;line-height:1;flex-shrink:0;font-family:'JetBrains Mono',monospace;margin-left:4px}}
.scan-test:hover{{background:var(--surf2);color:var(--text)}}
.scan-deep-lbl{{display:inline-flex;align-items:center;gap:3px;font-size:10px;color:var(--muted);cursor:pointer;margin-left:4px;padding:4px 6px;border:1px solid var(--border);border-radius:3px;white-space:nowrap;font-family:'JetBrains Mono',monospace}}
.scan-deep-lbl:hover{{border-color:var(--accent);color:var(--accent)}}
.scan-deep-lbl input{{accent-color:#8b5cf6;cursor:pointer}}
.loop-toggle{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:8px 10px;font-size:11px;cursor:pointer;line-height:1;flex-shrink:0;font-family:'JetBrains Mono',monospace;margin-left:4px}}
.loop-toggle.loop-on{{background:#8b5cf6;color:#fff;border-color:#8b5cf6;font-weight:600}}
.retry-group{{display:none;align-items:center;gap:2px;margin-left:4px}}
.retry-group.show{{display:inline-flex}}
.suspect{{background:rgba(245,158,11,0.2);border-left:3px solid #f59e0b;padding:2px 6px;border-radius:2px}}
.tool-call{{background:var(--surf2);border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;margin:6px 0;font-size:12px}}
.tool-call summary{{cursor:pointer;color:var(--accent);font-weight:600}}
.tool-call .tool-name{{color:var(--yellow)}}
.tool-call .tool-input{{color:var(--muted);white-space:pre-wrap;word-break:break-word;font-size:11px;margin-top:4px}}
.tool-call .tool-result{{color:var(--text);white-space:pre-wrap;word-break:break-word;font-size:11px;margin-top:4px;max-height:200px;overflow-y:auto;background:var(--bg);padding:6px;border-radius:3px}}
.agent-trace{{margin:4px 0 6px;border:1px solid var(--border);border-radius:6px;background:rgba(148,163,184,.05);max-width:100%}}
.agent-trace summary{{cursor:pointer;padding:5px 8px;font-size:10px;color:var(--muted);font-family:'JetBrains Mono',monospace;user-select:none;list-style:none}}
.agent-trace summary::-webkit-details-marker{{display:none}}
.agent-trace summary::before{{content:'▸ ';color:var(--accent)}}
.agent-trace[open] summary::before{{content:'▾ '}}
.agent-trace .agent-trace-body{{padding:6px 10px;font-size:11px;line-height:1.5;color:var(--muted);white-space:pre-wrap;word-break:break-word;max-height:260px;overflow-y:auto;border-top:1px solid var(--border)}}
.shell-btns{{display:flex;gap:4px;margin-top:6px}}
.shell-btns button{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:2px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace}}
.shell-btns button:hover{{border-color:var(--accent);color:var(--accent)}}
.shell-btns button.allow{{color:var(--green);border-color:var(--green)}}
.shell-btns button.allow:hover{{background:var(--green);color:#000}}
.shell-btns button.deny{{color:var(--red);border-color:var(--red)}}
.shell-btns button.deny:hover{{background:var(--red);color:#000}}
/* ── Settings panel ── */
.settings-row{{display:flex;align-items:center;gap:6px;flex-wrap:wrap}}
.param-group{{display:flex;align-items:center;gap:4px}}
.param-label{{font-size:10px;color:var(--muted);white-space:nowrap}}
.param-slider{{width:60px;height:4px;-webkit-appearance:none;background:var(--border);border-radius:2px;outline:none;cursor:pointer}}
.param-slider::-webkit-slider-thumb{{-webkit-appearance:none;width:12px;height:12px;border-radius:50%;background:var(--accent);cursor:pointer}}
.param-val{{font-size:10px;color:var(--accent);min-width:28px;text-align:center;font-family:'JetBrains Mono',monospace}}
.settings-toggle{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace;flex-shrink:0;white-space:nowrap}}
.settings-toggle:hover{{color:var(--text);border-color:var(--accent)}}
.settings-panel{{display:none;background:var(--surf);border-top:1px solid var(--border);padding:8px 10px}}
.settings-panel.open{{display:block}}
.right.fullscreen{{position:fixed;top:48px;left:0;right:0;bottom:0;z-index:100;background:var(--bg);border-top:1px solid var(--border)}}
.right.fullscreen .chat-messages{{flex:0 1 auto;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:10px;min-height:0}}
.right.fullscreen .chat-input-bar{{flex-shrink:0}}
#tourOv{{position:fixed;top:0;left:0;right:0;bottom:0;z-index:9998;display:none}}
#tourOv.on{{display:block}}
#tourSpot{{position:fixed;z-index:9999;pointer-events:none;border-radius:8px;box-shadow:0 0 0 9999px rgba(0,0,0,.55);transition:all .35s ease}}
#tourTip{{position:fixed;z-index:10000;background:var(--surf);border:1px solid var(--accent);border-radius:10px;padding:18px 22px;max-width:380px;box-shadow:0 8px 32px rgba(0,0,0,.5);display:none}}
#tourTip.on{{display:block}}
#tourTip h3{{color:var(--accent);font-size:14px;font-weight:700;margin-bottom:6px;font-family:'Syne',sans-serif}}
#tourTip p{{color:var(--text);font-size:12px;line-height:1.7;margin-bottom:14px}}
#tourTip .tc{{display:flex;align-items:center;justify-content:space-between}}
#tourTip .tc .step{{color:var(--muted);font-size:11px}}
#tourTip .tc .btns{{display:flex;gap:6px}}
#tourTip .tc button{{background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:5px;padding:6px 14px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace}}
#tourTip .tc button:hover{{border-color:var(--accent);color:var(--accent)}}
#tourTip .tc button.prim{{background:var(--accent);border-color:var(--accent);color:#000;font-weight:700}}
.cloud-banner{{display:flex;align-items:center;gap:12px;background:#2a0a0a;border-bottom:2px solid #dc2626;padding:10px 20px;color:#fca5a5;font-size:13px;flex-shrink:0}}
.cloud-banner strong{{color:#ef4444}}
.sec-alert{{position:fixed;top:0;left:0;right:0;z-index:5000;background:#7f1d1d;color:#fecaca;border-bottom:2px solid #ef4444;padding:8px 16px;font-size:12px;font-family:'JetBrains Mono',monospace;box-shadow:0 2px 10px rgba(0,0,0,.4)}}
tr.cloud-on td{{background:#2a0a0a!important;color:#fca5a5!important;border-top-color:#dc2626!important}}
tr.cloud-off td{{background:#0a1a2e!important;color:#22c55e!important;border-top-color:#22c55e!important}}
</style>
</head>
<body>
<div id="secAlert" class="sec-alert" style="display:none"></div>

<div class="header">
  <div class="logo">ContextCut<span>-PRO</span><a class="logo-info" href="https://github.com/StevoKeano/ContextCut-PRO/blob/main/README.md" target="_blank" rel="noopener noreferrer" title="README / documentation" aria-label="Open README on GitHub">i</a></div>
  <div class="hinfo">{_legacy.UPSTREAM} · Qdrant {_legacy.QDRANT_HOST}:{_legacy.QDRANT_PORT} · min_score={_legacy.MIN_SCORE} · top_k={_legacy.TOP_K}</div>
  <button class="tog" id="togBtn" title="Toggle day/night">☀</button>
  <a href="/settings" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 10px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace;text-decoration:none">LLM-Provider ⚙</a>
  <a href="/swarm" style="background:#8b5cf6;color:#fff;border:1px solid #8b5cf6;border-radius:3px;padding:3px 8px;font-size:11px;font-weight:600;cursor:pointer;font-family:'JetBrains Mono',monospace;text-decoration:none" title="Parallel company research with verification">🐝 Swarm</a>
  <a href="/experiments" style="background:#22c55e;color:#052e16;border:1px solid #22c55e;border-radius:3px;padding:3px 8px;font-size:11px;font-weight:600;cursor:pointer;font-family:'JetBrains Mono',monospace;text-decoration:none" title="AEO content experiments with human approval">🧪 AEO</a>
  <button onclick="openFileBrowser()" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 10px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace">Browse Files 📂</button>
  <a href="/api/logs/export" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace;text-decoration:none" title="Download audit log CSV">Export Log</a>
  <button onclick="seedDemo()" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace" title="Load sample data for demo">Demo Data</button>
  <button onclick="openHistory()" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace" title="Browse past chat sessions" id="histBtn">History</button>
  <button onclick="startTour()" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:3px 8px;font-size:11px;cursor:pointer;font-family:'JetBrains Mono',monospace" title="Guided tour">Tour</button>
  <div class="live"><span class="dot"></span>live</div>
</div>

{cloud_banner}

<div class="main">

  <!-- ── LEFT: Stats + Table ── -->
  <div class="left">
    <div class="left-scroll">
      <div class="cards">
        <div class="card"><div class="card-label">License</div><div class="card-val" id="cardLicense" style="font-size:13px">—</div></div>
        <div class="card"><div class="card-label">Requests</div><div class="card-val" id="cardReq">{s["total_requests"]}</div></div>
        <div class="card"><div class="card-label">Last CTX</div><div class="card-val {"green" if last_pct < 60 else "yellow" if last_pct < 80 else "red"}" id="cardCtx">{last_pct}%</div></div>
        <div class="card"><div class="card-label">Tokens Saved</div><div class="card-val green" id="cardSave">{s.get("total_saved", 0):,}</div></div>
        <div class="card"><div class="card-label">Peak Tokens</div><div class="card-val {"red" if s["max_tokens_seen"] > _legacy.CTX_LIMIT * 0.8 else ""}" id="cardPeak">{s["max_tokens_seen"]:,}</div></div>
        <div class="card"><div class="card-label">CTX Limit</div><div class="card-val">{_legacy.CTX_LIMIT:,}</div></div>
        <div class="card"><div class="card-label">GPU</div><div class="card-val" id="cardGpu" style="font-size:12px">—</div></div>
        <div class="card"><div class="card-label">Cache Hits</div><div class="card-val" style="font-size:13px" id="cardCache">{s.get("cache_hits", 0)}</div></div>
        </div>
      <div class="ctx-wrap">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:7px">
          <div class="ctx-label" style="margin-bottom:0">Most Recent Context Usage</div>
          <div style="display:flex;gap:6px;align-items:center">
            <span id="embedBadge" class="badge" title="Current embedding backend">—</span>
            <button class="clear-btn" onclick="openEmbedSettings()" title="Configure embedding model">⚙ Embed</button>
            <button class="clear-btn" onclick="clearContext()" title="Clears response cache and resets session context">Clear Context</button>
          </div>
        </div>
        <div class="ctx-track"><div class="ctx-fill" id="ctxBar"></div></div>
        <div class="ctx-info"><span id="ctxTok">{last_tok:,} / {_legacy.CTX_LIMIT:,} tokens</span><strong style="color:{bc}" id="ctxPct">{last_pct}%</strong></div>
      </div>
      <div id="cmStatsCard" style="margin-top:10px;padding:10px 12px;border:1px solid var(--border);border-radius:6px;background:var(--surf2)">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px">
            <span style="font-size:10px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;color:var(--muted)">Context-Mode Savings</span>
            <span id="cmInfoTip" tabindex="0" title="Context-Mode intercepts tool output, indexes it into FTS5, and returns compact snippets instead of raw blobs. Tracks bytes saved, compression ratio, and intercepted tool calls. Endpoint: /api/context-mode/stats." style="display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;border-radius:999px;border:1px solid var(--border);color:var(--muted);font-size:9px;cursor:help;flex:0 0 auto">i</span>
          </div>
          <span id="cmStatusBadge" style="font-size:9px;font-weight:700;text-transform:uppercase;color:var(--muted);background:rgba(100,116,139,.14);border:1px solid rgba(100,116,139,.35);padding:2px 8px;border-radius:999px;letter-spacing:.4px">IDLE</span>
        </div>
        <div style="display:flex;gap:18px;flex-wrap:wrap">
          <div><div id="cmSavedBytes" style="font-size:14px;font-weight:800;color:#a5b4fc">—</div><div style="font-size:9px;color:var(--muted)">Bytes saved</div></div>
          <div><div id="cmRatio" style="font-size:14px;font-weight:800;color:#22d3ee">—</div><div style="font-size:9px;color:var(--muted)">Compression</div></div>
          <div><div id="cmIntercepted" style="font-size:14px;font-weight:800;color:var(--text)">—</div><div style="font-size:9px;color:var(--muted)">Calls intercepted</div></div>
          <div><div id="cmIndexed" style="font-size:14px;font-weight:800;color:#34d399">—</div><div style="font-size:9px;color:var(--muted)">Chunks indexed</div></div>
        </div>
        <div style="margin-top:8px;font-size:9px;color:var(--muted)">Live from <code>/api/context-mode/stats</code> · updated <span id="cmStatsUpdated">—</span></div>
      </div>
      <div id="jepaStatusCard" onclick="openJepaInspector()" title="Click to open Visual Memory Inspector" style="margin-top:10px;padding:10px 12px;border:1px solid var(--border);border-radius:6px;background:var(--surf2);cursor:pointer">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px">
            <span style="font-size:10px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;color:var(--muted)">JEPA Multimodal</span>
            <span id="jepaInfoTip" tabindex="0" title="JEPA front door: encodes visual frames into a shared latent space, collapses near-duplicate frames via cosine-similarity delta filtering (no VLM/Qdrant write), indexes novel latents for cross-modal recall in Qdrant, and decodes lazily only for high-similarity hits. Endpoint: /api/jepa/stats." style="display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;border-radius:999px;border:1px solid var(--border);color:var(--muted);font-size:9px;cursor:help;flex:0 0 auto">i</span>
          </div>
          <span style="font-size:9px;color:var(--accent);font-family:monospace">Inspect ↗</span>
          <span id="jepaStatusBadge" style="font-size:9px;font-weight:700;text-transform:uppercase;color:var(--muted);background:rgba(100,116,139,.14);border:1px solid rgba(100,116,139,.35);padding:2px 8px;border-radius:999px;letter-spacing:.4px">OFFLINE</span>
        </div>
        <div id="jepaModelInfo" style="font-size:10px;color:var(--muted);margin-bottom:8px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">—</div>
        <div style="display:flex;gap:18px;flex-wrap:wrap">
          <div><div id="jepaIndexedCount" style="font-size:14px;font-weight:800;color:#34d399">—</div><div style="font-size:9px;color:var(--muted)">Frames indexed</div></div>
          <div><div id="jepaDedupCount" style="font-size:14px;font-weight:800;color:#fbbf24">—</div><div style="font-size:9px;color:var(--muted)">Duplicate skips</div></div>
          <div><div id="jepaLatencyMs" style="font-size:14px;font-weight:800;color:var(--text)">—</div><div style="font-size:9px;color:var(--muted)">Avg embed latency</div></div>
        </div>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead><tr><th>Time</th><th>Query</th><th>Before</th><th>After</th><th>CTX%</th><th>Hits</th></tr></thead>
          <tbody id="tblBody">{rows_html if rows_html else no_rows}</tbody>
        </table>
        <div class="tbl-footer">Token counting: {_legacy.TOKEN_METHOD} · auto-refreshes on each request</div>
        <div class="tbl-footer" style="border-top:none;padding-top:0">Chats saved to <code>.contextcut_sessions.db</code> &middot; Explore with <a href="https://github.com/simonw/datasette" target="_blank" style="color:var(--accent)">Datasette</a></div>
      </div>
    </div>
  </div>

  <!-- ── RIGHT: Chat ── -->
  <div class="right">
    <div class="chat-header" id="chatHeader">
      <span class="session-badge" id="sessionBadge">Session: new</span>
      <span class="session-badge" id="tokBadge" style="display:none;margin-left:6px" title="Strata throughput">tok/s: —</span>
      <span class="task-badge" id="taskBadge" style="display:none;font-size:9px;color:var(--muted);margin-left:4px"></span>
      <button class="clear-btn" id="resumeBtn" onclick="resumeTask()" style="display:none;font-size:9px;padding:1px 6px" title="Resume previous agent task">↩ Resume</button>
      <button class="clear-btn" id="fsBtn" onclick="toggleFullscreen()" title="Toggle fullscreen (F11)" style="font-size:15px;padding:2px 8px;line-height:1">⛶</button>
      <button class="clear-btn" id="ttsSpeakBtn" onclick="speakLastReply()" title="Read the last assistant reply aloud (BlueTTS)">🔊</button>
      <button class="clear-btn" id="ttsLiveBtn" onclick="toggleTtsLive()" title="Play orchestrator handoff audio live in this browser">🎧 Live</button>
      <button class="clear-btn" id="inboxBtn" onclick="openInbox()" title="Pending approvals and scheduled job runs awaiting review">📥 Inbox<span id="inboxCount" style="display:none;background:#e5484d;color:#fff;border-radius:8px;padding:0 5px;font-size:9px;margin-left:4px;font-weight:600">0</span></button>
      <button class="clear-btn" id="clearBtn" onclick="clearConversation()" title="Clear conversation (/clear)">Clear</button>
    </div>
    <div id="inboxModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:9999" onclick="if(event.target===this)closeInbox()">
      <div style="max-width:680px;margin:6vh auto;background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:12px;max-height:85vh;overflow:auto;font-family:'JetBrains Mono',monospace;font-size:11px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <strong>📥 Inbox</strong>
          <button class="clear-btn" onclick="closeInbox()" title="Close">✕</button>
        </div>
        <div id="inboxErrors" style="display:none;color:#e5484d;font-size:10px;margin-bottom:6px"></div>
        <div id="inboxList" style="color:var(--muted)">Loading…</div>
      </div>
    </div>
    <div class="chat-messages" id="messages" role="log" aria-live="polite" aria-label="Chat messages">
      <div class="msg assistant">
        <div class="bubble">👋 <strong>ContextCut-PRO</strong> — Ask anything. Relevant context from your knowledge base is injected automatically. Conversation history is maintained automatically. Watch the left panel update after each message.</div>
      </div>
    </div>
    <div class="chat-input-bar">
      <div class="model-row">
        <span class="model-label">Model:</span>
        <div class="model-combo">
          <input class="model-input" id="modelInput" type="text" value="{_legacy._selected_model}" placeholder="e.g. qwen4-cc:latest" onchange="onModelInputChange()">
          <select class="model-select" id="modelSelect" title="Available models" onchange="if(this.value){{setChatModel(this.value);this.value=\'\';}}">
            <option value="">▾</option>
          </select>
        </div>
        <button class="settings-toggle" id="settingsToggle" onclick="toggleSettings()">Params ⚙</button>
      </div>
      <div class="settings-panel" id="settingsPanel">
        <div class="settings-row">
          <div class="param-group">
            <span class="param-label">Temp:</span>
            <input type="range" class="param-slider" id="tempSlider" min="0" max="2" step="0.05" value="{_legacy.DEFAULT_TEMP}" oninput="updateParamVal('tempSlider','tempVal')">
            <span class="param-val" id="tempVal">{_legacy.DEFAULT_TEMP}</span>
          </div>
          <div class="param-group">
            <span class="param-label">Top-p:</span>
            <input type="range" class="param-slider" id="toppSlider" min="0" max="1" step="0.05" value="{_legacy.DEFAULT_TOP_P}" oninput="updateParamVal('toppSlider','toppVal')">
            <span class="param-val" id="toppVal">{_legacy.DEFAULT_TOP_P}</span>
          </div>
          <div class="param-group">
            <span class="param-label">Max tokens:</span>
            <input type="number" class="param-slider" id="maxTokInput" min="0" max="32768" step="64" value="{_legacy.DEFAULT_MAX_TK}" style="width:70px;height:20px;box-sizing:border-box;background:var(--bg);border:1px solid var(--border);border-radius:2px;padding:2px 4px;color:var(--accent);font-size:10px;font-family:'JetBrains Mono',monospace">
            <span class="param-val" id="maxTokVal">{_legacy.DEFAULT_MAX_TK}</span>
          </div>
          <div class="param-group">
            <span class="param-label">Thinking:</span>
            <select id="reasoningSelect" onchange="saveState()" style="background:var(--bg);border:1px solid var(--border);border-radius:2px;padding:2px 4px;color:var(--accent);font-size:10px;font-family:'JetBrains Mono',monospace">
              <option value="default">default</option>
              <option value="none">none</option>
              <option value="low" selected>low</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
            </select>
          </div>
          <div class="param-group">
            <span class="param-label">Timeout:</span>
            <select id="timeoutSelect" onchange="updateAgentTimeout(this.value)" title="Agent wall-clock timeout" style="background:var(--bg);border:1px solid var(--border);border-radius:2px;padding:2px 4px;color:var(--accent);font-size:10px;font-family:'JetBrains Mono',monospace">
              {timeout_options}
            </select>
            <span class="param-val" id="timeoutVal">{_legacy.AGENT_TIMEOUT}s</span>
          </div>
          <div class="param-group">
            <span class="param-label">Min score:</span>
            <input type="range" class="param-slider" id="minscoreSlider" min="0.0" max="1.0" step="0.05" value="{_legacy.MIN_SCORE}" oninput="updateMinScore()">
            <span class="param-val" id="minscoreVal">{_legacy.MIN_SCORE}</span>
          </div>
          <div class="param-group">
            <span class="param-label">Top-K:</span>
            <input type="range" class="param-slider" id="topkSlider" min="1" max="15" step="1" value="{_legacy.TOP_K}" oninput="updateTopK()" style="width:50px">
            <span class="param-val" id="topkVal">{_legacy.TOP_K}</span>
          </div>
          <div class="param-group" style="border-top:1px solid var(--border);padding-top:6px;margin-top:4px">
            <span class="param-label">Mode:</span>
            <button class="agent-toggle" id="agentToggle" onclick="toggleAgentMode()" title="Toggle Agent mode (tool-use)" style="font-size:10px;padding:4px 8px">🤖 Agent OFF</button>
            <button class="kb-toggle" id="kbToggle" onclick="toggleAgentKb()" title="Allow automatic knowledge-base retrieval on Agent runs (off by default)">📚 KB OFF</button>
            <button class="opencode-toggle" id="opencodeToggle" onclick="toggleOpenCodeMode()" title="Route Agent runs through the opencode CLI (changes apply to the next run)" style="background:{'var(--accent)' if _legacy.USE_OPENCODE else 'transparent'};border:1px solid {'var(--accent)' if _legacy.USE_OPENCODE else 'var(--border)'};color:{'#000' if _legacy.USE_OPENCODE else 'var(--muted)'};border-radius:3px;padding:4px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace;font-weight:{'600' if _legacy.USE_OPENCODE else '400'}">⌨ OpenCode {'ON' if _legacy.USE_OPENCODE else 'OFF'}</button>
            <label class="unattended-lbl{' show' if _legacy.USE_OPENCODE else ''}" id="opencodeCacheLbl" title="Pass -c to continue the last OpenCode session. If you change the workspace, -c may resume a different session. Applies to the next run."><input type="checkbox" id="opencodeCacheChk"{' checked' if _legacy.OPENCODE_CACHE else ''} onchange="setOpenCodeCache(this.checked)"> -c cache</label>
            <label class="unattended-lbl{' show' if _legacy.USE_OPENCODE else ''}" id="opencodeAutoLbl" title="Pass --auto to opencode: auto-approve tool permission prompts. OFF = every prompt is auto-REJECTED in non-interactive runs (agent dies mid-task with 'user rejected permission'). Applies to the next run."><input type="checkbox" id="opencodeAutoChk"{' checked' if _legacy.OPENCODE_AUTO else ''} onchange="setOpenCodeAuto(this.checked)"> auto-approve</label>
            <span id="opencodeNextRunHint" title="OpenCode changes apply to the next Agent run; an in-flight run keeps its current mode" style="font-size:9px;color:var(--muted);margin:0 4px;white-space:nowrap">⏭ applies to the next run</span>
            <button class="scan-toggle" id="scanToggle" onclick="toggleScanMode()" title="Scan responses for potential hallucinations" style="font-size:10px;padding:4px 8px">🧪 Scan OFF</button>
            <button class="scan-test" id="scanTestBtn" onclick="testScan()" title="Run a demo scan on known false claims to test highlighting" style="font-size:10px;padding:4px 8px">🔬 Test</button>
            <label class="scan-deep-lbl" id="deepLbl" title="Use Deep Agents harness with sub-agent verification"><input type="checkbox" id="deepChk" onchange="toggleDeepMode(this)"> DEEP</label>
            <label class="unattended-lbl" id="unattendedLbl" title="Auto-approve shell commands"><input type="checkbox" id="unattendedChk" onchange="confirmUnattended(this)"> Unattended</label>
            <button class="loop-toggle" id="loopToggle" onclick="toggleLoopMode()" title="Auto-correct flagged passages" style="font-size:10px;padding:4px 8px">🔄 Loop OFF</button>
            <span class="retry-group" id="retryGroup">
              <span class="param-label" style="font-size:9px;margin:0 2px">Retry:</span>
              <input type="range" class="param-slider" id="retrySlider" min="1" max="5" step="1" value="3" oninput="updateRetry()" style="width:40px">
              <span class="param-val" id="retryVal">3</span>
            </span>
            <button class="hybrid-toggle" id="hybridToggle" onclick="toggleHybridMode()" title="Combine vector search + BM25 keyword search (hybrid retrieval)" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:3px;padding:4px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace">🔍 Hybrid ON</button>
            <button class="typesafe-toggle" id="typesafeToggle" onclick="toggleTypesafeMode()" title="Verify claims with TypeSafe.ai (cloud). Requires TYPESAFE_API_KEY in .env." style="background:{'var(--accent)' if ts_on else 'transparent'};border:1px solid {'var(--accent)' if ts_on else 'var(--border)'};color:{'#000' if ts_on else 'var(--muted)'};border-radius:3px;padding:4px 8px;font-size:10px;cursor:pointer;font-family:'JetBrains Mono',monospace;font-weight:{'600' if ts_on else '400'}">🛡 TypeSafe {'ON' if ts_on else 'OFF'}</button>
            <button class="clear-btn" id="defaultBtn" onclick="resetDefaults()" title="Reset all settings to defaults" style="font-size:9px;padding:4px 8px;margin-left:auto">Default</button>
          </div>
          <div class="param-group" style="border-top:1px solid var(--border);padding-top:6px;margin-top:4px">
            <span class="param-label">Workspace:</span>
            <input type="text" id="agentWorkspaceInput" value="{html.escape(_legacy.AGENT_WORKSPACE, quote=True)}" title="Active workspace for Agent and OpenCode runs. Relative paths resolve here. Applies to the next run." style="flex:1;min-width:0;background:var(--panel);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:4px 6px;font-size:10px;font-family:'JetBrains Mono',monospace" onkeydown="if(event.key==='Enter'){{event.preventDefault();setWorkspace();}}">
            <button class="clear-btn" onclick="setWorkspace()" title="Save workspace (applies to the next run)" style="font-size:9px;padding:4px 8px">Apply</button>
            <span id="agentWorkspaceHint" title="Workspace applies to the next Agent/OpenCode run" style="font-size:9px;color:var(--muted);white-space:nowrap">next run</span>
          </div>
          <div style="font-size:9px;color:var(--muted);margin-top:6px;border-top:1px solid var(--border);padding-top:6px">
            ⚡ 128K context = 5GB VRAM for KV cache. If responses take &gt;5s, your GPU is swapping models — set <code>OLLAMA_CONTEXT_LENGTH=32768</code> on the Ollama host to fit both embed &amp; chat models in VRAM.
          </div>
        </div>
      </div>
      <div class="input-row">
        <button class="att-btn" id="attachBtn" onclick="document.getElementById('fileInput').click()" title="Attach file to knowledge base">📎</button>
        <input type="file" multiple id="fileInput" accept=".md,.txt,.py,.js,.ts,.html,.css,.csv,.json,.xml,.yaml,.yml,.go,.rs,.rb,.java,.c,.cpp,.h,.sh,.sql,.log,.pdf,.docx,.xlsx,.png,.jpg,.jpeg,.webp" style="display:none" onchange="attachFile(this)" />
        <label class="direct-image-lbl" id="directImageLbl" title="Send prompt directly to the diffusion model without the chat LLM"><input type="checkbox" id="directImageChk" onchange="toggleDirectImage(this)"> Direct image</label>
        <textarea class="chat-input" id="chatInput" rows="2" role="textbox" aria-label="Message input"
          placeholder="Type a message… (Enter to send, Shift+Enter for newline). Try: /clear, /help"
          onkeydown="handleKey(event)"></textarea>
        <button class="send-btn" id="sendBtn" onclick="sendMessage()" aria-label="Send message">Send ↑</button>
      </div>
    </div>
  </div>

</div>

<script>
window.__CC_DIFFUSION_ORIGIN = {json.dumps(diffusion_origin)};
let sessionId = null;
let conversationHistory = [];
let inputHistory = [];
let inputHistoryIdx = -1;
 let agentMode = false;
 let agentKbMode = {'true' if _legacy.AGENT_KB_DEFAULT else 'false'};
 let scanMode = false;

let scanPending = false;
let deepMode = false;
let loopMode = false;
let maxRetries = 3;
let abortController = null;
let lastEsc = 0;
let lastTaskId = null;
let hybridMode = true;
let typesafeMode = {'true' if ts_on else 'false'};
let typesafeKeyPresent = {'true' if ts_key_present else 'false'};
let opencodeMode = {'true' if _legacy.USE_OPENCODE else 'false'};
let opencodeCache = {'true' if _legacy.OPENCODE_CACHE else 'false'};
let opencodeAuto = {'true' if _legacy.OPENCODE_AUTO else 'false'};
let clientTimeoutMs = {_legacy.CLIENT_TIMEOUT_MS};

function saveState() {{
   localStorage.setItem('cc_agentMode', agentMode ? '1' : '0');
   localStorage.setItem('cc_agentKbMode', agentKbMode ? '1' : '0');
   localStorage.setItem('cc_scanMode', scanMode ? '1' : '0');

  localStorage.setItem('cc_deepMode', deepMode ? '1' : '0');
  localStorage.setItem('cc_loopMode', loopMode ? '1' : '0');
  localStorage.setItem('cc_maxRetries', String(maxRetries));
  localStorage.setItem('cc_hybridMode', hybridMode ? '1' : '0');
  try {{
    fetch('/api/settings', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{hybrid: hybridMode}})}});
  }} catch(e){{}}
  const uc = document.getElementById('unattendedChk');
  if (uc) localStorage.setItem('cc_unattended', uc.checked ? '1' : '0');
  const mi = document.getElementById('modelInput');
  if (mi) localStorage.setItem('cc_model', mi.value);
  const ts = document.getElementById('tempSlider');
  if (ts) localStorage.setItem('cc_temp', ts.value);
  const tp = document.getElementById('toppSlider');
  if (tp) localStorage.setItem('cc_topp', tp.value);
  const mt = document.getElementById('maxTokInput');
  if (mt) localStorage.setItem('cc_maxTok', mt.value);
  const rs = document.getElementById('reasoningSelect');
  if (rs) localStorage.setItem('cc_reasoning', rs.value);
  const ms = document.getElementById('minscoreSlider');
  if (ms) localStorage.setItem('cc_minscore', ms.value);
  const tk = document.getElementById('topkSlider');
  if (tk) localStorage.setItem('cc_topk', tk.value);
}}

function loadState() {{
  const ls = localStorage;
  function setChk(id, key) {{
    const v = ls.getItem(key);
    if (v !== null) {{
      const el = document.getElementById(id);
      if (el) el.checked = v === '1';
    }}
  }}
  function setVal(id, key) {{
    const v = ls.getItem(key);
    if (v !== null) {{
      const el = document.getElementById(id);
      if (el) el.value = v;
    }}
  }}
   const am = ls.getItem('cc_agentMode');
   if (am !== null) agentMode = am === '1';
   const ak = ls.getItem('cc_agentKbMode');
   if (ak !== null) agentKbMode = ak === '1';
   const sm = ls.getItem('cc_scanMode');

  if (sm !== null) scanMode = sm === '1';
  const dm = ls.getItem('cc_deepMode');
  if (dm !== null) deepMode = dm === '1';
  const lm = ls.getItem('cc_loopMode');
  if (lm !== null) loopMode = lm === '1';
  const hm = ls.getItem('cc_hybridMode');
  if (hm !== null) hybridMode = hm === '1';
  const mr = ls.getItem('cc_maxRetries');
  if (mr !== null) maxRetries = parseInt(mr, 10) || 3;
  setChk('unattendedChk', 'cc_unattended');
  const di = document.getElementById('directImageChk');
  if (di) di.checked = sessionStorage.getItem('cc_directImageUnlocked') === '1';
  setVal('modelInput', 'cc_model');
  setVal('tempSlider', 'cc_temp');
  updateParamVal('tempSlider', 'tempVal');
  setVal('toppSlider', 'cc_topp');
  updateParamVal('toppSlider', 'toppVal');
  const mtSaved = ls.getItem('cc_maxTok');
  if (mtSaved !== null) {{
    const el = document.getElementById('maxTokInput');
    if (el) {{
      const mtNum = Number(mtSaved);
      const staleLow = mtSaved === '0' || (Number.isFinite(mtNum) && mtNum > 0 && mtNum < 16384);
      if (staleLow && !ls.getItem('cc_maxTokBudgetMigrated')) {{
        el.value = '{_legacy.DEFAULT_MAX_TK}';
        ls.setItem('cc_maxTokBudgetMigrated', '1');
        ls.setItem('cc_maxTok', el.value);
      }} else if (mtSaved === '0' && {_legacy.DEFAULT_MAX_TK} > 0 && !ls.getItem('cc_maxTokMigrated')) {{
        el.value = '{_legacy.DEFAULT_MAX_TK}';
        ls.setItem('cc_maxTokMigrated', '1');
      }} else {{
        el.value = mtSaved;
      }}
    }}
  }}
  updateParamVal('maxTokInput', 'maxTokVal');
  setVal('reasoningSelect', 'cc_reasoning');
  setVal('minscoreSlider', 'cc_minscore');
  setVal('topkSlider', 'cc_topk');
  updateMinScore();
  updateTopK();
  const agentBtn = document.getElementById('agentToggle');
  if (agentBtn) {{
    agentBtn.textContent = agentMode ? '🤖 Agent ON' : '🤖 Agent OFF';
    agentBtn.classList.toggle('agent-on', agentMode);
  }}
   const kbBtn = document.getElementById('kbToggle');
   if (kbBtn) {{
     kbBtn.textContent = agentKbMode ? '📚 KB ON' : '📚 KB OFF';
     kbBtn.classList.toggle('kb-on', agentKbMode);
   }}
   const scanBtn = document.getElementById('scanToggle');
   if (scanBtn) {{
     scanBtn.textContent = scanMode ? '🧪 Scan ON' : '🧪 Scan OFF';
     scanBtn.classList.toggle('scan-on', scanMode);
   }}

  const loopBtn = document.getElementById('loopToggle');
  if (loopBtn) {{
    loopBtn.textContent = loopMode ? '🔄 Loop ON' : '🔄 Loop OFF';
    loopBtn.classList.toggle('loop-on', loopMode);
  }}
  const hybridBtn = document.getElementById('hybridToggle');
  if (hybridBtn) {{
    hybridBtn.textContent = hybridMode ? '🔍 Hybrid ON' : '🔍 Hybrid OFF';
    hybridBtn.style.background = hybridMode ? 'var(--accent)' : 'transparent';
    hybridBtn.style.color = hybridMode ? '#000' : 'var(--muted)';
    hybridBtn.style.borderColor = hybridMode ? 'var(--accent)' : 'var(--border)';
    hybridBtn.style.fontWeight = hybridMode ? '600' : '400';
  }}
  try {{
    fetch('/api/settings', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{hybrid: hybridMode}})}});
  }} catch(e){{}}
  const rg = document.getElementById('retryGroup');
  if (rg) rg.classList.toggle('show', loopMode);
  const rs = document.getElementById('retrySlider');
  if (rs) rs.value = maxRetries;
  const rv = document.getElementById('retryVal');
  if (rv) rv.textContent = maxRetries;
  const dc = document.getElementById('deepChk');
  if (dc) dc.checked = deepMode;
  const ul = document.getElementById('unattendedLbl');
  if (ul) ul.classList.toggle('show', agentMode);
  const input = document.getElementById('chatInput');
  if (input) {{
    input.placeholder = agentMode
      ? 'Agent: use tools, run code, search the web…'
      : 'Type a message… (Enter to send, Shift+Enter for newline). Try: /clear, /help';
  }}
  updateOpenCodeUI();
}}

function resetDefaults() {{
  if (!confirm('Reset all settings to defaults?')) return;
  const keys = ['cc_agentMode','cc_agentKbMode','cc_scanMode','cc_deepMode','cc_unattended','cc_model','cc_temp','cc_topp','cc_maxTok','cc_maxTokMigrated','cc_maxTokBudgetMigrated','cc_reasoning','cc_minscore','cc_topk','cc_loopMode','cc_maxRetries'];
  keys.forEach(k => localStorage.removeItem(k));
  sessionStorage.removeItem('cc_directImageUnlocked');
  location.reload();
}}

function toggleAgentMode() {{
  agentMode = !agentMode;
  const btn = document.getElementById('agentToggle');
  if (btn) {{
    btn.textContent = agentMode ? '🤖 Agent ON' : '🤖 Agent OFF';
    btn.classList.toggle('agent-on', agentMode);
  }}
  const input = document.getElementById('chatInput');
  if (input) {{
    input.placeholder = agentMode
      ? 'Agent: use tools, run code, search the web…'
      : 'Type a message… (Enter to send, Shift+Enter for newline). Try: /clear, /help';
  }}
  const lbl = document.getElementById('unattendedLbl');
  if (lbl) lbl.classList.toggle('show', agentMode);
  if (!agentMode) {{
    const chk = document.getElementById('unattendedChk');
    if (chk) {{
      if (chk.checked) {{
        chk.checked = false;
        fetch('/api/agent/shell-mode', {{
          method: 'POST',
          headers: {{'Content-Type':'application/json'}},
          body: JSON.stringify({{session_id: sessionId, mode: 'ask'}})
        }});
      }}
    }}
  }} else {{
    syncShellModeFromUi();
  }}
  saveState();
}}

 function toggleAgentKb() {{
   agentKbMode = !agentKbMode;
   const btn = document.getElementById('kbToggle');
   if (btn) {{
     btn.textContent = agentKbMode ? '📚 KB ON' : '📚 KB OFF';
     btn.classList.toggle('kb-on', agentKbMode);
   }}
   saveState();
 }}

 function toggleScanMode() {{

  scanMode = !scanMode;
  const btn = document.getElementById('scanToggle');
  if (btn) {{
    btn.textContent = scanMode ? '🧪 Scan ON' : '🧪 Scan OFF';
    btn.classList.toggle('scan-on', scanMode);
  }}
}}

function toggleDeepMode(cb) {{
  deepMode = cb.checked;
  saveState();
}}

function toggleLoopMode() {{
  loopMode = !loopMode;
  const btn = document.getElementById('loopToggle');
  if (btn) {{
    btn.textContent = loopMode ? '🔄 Loop ON' : '🔄 Loop OFF';
    btn.classList.toggle('loop-on', loopMode);
  }}
  const rg = document.getElementById('retryGroup');
  if (rg) rg.classList.toggle('show', loopMode);
  saveState();
}}

function toggleHybridMode() {{
  hybridMode = !hybridMode;
  const btn = document.getElementById('hybridToggle');
  if (btn) {{
    btn.textContent = hybridMode ? '🔍 Hybrid ON' : '🔍 Hybrid OFF';
    btn.style.background = hybridMode ? 'var(--accent)' : 'transparent';
    btn.style.color = hybridMode ? '#000' : 'var(--muted)';
    btn.style.borderColor = hybridMode ? 'var(--accent)' : 'var(--border)';
    btn.style.fontWeight = hybridMode ? '600' : '400';
  }}
  saveState();
}}

function renderTypesafeBtn() {{
  const btn = document.getElementById('typesafeToggle');
  if (!btn) return;
  btn.textContent = typesafeMode ? '🛡 TypeSafe ON' : '🛡 TypeSafe OFF';
  btn.style.background = typesafeMode ? 'var(--accent)' : 'transparent';
  btn.style.color = typesafeMode ? '#000' : 'var(--muted)';
  btn.style.borderColor = typesafeMode ? 'var(--accent)' : 'var(--border)';
  btn.style.fontWeight = typesafeMode ? '600' : '400';
}}

async function toggleTypesafeMode() {{
  const want = !typesafeMode;
  if (want && !typesafeKeyPresent) {{
    alert('TypeSafe is not configured.\\n\\nAdd TYPESAFE_API_KEY=... to ~/contextcut/.env and restart with ./stop.sh && ./start.sh.');
    return;
  }}
  if (want && !localStorage.getItem('cc_typesafeCloudAck')) {{
    if (!confirm('TypeSafe is a cloud verifier. The scanned text and retrieved evidence (KB/web context) are sent to api.typesafe.ai.\\n\\nEnable cloud verification?')) return;
    localStorage.setItem('cc_typesafeCloudAck', '1');
  }}
  try {{
    const resp = await fetch('/api/settings', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{typesafe: want}})}});
    const data = await resp.json();
    if (!data.ok) {{
      alert(data.error || 'Could not update TypeSafe setting.');
      return;
    }}
    typesafeMode = !!data.typesafe;
    typesafeKeyPresent = !!data.key_present;
    renderTypesafeBtn();
  }} catch(e) {{
    alert('TypeSafe settings request failed: ' + e);
  }}
}}

function updateRetry() {{
  const rs = document.getElementById('retrySlider');
  const rv = document.getElementById('retryVal');
  if (rs && rv) {{
    maxRetries = parseInt(rs.value, 10);
    rv.textContent = maxRetries;
  }}
  saveState();
}}

function addSelfEvalWarning(sd, parent) {{
  if (!sd || !sd.self_eval || !parent) return;
  const w = document.createElement('div');
  w.style.cssText = 'font-size:9px;color:#f59e0b;padding:2px 6px;margin-top:1px;border-top:1px solid var(--border)';
  w.innerHTML = '⚠ Self-evaluating (no independent verifier). Set <code>CONTEXTCUT_SCAN_MODEL</code> to a small model, or <code>CONTEXTCUT_SCAN_BACKEND=typesafe</code> + <code>TYPESAFE_API_KEY</code>, in <code>~/contextcut/.env</code> then <code>./stop.sh && ./start.sh</code>.';
  parent.appendChild(w);
}}

async function runScan(text, assistantDiv, bubble, signal) {{
  if (!scanMode || !assistantDiv || !text) return;
  let indicator = document.createElement('div');
  indicator.style.cssText = 'font-size:10px;color:var(--muted);padding:2px 6px;margin-top:2px';
  indicator.textContent = deepMode ? '🔍 DEEP scanning…' : '🔍 Scanning…';
  assistantDiv.appendChild(indicator);
  try {{
    const sr = await fetch('/api/agent/confidence-scan', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{text, deep: deepMode, session_id: sessionId, query: conversationHistory.length > 1 ? conversationHistory[conversationHistory.length - 2].content : ''}}),
      signal,
    }});
    indicator.remove();
    if (!sr.ok) return;
    const sd = await sr.json();
    if (!sd.passages || !sd.passages.length) {{
      indicator.textContent = deepMode ? '🧠 DEEP Scan: no issues found' : '✅ Scan: no issues found';
      indicator.style.color = 'var(--green)';
      assistantDiv.appendChild(indicator);
      addSelfEvalWarning(sd, assistantDiv);
      return;
    }}
    let highlighted = text;
    let flags = {{incorrect:0, uncertain:0, correct:0}};
    let flagged = [];
    let correctWithSrc = [];
    for (const p of sd.passages) {{
      const factual = p.factual;
      if (factual === 'correct') {{
        flags.correct++;
        if (p.source_url && p.source_url !== 'unverifiable' && p.start != null && p.end != null && p.start >= 0 && p.end <= text.length && p.text && p.text.length > 5) {{
          correctWithSrc.push(p);
        }}
        continue;
      }}
      if (factual === 'incorrect' || factual === 'uncertain') {{
        flags[factual]++;
        if (p.text && p.text.length > 5 && p.start != null && p.end != null && p.start >= 0 && p.end <= text.length) {{
          flagged.push(p);
        }}
      }}
    }}
    // Combine and sort all passages that need modification (reverse order by start)
    const allMods = [...flagged, ...correctWithSrc.map(p => ({{...p, _isCorrect: true}}))];
    if (allMods.length > 0) {{
      allMods.sort((a,b) => b.start - a.start);
      for (const p of allMods) {{
        const before = highlighted.slice(0, p.start);
        const match = highlighted.slice(p.start, p.end);
        const after = highlighted.slice(p.end);
        let suffix = '';
        if (p.source_url && p.source_url !== 'unverifiable') {{
          const label = esc(p.source_url);
          if (p.source_url.startsWith('http')) {{
            suffix = ' <a href="' + label + '" target="_blank" rel="noopener" style="font-size:9px;text-decoration:none" title="' + label + '">🔗</a>';
          }} else {{
            suffix = ' <span style="font-size:9px;color:var(--muted);font-style:italic">' + label + '</span>';
          }}
        }} else if (p.text) {{
          suffix = matchKnowledgeFile(p.text);
        }}
        if (p._isCorrect) {{
          // Correct passage: no highlight/icon, just append source link
          highlighted = before + esc(match) + suffix + after;
        }} else {{
          const icon = p.factual === 'incorrect' ? '\\u26a0\\ufe0f ' : '\\u26a1 ';
          const title = esc('factual=' + p.factual + ': ' + (p.reason || ''));
          highlighted = before + '<span class=\\"suspect\\" title=\\"' + title + '\\">' + icon + esc(match) + '</span>' + suffix + after;
        }}
      }}
    }}
    // Update conversation history with scan-corrected text (deep mode only)
    if (deepMode && allMods.length > 0) {{
      let correctedText = text;
      for (const p of allMods) {{
        const before = correctedText.slice(0, p.start);
        const match = correctedText.slice(p.start, p.end);
        const after = correctedText.slice(p.end);
        if (p._isCorrect) {{
          if (p.source_url && p.source_url !== 'unverifiable' && p.source_url.startsWith('http')) {{
            correctedText = before + match + ' [source: ' + p.source_url + ']' + after;
          }} else {{
            correctedText = before + match + after;
          }}
        }} else {{
          const tag = p.factual === 'incorrect' ? '⚠incorrect' : '⚡uncertain';
          const reason = p.reason ? ': ' + p.reason : '';
          correctedText = before + '[' + tag + reason + ': ' + match + ']' + after;
        }}
      }}
      if (conversationHistory.length > 0) {{
        const last = conversationHistory[conversationHistory.length - 1];
        if (last.role === 'assistant') {{
          last.content = correctedText;
        }}
      }}
    }}
    // Persist scan display HTML to server session (always, even if no passages matched)
    if (bubble) {{
      const finalHtml = stripFontTags(protectCodeFences(sanitizeScanHtml(stripDeadKnowledgeLinks(linkCitations(highlighted))), text));
      bubble.innerHTML = finalHtml;
      renderMathInBubble(bubble);
      attachDiffusionImages(bubble, text);
      if (sessionId && conversationHistory.length > 0) {{
        const idx = conversationHistory.length - 1;
        fetch('/api/session/scan/' + sessionId, {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{index: idx, html: finalHtml}})
        }}).catch(e => console.warn('scan persist:', e));
      }}
    }}
    const summary = document.createElement('div');
    summary.style.cssText = 'font-size:10px;color:var(--muted);padding:2px 6px;border-top:1px solid var(--border);margin-top:4px';
    let parts = [];
    if (flags.incorrect) parts.push('<span style=\\"color:#ef4444\\">\\u26a0\\ufe0f ' + flags.incorrect + ' incorrect</span>');
    if (flags.uncertain) parts.push('<span style=\\"color:#f59e0b\\">\\u26a1 ' + flags.uncertain + ' uncertain</span>');
    if (flags.correct) parts.push('<span style=\\"color:#22c55e\\">\\u2713 ' + flags.correct + ' correct</span>');
    const meta = [];
    if (sd.backend) meta.push('backend: ' + sd.backend);
    if (sd.evidence) meta.push('evidence: ' + sd.evidence);
    const metaTxt = meta.length ? ' (' + esc(meta.join(' / ')) + ')' : '';
    summary.innerHTML = (deepMode ? '🧠 DEEP ' : '') + 'Scan' + metaTxt + ': ' + (parts.length ? parts.join(' | ') : '✅ no issues');
    assistantDiv.appendChild(summary);
    addSelfEvalWarning(sd, assistantDiv);
  }} catch(e) {{ console.warn('Scan failed:', e); indicator.remove(); }}
}}

const TEST_SCAN_TEXT = `The Moon is made of green cheese. The capital of Australia is Canberra. The Great Wall of China is visible from space with the naked eye. Humans only use ten percent of their brain. At sea level, water boils at 100 degrees Celsius.`;
const TEST_SCAN_EVIDENCE = `Reference notes: Canberra is the capital city of Australia. The Moon is composed primarily of rock and dust, not cheese. The Great Wall of China is not visible from space with the naked eye; astronauts say it is very difficult to see. Humans use virtually all of their brain, not just ten percent of it. At standard atmospheric pressure at sea level, water boils at 100 degrees Celsius.`;

async function testScan() {{
  const btn = document.getElementById('scanTestBtn');
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = '🔬 Scanning…';
  const msgs = document.getElementById('messages');
  if (!msgs) {{ btn.disabled = false; btn.textContent = '🔬 Test'; return; }}
  const userDiv = document.createElement('div');
  userDiv.className = 'msg user';
  userDiv.innerHTML = '<div class="bubble"><strong>🧪 Test Scan</strong><br><span style="color:var(--muted);font-size:11px">' + esc(TEST_SCAN_TEXT) + '</span></div>';
  msgs.appendChild(userDiv);
  const asstDiv = document.createElement('div');
  asstDiv.className = 'msg assistant';
  asstDiv.innerHTML = '<div class="bubble">🔍 Scanning for errors…</div>';
  msgs.appendChild(asstDiv);
  asstDiv.scrollIntoView({{behavior:'smooth', block:'start'}});
  try {{
    const resp = await fetch('/api/agent/confidence-scan', {{
      method:'POST', headers:{{'Content-Type':'application/json'}},
      body: JSON.stringify({{text: TEST_SCAN_TEXT, deep: deepMode, evidence: TEST_SCAN_EVIDENCE}})
    }});
    if (!resp.ok) throw new Error('Scan request failed');
    const data = await resp.json();
    let highlighted = TEST_SCAN_TEXT;
    if (data.passages && data.passages.length > 0) {{
      let flagged = [];
      for (const p of data.passages) {{
        if ((p.factual === 'incorrect' || p.factual === 'uncertain') && p.text && p.text.length > 5 && p.start != null && p.end != null && p.start >= 0 && p.end <= TEST_SCAN_TEXT.length) {{
          flagged.push(p);
        }}
      }}
      if (flagged.length > 0) {{
        flagged.sort((a,b) => b.start - a.start);
        for (const p of flagged) {{
          const before = highlighted.slice(0, p.start);
          const match = highlighted.slice(p.start, p.end);
          const after = highlighted.slice(p.end);
          const icon = p.factual === 'incorrect' ? '\\u26a0\\ufe0f ' : '\\u26a1 ';
          const title = esc('factual=' + p.factual + ': ' + (p.reason || ''));
          let src = '';
          if (p.source_url && p.source_url !== 'unverifiable') {{
            const label = esc(p.source_url);
            if (p.source_url.startsWith('http')) {{
              src = ' <a href="' + label + '" target="_blank" rel="noopener" style="font-size:9px;color:#3b82f6;text-decoration:underline;white-space:nowrap">source</a>';
            }} else {{
              src = ' <span style="font-size:9px;color:var(--muted);font-style:italic">' + label + '</span>';
            }}
          }}
          highlighted = before + '<span class=\\"suspect\\" title=\\"' + title + '\\">' + icon + esc(match) + '</span>' + src + after;
        }}
      }}
    }}
    const meta = [];
    if (data.backend) meta.push('backend: ' + data.backend);
    if (data.evidence) meta.push('evidence: ' + data.evidence);
    const note = meta.length ? '<div style="font-size:9px;color:var(--muted);margin-top:4px">' + esc(meta.join(' / ')) + '</div>' : '';
    asstDiv.innerHTML = '<div class="bubble">' + stripFontTags(protectCodeFences(sanitizeScanHtml(highlighted), TEST_SCAN_TEXT)) + note + '</div>';
    renderMathInBubble(asstDiv);
  }} catch(e) {{
    asstDiv.innerHTML = '<div class="bubble">\\u274c Test scan error: ' + esc(e.message) + '</div>';
  }}
  btn.disabled = false;
  btn.textContent = '🔬 Test';
  asstDiv.scrollIntoView({{behavior:'smooth', block:'start'}});
}}

function esc(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;').replace(/\\n/g,'<br>');
}}

function escCode(s) {{
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}}

const KATEX_DELIMITERS = [
  {{left: '$$', right: '$$', display: true}},
  {{left: '\\\\[', right: '\\\\]', display: true}},
  {{left: '\\\\(', right: '\\\\)', display: false}}
];
const MATH_SEGMENTS = Object.create(null);
let mathSegmentSeq = 0;

function renderMathInBubble(el) {{
  if (!el || typeof window.renderMathInElement !== 'function') return;
  try {{
    window.renderMathInElement(el, {{
      delimiters: KATEX_DELIMITERS,
      throwOnError: false,
      strict: function(errorCode) {{
        return errorCode === 'unicodeTextInMathMode' ? 'ignore' : 'ignore';
      }}
    }});
  }} catch(e) {{}}
}}

function stripFontTags(s) {{
  return String(s == null ? '' : s)
    .replace(/<\\/?font\\b[^>]*>/gi, '')
    .replace(/&lt;\\/?font\\b[^&]*&gt;/gi, '');
}}

function protectMath(text) {{
  const src = String(text || '');
  let out = '';
  let i = 0;
  while (i < src.length) {{
    let open = '';
    let close = '';
    let display = false;
    let end = -1;
    if (src.startsWith('$$', i)) {{
      open = '$$'; close = '$$'; display = true;
    }} else if (src.startsWith('\\\\[', i)) {{
      open = '\\\\['; close = '\\\\]'; display = true;
    }} else if (src.startsWith('\\\\(', i)) {{
      open = '\\\\('; close = '\\\\)'; display = false;
    }} else if (src[i] === '$') {{
      open = '$'; close = '$'; display = false;
    }}
    if (!open) {{ out += src[i++]; continue; }}
    end = src.indexOf(close, i + open.length);
    if (end < 0) {{ out += src[i++]; continue; }}
    const tex = src.slice(i + open.length, end);
    const id = ++mathSegmentSeq;
    MATH_SEGMENTS[id] = {{left: open, right: close, tex, display}};
    out += 'CTXMATHPLACEHOLDER' + id + 'END';
    i = end + close.length;
  }}
  return out;
}}

function restoreMath(html) {{
  return String(html || '').replace(/CTXMATHPLACEHOLDER(\\d+)END/g, (m, id) => {{
    const seg = MATH_SEGMENTS[id];
    if (!seg) return m;
    return escCode(seg.left + seg.tex + seg.right);
  }});
}}

function renderInlineText(raw) {{
  return restoreMath(stripDeadKnowledgeLinks(linkCitations(esc(protectMath(stripFontTags(raw))))));
}}

function jepaArtifactUrls(text) {{
  const re = /(?:https?:\\/\\/[^\\s"'<>]+|\\/api\\/jepa\\/artifact\\/[a-zA-Z0-9_-]+)/g;
  const seen = new Set();
  const out = [];
  let m;
  const src = String(text || '');
  while ((m = re.exec(src)) !== null) {{
    const tail = m[0].split('/api/jepa/artifact/')[1];
    if (!tail) continue;
    const rel = '/api/jepa/artifact/' + tail.replace(/[\\s"'<>).,;]+$/, '');
    if (!seen.has(rel)) {{ seen.add(rel); out.push(rel); }}
  }}
  return out;
}}

function jepaRecallBadgeHtml(text) {{
  const src = String(text || '');
  if (!/jepa_visual|\\/api\\/jepa\\/artifact\\//.test(src)) return '';
  const urls = jepaArtifactUrls(src);
  const badge = '<span class="jepa-recall-badge" title="JEPA visual memory recall">🧠 JEPA recall</span>';
  if (!urls.length) return badge;
  let imgs = '';
  for (const rel of urls) {{
    const u = escAttr(rel);
    imgs += '<a href="' + u + '" target="_blank" rel="noopener">' +
      '<img class="jepa-recall-img" loading="lazy" src="' + u + '" alt="JEPA visual memory recall" ' +
      'onerror="this.onerror=null;this.parentNode.textContent=\\'🖼 artifact\\';" /></a>';
  }}
  return '<span class="jepa-recall-row">' + badge + imgs + '</span>';
}}

function stripJepaVisualBrackets(text) {{
  return String(text || '')
    .replace(/<\\/?session_recall[^>]*>/g, '')
    .replace(/jepa_visual[\\]\\[]*/g, '');
}}

function stripJepaArtifactProse(text) {{
  return String(text || '')
    .replace(/^\\s*Image(?: artifact)?:\\s*(?:https?:\\/\\/[^\\s"']+|\\/api\\/jepa\\/artifact\\/[a-zA-Z0-9_-]+)\\s*$/gm, '')
    .replace(/\\n{{3,}}/g, '\\n\\n');
}}

function attachJepaRecallImages(root, text) {{
  if (!root) return;
  const old = root.querySelector('.jepa-recall-row');
  if (old) old.remove();
  const html = jepaRecallBadgeHtml(stripJepaVisualBrackets(text));
  if (!html) return;
  const wrap = document.createElement('span');
  wrap.className = 'jepa-recall-row';
  wrap.innerHTML = html;
  root.appendChild(wrap);
}}

function setAssistantHtml(el, raw, final) {{
  if (!el) return;
  el.innerHTML = final ? renderChatText(raw) : renderInlineText(raw);
  renderMathInBubble(el);
}}

const CODE_BLOCK_TEXT = Object.create(null);
const RAW_MESSAGE_TEXT = new WeakMap();
let codeBlockSeq = 0;

function findFenceBlocks(text) {{
  const src = String(text || '');
  const lines = src.split('\\n');
  const blocks = [];
  let offset = 0;
  let openLine = -1;
  let fenceLen = 0;
  let start = 0;
  let codeStart = 0;
  for (let i = 0; i < lines.length; i++) {{
    const line = lines[i];
    const lineStart = offset;
    const lineEnd = lineStart + line.length;
    const trimmed = line.replace(/^ {{0,3}}/, '');
    if (openLine < 0) {{
      const m = trimmed.match(/^(`{{3,}})([^`\\n]*)$/);
      if (m) {{
        openLine = i;
        fenceLen = m[1].length;
        start = lineStart;
        codeStart = lineEnd + 1;
      }}
    }} else {{
      const m = trimmed.match(/^(`{{3,}})\\s*$/);
      if (m && m[1].length >= fenceLen) {{
        blocks.push({{start, end: lineEnd, codeStart, codeEnd: lineStart}});
        openLine = -1;
      }}
    }}
    offset = lineEnd + 1;
  }}
  if (openLine >= 0) {{
    blocks.push({{start, end: src.length, codeStart, codeEnd: src.length}});
  }}
  return blocks;
}}

function extractCodeBlocks(text) {{
  const src = String(text || '');
  return findFenceBlocks(src).map(b => ({{
    start: b.start,
    end: b.end,
    code: src.slice(b.codeStart, b.codeEnd).replace(/\\n$/, '')
  }}));
}}

function codeBlockHtml(code) {{
  const id = 'code-' + (++codeBlockSeq);
  CODE_BLOCK_TEXT[id] = code;
  return '<div class="code-block"><button type="button" class="code-copy" data-code-id="' + id + '">Copy</button><pre><code data-code="' + escAttr(code) + '">' + escCode(code) + '</code></pre></div>';
}}

function attachRawCopy(msgDiv, getText) {{
  if (!msgDiv || typeof getText !== 'function') return;
  RAW_MESSAGE_TEXT.set(msgDiv, getText);
  let actions = null;
  for (const child of msgDiv.children) {{
    if (child.classList && child.classList.contains('msg-actions')) {{ actions = child; break; }}
  }}
  if (!actions) {{
    actions = document.createElement('div');
    actions.className = 'msg-actions';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'raw-copy';
    btn.textContent = 'Copy raw';
    btn.title = 'Copy the exact reply, including brackets';
    actions.appendChild(btn);
    msgDiv.appendChild(actions);
  }}
}}

function attachAgentTrace(msgDiv, traceText) {{
  if (!msgDiv) return;
  const text = String(traceText || '').trim();
  let details = msgDiv.querySelector('.agent-trace');
  if (!text) {{
    if (details) details.remove();
    return;
  }}
  const bubble = msgDiv.querySelector('.bubble');
  if (bubble && bubble.textContent.trim() === text) {{
    if (details) details.remove();
    return;
  }}
  if (!details) {{
    details = document.createElement('details');
    details.className = 'agent-trace';
    details.innerHTML = '<summary>Agent trace</summary><div class="agent-trace-body"></div>';
    if (bubble) msgDiv.insertBefore(details, bubble);
    else msgDiv.appendChild(details);
  }}
  const body = details.querySelector('.agent-trace-body');
  if (body) body.textContent = text;
}}

function renderChatText(raw) {{
  const text = stripJepaArtifactProse(stripJepaVisualBrackets(stripFontTags(raw)));
  const blocks = extractCodeBlocks(text);
  let html = '';
  let cursor = 0;
  for (const b of blocks) {{
    html += renderInlineText(text.slice(cursor, b.start));
    html += codeBlockHtml(stripFontTags(b.code));
    cursor = b.end;
  }}
  html += renderInlineText(text.slice(cursor));
  html += jepaRecallBadgeHtml(raw);
  return html;
}}

function protectCodeFences(html, raw) {{
  const src = String(html || '');
  const blocks = extractCodeBlocks(String(raw || ''));
  if (!blocks.length) return src;
  let norm = '';
  const map = [];
  for (let i = 0; i < src.length;) {{
    if (src.startsWith('<br>', i)) {{ norm += '\\n'; map.push(i); i += 4; }}
    else if (src.startsWith('<br/>', i)) {{ norm += '\\n'; map.push(i); i += 5; }}
    else if (src.startsWith('<br />', i)) {{ norm += '\\n'; map.push(i); i += 6; }}
    else {{ norm += src[i]; map.push(i); i += 1; }}
  }}
  map.push(src.length);
  const ranges = findFenceBlocks(norm);
  let out = '';
  let cursor = 0;
  for (let i = 0; i < ranges.length; i++) {{
    const r = ranges[i];
    const start = map[r.start] !== undefined ? map[r.start] : r.start;
    const end = map[r.end] !== undefined ? map[r.end] : src.length;
    if (start < cursor) continue;
    out += src.slice(cursor, start);
    const code = blocks[i] ? blocks[i].code : norm.slice(r.codeStart, r.codeEnd).replace(/\\n$/, '');
    out += codeBlockHtml(code);
    cursor = end;
  }}
  out += src.slice(cursor);
  return out;
}}

async function copyPlainText(text) {{
  try {{
    await navigator.clipboard.writeText(text);
    return true;
  }} catch (e) {{
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {{ ok = document.execCommand('copy'); }} catch (e2) {{}}
    ta.remove();
    return ok;
  }}
}}

document.addEventListener('click', async (e) => {{
  const btn = e.target.closest('.code-copy, .raw-copy');
  if (!btn) return;
  e.preventDefault();
  let text = '';
  if (btn.classList.contains('raw-copy')) {{
    const msgDiv = btn.closest('.msg');
    const getter = msgDiv && RAW_MESSAGE_TEXT.get(msgDiv);
    text = typeof getter === 'function' ? String(getter() || '') : String(getter || '');
  }} else {{
    const codeEl = btn.parentElement && btn.parentElement.querySelector('code');
    text = CODE_BLOCK_TEXT[btn.dataset.codeId] || (codeEl && codeEl.dataset.code) || '';
  }}
  const ok = await copyPlainText(text);
  const label = btn.classList.contains('raw-copy') ? 'Copy raw' : 'Copy';
  btn.textContent = ok ? 'Copied' : 'Failed';
  setTimeout(() => {{ btn.textContent = label; }}, 1600);
}});

function _diffusionImageAllowed(raw) {{
  try {{
    const u = new URL(raw, window.location.href);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
    if (!u.pathname.startsWith('/outputs/images/')) return false;
    if (!u.pathname.toLowerCase().endsWith('.png')) return false;
    return u.origin === window.location.origin ||
      (window.__CC_DIFFUSION_ORIGIN && u.origin === window.__CC_DIFFUSION_ORIGIN);
  }} catch(e) {{ return false; }}
}}

function attachDiffusionImages(root, text) {{
  if (!root || !text) return;
  const old = root.querySelector('.generated-images');
  if (old) old.remove();
  const found = new Set();
  const re = /(?:https?:\\/\\/[^\\s"'<>]+|\\/outputs\\/images\\/[^\\s"'<>]+?)\\.png/gi;
  let m;
  while ((m = re.exec(text)) !== null) {{
    if (_diffusionImageAllowed(m[0])) found.add(m[0]);
  }}
  if (!found.size) return;
  const wrap = document.createElement('div');
  wrap.className = 'generated-images';
  for (const url of found) {{
    const link = document.createElement('a');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener';
    const img = document.createElement('img');
    img.src = url;
    img.alt = 'Generated image';
    img.className = 'generated-image';
    img.loading = 'lazy';
    img.onerror = function() {{ img.replaceWith(document.createTextNode('[image unavailable] ')); }};
    link.appendChild(img);
    wrap.appendChild(link);
  }}
  root.appendChild(wrap);
}}

function sanitizeScanHtml(html) {{
  if (!html) return '';
  try {{
    const parsed = new DOMParser().parseFromString('<div>' + html + '</div>', 'text/html');
    const root = parsed.body.firstElementChild;
    if (!root) return '';
    const allowed = new Set(['A','SPAN','BR','DIV','P']);
    const attrs = {{A:['href','title','target','rel'],SPAN:['class','title','style'],DIV:['class','style'],P:['class','style'],BR:[]}};
    const safeProps = ['font-size','text-decoration','color','font-style','margin-top','padding','border-top','display','width'];
    const safeStyle = (v) => String(v||'').split(';').filter(d => {{
      const p = d.split(':')[0].trim().toLowerCase();
      return safeProps.includes(p);
    }}).join(';');
    function walk(node) {{
      if (node.nodeType === 3) return document.createTextNode(node.nodeValue);
      if (node.nodeType !== 1) return document.createDocumentFragment();
      const tag = node.tagName;
      const frag = document.createDocumentFragment();
      if (!allowed.has(tag)) {{
        node.childNodes.forEach(c => frag.appendChild(walk(c)));
        return frag;
      }}
      const el = document.createElement(tag.toLowerCase());
      for (const a of node.attributes) {{
        const name = a.name.toLowerCase();
        if (!(attrs[tag]||[]).includes(name)) continue;
        if (name === 'href') {{
          const v = a.value || '';
          if (v.startsWith('/knowledge/') || v.startsWith('http://') || v.startsWith('https://')) el.setAttribute('href', v);
          continue;
        }}
        if (name === 'style') {{ el.setAttribute('style', safeStyle(a.value)); continue; }}
        el.setAttribute(name, a.value);
      }}
      node.childNodes.forEach(c => el.appendChild(walk(c)));
      return el;
    }}
    const out = document.createElement('div');
    root.childNodes.forEach(c => out.appendChild(walk(c)));
    return out.innerHTML;
  }} catch(e) {{ return esc(html); }}
}}

let pendingApproval = null;
let lastAlertSeq = 0;

function showSecurityAlert(alert) {{
  const el = document.getElementById('secAlert');
  if (!el || !alert) return;
  if (alert.seq && alert.seq <= lastAlertSeq) return;
  if (alert.seq) lastAlertSeq = alert.seq;
  const cats = (alert.categories || []).join(', ');
  el.textContent = '⚠ Security alert [' + (alert.severity||'?') + '] ' + cats + ' — ' + (alert.source||'unknown');
  el.style.display = 'block';
  clearTimeout(window._secAlertTimer);
  window._secAlertTimer = setTimeout(() => {{ el.style.display = 'none'; }}, 15000);
}}

function markApprovalResolved(approvalId, status, message) {{
  if (!approvalId) return;
  const labels = {{
    approved: '🟢 Approved',
    rejected: '🔴 Rejected',
    expired: '⌛ Expired'
  }};
  document.querySelectorAll('.approval-card').forEach(card => {{
    if (card.dataset.approvalId !== approvalId || card.dataset.resolved === '1') return;
    card.dataset.resolved = '1';
    card.dataset.status = status || 'resolved';
    const btns = card.querySelector('.shell-btns');
    if (!btns) return;
    const span = document.createElement('span');
    span.className = 'approval-status';
    span.textContent = labels[status] || ('⚪ ' + (message || 'Resolved'));
    if (message) span.title = message;
    btns.replaceChildren(span);
  }});
  if (pendingApproval && pendingApproval.approval_id === approvalId) pendingApproval = null;
}}

function renderApproval(data) {{
  const approvalId = data.approval_id || ('legacy-' + Date.now());
  if (pendingApproval && pendingApproval.approval_id &&
      pendingApproval.approval_id !== approvalId) {{
    markApprovalResolved(
      pendingApproval.approval_id,
      'expired',
      'Superseded by a newer approval request.'
    );
  }}
  pendingApproval = data;
  const box = document.getElementById('messages');
  if (!box) return;
  const div = document.createElement('div');
  div.className = 'msg assistant approval-card';
  div.dataset.approvalId = approvalId;
  const actions = data.actions || [];
  const rows = actions.map(a => {{
    const row = document.createElement('div');
    row.style.cssText = 'font-family:monospace;font-size:11px;margin:3px 0;color:var(--muted)';
    row.textContent = a.name + '(' + JSON.stringify(a.args || {{}}) + ')';
    return row.outerHTML;
  }}).join('');
  div.innerHTML = '<div class="bubble"><strong>🔐 Approval required</strong>' + rows +
    '<div class="shell-btns"><button class="allow" onclick="shellConfirm(this, true)">Allow</button>' +
    '<button class="deny" onclick="shellConfirm(this, false)">Deny</button>' +
    '<button class="allow" onclick="shellAlways(this)">Always Allow</button>' +
    '<button class="deny" onclick="shellReject(this)">Always Reject</button></div></div>';
  box.appendChild(div);
  div.scrollIntoView({{behavior:'smooth', block:'start'}});
}}

async function submitApproval(approvalId, allow) {{
  if (!pendingApproval || !approvalId || pendingApproval.approval_id !== approvalId) {{
    markApprovalResolved(approvalId, 'expired', 'This approval request is no longer active.');
    return;
  }}
  const taskId = pendingApproval.task_id;
  const count = (pendingApproval.actions || []).length || 1;
  const decisions = Array.from({{length: count}}, () => allow
    ? {{type:'approve'}}
    : {{type:'reject', message:'Denied by user.'}});
  try {{
    const resp = await fetch('/api/agent/approve', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{task_id: taskId, approval_id: approvalId, decisions: decisions}})
    }});
    if (!resp.ok) {{
      const data = await resp.json().catch(() => ({{}}));
      markApprovalResolved(
        approvalId,
        resp.status === 409 ? 'expired' : 'rejected',
        data.error || ('Approval failed (' + resp.status + ').')
      );
      return;
    }}
    markApprovalResolved(approvalId, allow ? 'approved' : 'rejected');
  }} catch(e) {{
    console.warn('approval:', e);
  }}
}}

async function shellConfirm(btn, allow) {{
  const card = btn && btn.closest ? btn.closest('.approval-card') : null;
  await submitApproval(card && card.dataset.approvalId, allow);
}}

async function shellAlways(btn) {{
  const card = btn && btn.closest ? btn.closest('.approval-card') : null;
  const approvalId = card ? card.dataset.approvalId : (pendingApproval && pendingApproval.approval_id);
  if (!pendingApproval || pendingApproval.approval_id !== approvalId) {{
    markApprovalResolved(approvalId, 'expired', 'This approval request is no longer active.');
    return;
  }}
  try {{
    await fetch('/api/agent/shell-mode', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{session_id: sessionId, mode: 'always'}})
    }});
    await submitApproval(approvalId, true);
  }} catch(e) {{}}
}}

async function shellReject(btn) {{
  const card = btn && btn.closest ? btn.closest('.approval-card') : null;
  const approvalId = card ? card.dataset.approvalId : (pendingApproval && pendingApproval.approval_id);
  if (!pendingApproval || pendingApproval.approval_id !== approvalId) {{
    markApprovalResolved(approvalId, 'expired', 'This approval request is no longer active.');
    return;
  }}
  try {{
    await fetch('/api/agent/shell-mode', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{session_id: sessionId, mode: 'reject'}})
    }});
    await submitApproval(approvalId, false);
  }} catch(e) {{}}
}}

async function confirmUnattended(cb) {{
  if (cb.checked) {{
    if (confirm('Unattended mode: shell commands will run automatically without Allow/Deny prompts.\\n\\nOnly enable this if you trust the agent code.\\n\\nClick OK to enable, Cancel to keep prompting.')) {{
      await fetch('/api/agent/shell-mode', {{
        method: 'POST',
        headers: {{'Content-Type':'application/json'}},
        body: JSON.stringify({{session_id: sessionId, mode: 'always'}})
      }});
    }} else {{
      cb.checked = false;
    }}
  }} else {{
    await fetch('/api/agent/shell-mode', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{session_id: sessionId, mode: 'ask'}})
    }});
  }}
  saveState();
}}

let _inboxItems = [];
async function pollInbox() {{
  try {{
    const resp = await fetch('/api/inbox');
    const data = await resp.json();
    _inboxItems = data.items || [];
    const badge = document.getElementById('inboxCount');
    const n = data.unread || 0;
    if (badge) {{
      badge.style.display = n > 0 ? 'inline-block' : 'none';
      badge.textContent = String(n);
    }}
    const errBox = document.getElementById('inboxErrors');
    if (errBox) {{
      errBox.textContent = (data.errors || []).join('; ');
      errBox.style.display = (data.errors || []).length ? 'block' : 'none';
    }}
    if (document.getElementById('inboxModal').style.display !== 'none') renderInbox();
  }} catch (e) {{ /* inbox is best-effort */ }}
}}
setInterval(pollInbox, 5000);
setTimeout(pollInbox, 1500);
function openInbox() {{
  document.getElementById('inboxModal').style.display = 'block';
  renderInbox();
  pollInbox();
}}
function closeInbox() {{
  document.getElementById('inboxModal').style.display = 'none';
}}
function renderInbox() {{
  const list = document.getElementById('inboxList');
  if (!list) return;
  if (!_inboxItems.length) {{
    list.innerHTML = '<div style="color:var(--muted)">Nothing pending. 🎉</div>';
    return;
  }}
  let html = '';
  _inboxItems.forEach(function(it, idx) {{
    html += '<div style="border:1px solid var(--border);border-radius:4px;padding:8px;margin-bottom:8px">';
    if (it.kind === 'agent_approval') {{
      html += '<strong>🤖 Agent approval</strong> <span style="color:var(--muted)">task ' + esc((it.task_id || '').slice(0, 8)) + ' · ' + (it.age_seconds || 0) + 's ago</span>';
      (it.actions || []).forEach(function(a) {{
        html += '<div style="margin:3px 0"><code>' + esc(a.name) + '</code> <span style="color:var(--muted)">' + esc(a.args_preview) + '</span></div>';
      }});
      html += '<div style="margin-top:5px"><button class="clear-btn" onclick="inboxAgent(' + idx + ',\\'approve\\')">Allow</button> <button class="clear-btn" onclick="inboxAgent(' + idx + ',\\'reject\\')">Deny</button></div>';
    }} else if (it.kind === 'experiment_approval') {{
      html += '<strong>🧪 Experiment: ' + esc(it.action) + '</strong> <span style="color:var(--muted)">' + esc(it.experiment_id) + ' · ' + esc(it.requested_at) + '</span>';
      html += '<div style="color:var(--muted);margin-top:3px">' + esc(JSON.stringify(it.payload || {{}}).slice(0, 300)) + '</div>';
      html += '<div style="margin-top:5px"><button class="clear-btn" onclick="inboxExperiment(' + idx + ',\\'approve\\')">Approve</button> <button class="clear-btn" onclick="inboxExperiment(' + idx + ',\\'reject\\')">Reject</button></div>';
    }} else {{
      html += '<strong>' + (it.failed ? '⚠️ Job failed:' : '✅ Job finished:') + ' ' + esc(it.name || it.job_id) + '</strong> <span style="color:var(--muted)">' + esc(it.trigger) + ' · exit ' + esc(it.exit_code) + ' · ' + esc(new Date((it.started || 0) * 1000).toLocaleString()) + '</span>';
      if (it.artifact) {{
        html += '<div style="margin-top:5px"><button class="clear-btn" onclick="inboxArtifacts(' + it.run_id + ')">🔎 Artifacts (' + (it.artifact.files || []).length + ')</button>';
        if (it.artifact.audio_url) html += ' <a href="' + esc(it.artifact.audio_url) + '" target="_blank" style="color:var(--accent)">🔊 audio</a>';
        html += '</div><div id="inboxArt' + it.run_id + '"></div>';
      }}
      html += '<div style="margin-top:5px"><button class="clear-btn" onclick="inboxAck(' + it.run_id + ')" title="Mark reviewed and remove from inbox">Done</button></div>';
    }}
    html += '</div>';
  }});
  list.innerHTML = html;
}}
async function inboxAgent(idx, decision) {{
  const it = _inboxItems[idx];
  if (!it) return;
  await fetch('/api/inbox', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{action: 'agent_decision', task_id: it.task_id, approval_id: it.approval_id, decision: decision}})
  }});
  pollInbox();
}}
async function inboxExperiment(idx, decision) {{
  const it = _inboxItems[idx];
  if (!it) return;
  await fetch('/api/inbox', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{action: 'experiment_decision', approval_id: it.id, decision: decision}})
  }});
  pollInbox();
}}
async function inboxAck(runId) {{
  await fetch('/api/inbox', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{action: 'ack_run', run_id: runId}})
  }});
  pollInbox();
}}
async function inboxArtifacts(runId) {{
  const el = document.getElementById('inboxArt' + runId);
  if (!el) return;
  el.textContent = 'loading…';
  try {{
    const resp = await fetch('/api/inbox/artifacts?run_id=' + runId);
    const data = await resp.json();
    const a = data.artifact;
    if (!a) {{ el.textContent = 'no orchestration artifacts found for this run'; return; }}
    let html = '<div style="border:1px solid var(--border);padding:6px;margin-top:5px"><div><strong>' + esc(a.dir) + '</strong> · ' + (a.files || []).length + ' files</div>';
    (a.files || []).forEach(function(f) {{
      html += '<div>' + esc(f.name) + ' <span style="color:var(--muted)">' + f.size + 'B</span></div>';
    }});
    if (a.report_preview) html += '<pre style="white-space:pre-wrap;font-size:10px;max-height:320px;overflow:auto;margin:6px 0 0">' + esc(a.report_preview) + '</pre>';
    el.innerHTML = html;
  }} catch (e) {{ el.textContent = 'artifact load failed'; }}
}}

function handleKey(e) {{
  if (e.key === 'Escape') {{
    const now = Date.now();
    if (now - lastEsc < 500) {{
      lastEsc = 0;
      if (abortController) abortGeneration();
      return;
    }}
    lastEsc = now;
    return;
  }}
  lastEsc = 0;
  const input = document.getElementById('chatInput');
  if (e.key === 'ArrowUp' && input.selectionStart === 0 && input.value === '') {{
    e.preventDefault();
    if (inputHistory.length > 0 && inputHistoryIdx < inputHistory.length - 1) {{
      inputHistoryIdx++;
      input.value = inputHistory[inputHistoryIdx];
    }}
    return;
  }}
  if (e.key === 'ArrowDown' && input.selectionStart === 0) {{
    e.preventDefault();
    if (inputHistoryIdx > 0) {{
      inputHistoryIdx--;
      input.value = inputHistory[inputHistoryIdx];
    }} else {{
      inputHistoryIdx = -1;
      input.value = '';
    }}
    return;
  }}
  if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }}
}}

function updateSessionBadge() {{
  const badge = document.getElementById('sessionBadge');
  if (badge) {{
    badge.textContent = sessionId ? 'Session: ' + sessionId : 'Session: new';
  }}
}}

function updateTaskBadge() {{
  const badge = document.getElementById('taskBadge');
  const btn = document.getElementById('resumeBtn');
  if (!badge) return;
  if (lastTaskId) {{
    badge.style.display = 'inline';
    badge.textContent = 'Task: ' + lastTaskId;
    if (btn) btn.style.display = 'inline';
  }} else {{
    badge.style.display = 'none';
    if (btn) btn.style.display = 'none';
  }}
}}

function resumeTask() {{
  if (!lastTaskId) return;
  const input = document.getElementById('chatInput');
  if (input) {{
    input.value = '/resume ' + lastTaskId + ' ';
    input.focus();
  }}
}}

function sendAgentMessage(tid, msg) {{
  if (!msg) msg = 'Continue from where I left off.';
  const input = document.getElementById('chatInput');
  if (input && msg) input.value = msg;
  sendMessage(tid);
}}

async function initSession() {{
  const saved = localStorage.getItem('contextcut_session');
  if (saved) {{
    sessionId = saved;
    localStorage.removeItem('contextcut_session');
    updateSessionBadge();
    restoreMessages();
    return;
  }}
  try {{
    const r = await fetch('/api/session/new');
    if (r.ok) {{
      const d = await r.json();
      sessionId = d.session_id;
      updateSessionBadge();
    }}
  }} catch(e) {{}}
}}

async function syncShellModeFromUi() {{
  if (!sessionId) return;
  const chk = document.getElementById('unattendedChk');
  const mode = agentMode && chk && chk.checked ? 'always' : 'ask';
  try {{
    await fetch('/api/agent/shell-mode', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{session_id: sessionId, mode}})
    }});
  }} catch(e) {{}}
}}

function restoreMessages() {{
  const saved = localStorage.getItem('contextcut_msgs');
  if (!saved) return;
  localStorage.removeItem('contextcut_msgs');
  const msgs = document.getElementById('messages');
  if (msgs) {{
    msgs.innerHTML = saved;
    msgs.querySelector('.bubble:last-of-type')?.scrollIntoView({{behavior:'instant', block:'end'}});
  }}
}}

function toggleFullscreen() {{
  document.querySelector('.right').classList.toggle('fullscreen');
}}

async function seedDemo() {{
  try {{
    const r = await fetch('/api/demo/seed');
    const d = await r.json();
    if (d.ok) {{
      const lr = await fetch('/log');
      if (lr.ok) {{
        const rows = await lr.json();
        const tb = document.getElementById('tblBody');
        if (tb) tb.innerHTML = rows.map(r => `<tr><td class="ts">${{r.ts}}</td><td class="qcell">${{esc(r.query.substring(0,60))}}</td><td class="num">${{r.tokens_before}}</td><td class="num">${{r.tokens_after}}</td><td class="num" style="color:var(--accent)">${{r.pct}}%</td><td class="hitcell">${{(r.hits||[]).map(h=>'<span class="hit">'+esc(h.source.replace(".md",""))+' <em>'+h.score+'</em></span>').join(' ')}}</td></tr>`).join('') + '<tr><td colspan="6" class="tbl-footer">Demo data loaded — ${{d.count}} requests</td></tr>';
      }}
      setTimeout(pollStats, 100);
    }}
  }} catch(e) {{}}
}}

const tourSteps = [
  {{sel:'.logo',title:'Dashboard Header',text:'ContextCut PRO dashboard with live status indicator. Green dot means the proxy is running and accepting requests.',pos:'bottom'}},
  {{sel:'button[onclick*="seedDemo"]',title:'Demo Data',text:'Click this to seed the audit log with sample queries from various professions (law, accounting, real estate, etc.). Demonstrates how real-world queries appear with before/after token counts and matched knowledge base hits.',pos:'bottom'}},
  {{sel:'button[onclick*="clearContext"]',title:'Clear Context',text:'Clears the response cache and resets session context without removing chat history.',pos:'bottom'}},
  {{sel:'.hinfo',title:'Connection Info',text:'Shows your LLM provider, Qdrant host, minimum relevance score, and Top-K setting. All configurable via the Settings page.',pos:'bottom'}},
  {{sel:'#kbToggle',title:'Agent KB Retrieval',text:'When ON, Agent runs query the knowledge base before planning. OFF is the default and skips hidden lookups; the model can still call vector_search explicitly.',pos:'bottom'}},
  {{sel:'.cards',title:'Statistics Cards',text:'Real-time metrics: license status, total requests, context compression %, tokens saved, peak token usage, context limit, and cache hits.',pos:'bottom'}},
  {{sel:'.ctx-wrap',title:'Context Usage Meter',text:'Visual bar showing how much of your token limit the most recent request consumed. Green = efficient. Red = nearing the limit.',pos:'bottom'}},
  {{sel:'.tbl-wrap',title:'Audit Log',text:'Every query is logged with timestamp, before/after tokens, compression percentage, and which knowledge base files matched. Exportable as CSV.',pos:'top'}},
  {{sel:'.chat-messages',title:'Chat Area',text:'Conversation with your AI. Context from your knowledge base is injected automatically into every message — no manual work needed.',pos:'left'}},
  {{sel:'.chat-input-bar',title:'Message Input',text:'Type your question here. Press Enter to send. Session history is maintained automatically.',pos:'top'}},
  {{sel:'#modelSelect',title:'Model Selector',text:'Quick-select from available models including Ollama local models and cloud providers like minimax-m2, gemini-3-flash, and glm-4.7. Auto-populated on startup.',pos:'bottom'}},
  {{sel:'#fsBtn',title:'Fullscreen Mode',text:'Expand the chat panel to full screen for focused work. Toggle on/off with this button or press F11. The tour will show and then restore it.',pos:'bottom'}},
  {{sel:'#settingsPanel',title:'Settings Panel',text:'Fine-tune generation parameters: temperature (creativity), top-p (diversity), max tokens, and minimum relevance score for RAG retrieval. Expand by clicking the Params ⚙ button.',pos:'top'}},
  {{sel:'button[onclick*="openFileBrowser"]',title:'File Browser',text:'Upload and manage .md files in your knowledge base. Files are auto-ingested into Qdrant vectors within seconds of being added.',pos:'bottom'}},
];
let tourIdx = -1;
function startTour(){{
  if(document.getElementById('tourOv')) return;
  const ov = document.createElement('div'); ov.id = 'tourOv'; ov.className = 'on';
  const sp = document.createElement('div'); sp.id = 'tourSpot';
  const tip = document.createElement('div'); tip.id = 'tourTip';
  tip.innerHTML = '<h3 id="tourTitle"></h3><p id="tourText"></p><div class="tc"><span class="step" id="tourStep"></span><div class="btns"><button onclick="tourPrev()" id="tourPrevBtn">Back</button><button class="prim" onclick="tourNext()" id="tourNextBtn">Next</button><button onclick="endTour()" id="tourEndBtn" style="display:none" class="prim">Done</button></div></div>';
  document.body.appendChild(ov); document.body.appendChild(sp); document.body.appendChild(tip);
  tourIdx = -1; tourNext();
}}
function endTour(){{
  const ov = document.getElementById('tourOv'); const sp = document.getElementById('tourSpot'); const tip = document.getElementById('tourTip');
  if(ov)ov.remove(); if(sp)sp.remove(); if(tip)tip.remove();
  const sp2 = document.getElementById('settingsPanel'); if(sp2&&sp2.classList.contains('open')) toggleSettings();
  const rg = document.querySelector('.right'); if(rg&&rg.classList.contains('fullscreen')) toggleFullscreen();
  tourIdx = -1;
}}
function tourGo(i){{
  const s = tourSteps[i]; if(!s) return endTour();
  const sp = document.getElementById('settingsPanel');
  if(s.sel==='#settingsPanel'){{ if(sp&&!sp.classList.contains('open')) toggleSettings(); }}
  else if(sp&&sp.classList.contains('open')) toggleSettings();
  const rg = document.querySelector('.right');
  if(s.sel==='#fsBtn'){{ if(rg&&!rg.classList.contains('fullscreen')) toggleFullscreen(); }}
  else if(rg&&rg.classList.contains('fullscreen')) toggleFullscreen();
  const el = document.querySelector(s.sel); if(!el) return tourNext();
  const r = el.getBoundingClientRect();
  const spot = document.getElementById('tourSpot');
  if(spot){{ spot.style.left = (r.left-6)+'px'; spot.style.top = (r.top-6)+'px'; spot.style.width = (r.width+12)+'px'; spot.style.height = (r.height+12)+'px'; }}
  const tip = document.getElementById('tourTip');
  if(tip){{
    document.getElementById('tourTitle').textContent = s.title;
    document.getElementById('tourText').textContent = s.text;
    document.getElementById('tourStep').textContent = (i+1)+' / '+tourSteps.length;
    document.getElementById('tourPrevBtn').style.display = i===0?'none':'';
    document.getElementById('tourNextBtn').style.display = i===tourSteps.length-1?'none':'';
    document.getElementById('tourEndBtn').style.display = i===tourSteps.length-1?'':'none';
    var tx, ty;
    if(s.pos==='bottom'){{ tx = r.left; ty = r.bottom + 16; }}
    else if(s.pos==='top'){{ tx = r.left; ty = r.top - 16 - tip.offsetHeight; }}
    else if(s.pos==='left'){{ tx = r.left - 16 - tip.offsetWidth; ty = r.top; }}
    else{{ tx = r.right + 16; ty = r.top; }}
    if(ty < 10) ty = 10; if(tx < 10) tx = 10;
    if(ty + tip.offsetHeight > window.innerHeight - 10) ty = window.innerHeight - 10 - tip.offsetHeight;
    if(tx + tip.offsetWidth > window.innerWidth - 10) tx = window.innerWidth - 10 - tip.offsetWidth;
    tip.style.left = tx+'px'; tip.style.top = ty+'px'; tip.className = 'on';
    el.scrollIntoView({{behavior:'smooth',block:'center'}});
  }}
}}
function tourNext(){{
  const cur = tourSteps[tourIdx];
  if(cur){{ if(cur.sel==='button[onclick*="seedDemo"]') seedDemo(); else if(cur.sel==='button[onclick*="clearContext"]') clearContext(); }}
  tourIdx++; tourGo(tourIdx);
}}
function tourPrev(){{ tourIdx--; tourGo(tourIdx); }}

function toggleSettings() {{
  const panel = document.getElementById('settingsPanel');
  panel.classList.toggle('open');
}}

function updateParamVal(sliderId, valId) {{
  const slider = document.getElementById(sliderId);
  const val = document.getElementById(valId);
  if (slider && val) {{
    val.textContent = slider.value;
  }}
}}

function updateMinScore() {{
  const slider = document.getElementById('minscoreSlider');
  const val = document.getElementById('minscoreVal');
  if (slider && val) {{
    val.textContent = parseFloat(slider.value).toFixed(2);
    fetch('/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{min_score: parseFloat(slider.value)}})
    }}).catch(e => console.warn('min_score sync failed', e));
    saveState();
  }}
}}

function updateTopK() {{
  const slider = document.getElementById('topkSlider');
  const val = document.getElementById('topkVal');
  if (slider && val) {{
    val.textContent = parseInt(slider.value);
    fetch('/api/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{top_k: parseInt(slider.value)}})
    }}).catch(e => console.warn('top_k sync failed', e));
    saveState();
  }}
}}

function updateAgentTimeout(secs) {{
  const n = parseInt(secs, 10);
  if (!n || n < 30) return;
  clientTimeoutMs = n * 1000;
  const val = document.getElementById('timeoutVal');
  if (val) val.textContent = n + 's';
  fetch('/api/settings', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{agent_timeout: n}})
  }}).then(r => r.json()).then(d => {{
    if (d && d.client_timeout_ms) {{
      clientTimeoutMs = d.client_timeout_ms;
      if (val) val.textContent = d.agent_timeout + 's';
    }}
  }}).catch(e => console.warn('agent_timeout sync failed', e));
  saveState();
}}

function updateOpenCodeUI() {{
  const btn = document.getElementById('opencodeToggle');
  if (btn) {{
    btn.textContent = opencodeMode ? '⌨ OpenCode ON' : '⌨ OpenCode OFF';
    btn.style.background = opencodeMode ? 'var(--accent)' : 'transparent';
    btn.style.borderColor = opencodeMode ? 'var(--accent)' : 'var(--border)';
    btn.style.color = opencodeMode ? '#000' : 'var(--muted)';
    btn.style.fontWeight = opencodeMode ? '600' : '400';
  }}
  const lbl = document.getElementById('opencodeCacheLbl');
  if (lbl) lbl.classList.toggle('show', opencodeMode);
  const chk = document.getElementById('opencodeCacheChk');
  if (chk) chk.checked = opencodeCache;
  const autoLbl = document.getElementById('opencodeAutoLbl');
  if (autoLbl) autoLbl.classList.toggle('show', opencodeMode);
  const autoChk = document.getElementById('opencodeAutoChk');
  if (autoChk) autoChk.checked = opencodeAuto;
}}

function toggleOpenCodeMode() {{
  opencodeMode = !opencodeMode;
  updateOpenCodeUI();
  fetch('/api/settings', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{use_opencode: opencodeMode}})
  }}).then(r => r.json()).then(d => {{
    if (d && typeof d.opencode_cache === 'boolean') {{
      opencodeCache = d.opencode_cache;
    }}
    if (d && typeof d.opencode_auto === 'boolean') {{
      opencodeAuto = d.opencode_auto;
    }}
    if (d && (typeof d.opencode_cache === 'boolean' || typeof d.opencode_auto === 'boolean')) {{
      updateOpenCodeUI();
    }}
  }}).catch(e => console.warn('use_opencode sync failed', e));
}}

function setOpenCodeCache(checked) {{
  opencodeCache = !!checked;
  const hint = document.getElementById('agentWorkspaceHint');
  if (hint && opencodeCache) hint.textContent = '⚠ -c resumes last session';
  fetch('/api/settings', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{opencode_cache: opencodeCache}})
  }}).catch(e => console.warn('opencode_cache sync failed', e));
}}

function setOpenCodeAuto(checked) {{
  opencodeAuto = !!checked;
  const hint = document.getElementById('agentWorkspaceHint');
  if (hint && !opencodeAuto) hint.textContent = '⚠ auto-approve OFF: opencode denies tool prompts';
  fetch('/api/settings', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{opencode_auto: opencodeAuto}})
  }}).catch(e => console.warn('opencode_auto sync failed', e));
}}

function setWorkspace() {{
  const inp = document.getElementById('agentWorkspaceInput');
  const hint = document.getElementById('agentWorkspaceHint');
  if (!inp) return;
  const value = (inp.value || '').trim();
  if (!value) {{
    if (hint) hint.textContent = '⚠ enter a directory';
    return;
  }}
  if (hint) hint.textContent = 'saving…';
  fetch('/api/settings', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{workspace: value}})
  }}).then(async r => {{
    const d = await r.json().catch(() => ({{}}));
    if (!r.ok) throw new Error(d.error || 'invalid workspace');
    inp.value = d.workspace || value;
    if (hint) hint.textContent = opencodeCache ? '✓ saved · -c resumes last session' : '✓ saved · next run';
  }}).catch(e => {{
    if (hint) hint.textContent = '⚠ ' + e.message;
  }});
}}

function getGenerationParams() {{
  const temp = parseFloat(document.getElementById('tempSlider').value);
  const topP = parseFloat(document.getElementById('toppSlider').value);
  const maxTok = parseInt(document.getElementById('maxTokInput').value);
  document.getElementById('maxTokVal').textContent = maxTok || '0';
  const params = {{temperature: temp, top_p: topP, num_ctx: {_legacy.CTX_LIMIT}}};
  if (maxTok > 0) params.max_tokens = maxTok;
  const reasoning = (document.getElementById('reasoningSelect') || {{}}).value || 'low';
  if (reasoning && reasoning !== 'default') params.reasoning_effort = reasoning;
  return params;
}}

async function clearConversation() {{
  if (!sessionId) return;
  try {{
    await fetch('/api/session/delete/' + sessionId, {{method: 'POST'}});
    conversationHistory = [];
    const msgs = document.getElementById('messages');
    msgs.innerHTML = '<div class="msg assistant"><div class="bubble">Conversation cleared. Starting fresh.</div></div>';
    const r = await fetch('/api/session/new');
    if (r.ok) {{
      const d = await r.json();
      sessionId = d.session_id;
      updateSessionBadge();
    }}
  }} catch(e) {{}}
}}

async function clearContext() {{
  if (sessionId) {{
    try {{ await fetch('/api/session/delete/' + sessionId, {{method: 'POST'}}); }} catch(e) {{}}
    conversationHistory = [];
    const msgs = document.getElementById('messages');
    msgs.innerHTML = '<div class="msg assistant"><div class="bubble">Context cleared. Starting fresh.</div></div>';
    try {{
      const r = await fetch('/api/session/new');
      if (r.ok) {{ const d = await r.json(); sessionId = d.session_id; updateSessionBadge(); }}
    }} catch(e) {{}}
  }}
  try {{
    const r = await fetch('/api/context/clear');
    if (r.ok) {{
      const tb = document.getElementById('tblBody');
      if (tb) tb.innerHTML = '<tr><td colspan="6" class="empty">Cache cleared — send a message to see new results</td></tr>';
      if (document.getElementById('cardCache')) document.getElementById('cardCache').textContent = '0';
    }}
  }} catch(e) {{}}
}}

const MAX_ATTACH_FILES = 5;
async function attachFile(input) {{
  const files = Array.from(input.files || []);
  if (!files.length) return;
  if (files.length > MAX_ATTACH_FILES) {{
    alert('Select at most ' + MAX_ATTACH_FILES + ' files at a time (' + files.length + ' selected).');
    input.value = '';
    return;
  }}
  for (const file of files) {{
    if (file.size > 10 * 1024 * 1024) {{ alert('File too large (max 10MB): '+file.name); continue; }}
    const ext = '.' + file.name.split('.').pop().toLowerCase();
    if (file.type.startsWith('image/') || {{'.png':1,'.jpg':1,'.jpeg':1,'.webp':1}}[ext]) {{
      const dataUrl = await new Promise((resolve, reject) => {{
        const r = new FileReader();
        r.onload = () => resolve(r.result);
        r.onerror = () => reject(r.error);
        r.readAsDataURL(file);
      }});
      appendMsg('assistant', '🖼️ Indexing image **'+esc(file.name)+'** into JEPA visual memory...', '');
      try {{
        const rr = await fetch('/api/jepa/ingest', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{
            filename: file.name,
            data_url: dataUrl,
            session_id: (typeof sessionId !== 'undefined' && sessionId) || ''
          }})
        }});
        if (!rr.ok) throw new Error('HTTP '+rr.status);
        appendMsg('assistant', '✅ **'+esc(file.name)+'** indexed into `contextcut_mm_latent`. Click **JEPA Multimodal** to inspect or decode.', '');
        if (typeof fetchJepaStats === 'function') fetchJepaStats();
      }} catch(e) {{
        appendMsg('assistant', '❌ Image index failed: '+esc(e.message), '');
      }}
      continue;
    }}
    const allowed = {{'.md':1,'.txt':1,'.py':1,'.js':1,'.ts':1,'.html':1,'.css':1,'.csv':1,'.json':1,'.xml':1,'.yaml':1,'.yml':1,'.go':1,'.rs':1,'.rb':1,'.java':1,'.c':1,'.cpp':1,'.h':1,'.sh':1,'.sql':1,'.log':1,'.pdf':1,'.docx':1,'.xlsx':1}};
    if (!allowed[ext]) {{ alert('File type not supported: '+ext); continue; }}
    const content_b64 = await new Promise((resolve, reject) => {{
      const r = new FileReader();
      r.onload = () => resolve(r.result.split(',')[1]);
      r.onerror = () => reject(r.error);
      r.readAsDataURL(file);
    }});
    appendMsg('assistant', '📄 Adding **'+esc(file.name)+'** to knowledge base and ingesting...', '');
    try {{
      const r = await fetch('/api/knowledge/upload', {{
        method: 'POST',
        headers: {{'Content-Type':'application/json'}},
        body: JSON.stringify({{name: file.name, content_b64: content_b64}})
      }});
      const d = await r.json();
      if (!d.ok) throw new Error(d.error||'upload failed');
      const rr = await fetch('/api/embed/reingest', {{method: 'POST'}});
      const dd = await rr.json();
      if (!dd.ok) throw new Error(dd.error||'re-ingest failed');
      appendMsg('assistant', '\u2705 **'+esc(file.name)+'** added to knowledge base and ingested. Ask a question about it!', '');
    }} catch(e) {{
      appendMsg('assistant', '\u274c Failed to add file: '+esc(e.message), '');
    }}
  }}
  input.value = '';
}}
function handleCommand(text) {{
  if (text === '/clear') {{
    clearConversation();
    return true;
  }}
  const lower = text.toLowerCase().trim();
  if ((lower === 'stop' || lower === "that's enough" || lower === 'stop.') && abortController) {{
    abortGeneration();
    return true;
  }}
  if (text.startsWith('/resume ')) {{
    const rest = text.slice(8).trim();
    const spaceIdx = rest.indexOf(' ');
    let tid, msg;
    if (spaceIdx === -1) {{
      tid = rest;
      msg = '';
    }} else {{
      tid = rest.slice(0, spaceIdx);
      msg = rest.slice(spaceIdx + 1).trim();
    }}
    if (tid && agentMode) {{
      lastTaskId = tid;
      updateTaskBadge();
      sendAgentMessage(lastTaskId, msg);
      return true;
    }}
  }}
  if (text === '/help') {{
    appendMsg('assistant',
      'Commands:\\n' +
      '/clear — Clear conversation history\\n' +
      '/resume &lt;task_id&gt; — Resume an interrupted agent task\\n' +
      '/swarm — Open Swarm Research page (parallel company research with verification)\\n' +
      '/help — Show this help\\n\\n' +
      'What ContextCut PRO can do:\\n' +
      '• Normal chat (Agent OFF) — answers with automatic knowledge-base retrieval\\n' +
      '• Agent mode (Agent ON) — tools for shell, files, web, Python, KB search, planning, memory\\n' +
      '• Coding — Agent mode with a Workspace, the headless coding_agent.py worker, or the two-agent orchestrator.py\\n' +
      '• Reliability — checkpoints + /resume, memory, Scan/DEEP/TypeSafe verification\\n' +
      '• Knowledge — drop files in ~/contextcut/knowledge or upload via the File Browser\\n' +
      'Ask "what can you do" or "how do I use you to code" for a fuller answer.\\n\\n' +
      'Natural commands:\\n' +
      '"stop" / "that\\'s enough" — Stop current response\\n' +
      '"continue" / "go on" — Continue previous response\\n' +
      '"revise..." / "rewrite..." — Ask for revision',
      '');
    return true;
  }}
  if (text === '/swarm') {{
    appendMsg('assistant',
      '🐝 <strong>Swarm Research</strong><br><br>' +
      'Navigate to <a href="/swarm" style="color:var(--accent)">/swarm</a> or click the <strong>🐝 Swarm</strong> button in the header.<br><br>' +
      'This is a separate page — not a chat command. It runs parallel research agents that:<br>' +
      '• Auto-discover up to 500 companies for any topic<br>' +
      '• Research each company via web search + source URL verification<br>' +
      '• Verify every figure against the checklist (revenue, margin, source URL resolvable)<br>' +
      '• Auto-retry failed companies<br>' +
      '• Generate an HTML comparison matrix + markdown research report',
      '');
    return true;
  }}
  return false;
}}

function abortGeneration() {{
  stopStrataMetrics();
  if (abortController) {{
    abortController.abort();
    abortController = null;
  }}
  const sendBtn = document.getElementById('sendBtn');
  if (sendBtn) {{
    sendBtn.textContent = 'Send \\u2191';
    sendBtn.onclick = function() {{ sendMessage(); }};
    sendBtn.disabled = false;
  }}
  removeTyping();
  const input = document.getElementById('chatInput');
  if (input) input.focus();
}}

function setSendStop() {{
  const sendBtn = document.getElementById('sendBtn');
  if (sendBtn) {{
    sendBtn.textContent = '\\u25a0 Stop';
    sendBtn.onclick = function() {{ abortGeneration(); }};
    sendBtn.disabled = false;
  }}
}}

function linkCitations(text) {{
  return text
    .replace(/\\[\\s*\\]/g, '')
    .replace(/\\[(?!https?:\\/\\/|\\w+\\.(?:md|pdf|docx|xlsx|txt)\\])/g, '')
    .replace(/\\[([^\\]]*)\\]\\((?!https?:\\/\\/)[^)]*\\)/g, '')
    .replace(/\\[\\]\\(\\)/g, '')
    .replace(/(\\b)(\\d[\\d.-]{8,})(\\b)/g,
      '<a href="/knowledge/$2" target="_blank" style="text-decoration:none" title="$2">🔗</a>')
    .replace(/(\\b)([\\w\\-.]+\\.(?:md|pdf|docx|xlsx|txt))(\\b)/g,
      '<a href="/knowledge/$2" target="_blank" style="text-decoration:none" title="$2">🔗</a>')
    .replace(/\\[([\\w\\-.]+\\.(?:md|pdf|docx|xlsx|txt))\\]/g,
      '<a href="/knowledge/$1" target="_blank" style="text-decoration:none" title="$1">🔗</a>');
}}

let _kbFiles = null;
let _kbStems = [];
function _loadKbFiles(data) {{
  _kbFiles = new Set(data.files.map(f => f.name));
  _kbStems = [];
  for (const f of data.files) {{
    let stem = f.name.replace(/\\.[^.]+$/, '').toLowerCase().replace(/[-_\\s]+/g, ' ');
    if (stem.length > 2) _kbStems.push([stem, f.name]);
  }}
  _kbStems.sort((a,b) => b[0].length - a[0].length);
  return _kbFiles;
}}
function matchKnowledgeFile(text) {{
  if (!_kbFiles || !_kbStems.length) return '';
  const lower = text.toLowerCase();
  for (const [stem, fname] of _kbStems) {{
    if (lower.includes(stem)) {{
      return ' <a href="/knowledge/' + encodeURIComponent(fname) + '" target="_blank" rel="noopener" style="font-size:9px;text-decoration:none" title="' + fname + '">🔗</a>';
    }}
  }}
  return '';
}}
function stripDeadKnowledgeLinks(html) {{
  if (_kbFiles === null) {{
    _kbFiles = fetch('/api/knowledge/files')
      .then(r => r.json())
      .then(_loadKbFiles)
      .catch(() => {{ _kbFiles = new Set(); return _kbFiles; }});
    return html;
  }}
  if (_kbFiles instanceof Promise) return html;
  html = html.replace(/<a\\s+href="\\/knowledge\\/([^"]+)"[^>]*>🔗<\\/a>/g, (m, fname) =>
    _kbFiles.has(fname) ? m : '');
  return html.replace(/🔗(?![^<]*>)/g, '');
}}

function chatIsNearBottom(box) {{
  if (!box) return true;
  return (box.scrollHeight - box.scrollTop - box.clientHeight) < 100;
}}
function scrollChatToBottom(force) {{
  const box = document.getElementById('messages');
  if (!box) return;
  if (force || chatIsNearBottom(box)) {{
    box.scrollTop = box.scrollHeight;
  }}
}}

function appendMsg(role, text, statHtml) {{
  const box = document.getElementById('messages');
  const div = document.createElement('div');
  div.className = 'msg ' + role;
  const display = role === 'assistant' ? renderChatText(text) : esc(text);
  div.innerHTML =
    `<div class="bubble">${{display}}</div>` +
    (statHtml ? `<div class="msg-meta"><div class="msg-stat">${{statHtml}}</div></div>` : '');
  box.appendChild(div);
  if (role === 'assistant') {{
    attachRawCopy(div, () => text);
    renderMathInBubble(div.querySelector('.bubble'));
  }}
  attachDiffusionImages(div.querySelector('.bubble'), text);
  scrollChatToBottom();
}}

let _ttsAudio = null;
let _ttsLiveEnabled = false;
let _ttsLiveSince = 0;
let _ttsLiveTimer = null;
let _ttsLiveQueue = [];
let _ttsLivePlaying = false;

async function speakLastReply() {{
  const bubbles = document.querySelectorAll('.msg.assistant .bubble');
  const text = bubbles.length ? bubbles[bubbles.length - 1].innerText.trim() : '';
  if (!text) return;
  try {{
    const resp = await fetch('/api/tts/speak', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{text}})
    }});
    const data = await resp.json();
    if (!data.ok) {{ console.warn('[tts]', data.error); return; }}
    if (_ttsAudio) _ttsAudio.pause();
    _ttsAudio = new Audio(data.url);
    _ttsAudio.play().catch(e => console.warn('[tts] playback blocked', e));
  }} catch(e) {{ console.warn('[tts]', e); }}
}}

function playNextTtsLive() {{
  if (_ttsLivePlaying || !_ttsLiveQueue.length) return;
  const event = _ttsLiveQueue.shift();
  _ttsLivePlaying = true;
  const audio = new Audio(event.url);
  const done = () => {{ _ttsLivePlaying = false; playNextTtsLive(); }};
  audio.onended = done;
  audio.onerror = done;
  audio.play().catch(e => {{ console.warn('[tts-live] playback blocked', e); done(); }});
}}

async function pollTtsLive() {{
  if (!_ttsLiveEnabled) return;
  try {{
    const resp = await fetch('/api/tts/events?since=' + _ttsLiveSince);
    const data = await resp.json();
    if (!data.ok) return;
    for (const event of (data.events || [])) {{
      _ttsLiveSince = Math.max(_ttsLiveSince, event.seq || 0);
      _ttsLiveQueue.push(event);
    }}
    if ((data.latest || 0) > _ttsLiveSince) _ttsLiveSince = data.latest;
    playNextTtsLive();
  }} catch(e) {{ console.warn('[tts-live]', e); }}
}}

async function toggleTtsLive() {{
  _ttsLiveEnabled = !_ttsLiveEnabled;
  const btn = document.getElementById('ttsLiveBtn');
  if (_ttsLiveEnabled) {{
    try {{
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {{ const ctx = new Ctx(); ctx.resume().catch(() => {{}}); }}
    }} catch(e) {{}}
    btn.textContent = '🎧 Live ON';
    btn.style.color = 'var(--accent)';
    try {{
      const resp = await fetch('/api/tts/events?since=0');
      const data = await resp.json();
      _ttsLiveSince = data.latest || 0;
    }} catch(e) {{ _ttsLiveSince = 0; }}
    if (!_ttsLiveTimer) _ttsLiveTimer = setInterval(pollTtsLive, 1000);
    pollTtsLive();
  }} else {{
    btn.textContent = '🎧 Live';
    btn.style.color = '';
    if (_ttsLiveTimer) clearInterval(_ttsLiveTimer);
    _ttsLiveTimer = null;
    _ttsLiveQueue = [];
  }}
}}

let _typingTimer = null;
let _typingStarted = 0;
function setTypingStatus(status) {{
  const div = document.getElementById('typing-indicator');
  if (!div) {{ showTyping(status); return; }}
  let label = div.querySelector('.typing-status');
  if (!label) {{
    label = document.createElement('span');
    label.className = 'typing-status';
    div.querySelector('.typing').appendChild(label);
  }}
  label.dataset.base = status;
  label.textContent = status;
  const box = document.getElementById('messages');
  if (box) box.appendChild(div);
}}
function showTyping(status) {{
  let div = document.getElementById('typing-indicator');
  if (!div) {{
    const box = document.getElementById('messages');
    div = document.createElement('div');
    div.className = 'msg assistant'; div.id = 'typing-indicator';
    div.innerHTML = '<div class="typing"><span></span><span></span><span></span><span class="typing-status">Working…</span></div>';
    box.appendChild(div);
    scrollChatToBottom();
    _typingStarted = Date.now();
    if (_typingTimer) clearInterval(_typingTimer);
    _typingTimer = setInterval(() => {{
      const el = document.getElementById('typing-indicator');
      if (!el) {{ clearInterval(_typingTimer); _typingTimer = null; return; }}
      const label = el.querySelector('.typing-status');
      if (label && label.dataset.base) {{
        const secs = Math.floor((Date.now() - _typingStarted) / 1000);
        label.textContent = label.dataset.base + ' · ' + secs + 's';
      }}
    }}, 1000);
  }}
  if (status) setTypingStatus(status);
}}

function removeTyping() {{
  if (_typingTimer) {{ clearInterval(_typingTimer); _typingTimer = null; }}
  const el = document.getElementById('typing-indicator');
  if (el) el.remove();
}}

let _genProgressTimer = null;
let _genStatsTimer = null;
async function refreshGenerationStats() {{
  const card = document.getElementById('generation-progress');
  if (!card) return;
  const el = card.querySelector('.gen-gpu');
  if (!el) return;
  try {{
    const resp = await fetch('/api/diffusion/status', {{cache:'no-store'}});
    const data = await resp.json();
    if (!data.ok) {{
      el.textContent = data.error ? 'GPU stats unavailable: ' + data.error : 'GPU stats unavailable';
      return;
    }}
    if (data.gpu_name) card.title = data.gpu_name;
    const parts = [];
    if (data.gpu_utilization_percent !== null && data.gpu_utilization_percent !== undefined) parts.push('GPU ' + data.gpu_utilization_percent + '%');
    if (data.gpu_memory_used_bytes && data.gpu_memory_total_bytes) parts.push((data.gpu_memory_used_bytes/1073741824).toFixed(1) + '/' + (data.gpu_memory_total_bytes/1073741824).toFixed(1) + ' GB');
    if (data.gpu_temperature_c !== null && data.gpu_temperature_c !== undefined) parts.push(data.gpu_temperature_c + '°C');
    if (data.gpu_power_watts !== null && data.gpu_power_watts !== undefined) parts.push(Math.round(data.gpu_power_watts) + 'W');
    if (data.active_model) parts.push(data.active_model);
    if (!parts.length && data.gpu_error) parts.push(data.gpu_error);
    el.textContent = parts.length ? parts.join(' · ') : 'GPU stats unavailable';
  }} catch(e) {{
    el.textContent = 'GPU stats unavailable';
  }}
}}
function _genProgressInput(input) {{
  if (typeof input === 'string') {{
    try {{ return JSON.parse(input); }} catch(e) {{ return {{prompt: input}}; }}
  }}
  return input || {{}};
}}
function startGenerationProgress(name, input) {{
  const box = document.getElementById('messages');
  if (!box) return;
  removeTyping();
  const info = _genProgressInput(input);
  let card = document.getElementById('generation-progress');
  if (!card) {{
    card = document.createElement('div');
    card.id = 'generation-progress';
    card.className = 'msg assistant gen-progress';
    box.appendChild(card);
  }}
  const model = esc(info.model || (name === 'edit_image' ? 'auto' : 'z-image-turbo'));
  const prompt = esc(String(info.prompt || '').slice(0, 160) || 'No prompt');
  const start = Date.now();
  let slowNoted = false;
  card.innerHTML =
    '<div class="gen-head"><span class="gen-spinner"></span><strong>Generating image</strong>' +
    '<span class="gen-elapsed" id="genElapsed">0s</span></div>' +
    '<div class="gen-bar"><div class="gen-bar-fill"></div></div>' +
    '<div class="gen-meta">Model: ' + model + ' · Prompt: ' + prompt + '</div>' +
    '<div class="gen-note">Preparing GPU → loading model → denoising. Keep this tab open; first runs can take a few minutes.</div>' +
    '<div class="gen-gpu">GPU stats: contacting worker…</div>';
  card.scrollIntoView({{behavior:'smooth', block:'start'}});
  if (_genProgressTimer) clearInterval(_genProgressTimer);
  if (_genStatsTimer) clearInterval(_genStatsTimer);
  refreshGenerationStats();
  _genStatsTimer = setInterval(refreshGenerationStats, 5000);
  _genProgressTimer = setInterval(() => {{
    const el = document.getElementById('genElapsed');
    if (!el) {{ clearInterval(_genProgressTimer); return; }}
    const s = Math.floor((Date.now() - start) / 1000);
    el.textContent = s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's';
    if (!slowNoted && s > 45) {{
      const note = card.querySelector('.gen-note');
      if (note) note.textContent = 'First run loads ~20 GB of weights; longer waits are normal.';
      slowNoted = true;
    }}
  }}, 1000);
}}
function markGenerationProgressDone() {{
  const card = document.getElementById('generation-progress');
  if (!card) return;
  if (_genProgressTimer) {{ clearInterval(_genProgressTimer); _genProgressTimer = null; }}
  if (_genStatsTimer) {{ clearInterval(_genStatsTimer); _genStatsTimer = null; }}
  card.classList.add('done');
  const head = card.querySelector('.gen-head');
  if (head) head.innerHTML = '<span class="gen-check">✓</span><strong>Image generated</strong>';
  const note = card.querySelector('.gen-note');
  if (note) note.textContent = 'Preview should appear in the tool result below.';
}}
function finishGenerationProgress() {{
  if (_genProgressTimer) {{ clearInterval(_genProgressTimer); _genProgressTimer = null; }}
  if (_genStatsTimer) {{ clearInterval(_genStatsTimer); _genStatsTimer = null; }}
  const card = document.getElementById('generation-progress');
  if (card) card.remove();
}}

function updateStats(d) {{
  if (!d) return;
  const pct = d.pct || 0;
  const col = pct < 60 ? 'var(--green)' : pct < 80 ? 'var(--yellow)' : 'var(--red)';
  const bar = document.getElementById('ctxBar');
  if (bar) {{ bar.style.width = Math.min(pct,100)+'%'; bar.style.background = col; }}
  const cp = document.getElementById('ctxPct');
  if (cp) {{ cp.textContent = pct+'%'; cp.style.color = col; }}
  const ct = document.getElementById('ctxTok');
  if (ct) ct.textContent = (d.tokens_after||0).toLocaleString() + ' / {_legacy.CTX_LIMIT:,} tokens';
  const tb = document.getElementById('tblBody');
  if (tb && d.ts) {{
    const hits = (d.hits||[]).map(h=>`<span class="hit">${{esc(h.source.replace('.md',''))}} <em>${{h.score}}</em></span>`).join(' ') || '<span class="nh">—</span>';
    const newRow = `<tr>
      <td class="ts">${{d.ts}}</td>
      <td class="qcell">${{esc((d.query||'').substring(0,60))}}</td>
      <td class="num">${{d.tokens_before||0}}</td>
      <td class="num">${{d.tokens_after||0}}</td>
      <td class="num" style="color:${{col}}">${{pct}}%<div class="mini-bar"><div class="mini-fill" style="width:${{Math.min(pct,100)}}%;background:${{col}}"></div></div></td>
      <td class="hitcell">${{hits}}</td>
    </tr>`;
    if (tb.querySelector('.empty')) tb.innerHTML = newRow;
    else tb.insertAdjacentHTML('afterbegin', newRow);
  }}
}}

async function fetchModels() {{
  try {{
    const r = await fetch('/api/tags');
    if (!r.ok) return;
    const d = await r.json();
    const models = (d.models||[]).map(m=>m.name).sort();
    const serverModel = (d.model || '').trim();
    const inp = document.getElementById('modelInput');
    const sel = document.getElementById('modelSelect');
    if (models.length && sel) {{
      sel.innerHTML = '<option value="">▾</option>' +
        models.map(m=>`<option value="${{m}}">${{m}}</option>`).join('');
    }}
    if (!inp) return;
    if (serverModel) {{
      inp.value = serverModel;
      localStorage.setItem('cc_model', serverModel);
      localStorage.removeItem('contextcut_model');
      return;
    }}
    if (!models.length) return;
    const savedModel = localStorage.getItem('contextcut_model');
    if (savedModel) {{
      inp.value = models.includes(savedModel) ? savedModel : models[0];
      localStorage.setItem('cc_model', inp.value);
      localStorage.removeItem('contextcut_model');
    }}
  }} catch(e) {{}}
}}

let _prevModel = null;

async function unloadIfLoaded(name) {{
  if (!name) return;
  try {{
    const pr = await fetch('/api/ollama-ps');
    const pd = await pr.json();
    const loaded = (pd.models || []).map(m => m.name);
    const norm = n => (n || '').includes(':') ? n : n + ':latest';
    const match = loaded.find(n => n === name || n === norm(name));
    if (!match) return;
    await fetch('/api/generate', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{model: match, keep_alive: 0}})
    }});
    setTimeout(pollGpu, 300);
  }} catch(e) {{}}
}}

function persistModel(name) {{
  if (!name) return;
  try {{
    fetch('/api/settings', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{model: name}})}});
  }} catch(e) {{}}
}}

async function setChatModel(name) {{
  const inp = document.getElementById('modelInput');
  if (!inp || !name) return;
  const old = _prevModel === null ? inp.value.trim() : _prevModel;
  if (old === name) {{ _prevModel = name; return; }}
  inp.value = name;
  _prevModel = name;
  saveState();
  persistModel(name);
  await unloadIfLoaded(old);
}}

async function onModelInputChange() {{
  const inp = document.getElementById('modelInput');
  if (!inp) return;
  const name = inp.value.trim();
  if (!name) return;
  if (_prevModel === null) {{ _prevModel = name; return; }}
  if (_prevModel === name) return;
  const old = _prevModel;
  _prevModel = name;
  saveState();
  persistModel(name);
  await unloadIfLoaded(old);
}}

let _lastTs = null;

async function pollStats() {{
  const g = (id) => document.getElementById(id);
  try {{
    const sr = await fetch('/stats');
    if (sr.ok) {{
      const d = await sr.json();
      if(g('cardReq'))  g('cardReq').textContent  = d.total_requests||0;
      if(g('cardSave')) g('cardSave').textContent = (d.total_saved||0).toLocaleString();
      if(g('cardPeak')) g('cardPeak').textContent = (d.max_tokens_seen||0).toLocaleString();
      const pct = d.pct||0;
      const col = pct<60?'var(--green)':pct<80?'var(--yellow)':'var(--red)';
      if(g('cardCtx')){{ g('cardCtx').textContent=pct+'%'; g('cardCtx').style.color=col; }}
      if(g('ctxBar')){{ g('ctxBar').style.width=Math.min(pct,100)+'%'; g('ctxBar').style.background=col; }}
      if(g('ctxTok')) g('ctxTok').textContent=(d.tokens_after||0).toLocaleString()+' / {_legacy.CTX_LIMIT} tokens';
      if(g('ctxPct')){{ g('ctxPct').textContent=pct+'%'; g('ctxPct').style.color=col; }}
    }}
  }} catch(e) {{}}
  try {{
    const lr = await fetch('/log');
    if (!lr.ok) return;
    const rows = await lr.json();
    if (!rows.length) return;
    const sig = rows[0].ts + '|' + rows[0].tokens_after;
    if (sig === _lastTs) return;
    _lastTs = sig;
    const tb = g('tblBody');
    if (!tb) return;
    tb.innerHTML = rows.map(r => {{
      if (r.type === 'provider_switch') {{
        var cls = r.is_cloud ? 'cloud-on' : 'cloud-off';
        return `<tr class="${{cls}}"><td class="ts">${{r.ts||''}}</td><td class="qcell" colspan="5" style="font-weight:600">${{esc(r.query||'')}}</td></tr>`;
      }}
      const p = r.pct||0;
      const c = p<60?'var(--green)':p<80?'var(--yellow)':'var(--red)';
      const hits = (r.hits||[]).map(h=>
        `<span class="hit">${{esc((h.source||'?').replace('.md',''))}} <em>${{h.score}}</em></span>`
      ).join(' ') || '<span class="nh">\u2014</span>';
      return `<tr>
        <td class="ts">${{r.ts||''}}</td>
        <td class="qcell">${{esc((r.query||'').substring(0,60))}}</td>
        <td class="num">${{r.tokens_before||0}}</td>
        <td class="num">${{r.tokens_after||0}}</td>
        <td class="num" style="color:${{c}}">${{p}}%<div class="mini-bar"><div class="mini-fill" style="width:${{Math.min(p,100)}}%;background:${{c}}"></div></div></td>
        <td class="hitcell">${{hits}}</td>
      </tr>`;
    }}).join('');
  }} catch(e) {{ console.error('poll/log error:', e); }}
}}

async function pollLicense() {{
  try {{
    const r = await fetch('/api/license');
    if (!r.ok) return;
    const d = await r.json();
    const el = document.getElementById('cardLicense');
    if (!el) return;
    if (d.valid) {{
      el.textContent = d.license_type || 'valid';
      el.className = 'card-val green';
      el.title = (d.message || '') + (d.last_heartbeat ? '\\nLast heartbeat: ' + d.last_heartbeat : '');
    }} else if (d.license_type) {{
      el.textContent = 'expired';
      el.className = 'card-val red';
    }} else {{
      el.textContent = 'no key';
      el.className = 'card-val yellow';
    }}
  }} catch(e) {{}}
}}

async function pollGpu() {{
  try {{
    const r = await fetch('/api/ollama-ps');
    const d = await r.json();
    const el = document.getElementById('cardGpu');
    if (d.error || !d.models || d.models.length === 0) {{
      el.textContent = '—'; el.style.color = '';
      return;
    }}
    let lines = [];
    let totalVram = 0;
    let totalShared = 0;
    for (const m of d.models) {{
      const v = m.size_vram || 0;
      totalVram += v;
      const s = Math.max(0, (m.size || 0) - v);
      totalShared += s;
      const gb = (v / 1073741824).toFixed(1);
      lines.push(m.name + ' ' + gb + 'GB' + (s > 0 ? ' (' + (s / 1073741824).toFixed(1) + 'GB shared)' : ''));
    }}
    const vramGb = (totalVram / 1073741824).toFixed(1);
    const sharedGb = (totalShared / 1073741824).toFixed(1);
    const isOverflow = totalShared / 1073741824 > 0.7;
    if (totalShared > 0) {{
      el.textContent = vramGb + ' GB + ' + sharedGb + ' GB shared';
      if (isOverflow) {{
        el.title = '⚠ GPU VRAM exceeded — ' + sharedGb + ' GB spilling into shared/system memory.\\nModel(s) too large for available GPU memory — expect significantly slower inference.';
      }} else {{
        el.title = lines.join('\\n') + '\\n' + sharedGb + ' GB in shared memory.';
      }}
    }} else {{
      el.textContent = vramGb + ' GB';
      el.title = lines.join('\\n');
    }}
    el.style.color = isOverflow ? '#f87171' : '#22c55e';
  }} catch(_) {{}}
}}

let _tokPollMs = 1000;
let _tokPollTimer = null;
let _tokActive = false;
let _tokRun = 0;
let _tokModel = '';
const DEFAULT_AVG_DECODE_TOK_S = 125.5;

function _fmtTokS(v) {{
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 0) return null;
  return n >= 10 ? n.toFixed(1) : n.toFixed(2);
}}

function _renderFallbackTokBadge() {{
  const el = document.getElementById('tokBadge');
  if (!el) return;
  const fallback = _fmtTokS(DEFAULT_AVG_DECODE_TOK_S);
  el.style.display = 'inline-block';
  el.textContent = 'tok/s: ' + fallback;
  el.style.color = 'var(--muted)';
  el.title = 'Strata throughput (fallback avg_decode_tok_s: ' + fallback + ')';
}}

function stopStrataMetrics() {{
  _tokActive = false;
  _tokRun++;
  clearTimeout(_tokPollTimer);
  _tokPollTimer = null;
}}

function startStrataMetrics(model) {{
  stopStrataMetrics();
  _tokActive = true;
  _tokModel = model || '';
  _tokPollMs = 1000;
  pollStrataMetrics();
}}

async function pollStrataMetrics() {{
  if (!_tokActive) return;
  const el = document.getElementById('tokBadge');
  if (!el) return;
  const run = _tokRun;
  try {{
    const qs = _tokModel ? '?model=' + encodeURIComponent(_tokModel) : '';
    const r = await fetch('/api/strata/metrics' + qs, {{cache:'no-store'}});
    if (!r.ok) throw new Error('http ' + r.status);
    const d = await r.json();
    if (!_tokActive || run !== _tokRun) return;
    if (!d.ok) {{
      _renderFallbackTokBadge();
      _tokPollMs = 1000;
      return;
    }}
    const live = _fmtTokS(d.live_tok_s);
    const last = _fmtTokS(d.last_decode_tok_s);
    const avg = _fmtTokS(d.avg_decode_tok_s ?? DEFAULT_AVG_DECODE_TOK_S);
    const shown = live || last || avg;
    _tokPollMs = 1000;
    el.style.display = 'inline-block';
    el.textContent = 'tok/s: ' + shown;
    const active = d.state === 'generating' || d.state === 'prefilling';
    el.style.color = live && active ? 'var(--accent)' : 'var(--muted)';
    const parts = [];
    if (live) parts.push('live ' + live + ' tok/s');
    if (last) parts.push('last ' + last + ' tok/s');
    if (avg) parts.push('avg ' + avg + ' tok/s');
    if (d.state) parts.push('state ' + d.state);
    el.title = 'Strata throughput (' + (d.url || '') + ')\\n' + parts.join(' · ');
  }} catch(_) {{
    if (_tokActive && run === _tokRun) {{
      _renderFallbackTokBadge();
      _tokPollMs = Math.min(_tokPollMs * 2, 5000);
    }}
  }} finally {{
    if (_tokActive && run === _tokRun) {{
      clearTimeout(_tokPollTimer);
      _tokPollTimer = setTimeout(pollStrataMetrics, _tokPollMs);
    }}
  }}
}}

async function openJepaInspector() {{
  let m = document.getElementById('jepaInspectorModal');
  if (!m) {{
    m = document.createElement('div');
    m.id = 'jepaInspectorModal';
    m.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:9999;display:flex;align-items:center;justify-content:center;padding:20px';
    m.innerHTML = '<div style="background:var(--surf,#111827);border:1px solid var(--border,#334155);border-radius:10px;width:min(760px,96vw);max-height:86vh;display:flex;flex-direction:column;overflow:hidden">'
      + '<div style="padding:12px 16px;border-bottom:1px solid var(--border,#334155);display:flex;justify-content:space-between;align-items:center;gap:8px">'
      + '<strong style="font-size:13px">JEPA Visual Memory Inspector</strong>'
      + '<div style="display:flex;gap:8px">'
      + '<label style="display:inline-flex;align-items:center;gap:4px;font-size:11px;cursor:pointer;user-select:none"><input type="checkbox" id="jepaSelectAll" onchange="toggleJepaSelectAll(this.checked)" /> Select All</label>'
      + '<button id="jepaDeleteCheckedBtn" onclick="deleteCheckedJepaPoints()" style="padding:4px 10px;font-size:11px;cursor:pointer;color:#fca5a5;border-color:#7f1d1d">Delete Checked</button>'
      + '<button id="jepaDeleteAllBtn" onclick="deleteAllJepaPoints()" style="padding:4px 10px;font-size:11px;cursor:pointer;color:#fca5a5;border-color:#7f1d1d">Delete All</button>'
      + '<button id="jepaDecodeBtn" onclick="runJepaDecodePending()" style="padding:4px 10px;font-size:11px;cursor:pointer">Decode Pending</button>'
      + '<button onclick="document.getElementById(\\\'jepaInspectorModal\\\').style.display=\\\'none\\\'" style="padding:4px 10px;font-size:11px;cursor:pointer">Close</button>'
      + '</div></div>'
      + '<div id="jepaInspectorBody" style="padding:14px;overflow-y:auto;display:flex;flex-direction:column;gap:10px;font-size:12px">Loading...</div>'
      + '</div>';
    document.body.appendChild(m);
  }}
  m.style.display = 'flex';
  await refreshJepaInspector();
}}

async function refreshJepaInspector() {{
  const body = document.getElementById('jepaInspectorBody');
  if (!body) return;
  body.innerHTML = '<div style="color:var(--muted)">Loading points from contextcut_mm_latent…</div>';
  try {{
    const r = await fetch('/api/jepa/points');
    const d = await r.json();
    const pts = d.points || [];
    if (!pts.length) {{ body.innerHTML = '<div style="color:var(--muted)">No visual points indexed yet. Attach a .png/.jpg via 📎.</div>'; return; }}
    const selAll = document.getElementById('jepaSelectAll');
    if (selAll) selAll.checked = false;
    body.innerHTML = pts.map(p => {{
      const badge = p.decoded ? '<span style="color:#34d399;font-weight:700">DECODED</span>' : '<span style="color:#fbbf24;font-weight:700">PENDING</span>';
      const txt = p.decoded_text ? esc(p.decoded_text) : '<em style="color:var(--muted)">Not yet decoded</em>';
      const cbAttr = p.decoded ? ' data-decoded="1"' : '';
      return '<div style="display:flex;align-items:flex-start;gap:10px;padding:10px;border:1px solid var(--border,#334155);border-radius:6px;background:var(--surf2,#1f2937)">'
        + '<input type="checkbox" class="jepa-point-cb" value="' + esc(p.id) + '"' + cbAttr + ' onchange="syncJepaSelectAll()" style="margin-top:4px;cursor:pointer" />'
        + '<img src="/api/jepa/artifact/' + encodeURIComponent(p.id) + '" style="width:72px;height:72px;object-fit:cover;border-radius:4px;flex:0 0 72px;background:#000" />'
        + '<div style="min-width:0;flex:1">'
        + '<div style="font-family:monospace;font-size:10px;color:var(--muted);margin-bottom:4px">' + esc(p.id.slice(0,12)) + ' · ' + badge + '</div>'
        + '<div style="line-height:1.4;word-break:break-word">' + txt + '</div>'
        + '</div></div>';
    }}).join('');
  }} catch(e) {{
    body.innerHTML = '<div style="color:#f87171">Failed to load points: ' + esc(e.message) + '</div>';
  }}
}}


function toggleJepaSelectAll(checked) {{
  document.querySelectorAll('#jepaInspectorBody .jepa-point-cb').forEach(cb => {{ cb.checked = !!checked; }});
}}
function syncJepaSelectAll() {{
  const boxes = Array.from(document.querySelectorAll('#jepaInspectorBody .jepa-point-cb'));
  const selAll = document.getElementById('jepaSelectAll');
  if (!selAll) return;
  selAll.checked = boxes.length > 0 && boxes.every(cb => cb.checked);
}}
async function deleteSelectedJepaPoints() {{
  const ids = Array.from(document.querySelectorAll('#jepaInspectorBody .jepa-point-cb:checked')).map(cb => cb.value);
  if (!ids.length) return;
  const btn = document.getElementById('jepaDeleteBtn');
  if (btn) {{ btn.disabled = true; btn.textContent = 'Deleting…'; }}
  try {{
    const r = await fetch('/api/jepa/points/delete', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{ ids }})
    }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    await refreshJepaInspector();
    if (typeof fetchJepaStats === 'function') fetchJepaStats();
  }} catch(e) {{
    alert('Delete failed: ' + e.message);
  }} finally {{
    if (btn) {{ btn.disabled = false; btn.textContent = 'Delete Selected'; }}
  }}
}}


async function deleteCheckedJepaPoints() {{
  const ids = Array.from(document.querySelectorAll('#jepaInspectorBody .jepa-point-cb:checked')).map(cb => cb.value);
  if (!ids.length) return;
  const btn = document.getElementById('jepaDeleteCheckedBtn');
  if (btn) {{ btn.disabled = true; btn.textContent = 'Deleting…'; }}
  try {{
    const r = await fetch('/api/jepa/points/delete', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{ ids }})
    }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    await refreshJepaInspector();
    if (typeof fetchJepaStats === 'function') fetchJepaStats();
  }} catch(e) {{
    alert('Delete checked failed: ' + e.message);
  }} finally {{
    if (btn) {{ btn.disabled = false; btn.textContent = 'Delete Checked'; }}
  }}
}}

async function deleteAllJepaPoints() {{
  const ids = Array.from(document.querySelectorAll('#jepaInspectorBody .jepa-point-cb')).map(cb => cb.value);
  if (!ids.length) return;
  const btn = document.getElementById('jepaDeleteAllBtn');
  if (btn) {{ btn.disabled = true; btn.textContent = 'Deleting…'; }}
  try {{
    const r = await fetch('/api/jepa/points/delete', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{ ids }})
    }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    await refreshJepaInspector();
    if (typeof fetchJepaStats === 'function') fetchJepaStats();
  }} catch(e) {{
    alert('Delete all failed: ' + e.message);
  }} finally {{
    if (btn) {{ btn.disabled = false; btn.textContent = 'Delete All'; }}
  }}
}}

async function runJepaDecodePending() {{
  const btn = document.getElementById('jepaDecodeBtn');
  if (btn) {{ btn.disabled = true; btn.textContent = 'Decoding…'; }}
  try {{
    const r = await fetch('/api/jepa/decode-pending', {{method: 'POST'}});
    await r.json();
    await refreshJepaInspector();
    if (typeof fetchJepaStats === 'function') fetchJepaStats();
  }} finally {{
    if (btn) {{ btn.disabled = false; btn.textContent = 'Decode Pending'; }}
  }}
}}

function jepaSet(id, text) {{ const el = document.getElementById(id); if (el) el.textContent = text; }}
function jepaSetBadge(state) {{
  const el = document.getElementById('jepaStatusBadge');
  if (!el) return;
  const s = String(state || 'OFFLINE').toUpperCase();
  el.textContent = s;
  const styles = {{
    ONLINE:   {{ color:'#34d399', bg:'rgba(52,211,153,.14)',  border:'rgba(52,211,153,.35)' }},
    DEGRADED: {{ color:'#fbbf24', bg:'rgba(251,191,36,.14)',  border:'rgba(251,191,36,.35)' }},
    DISABLED: {{ color:'#94a3b8', bg:'rgba(148,163,184,.14)', border:'rgba(148,163,184,.35)' }},
    OFFLINE:  {{ color:'#f87171', bg:'rgba(248,113,113,.12)', border:'rgba(248,113,113,.35)' }},
  }};
  const st = styles[s] || styles.OFFLINE;
  el.style.color = st.color; el.style.background = st.bg; el.style.borderColor = st.border;
}}
function jepaNum(v) {{ return (typeof v === 'number' && Number.isFinite(v)) ? String(v) : '—'; }}
function jepaLatencyMs(d) {{
  const cand = [d && d.avg_latency_ms, d && d.avg_embed_latency_ms, d && d.embed_latency_ms, d && d.avg_embed_ms];
  for (const v of cand) {{ if (typeof v === 'number' && Number.isFinite(v)) return v.toFixed(1) + ' ms'; }}
  return 'n/a';
}}
function jepaModelInfo(d) {{
  const model = (d && (d.model || d.lazy_vlm_model || d.embed_model)) || '';
  const dim = (d && typeof d.vector_dim === 'number' && d.vector_dim > 0) ? (d.vector_dim + 'd') : '';
  const endpoint = (d && d.embed_url) || '';
  let host = ''; try {{ host = endpoint ? new URL(endpoint).host : ''; }} catch (_) {{ host = ''; }}
  const parts = [model, dim].filter(Boolean);
  const left = parts.length ? parts.join(' · ') : 'JEPA sidecar';
  return host ? (left + ' (' + host + ')') : left;
}}
function renderJepaStats(data) {{
  const d = (data && typeof data === 'object') ? data : {{}};
  const enabled = d.enabled === true;
  const healthy = d.sidecar_healthy === true || d.jepa_sidecar_healthy === true;
  const hasError = d.ok === false || (typeof d.error === 'string' && d.error);
  let state = 'OFFLINE';
  if (hasError && !enabled) state = 'OFFLINE';
  else if (!enabled) state = 'DISABLED';
  else if (healthy) state = 'ONLINE';
  else state = 'DEGRADED';
  jepaSetBadge(state);
  jepaSet('jepaModelInfo', (enabled || d.embed_url || d.model) ? jepaModelInfo(d) : 'Disabled');
  const indexed = (typeof d.indexed_latents === 'number') ? d.indexed_latents : (typeof d.indexed_count === 'number' ? d.indexed_count : null);
  const deduped = (typeof d.filtered_duplicates === 'number') ? d.filtered_duplicates : (typeof d.deduped_count === 'number' ? d.deduped_count : null);
  jepaSet('jepaIndexedCount', jepaNum(indexed));
  jepaSet('jepaDedupCount', jepaNum(deduped));
  jepaSet('jepaLatencyMs', jepaLatencyMs(d));
}}
function jepaSetOffline() {{
  jepaSetBadge('OFFLINE');
  jepaSet('jepaModelInfo', 'Stats unavailable');
  jepaSet('jepaIndexedCount', '—');
  jepaSet('jepaDedupCount', '—');
  jepaSet('jepaLatencyMs', '—');
}}
async function fetchJepaStats() {{
  if (!document.getElementById('jepaStatusCard')) return;
  try {{
    const r = await fetch('/api/jepa/stats', {{cache:'no-store'}});
    if (!r.ok) throw new Error('http ' + r.status);
    renderJepaStats(await r.json());
  }} catch (_) {{
    jepaSetOffline();
  }}
}}
async function refreshJepaStats() {{ return fetchJepaStats(); }}
function cmSetText(id, text) {{ const el = document.getElementById(id); if (el) el.textContent = text; }}
function cmSetBadge(state) {{
  const el = document.getElementById('cmStatusBadge');
  if (!el) return;
  const s = String(state || 'OFFLINE').toUpperCase();
  el.textContent = s;
  const styles = {{
    ACTIVE:  {{ color:'#22d3ee', bg:'rgba(34,211,238,.14)',  border:'rgba(34,211,238,.35)' }},
    IDLE:    {{ color:'#94a3b8', bg:'rgba(148,163,184,.14)', border:'rgba(148,163,184,.35)' }},
    OFFLINE: {{ color:'#f87171', bg:'rgba(248,113,113,.12)', border:'rgba(248,113,113,.35)' }},
  }};
  const st = styles[s] || styles.OFFLINE;
  el.style.color = st.color; el.style.background = st.bg; el.style.borderColor = st.border;
}}
function fmtBytes(n) {{
  if (typeof n !== 'number' || !Number.isFinite(n)) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / (1024 * 1024)).toFixed(2) + ' MB';
}}
function renderContextModeStats(data) {{
  const d = (data && typeof data === 'object') ? data : {{}};
  const s = (d.savings && typeof d.savings === 'object') ? d.savings : d;
  const saved = (typeof s.bytes_saved === 'number') ? s.bytes_saved : ((typeof s.raw_bytes_total === 'number' && typeof s.sent_bytes_total === 'number') ? (s.raw_bytes_total - s.sent_bytes_total) : null);
  const raw = (typeof s.raw_bytes_total === 'number') ? s.raw_bytes_total : ((typeof s.bytes_saved === 'number' && typeof s.sent_bytes_total === 'number') ? (s.bytes_saved + s.sent_bytes_total) : null);
  const ratio = (typeof s.compression_ratio === 'number' && Number.isFinite(s.compression_ratio)) ? s.compression_ratio : ((typeof raw === 'number' && raw > 0 && typeof saved === 'number') ? (raw / Math.max(raw - saved, 1)) : null);
  const calls = (typeof s.tool_calls_intercepted === 'number') ? s.tool_calls_intercepted : (typeof s.intercepted_calls === 'number' ? s.intercepted_calls : null);
  const indexed = (typeof s.indexed_chunks === 'number') ? s.indexed_chunks : null;
  const active = (typeof calls === 'number' && calls > 0) || (typeof saved === 'number' && saved > 0) || d.enabled === true;
  cmSetBadge(active ? 'ACTIVE' : 'IDLE');
  cmSetText('cmSavedBytes', fmtBytes(saved));
  cmSetText('cmRatio', (typeof ratio === 'number' && Number.isFinite(ratio)) ? (ratio.toFixed(2) + 'x') : '—');
  cmSetText('cmIntercepted', (typeof calls === 'number') ? String(calls) : '—');
  cmSetText('cmIndexed', (typeof indexed === 'number') ? String(indexed) : '—');
  cmSetText('cmStatsUpdated', new Date().toLocaleTimeString());
}}
function cmSetOffline() {{
  cmSetBadge('OFFLINE');
  cmSetText('cmSavedBytes', '—');
  cmSetText('cmRatio', '—');
  cmSetText('cmIntercepted', '—');
  cmSetText('cmIndexed', '—');
  cmSetText('cmStatsUpdated', new Date().toLocaleTimeString());
}}
async function fetchContextModeStats() {{
  if (!document.getElementById('cmStatsCard')) return;
  try {{
    const r = await fetch('/api/context-mode/stats', {{cache:'no-store'}});
    if (!r.ok) throw new Error('http ' + r.status);
    renderContextModeStats(await r.json());
  }} catch (_) {{
    cmSetOffline();
  }}
}}
setInterval(pollStats, 3000);
setInterval(pollLicense, 5000);
setInterval(pollGpu, 5000);
setInterval(fetchJepaStats, 5000);
setInterval(fetchContextModeStats, 5000);
if (window.__CC_IS_STRATA) {{
  const tokEl = document.getElementById('tokBadge');
  if (tokEl) tokEl.style.display = 'inline-block';
  pollStrataMetrics();
  setInterval(pollStrataMetrics, 2000);
}}
pollStats();
pollLicense();
pollGpu();
fetchJepaStats();
fetchContextModeStats();
fetchModels();
loadState();
initSession().then(() => syncShellModeFromUi());
renderTypesafeBtn();
// Pre-warm knowledge file cache
fetch('/api/knowledge/files').then(r=>r.json()).then(d=>{{ _kbFiles = new Set(d.files.map(f=>f.name)); }}).catch(()=>{{}});
document.querySelector('.right')?.classList.add('fullscreen');

function resetSendButton() {{
  stopStrataMetrics();
  const sendBtn = document.getElementById('sendBtn');
  if (!sendBtn) return;
  sendBtn.disabled = false;
  abortController = null;
  sendBtn.textContent = 'Send \\u2191';
  sendBtn.onclick = function() {{ sendMessage(); }};
  document.getElementById('chatInput')?.focus();
}}

async function doScan(text, assistantDiv, bubble) {{
  const sendBtn = document.getElementById('sendBtn');
  const scanAbort = new AbortController();
  sendBtn.textContent = '\\u25a0 Stop';
  sendBtn.disabled = false;
  sendBtn.onclick = function() {{ if (scanAbort) scanAbort.abort(); }};
  try {{
    await runScan(text, assistantDiv, bubble, scanAbort.signal);
  }} finally {{
    resetSendButton();
  }}
}}

const DIRECT_IMAGE_PASSWORD_HASH64 = '9fbbbb1c8701705b';
function directImageHash64(value) {{
  let h = 0xcbf29ce484222325n;
  const prime = 0x100000001b3n;
  const mask = 0xffffffffffffffffn;
  const bytes = new TextEncoder().encode(String(value || ''));
  for (const b of bytes) {{
    h ^= BigInt(b);
    h = (h * prime) & mask;
  }}
  return h.toString(16).padStart(16, '0');
}}
function directImageUnlocked() {{
  return sessionStorage.getItem('cc_directImageUnlocked') === '1';
}}
function toggleDirectImage(chk) {{
  if (!chk.checked) return;
  if (directImageUnlocked()) return;
  const password = prompt('Password to enable Direct image:');
  if (password === null || directImageHash64(password) !== DIRECT_IMAGE_PASSWORD_HASH64) {{
    chk.checked = false;
    alert('Incorrect password.');
    return;
  }}
  sessionStorage.setItem('cc_directImageUnlocked', '1');
}}

async function sendDirectImage(text) {{
  if (!directImageUnlocked()) {{
    const chk = document.getElementById('directImageChk');
    if (chk) chk.checked = false;
    alert('Direct image is locked. Enable it with the password first.');
    return;
  }}
  const input = document.getElementById('chatInput');
  const sendBtn = document.getElementById('sendBtn');
  inputHistory.unshift(text);
  if (inputHistory.length > 50) inputHistory.pop();
  inputHistoryIdx = -1;
  input.value = '';
  sendBtn.disabled = true;
  abortController = new AbortController();
  let directTimeout = null;
  function armDirectTimeout() {{
    if (directTimeout) clearTimeout(directTimeout);
    directTimeout = setTimeout(() => {{
      if (abortController) abortController.abort();
    }}, clientTimeoutMs);
  }}
  armDirectTimeout();
  setSendStop();
  appendMsg('user', text, '');
  scrollChatToBottom(true);
  const body = {{prompt: text, model: 'z-image-turbo', size: '1024x1024', n: 1, response_format: 'url'}};
  startGenerationProgress('generate_image', JSON.stringify(body));
  try {{
    const resp = await fetch('/v1/images/generations', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      signal: abortController.signal,
      body: JSON.stringify(body)
    }});
    if (!resp.ok) {{
      let errText = await resp.text();
      try {{
        const errJson = JSON.parse(errText);
        if (errJson.error && typeof errJson.error === 'object' && errJson.error.message) errText = errJson.error.message;
        else if (typeof errJson.error === 'string') errText = errJson.error;
      }} catch(e) {{}}
      finishGenerationProgress();
      appendMsg('assistant', '\u274c Direct image error ' + resp.status + ': ' + errText, '');
      return;
    }}
    const data = await resp.json();
    const urls = Array.isArray(data.data) ? data.data.map(x => x && x.url).filter(Boolean) : [];
    if (!urls.length) throw new Error(data.error || 'No image URL returned');
    markGenerationProgressDone();
    let reply = urls.map(u => '![Generated image](' + u + ')').join('\\n\\n');
    const elapsed = Number(data.elapsed_seconds);
    if (Number.isFinite(elapsed) && elapsed >= 0) reply += '\\n\\nGenerated in ' + elapsed.toFixed(1) + 's.';
    appendMsg('assistant', reply, '');
  }} catch(e) {{
    finishGenerationProgress();
    if (e.name === 'AbortError') appendMsg('assistant', '\u23f9 Stopped while generating image.', '');
    else appendMsg('assistant', '\u274c Direct image error: ' + e.message, '');
  }} finally {{
    if (directTimeout) clearTimeout(directTimeout);
    finishGenerationProgress();
    resetSendButton();
  }}
}}

async function sendMessage(taskIdOverride) {{
  const input   = document.getElementById('chatInput');
  const sendBtn = document.getElementById('sendBtn');
  const model   = document.getElementById('modelInput').value.trim();
  const text    = input.value.trim();
  if (!text) return;
  if (!taskIdOverride && handleCommand(text)) {{ input.value = ''; return; }}
  const directImageChk = document.getElementById('directImageChk');
  if (!taskIdOverride && directImageChk && directImageChk.checked) {{
    await sendDirectImage(text);
    return;
  }}
  if (!model) {{ alert('Enter a model name first.'); return; }}
  if (_prevModel === null) {{
    _prevModel = model;
  }} else if (_prevModel !== model) {{
    const _oldModel = _prevModel;
    _prevModel = model;
    saveState();
    await unloadIfLoaded(_oldModel);
  }}
  inputHistory.unshift(text);
  if (inputHistory.length > 50) inputHistory.pop();
  inputHistoryIdx = -1;
  input.value = '';
  sendBtn.disabled = true;
  abortController = new AbortController();
  startStrataMetrics(model);
  let assistantDiv = null;
  let bubble = null;
  let fullText = '';
  let traceText = '';
  let toolDetails = null;
  let toolCount = 0;
  let usage = {{}};
  let agentTimeout = null;
  function armAgentTimeout() {{
    if (agentTimeout) clearTimeout(agentTimeout);
    agentTimeout = setTimeout(() => {{
      if (abortController) abortController.abort();
    }}, clientTimeoutMs);
  }}
  armAgentTimeout();
  setSendStop();
  appendMsg('user', text, '');
  scrollChatToBottom(true);
  conversationHistory.push({{role:'user', content:text}});
  showTyping('Preparing request…');

  function ensureBubble() {{
    if (assistantDiv) return;
    const box = document.getElementById('messages');
    assistantDiv = document.createElement('div');
    assistantDiv.className = 'msg assistant';
    assistantDiv.innerHTML = '<div class="bubble"></div>';
    box.appendChild(assistantDiv);
    attachRawCopy(assistantDiv, () => fullText);
    bubble = assistantDiv.querySelector('.bubble');
    scrollChatToBottom();
  }}

  let thinkingBlock = null, thinkingText = '', thinkingTokens = 0;
  function updateThinking(text) {{
    if (!text) return;
    thinkingText += text;
    thinkingTokens = Math.round(thinkingText.length / 4);
    ensureBubble();
    if (!thinkingBlock) {{
      thinkingBlock = document.createElement('details');
      thinkingBlock.className = 'thinking-block';
      thinkingBlock.open = true;
      thinkingBlock.innerHTML = '<summary>🧠 Thinking… ~<span class="think-count">0</span> tokens</summary><div class="thinking-content"></div>';
      assistantDiv.insertBefore(thinkingBlock, bubble);
    }}
    const tc = thinkingBlock.querySelector('.thinking-content');
    if (tc) tc.textContent = thinkingText;
    const tk = thinkingBlock.querySelector('.think-count');
    if (tk) tk.textContent = thinkingTokens;
    scrollChatToBottom();
  }}

  // ── Agent mode ──
  if (agentMode) {{
    try {{
      const genParams = getGenerationParams();
      const resp = await fetch('/api/agent', {{
        method: 'POST',
        headers: {{'Content-Type':'application/json'}},
        signal: abortController.signal,
        body: JSON.stringify({{message: text, session_id: sessionId, model, stream: true, kb: agentKbMode, deep: deepMode, scan: scanMode, loop_retries: loopMode ? maxRetries : 0, task_id: taskIdOverride || lastTaskId || '', reasoning_effort: genParams.reasoning_effort || 'low', max_tokens: genParams.max_tokens || 0}})
      }});
      if (!resp.ok) {{
        removeTyping();
        let errText = await resp.text();
        try {{
          const errJson = JSON.parse(errText);
          if (errJson.error && typeof errJson.error === 'object' && errJson.error.message) {{
            errText = errJson.error.message;
          }} else if (typeof errJson.error === 'string') {{
            errText = errJson.error;
          }}
        }} catch(e) {{}}
        let msg = '\u274c Agent Error: ' + errText;
        if (errText.includes('does not support tools')) {{
          msg = '\u274c Model <strong>' + model + '</strong> does not support tool calling. Agent mode requires a model with tool-use capability (e.g. qwen3, llama3, deepseek-v3). Switch to a compatible model or disable Agent ON.';
        }}
        appendMsg('assistant', msg, '');
        return;
      }}
      const reader  = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      function getToolDiv() {{
        if (!toolDetails) {{
          ensureBubble();
          toolDetails = document.createElement('details');
          toolDetails.className = 'tool-call';
          toolDetails.innerHTML = '<summary>Tool Calls</summary>';
          assistantDiv.insertBefore(toolDetails, assistantDiv.querySelector('.msg-meta'));
        }}
        return toolDetails;
      }}
      let tFirst = 0;
      let chunkCount = 0;
      const tokBadge = document.getElementById('tokBadge');
      if (tokBadge) {{
        tokBadge.style.display = 'inline-block';
      }}
      while (true) {{
        const {{done, value}} = await reader.read();
        if (done) break;
        armAgentTimeout();
        buf += decoder.decode(value, {{stream: true}});
        const lines = buf.split('\\n');
        buf = lines.pop();
        for (const line of lines) {{
          const trimmed = line.trim();
          if (!trimmed) continue;
          if (trimmed.startsWith('event: ')) {{
            const eventType = trimmed.slice(7).trim();
            continue;
          }}
          if (trimmed.startsWith('data: ')) {{
            try {{
              const data = JSON.parse(trimmed.slice(6));
              if (data.task_id) {{
                lastTaskId = data.task_id;
                updateTaskBadge();
              }}
              if (data.alert) {{
                showSecurityAlert(data.alert);
              }} else if (data.approval) {{
                renderApproval(data);
                setTypingStatus('Waiting for approval…');
              }} else if (data.type === 'approval_resolved') {{
                markApprovalResolved(data.approval_id, data.status, data.message);
              }} else if (data.type === 'reset') {{
                fullText = '';
                if (bubble) bubble.innerHTML = '';
              }} else if (data.type === 'warning') {{
                ensureBubble();
                if (assistantDiv && !assistantDiv.querySelector('.agent-warning')) {{
                  const wdiv = document.createElement('div');
                  wdiv.className = 'agent-warning';
                  wdiv.style.cssText = 'font-size:10px;color:#f59e0b;padding:4px 6px;margin:0 0 4px;border-left:2px solid #f59e0b;line-height:1.4';
                  wdiv.textContent = '\u26a0 ' + (data.warning || '');
                  assistantDiv.insertBefore(wdiv, bubble);
                }}
              }} else if (data.type === 'malformed_tool_call') {{
                ensureBubble();
                if (assistantDiv) {{
                  const mdiv = document.createElement('div');
                  mdiv.className = 'agent-warning';
                  mdiv.style.cssText = 'font-size:10px;color:#f59e0b;padding:4px 6px;margin:0 0 4px;border-left:2px solid #f59e0b;line-height:1.4';
                  mdiv.textContent = '\u26a0 ' + (data.message || '');
                  assistantDiv.insertBefore(mdiv, bubble);
                }}
              }} else if (data.type === 'phase') {{
                setTypingStatus(data.phase || 'Working…');
              }} else if (data.reasoning) {{
                updateThinking(data.reasoning);
                setTypingStatus('Thinking…');
              }} else if (data.token) {{
                setTypingStatus('Writing response…');
                if (thinkingBlock) thinkingBlock.open = false;
                fullText += data.token;
                traceText += data.token;
                ensureBubble();
                setAssistantHtml(bubble, fullText, false);
                attachDiffusionImages(bubble, fullText);
                scrollChatToBottom();
              }} else if (data.name && data.input && !data.result) {{
                const td = getToolDiv();
                const div = document.createElement('div');
                div.className = 'tool-call-entry';
                if (data.run_id) div.dataset.runId = data.run_id;
                div.innerHTML = '<span style="color:var(--yellow)">\u2699 ' + esc(data.name) + '</span>' +
                  '<div class="tool-input">' + esc(typeof data.input === 'string' ? data.input : JSON.stringify(data.input, null, 2)) + '</div>';
                td.appendChild(div);
                toolCount += 1;
                if (data.name === 'generate_image' || data.name === 'edit_image') {{
                  startGenerationProgress(data.name, data.input);
                  setTypingStatus('Generating image…');
                }} else {{
                  setTypingStatus('Running ' + data.name + '…');
                }}
              }} else if (data.name && data.result) {{
                let existing = null;
                if (assistantDiv) {{
                  if (data.run_id) {{
                    existing = Array.from(assistantDiv.querySelectorAll('.tool-call-entry'))
                      .find(el => el.dataset.runId === data.run_id) || null;
                  }}
                  if (!existing) existing = assistantDiv.querySelector('.tool-call-entry:last-child');
                }}
                if (existing) {{
                  let rdiv = existing.querySelector('.tool-result');
                  if (!rdiv) {{
                    rdiv = document.createElement('div');
                    rdiv.className = 'tool-result';
                    existing.appendChild(rdiv);
                  }}
                  const resultText = typeof data.result === 'string' ? data.result.substring(0,2000) : JSON.stringify(data.result).substring(0,2000);
                  rdiv.textContent = resultText;
                  attachDiffusionImages(rdiv, resultText);
                }}
                if (data.name === 'generate_image' || data.name === 'edit_image') {{
                  markGenerationProgressDone();
                }}
                setTypingStatus('Continuing…');
              }} else if (data.type === 'correction') {{
                ensureBubble();
                const corrDiv = document.createElement('div');
                corrDiv.style.cssText = 'font-size:9px;color:#f59e0b;padding:2px 6px;margin-top:2px;border-top:1px solid var(--border)';
                corrDiv.textContent = '\\ud83d\\udd04 Correction: ' + (data.reasons || '');
                assistantDiv.appendChild(corrDiv);
              }} else if (data.type === 'done') {{
                removeTyping();
                finishGenerationProgress();
                if (thinkingBlock) thinkingBlock.open = false;
                const doneText = typeof data.response === 'string' ? stripFontTags(data.response) : '';
                if (doneText.trim()) {{
                  fullText = doneText;
                  ensureBubble();
                  setAssistantHtml(bubble, fullText, false);
                  attachDiffusionImages(bubble, fullText);
                }} else if (!fullText) {{
                  ensureBubble();
                  const n = toolCount;
                  bubble.innerHTML = '<span style="color:var(--green)">\u2705 Agent finished' +
                    (n ? ' after ' + n + ' tool call' + (n === 1 ? '' : 's') : '') +
                    ' — no textual summary was returned.</span>';
                }}
                if (toolCount > 0) attachAgentTrace(assistantDiv, traceText);
              }} else if (data.response) {{
                removeTyping();
                if (thinkingBlock) thinkingBlock.open = false;
                fullText = stripFontTags(data.response);
                ensureBubble();
                setAssistantHtml(bubble, fullText, false);
                attachDiffusionImages(bubble, fullText);
              }} else if (data.error) {{
                removeTyping();
                finishGenerationProgress();
                ensureBubble();
                bubble.innerHTML = '\u274c Agent error: ' + esc(data.error);
              }}
            }} catch(e) {{}}
          }}
        }}
      }}
    }} catch(e) {{
      removeTyping();
      finishGenerationProgress();
      if (e.name === 'AbortError') {{
        if (!fullText) appendMsg('assistant', '⏹ Stopped after ' + Math.round(clientTimeoutMs/1000) + 's — no response from model.', '');
      }} else {{
        appendMsg('assistant', '\u274c Agent network error: ' + e.message, '');
        input.focus();
      }}
    }} finally {{
      clearTimeout(agentTimeout);
      removeTyping();
      finishGenerationProgress();
      if (thinkingBlock) thinkingBlock.open = false;
      fullText = stripFontTags(fullText);
      if (fullText) {{
        conversationHistory.push({{role:'assistant', content:fullText}});
        if (bubble) {{
          setAssistantHtml(bubble, fullText, true);
          attachDiffusionImages(bubble, fullText);
          scrollChatToBottom();
        }}
        if (scanMode) {{
          resetSendButton();
          doScan(fullText, assistantDiv, bubble);
          return;
        }}
      }} else if (bubble && !bubble.textContent.trim()) {{
        const n = toolCount;
        bubble.innerHTML = '<span style="color:var(--green)">\u2705 Agent finished' +
          (n ? ' after ' + n + ' tool call' + (n === 1 ? '' : 's') : '') +
          ' — no textual summary was returned.</span>';
      }}
      if (toolCount > 0) attachAgentTrace(assistantDiv, traceText);
      resetSendButton();
    }}
    return;
  }}

  try {{
    const genParams = getGenerationParams();
    const resp = await fetch('/v1/chat/completions', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      signal: abortController.signal,
      body: JSON.stringify({{model, messages: conversationHistory, stream:true, stream_options: {{include_usage: true}}, session_id: sessionId, ...genParams}})
    }});

    if (!resp.ok) {{
      clearTimeout(agentTimeout);
      removeTyping();
      appendMsg('assistant', '\u274c Error ' + resp.status + ': ' + await resp.text(), '');
      resetSendButton();
      return;
    }}

    const reader  = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let sawDone = false;

    let tFirst = 0;
    let chunkCount = 0;
    const isStrata = /strata|deepseek|qwen3\\.8|ornith|hy4|inkling/i.test(model || '') || /strata/i.test(document.getElementById('providerSelect')?.value || '');
    const tokBadge = document.getElementById('tokBadge');
    if (tokBadge) {{
      tokBadge.style.display = isStrata ? 'inline' : 'none';
      if (isStrata) tokBadge.textContent = 'tok/s: —';
    }}
    while (true) {{
      const {{done, value}} = await reader.read();
      if (done) break;
      armAgentTimeout();
      buf += decoder.decode(value, {{stream: true}});
      const lines = buf.split('\\n');
      buf = lines.pop();
      for (const line of lines) {{
        const trimmed = line.trim();
        if (!trimmed) continue;
        if (trimmed === 'data: [DONE]') {{
          sawDone = true;
          renderMathInBubble(bubble);
          continue;
        }}
        if (!trimmed.startsWith('data: ')) continue;
        try {{
          const chunk = JSON.parse(trimmed.slice(6));
          if (chunk.usage) usage = chunk.usage;
          if (chunk.error) {{
            const em = typeof chunk.error === 'string' ? chunk.error : (chunk.error.message || JSON.stringify(chunk.error));
            fullText += '\\n\\n\\u26a0 ' + em;
            ensureBubble();
            setAssistantHtml(bubble, fullText, false);
            attachDiffusionImages(bubble, fullText);
            continue;
          }}

          const delta = chunk.choices && chunk.choices[0] && chunk.choices[0].delta;
          if (!delta) continue;
          const think = delta.reasoning_content || delta.reasoning;
          const token = delta.content || '';
          if (think) updateThinking(think);
          if (!token) continue;
          if (thinkingBlock) thinkingBlock.open = false;
          fullText += token;
          ensureBubble();
          setAssistantHtml(bubble, fullText, false);
          attachDiffusionImages(bubble, fullText);
          scrollChatToBottom();
        }} catch(e) {{}}
      }}
    }}
    if (thinkingBlock) thinkingBlock.open = false;
    if (sawDone) renderMathInBubble(bubble);

    scrollChatToBottom();

    fullText = stripFontTags(fullText);
    ensureBubble();
    if (!fullText) bubble.innerHTML = '<em>(no response)</em>';
    else {{
      setAssistantHtml(bubble, fullText, true);
      attachDiffusionImages(bubble, fullText);
    }}
    conversationHistory.push({{role:'assistant', content:fullText}});

    try {{
      const sr = await fetch('/stats');
      if (sr.ok) {{
        const d = await sr.json();
        updateStats(d);
        const saved = Math.max(0,(d.tokens_before||0)-(d.tokens_after||0));
        const pct   = d.pct||0;
        const col   = pct<60?'var(--green)':pct<80?'var(--yellow)':'var(--red)';
        const hits  = (d.hits||[]).length;
        const statHtml =
          '<span class="stat-pill ctx" style="color:'+col+'">'+pct+'% CTX</span>' +
          '<span class="stat-pill">\u2191'+(usage.prompt_tokens||'?')+' prompt</span>' +
          '<span class="stat-pill">\u2193'+(usage.completion_tokens||'?')+' completion</span>' +
          (saved>0 ? '<span class="stat-pill save">-'+saved+' saved</span>' : '') +
          (hits>0  ? '<span class="stat-pill hit">'+hits+' chunk'+(hits>1?'s':'')+' injected</span>' : '<span class="stat-pill">no injection</span>');
        assistantDiv.insertAdjacentHTML('beforeend',
          '<div class="msg-meta"><div class="msg-stat">'+statHtml+'</div></div>');
      }}
    }} catch(e) {{}}

    if (scanMode) {{
      clearTimeout(agentTimeout);
      resetSendButton();
      doScan(fullText, assistantDiv, bubble);
      return;
    }}

  }} catch(e) {{
    clearTimeout(agentTimeout);
    removeTyping();
    if (e.name === 'AbortError') {{
      if (!fullText) appendMsg('assistant', '⏹ Stopped after ' + Math.round(clientTimeoutMs/1000) + 's — no response from model.', '');
    }} else {{
      appendMsg('assistant', '\u274c Network error: ' + e.message, '');
    }}
  }}
  clearTimeout(agentTimeout);
  resetSendButton();
}}

// ── Embed Settings Modal ─────────────────────────────────────────────────────
let embedModalOpen = false;

function openEmbedSettings() {{
  if (embedModalOpen) return;
  embedModalOpen = true;
  fetch('/api/embed/config')
    .then(r => r.json())
    .then(cfg => {{
      const overlay = document.createElement('div');
      overlay.id = 'embedOverlay';
      overlay.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.55);z-index:9999;display:flex;align-items:center;justify-content:center';
      overlay.onclick = (e) => {{ if (e.target === overlay) closeEmbedOverlay(overlay); }};

      const isVoyage = cfg.mode === 'voyage';
      const kbDir = cfg.kb_dir || '/knowledge';

      const html = '<div style="background:var(--surf);border:1px solid var(--border);border-radius:8px;padding:24px;width:420px;max-width:90vw;font-family:JetBrains Mono,monospace;font-size:12px;color:var(--text)">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">' +
          '<strong style="font-size:14px">\\u2699 Embed Model Settings</strong>' +
          '<button id="emCloseBtn" style="background:none;border:none;color:var(--muted);font-size:18px;cursor:pointer">&times;</button>' +
        '</div>' +
        '<div style="background:var(--bg);border:1px solid #dc2626;border-radius:6px;padding:12px;margin-bottom:16px">' +
          '<div style="color:#ef4444;font-weight:700;font-size:13px;margin-bottom:4px">\\u26a0 DANGER ZONE</div>' +
          '<div style="color:#fca5a5;font-size:11px;line-height:1.5">Switching embedding models will <b>delete all existing vectors</b> in Qdrant. Your knowledge base will be wiped and you must re-ingest all files. This action cannot be undone.</div>' +
        '</div>' +
        '<label style="display:block;margin-bottom:4px;color:var(--muted);font-size:11px">Backend</label>' +
        '<select id="emMode" style="width:100%;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;padding:7px 10px;font-family:inherit;font-size:12px;margin-bottom:4px">' +
          '<option value="voyage" '+(isVoyage?'selected':'')+'>Voyage AI (voyage-3)</option>' +
          '<option value="ollama" '+(!isVoyage?'selected':'')+'>Ollama Local</option>' +
        '</select>' +
        '<div id="emModeDesc" style="color:var(--muted);font-size:10px;margin-bottom:14px">'+(isVoyage?'Cloud \\u2014 highest quality, requires API key':'100% local \\u2014 nomic-embed-text, mxbai-embed-large, bge-m3, qwen3-embedding')+'</div>' +
        '<div id="emVoyageFields" style="display:'+(isVoyage?'block':'none')+'">' +
          '<label style="display:block;margin-bottom:4px;color:var(--muted);font-size:11px">Voyage API Key</label>' +
           '<input id="emVoyageKey" type="password" value="'+(cfg.voyage_key||'')+'" placeholder="Paste your voyage-ai key" style="width:100%;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;padding:7px 10px;font-family:inherit;font-size:12px;margin-bottom:14px" />' +
        '</div>' +
        '<div id="emOllamaFields" style="display:'+(isVoyage?'none':'block')+'">' +
          '<label style="display:block;margin-bottom:4px;color:var(--muted);font-size:11px">Ollama Embedding Model</label>' +
           '<select id="emModel" style="width:100%;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;padding:7px 10px;font-family:inherit;font-size:12px;margin-bottom:14px">' +
            '<option value="nomic-embed-text"'+(cfg.ollama_model==='nomic-embed-text'?' selected':'')+'>nomic-embed-text (274MB, 8K ctx)</option>' +
            '<option value="mxbai-embed-large"'+(cfg.ollama_model==='mxbai-embed-large'?' selected':'')+'>mxbai-embed-large (670MB, 512 ctx)</option>' +
            '<option value="bge-m3"'+(cfg.ollama_model==='bge-m3'?' selected':'')+'>bge-m3 (1.2GB, 8K ctx, multilingual)</option>' +
            '<option value="qwen3-embedding:8b"'+(cfg.ollama_model==='qwen3-embedding:8b'?' selected':'')+'>qwen3-embedding:8b (4.9GB, best quality)</option>' +
          '</select>' +
          '<div style="color:var(--muted);font-size:10px;margin-bottom:14px">Ollama URL: '+(cfg.ollama_url||'http://localhost:11434')+'</div>' +
        '</div>' +
        '<div style="display:flex;gap:8px;justify-content:flex-end">' +
          '<button id="emCancelBtn" style="background:transparent;border:1px solid var(--border);color:var(--muted);border-radius:4px;padding:6px 16px;font-size:11px;cursor:pointer;font-family:inherit">Cancel</button>' +
          '<button id="emSaveBtn" onclick="saveEmbedConfig()" style="background:var(--accent);color:#000;border:none;border-radius:4px;padding:6px 16px;font-size:11px;cursor:pointer;font-family:inherit;font-weight:600">Save</button>' +
        '</div>' +
        '<div id="emMsg" style="margin-top:10px;font-size:11px;min-height:16px"></div>' +
        '<label style="display:flex;align-items:flex-start;gap:8px;margin-top:12px;cursor:pointer">' +
          '<input type="checkbox" id="emDangerCheck" style="margin-top:2px;accent-color:#ef4444;width:16px;height:16px" />' +
          '<span style="color:#f87171;font-size:10px;line-height:1.4">I understand this will delete all existing embeddings and I will need to re-ingest my knowledge base.</span>' +
        '</label>' +

      '</div>';

      overlay.innerHTML = html;
      document.body.appendChild(overlay);

      document.getElementById('emCloseBtn').onclick = function() {{ closeEmbedOverlay(overlay); }};
      document.getElementById('emCancelBtn').onclick = function() {{ closeEmbedOverlay(overlay); }};

      document.getElementById('emMode').onchange = function() {{
        const v = this.value;
        document.getElementById('emVoyageFields').style.display = v==='voyage'?'block':'none';
        document.getElementById('emOllamaFields').style.display = v==='ollama'?'block':'none';
        if (v === 'voyage')
          document.getElementById('emModeDesc').textContent = 'Cloud \\u2014 highest quality, requires API key';
        else
          document.getElementById('emModeDesc').textContent = '100% local \\u2014 nomic-embed-text, mxbai-embed-large, bge-m3, qwen3-embedding';
      }};
    }})
    .catch(e => {{
      embedModalOpen = false;
      alert('Failed to load embed config: ' + e.message);
    }});
}}

function closeEmbedOverlay(el) {{
  if (el) el.remove();
  embedModalOpen = false;
}}

function saveEmbedConfig() {{
  const chk = document.getElementById('emDangerCheck');
  if (!chk || !chk.checked) {{
    const msg = document.getElementById('emMsg');
    msg.style.color = '#ef4444';
    msg.textContent = '\\u26a0 You must check the confirmation box below first.';
    return;
  }}

  const mode = document.getElementById('emMode').value;
  const data = {{ mode }};
  if (mode === 'voyage') {{
    data.voyage_key = document.getElementById('emVoyageKey').value;
  }} else {{
    data.ollama_model = document.getElementById('emModel').value;
  }}

  const btn = document.getElementById('emSaveBtn');
  const msg = document.getElementById('emMsg');
  btn.disabled = true;
  btn.textContent = 'Deleting & recreating...';
  msg.textContent = '';

  fetch('/api/embed/config', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify(data)
  }})
  .then(r => r.json())
  .then(resp => {{
    if (resp.ok) {{
      msg.style.color = 'var(--green)';
      msg.textContent = '\\u2713 Embedding model changed. Knowledge base re-ingested with ' + resp.mode + '.';
      loadEmbedBadge();
      document.getElementById('emDangerCheck').checked = false;
    }} else {{
      msg.style.color = 'var(--red)';
      msg.textContent = 'Error: ' + (resp.error || 'Unknown');
    }}
  }})
  .catch(e => {{
    msg.style.color = 'var(--red)';
    msg.textContent = 'Network error: ' + e.message;
  }})
  .finally(() => {{
    btn.disabled = false;
    btn.textContent = 'Save';
  }});
}}

function reIngestKnowledgeBase() {{
  const btn = document.getElementById('emReingestBtn');
  const msg = document.getElementById('emReingestMsg');
  btn.disabled = true;
  btn.textContent = 'Ingesting...';
  msg.textContent = '';

  fetch('/api/embed/reingest', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{}})
  }})
  .then(r => r.json())
  .then(resp => {{
    if (resp.ok) {{
      btn.style.background = '#16a34a';
      btn.textContent = '\\u2713 Done!';
      msg.innerHTML = '<span style="color:var(--green)">Knowledge base re-ingested successfully.</span>';
      setTimeout(() => {{
        closeEmbedOverlay(document.getElementById('embedOverlay'));
      }}, 1500);
    }} else {{
      msg.innerHTML = '<span style="color:var(--red)">Error: ' + (resp.error || 'Unknown') + '</span>';
      btn.disabled = false;
      btn.textContent = 'Re-ingest';
    }}
  }})
  .catch(e => {{
    msg.innerHTML = '<span style="color:var(--red)">Network error: ' + e.message + '</span>';
    btn.disabled = false;
    btn.textContent = 'Re-ingest';
  }});
}}

async function openHistory() {{
  try {{
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.6);z-index:1000;display:flex;align-items:center;justify-content:center;font-family:JetBrains Mono,monospace;font-size:12px';
    overlay.onclick = (e) => {{ if (e.target === overlay) overlay.remove(); }};
    const panel = document.createElement('div');
    panel.style.cssText = 'background:#1E293B;border:1px solid #334155;border-radius:8px;width:560px;max-width:90vw;max-height:80vh;display:flex;flex-direction:column';
    const hdr = document.createElement('div');
    hdr.style.cssText = 'display:flex;justify-content:space-between;align-items:center;padding:16px 20px;border-bottom:1px solid #334155';
    hdr.innerHTML = '<span style="font-weight:600;color:var(--text)">Session History</span><span style="color:var(--muted);font-size:10px" id="histCount"></span>';
    const closeBtn = document.createElement('button');
    closeBtn.textContent = '\\u2715';
    closeBtn.style.cssText = 'background:none;border:none;color:var(--muted);cursor:pointer;font-size:14px';
    closeBtn.onclick = () => overlay.remove();
    hdr.appendChild(closeBtn);
    panel.appendChild(hdr);
    const searchBox = document.createElement('input');
    searchBox.type = 'text';
    searchBox.placeholder = 'Search sessions...';
    searchBox.style.cssText = 'margin:8px 20px;padding:6px 10px;background:#0F172A;border:1px solid #334155;border-radius:4px;color:var(--text);font-family:inherit;font-size:11px;outline:none';
    let debounceTimer;
    searchBox.oninput = function() {{
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => loadHistory(this.value), 250);
    }};
    panel.appendChild(searchBox);
    const list = document.createElement('div');
    list.id = 'histList';
    list.style.cssText = 'overflow-y:auto;padding:8px 0;flex:1';
    panel.appendChild(list);
    overlay.appendChild(panel);
    document.body.appendChild(overlay);
    loadHistory('');
    setTimeout(() => searchBox.focus(), 100);
  }} catch(e) {{ console.error('history error:', e); }}
}}

async function loadHistory(q) {{
  const list = document.getElementById('histList');
  if (!list) return;
  try {{
    const url = q ? '/api/sessions/archive?q=' + encodeURIComponent(q) : '/api/sessions/archive';
    const r = await fetch(url);
    if (!r.ok) return;
    const sessions = await r.json();
    const countEl = document.getElementById('histCount');
    if (countEl) countEl.textContent = sessions.length + ' session(s)';
    if (!sessions.length) {{
      list.innerHTML = '<div style="padding:24px;text-align:center;color:var(--muted)">' + (q ? 'No sessions match "' + esc(q) + '".' : 'No past sessions yet.') + '</div>';
      return;
    }}
    list.innerHTML = '';
    for (const s of sessions) {{
      const item = document.createElement('div');
      const warn = s.ctx_limit_reached ? ' <span style="color:#f87171">\\u26a0</span>' : '';
      const title = esc(s.title || s.preview || '(empty session)');
      const detail = s.created + ' \\u2022 ' + s.msg_count + ' msg(s) \\u2022 ' + s.total_tokens + ' tokens';
      item.style.cssText = 'display:flex;justify-content:space-between;align-items:center;padding:10px 20px;cursor:pointer;border-bottom:1px solid rgba(51,65,85,0.5)';
      item.onmouseenter = () => item.style.background = '#1a2536';
      item.onmouseleave = () => item.style.background = 'transparent';
      item.onclick = () => recallSession(s.id);
      item.innerHTML = '<div style="flex:1;min-width:0;padding-right:12px"><div style="color:var(--text);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + title + ' ' + warn + '</div><div style="color:var(--muted);font-size:10px;margin-top:3px">' + detail + '</div></div>';
      item.innerHTML += '<span style="color:var(--accent);font-size:11px;flex-shrink:0">Load \\u2192</span>';
      list.appendChild(item);
    }}
  }} catch(e) {{ console.error('loadHistory error:', e); }}
}}

async function recallSession(sid) {{
  try {{
    const r = await fetch('/api/session/recall/' + sid);
    if (!r.ok) return;
    const data = await r.json();
    if (!data.ok) return;
    const s = data.session;
    if (!s.history || !s.history.length) return;
    if (s.ctx_limit_reached && !confirm('This session reached the context limit (' + s.total_tokens + ' tokens). Continuing may produce degraded responses.\\n\\nLoad anyway?')) return;
    await fetch('/api/session/delete/' + sessionId, {{method: 'POST'}});
    await fetch('/api/session/recall/' + s.id);
    sessionId = s.id;
    updateSessionBadge();
    if (s.task_id) {{
      lastTaskId = s.task_id;
      updateTaskBadge();
    }}
    conversationHistory = s.history.map(m => ({{role: m.role, content: m.content}}));
    const msgs = document.getElementById('messages');
    if (msgs) {{
      msgs.innerHTML = s.history.map(m => {{
        if (m.role === 'assistant' && m.scan_html) {{
          const scanHtml = protectCodeFences(stripFontTags(sanitizeScanHtml(stripDeadKnowledgeLinks(m.scan_html))), m.content || '');
          return '<div class="msg assistant"><div class="bubble">' + scanHtml + '</div></div>';
        }}
        return '<div class="msg ' + m.role + '"><div class="bubble">' + (m.role === 'assistant' ? renderChatText(m.content) : esc(m.content)) + '</div></div>';
        }}).join('');
        msgs.querySelectorAll('.msg.assistant .bubble').forEach(renderMathInBubble);
        const assistantMsgs = Array.from(msgs.querySelectorAll('.msg.assistant'));
        const assistantHistory = s.history.filter(m => m.role === 'assistant');
      assistantMsgs.forEach((div, i) => {{
        const m = assistantHistory[i];
        attachRawCopy(div, () => m.content || '');
      }});
      msgs.querySelector('.bubble:last-of-type')?.scrollIntoView({{behavior:'instant', block:'end'}});
    }}
    document.querySelectorAll('[style*="z-index:1000"]').forEach(el => el.remove());
  }} catch(e) {{ console.error('recall error:', e); }}
}}

function loadEmbedBadge() {{
  fetch('/api/embed/config')
    .then(r => r.json())
    .then(cfg => {{
      const badge = document.getElementById('embedBadge');
      if (cfg.mode === 'voyage') {{
        badge.textContent = '\u26a1 VoyageAI';
        badge.title = 'Embedding: Voyage AI (voyage-3)';
      }} else if (cfg.mode === 'ollama') {{
        badge.textContent = 'Local ' + (cfg.ollama_model || 'ollama');
        badge.title = 'Embedding: Ollama local — ' + (cfg.ollama_model || 'not set');
      }} else {{
        badge.textContent = cfg.mode || '\u2014';
      }}
    }})
    .catch(() => {{}});
}}
loadEmbedBadge();

// ── File Browser Modal ─────────────────────────────────────────────────────────
let fbOpen = false;
function openFileBrowser() {{
  if (fbOpen) return;
  fbOpen = true;
  fetch('/api/knowledge/files')
    .then(r => r.json())
    .then(data => {{
      const overlay = document.createElement('div');
      overlay.id = 'fbOverlay';
      overlay.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.55);z-index:9999;display:flex;align-items:center;justify-content:center';
      overlay.onclick = (e) => {{ if (e.target === overlay) closeFB(overlay); }};

      let listHtml = data.files.map(f =>
        '<div class="fb-file" data-path="'+escAttr(f.path)+'" onclick="fbOpenFile(this)" style="padding:6px 10px;cursor:pointer;border-radius:4px;display:flex;justify-content:space-between">' +
          '<span>'+esc(f.name)+'</span>' +
          '<span style="color:var(--muted);font-size:10px">'+(f.size||0)+'B</span>' +
        '</div>'
      ).join('') || '<div style="color:var(--muted);padding:20px;text-align:center">No .md files found</div>';

      const kbd = data.kb_dir || '~/contextcut/knowledge';
      overlay.innerHTML =
        '<div style="background:var(--surf);border:1px solid var(--border);border-radius:8px;width:700px;max-width:95vw;max-height:85vh;display:flex;flex-direction:column;font-family:JetBrains Mono,monospace;font-size:12px;color:var(--text)">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;padding:16px 20px;border-bottom:1px solid var(--border)">' +
            '<div><strong style="font-size:14px">📂 Knowledge Files</strong><div style="font-size:10px;color:var(--muted);margin-top:2px">'+esc(kbd)+'</div></div>' +
            '<div style="display:flex;gap:8px;align-items:center">' +
              '<button onclick="document.getElementById(\\'fbFileInput\\').click()" style="background:none;border:none;font-size:15px;cursor:pointer;line-height:1" title="Attach file to knowledge base">📎</button>' +
              '<input type="file" id="fbFileInput" accept=".md,.txt,.py,.js,.ts,.html,.css,.csv,.json,.xml,.yaml,.yml,.go,.rs,.rb,.java,.c,.cpp,.h,.sh,.sql,.log,.pdf,.docx,.xlsx" style="display:none" onchange="fbAttachFile(this)" />' +
              '<button onclick="fbUploadFile()" style="background:var(--accent);color:#000;border:none;border-radius:4px;padding:4px 12px;font-size:11px;cursor:pointer;font-family:inherit;font-weight:600">+ New</button>' +
              '<button id="fbCloseBtn" style="background:none;border:none;color:var(--muted);font-size:18px;cursor:pointer">&times;</button>' +
            '</div>' +
          '</div>' +
          '<div style="display:flex;flex:1;min-height:0">' +
            '<div id="fbFileList" style="width:220px;min-width:180px;overflow-y:auto;border-right:1px solid var(--border);padding:6px 0">'+listHtml+'</div>' +
            '<div id="fbEditor" style="flex:1;display:flex;flex-direction:column;min-width:0">' +
              '<div id="fbEditorPlaceholder" style="flex:1;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:12px">Select a file to edit</div>' +
              '<div id="fbEditorContent" style="display:none;flex:1;flex-direction:column;min-height:0">' +
                '<div id="fbFileName" style="padding:8px 14px;font-size:11px;color:var(--accent);border-bottom:1px solid var(--border)"></div>' +
                '<textarea id="fbTextArea" style="flex:1;background:var(--bg);color:var(--text);border:none;padding:12px 14px;font-family:JetBrains Mono,monospace;font-size:12px;resize:none;outline:none" spellcheck="false"></textarea>' +
                '<div style="display:flex;gap:8px;justify-content:flex-end;padding:8px 14px;border-top:1px solid var(--border)">' +
                  '<button id="fbDeleteBtn" onclick="fbDeleteFile()" style="background:#7f1d1d;color:#fca5a5;border:1px solid #dc2626;border-radius:4px;padding:5px 14px;font-size:11px;cursor:pointer;font-family:inherit">Delete</button>' +
                  '<button id="fbSaveBtn" onclick="fbSaveFile()" style="background:var(--accent);color:#000;border:none;border-radius:4px;padding:5px 14px;font-size:11px;cursor:pointer;font-family:inherit;font-weight:600">Save</button>' +
                '</div>' +
              '</div>' +
            '</div>' +
          '</div>' +
          '<div id="fbMsg" style="padding:6px 20px;font-size:10px;min-height:16px;color:var(--muted);border-top:1px solid var(--border)"></div>' +
        '</div>';

      document.body.appendChild(overlay);
      document.getElementById('fbCloseBtn').onclick = () => closeFB(overlay);
    }});
}}

function closeFB(overlay) {{
  fbOpen = false;
  overlay.remove();
}}

function escAttr(s) {{ return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/'/g,'&#39;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }}

let _fbCurrentPath = '';

function fbOpenFile(el) {{
  document.querySelectorAll('.fb-file').forEach(e => e.classList.remove('selected'));
  el.classList.add('selected');
  _fbCurrentPath = el.dataset.path;
  const name = el.querySelector('span').textContent;
  document.getElementById('fbFileName').textContent = name;
  document.getElementById('fbEditorPlaceholder').style.display = 'none';
  document.getElementById('fbEditorContent').style.display = 'flex';
  document.getElementById('fbTextArea').value = 'Loading...';
  document.getElementById('fbTextArea').disabled = true;
  document.getElementById('fbMsg').textContent = '';
  fetch('/api/knowledge/read?path='+encodeURIComponent(_fbCurrentPath))
    .then(r => r.json())
    .then(d => {{
      if (d.error) {{ document.getElementById('fbTextArea').value = 'Error: '+d.error; return; }}
      if (d.binary) {{
        document.getElementById('fbTextArea').value = '[Binary file - preview not available]';
        document.getElementById('fbTextArea').disabled = true;
        document.getElementById('fbSaveBtn').style.display = 'none';
        return;
      }}
      document.getElementById('fbTextArea').value = d.content;
      document.getElementById('fbTextArea').disabled = false;
      document.getElementById('fbTextArea').focus();
    }})
    .catch(() => {{ document.getElementById('fbTextArea').value = 'Network error'; }});
}}

function fbSaveFile() {{
  const content = document.getElementById('fbTextArea').value;
  const btn = document.getElementById('fbSaveBtn');
  btn.disabled = true;
  btn.textContent = 'Saving...';
  fetch('/api/knowledge/save', {{
    method: 'POST',
    headers: {{'Content-Type':'application/json'}},
    body: JSON.stringify({{path: _fbCurrentPath, content: content}})
  }})
  .then(r => r.json())
  .then(d => {{
    const msg = document.getElementById('fbMsg');
    if (d.ok) {{ msg.innerHTML = '<span style="color:#4ade80">Saved</span>'; }}
    else {{ msg.innerHTML = '<span style="color:#f87171">Error: '+(d.error||'')+'</span>'; }}
    btn.disabled = false;
    btn.textContent = 'Save';
  }})
  .catch(e => {{
    document.getElementById('fbMsg').innerHTML = '<span style="color:#f87171">Network error</span>';
    btn.disabled = false;
    btn.textContent = 'Save';
  }});
}}

function fbDeleteFile() {{
  if (!confirm('Delete this file? The Qdrant vector will also be removed.')) return;
  const btn = document.getElementById('fbDeleteBtn');
  btn.disabled = true;
  btn.textContent = 'Deleting...';
  fetch('/api/knowledge/delete', {{
    method: 'POST',
    headers: {{'Content-Type':'application/json'}},
    body: JSON.stringify({{path: _fbCurrentPath}})
  }})
  .then(r => r.json())
  .then(d => {{
    if (d.ok) {{
      closeFB(document.getElementById('fbOverlay'));
      openFileBrowser();
    }} else {{
      document.getElementById('fbMsg').innerHTML = '<span style="color:#f87171">Error: '+(d.error||'')+'</span>';
      btn.disabled = false;
      btn.textContent = 'Delete';
    }}
  }})
  .catch(e => {{
    document.getElementById('fbMsg').innerHTML = '<span style="color:#f87171">Network error</span>';
    btn.disabled = false;
    btn.textContent = 'Delete';
  }});
}}

function fbAttachFile(input) {{
  const file = input.files[0];
  if (!file) return;
  if (file.size > 10 * 1024 * 1024) {{ alert('File too large (max 10MB): '+file.name); input.value = ''; return; }}
  const ext = '.' + file.name.split('.').pop().toLowerCase();
  const allowed = {{'.md':1,'.txt':1,'.py':1,'.js':1,'.ts':1,'.html':1,'.css':1,'.csv':1,'.json':1,'.xml':1,'.yaml':1,'.yml':1,'.go':1,'.rs':1,'.rb':1,'.java':1,'.c':1,'.cpp':1,'.h':1,'.sh':1,'.sql':1,'.log':1,'.pdf':1,'.docx':1,'.xlsx':1}};
  if (!allowed[ext]) {{ alert('File type not supported: '+ext); input.value = ''; return; }}
  document.getElementById('fbMsg').textContent = 'Uploading '+file.name+'...';
  const reader = new FileReader();
  reader.onload = function(e) {{
    const content_b64 = e.target.result.split(',')[1];
    fetch('/api/knowledge/upload', {{
      method: 'POST',
      headers: {{'Content-Type':'application/json'}},
      body: JSON.stringify({{name: file.name, content_b64: content_b64}})
    }})
    .then(r => r.json())
    .then(d => {{
      if (!d.ok) throw new Error(d.error||'upload failed');
      return fetch('/api/embed/reingest', {{method: 'POST'}});
    }})
    .then(r => r.json())
    .then(dd => {{
      if (!dd.ok) throw new Error(dd.error||'re-ingest failed');
      document.getElementById('fbMsg').innerHTML = '<span style="color:#4ade80">'+esc(file.name)+' added and ingested</span>';
      fbRefreshList();
    }})
    .catch(err => {{
      document.getElementById('fbMsg').innerHTML = '<span style="color:#f87171">Error: '+esc(err.message)+'</span>';
    }});
  }};
  reader.readAsDataURL(file);
  input.value = '';
}}

function fbRefreshList() {{
  fetch('/api/knowledge/files')
    .then(r => r.json())
    .then(data => {{
      const container = document.getElementById('fbFileList');
      if (!container) return;
      container.innerHTML = data.files.map(f =>
        '<div class="fb-file" data-path="'+escAttr(f.path)+'" onclick="fbOpenFile(this)" style="padding:6px 10px;cursor:pointer;border-radius:4px;display:flex;justify-content:space-between">' +
          '<span>'+esc(f.name)+'</span>' +
          '<span style="color:var(--muted);font-size:10px">'+(f.size||0)+'B</span>' +
        '</div>'
      ).join('') || '<div style="color:var(--muted);padding:20px;text-align:center">No .md files found</div>';
    }});
}}

function fbUploadFile() {{
  const name = prompt('New filename (e.g. notes.md, data.csv):', '');
  if (!name) return;
  const ext = '.' + name.split('.').pop().toLowerCase();
  const allowed = {{'.md':1,'.txt':1,'.py':1,'.js':1,'.ts':1,'.html':1,'.css':1,'.csv':1,'.json':1,'.xml':1,'.yaml':1,'.yml':1,'.go':1,'.rs':1,'.rb':1,'.java':1,'.c':1,'.cpp':1,'.h':1,'.sh':1,'.sql':1,'.log':1,'.pdf':1,'.docx':1,'.xlsx':1}};
  if (!allowed[ext]) {{ alert('File type not supported.'); return; }}
  if (name.includes('/') || name.includes('\\\\')) {{ alert('Invalid filename.'); return; }}
  fetch('/api/knowledge/upload', {{
    method: 'POST',
    headers: {{'Content-Type':'application/json'}},
    body: JSON.stringify({{name: name, content: ''}})
  }})
  .then(r => r.json())
  .then(d => {{
    if (d.ok) {{
      fbRefreshList();
      const items = document.querySelectorAll('.fb-file');
      for (let i = 0; i < items.length; i++) {{
        if (items[i].dataset.path === d.path) {{
          fbOpenFile(items[i]);
          break;
        }}
      }}
    }} else {{
      alert('Upload failed: '+(d.error||''));
    }}
  }})
  .catch(e => {{ alert('Network error: '+e.message); }});
}}
setInterval(async function() {{
  try {{
    const r = await fetch('/api/security/alerts?limit=1');
    if (!r.ok) return;
    const d = await r.json();
    (d.alerts || []).forEach(showSecurityAlert);
  }} catch(e) {{}}
}}, 15000);
(function(){{
  var t=localStorage.getItem('ccTheme');
  if(!t)t=window.matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light';
  if(t==='light')document.body.classList.add('light');
  var b=document.getElementById('togBtn');
  if(b)b.textContent=t==='light'?'☽':'☀';
}})();
function togTheme(){{
  document.body.classList.toggle('light');
  var l=document.body.classList.contains('light');
  localStorage.setItem('ccTheme',l?'light':'dark');
  document.getElementById('togBtn').textContent=l?'☽':'☀';
}}
document.getElementById('togBtn').addEventListener('click',togTheme);
</script>
{_legacy._OPS_DRAWER_HTML}
</body></html>"""
