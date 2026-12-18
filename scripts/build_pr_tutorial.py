#!/usr/bin/env python3
import argparse
import datetime
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("TUTORIAL_BASE_URL", "http://192.168.137.1:11434").rstrip("/")
MODEL = os.environ.get("TUTORIAL_MODEL", "qwen4-cc:latest")
API_KEY = os.environ.get("STRATA_API_KEY", os.environ.get("TUTORIAL_API_KEY", "")).strip()
OLLAMA_NO_THINK = os.environ.get("OLLAMA_NO_THINK", "1") == "1"
MAX_TOKENS = int(os.environ.get("TUTORIAL_MAX_TOKENS", "8192"))
USE_REASONING = os.environ.get("USE_REASONING_PARAMS", "1" if ":8081" in BASE_URL else "0") == "1"

BASELINE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" href="data:," />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.css" />
<script src="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/contrib/auto-render.min.js"></script>
<script type="importmap">
{
  "imports": {
    "three": "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
    "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/"
  }
}
</script>
<style>
  :root {
    --bg:#0b1220; --panel:#111a2b; --card:#0e1726; --hover:#16233a; --active:#1b2c47;
    --ink:#e6edf7; --muted:#8fa3bf; --accent:#7fd1ff; --border:#1e2a3d; --border2:#24344d;
    --ok:#3ddc84; --warn:#fbbf24; --bad:#ff6b6b;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin:0; height:100%; background:var(--bg); color:var(--ink); font-family:var(--sans); }
  #app { display:grid; grid-template-columns:340px minmax(0, 1fr); height:100dvh; overflow:hidden; }
  @media (max-width:920px) {
    #app { grid-template-columns:1fr; grid-template-rows:minmax(320px, 60dvh) auto; height:auto; min-height:100dvh; overflow:auto; }
    #stage { order:1; min-height:60dvh; }
    #sidebar { order:2; border-right:none; border-top:1px solid var(--border); }
  }
  #sidebar { background:var(--panel); border-right:1px solid var(--border); padding:14px; overflow-y:auto; display:flex; flex-direction:column; gap:10px; }
  #sidebar h1 { font-size:15.5px; margin:0 0 2px; line-height:1.3; }
  #sidebar .sub { color:var(--muted); font-size:11px; font-family:var(--mono); }
  .side-links { display:flex; flex-wrap:wrap; gap:6px; align-items:center; }
  .pill-btn { background:var(--card); color:var(--ink); border:1px solid var(--border2); border-radius:6px; padding:4px 8px; font-size:11.5px; cursor:pointer; text-decoration:none; }
  .pill-btn:hover { background:var(--hover); border-color:var(--accent); }
  .pill-btn.due { border-color:var(--warn); color:#fde68a; }
  #moduleList { list-style:none; padding:0; margin:0; }
  #moduleList li { padding:8px 10px; border-radius:8px; cursor:pointer; font-size:13px; border:1px solid transparent; margin-bottom:4px; color:#cbd5e1; }
  #moduleList li:hover { background:var(--hover); }
  #moduleList li.active { background:var(--active); border-color:var(--accent); color:#fff; font-weight:600; }
  #controls { display:flex; flex-direction:column; gap:8px; }
  .ctrl { display:flex; flex-direction:column; gap:3px; font-size:12px; }
  .ctrl-top { display:flex; justify-content:space-between; color:var(--muted); }
  .ctrl-top strong { color:var(--ink); font-family:var(--mono); font-size:11.5px; }
  .ctrl input[type="range"] { width:100%; accent-color:var(--accent); }
  .ctrl select { background:var(--card); color:var(--ink); border:1px solid var(--border2); border-radius:6px; padding:5px 6px; font-size:12px; }
  .ctrl label.chk { display:flex; align-items:center; gap:7px; color:var(--ink); cursor:pointer; }
  #hud { background:var(--card); border:1px solid var(--border2); border-radius:8px; padding:10px; }
  #hudTitle { font-weight:600; font-size:12.5px; color:var(--accent); margin-bottom:5px; }
  #hudEq { font-size:12.5px; margin-bottom:7px; overflow-x:auto; }
  #hudRows { display:grid; grid-template-columns:auto 1fr; gap:3px 10px; font-size:11.5px; }
  #hudRows .k { color:var(--muted); }
  #hudRows .v { font-family:var(--mono); text-align:right; color:var(--ink); }
  #sideNote { font-size:12px; line-height:1.5; color:#c9d6e8; }
  #fileJumpWrap { display:none; flex-direction:column; gap:4px; border-top:1px solid var(--border); padding-top:8px; }
  #fileJumpWrap .lbl { font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:0.04em; }
  .file-jump { background:var(--card); border:1px solid var(--border); color:var(--ink); border-radius:6px; padding:6px 8px; text-align:left; font-family:var(--mono); font-size:11px; cursor:pointer; word-break:break-all; }
  .file-jump:hover { border-color:var(--accent); background:var(--hover); }
  #stage { position:relative; min-width:0; min-height:0; overflow:hidden; background:var(--bg); }
  #visualWrap { position:relative; width:100%; height:100%; display:flex; flex-direction:column; }
  #threeHost { position:relative; flex:1 1 auto; min-width:0; min-height:260px; overflow:hidden; }
  #threeHost canvas { display:block; width:100%; height:100%; touch-action:none; }
  #chart { position:absolute; right:12px; bottom:12px; width:320px; height:200px; background:rgba(14,23,38,0.94); border:1px solid var(--border2); border-radius:8px; pointer-events:none; }
  #chartLabel { position:absolute; right:16px; bottom:216px; font-size:11px; color:var(--muted); background:rgba(11,18,32,0.7); padding:1px 6px; border-radius:4px; pointer-events:none; }
  @media (max-width:600px) { #chart, #chartLabel { display:none; } }
  #stageHint { position:absolute; left:12px; bottom:10px; font-size:11px; color:var(--muted); background:rgba(11,18,32,0.65); padding:2px 7px; border-radius:4px; pointer-events:none; }
  #proseTray { flex:0 0 auto; max-height:46%; overflow-y:auto; background:#0d1626; border-top:1px solid var(--border2); padding:14px 24px 20px; }
  #proseTray.collapsed { max-height:36px; overflow:hidden; padding:6px 16px; }
  .tray-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; gap:10px; }
  .tray-head strong { font-size:12.5px; color:var(--accent); }
  .prose { max-width:74ch; font-size:14.5px; line-height:1.66; color:#d7e2f1; }
  .prose p { margin:0 0 11px; }
  .prose p:last-child { margin-bottom:0; }
  .prose code, .sr-card code, .fq-item code { font-family:var(--mono); font-size:0.87em; background:#16233a; color:#bae6fd; padding:1px 5px; border-radius:4px; }
  .tradeoff-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:10px; margin:12px 0; max-width:920px; }
  .to-card { background:var(--card); border:1px solid var(--border2); border-radius:8px; padding:10px 12px; font-size:13px; line-height:1.5; }
  .to-card h4 { margin:0 0 4px; color:var(--warn); font-size:13px; }
  #literatePane, #finalQuizPane { display:none; width:100%; height:100%; overflow-y:auto; padding:26px 34px 80px; background:var(--bg); }
  .lit-inner { max-width:960px; margin:0 auto; }
  .lit-intro { margin-bottom:24px; padding-bottom:16px; border-bottom:1px solid var(--border); }
  .lit-intro h2 { margin:0 0 6px; font-size:22px; }
  .file-section { margin:30px 0 42px; }
  .file-briefing { background:var(--panel); border:1px solid var(--border2); border-left:4px solid var(--accent); border-radius:10px; padding:16px 20px; margin-bottom:18px; }
  .file-briefing .file-path { font-family:var(--mono); font-size:13px; color:var(--accent); font-weight:700; margin-bottom:8px; word-break:break-all; }
  .file-briefing .brief-tag { display:inline-block; font-size:10.5px; text-transform:uppercase; color:var(--muted); background:var(--card); border:1px solid var(--border); padding:2px 6px; border-radius:4px; margin-bottom:8px; }
  .hunk-block { margin:22px 0 28px; }
  .why-now { font-size:11.5px; font-family:var(--mono); color:var(--ok); margin:0 0 6px; }
  .code-frame { margin:12px 0 14px; border:1px solid var(--border2); border-radius:9px; overflow:hidden; background:#080d17; }
  .code-bar { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; padding:7px 12px; background:var(--card); border-bottom:1px solid var(--border); font-family:var(--mono); font-size:11.5px; color:var(--muted); }
  .toggle-grp { display:flex; gap:4px; }
  .toggle-grp button { background:var(--bg); color:var(--muted); border:1px solid var(--border2); border-radius:5px; padding:3px 8px; font-size:11px; cursor:pointer; font-family:var(--mono); }
  .toggle-grp button.on { background:var(--active); border-color:var(--accent); color:#fff; }
  .code-lines { overflow-x:auto; padding:6px 0; font-family:var(--mono); font-size:12.2px; line-height:1.5; }
  .c-ln { white-space:pre; padding:0 14px; }
  .c-ln.d-add { background:rgba(61,220,132,0.13); color:#bbf7d0; }
  .c-ln.d-del { background:rgba(255,107,107,0.13); color:#fecaca; }
  .c-ln.d-hdr { background:rgba(127,209,255,0.11); color:#bae6fd; font-weight:600; }
  .c-ln.d-ctx { color:#cbd5e1; }
  .sr-card { background:#101b2e; border:1px solid var(--border2); border-radius:9px; padding:13px 15px; margin:14px 0; max-width:780px; }
  .sr-head { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-bottom:7px; font-size:11px; }
  .sr-badge { font-family:var(--mono); padding:2px 7px; border-radius:999px; background:var(--card); border:1px solid var(--border2); color:var(--accent); }
  .sr-badge.spiral { color:#fde68a; border-color:rgba(251,191,36,0.45); }
  .sr-q { font-size:13.5px; font-weight:600; margin-bottom:8px; line-height:1.45; }
  .sr-opts, .fq-opts { display:flex; flex-direction:column; gap:5px; }
  .sr-opts button, .fq-opts button { background:var(--hover); color:var(--ink); border:1px solid var(--border2); border-radius:6px; padding:7px 10px; text-align:left; font-size:12.8px; cursor:pointer; }
  .sr-opts button:hover:not(:disabled), .fq-opts button:hover:not(:disabled) { border-color:var(--accent); }
  .sr-opts button.correct, .fq-opts button.correct { border-color:var(--ok); background:rgba(61,220,132,0.16); }
  .sr-opts button.wrong, .fq-opts button.wrong { border-color:var(--bad); background:rgba(255,107,107,0.16); }
  .sr-feedback { margin-top:9px; padding-top:8px; border-top:1px dashed var(--border2); font-size:12.6px; color:#cbd5e1; line-height:1.5; }
  .ref-tag { display:inline-block; margin-top:4px; font-family:var(--mono); font-size:11px; color:var(--accent); }
  .rate-row { display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; align-items:center; }
  .rate-row span { font-size:11.5px; color:var(--muted); margin-right:4px; }
  .rate-btn { border-radius:5px; padding:4px 9px; font-size:11.5px; cursor:pointer; background:var(--card); color:var(--ink); border:1px solid var(--border2); }
  .rate-btn.r-again { border-color:var(--bad); color:#fecaca; }
  .rate-btn.r-hard { border-color:var(--warn); color:#fde68a; }
  .rate-btn.r-good { border-color:var(--accent); color:#bae6fd; }
  .rate-btn.r-easy { border-color:var(--ok); color:#bbf7d0; }
  .requeue-box { margin-top:28px; padding:16px 18px; background:#161f33; border:1px dashed var(--warn); border-radius:10px; }
  .requeue-box h3 { margin:0 0 6px; font-size:15px; color:#fde68a; }
  .fq-inner { max-width:780px; margin:0 auto; }
  .fq-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:baseline; gap:10px; margin-bottom:18px; border-bottom:1px solid var(--border); padding-bottom:12px; }
  .fq-head h2 { margin:0; font-size:22px; }
  .score-pill { font-family:var(--mono); font-size:13px; padding:4px 10px; border-radius:999px; background:var(--card); border:1px solid var(--accent); color:var(--accent); }
  .fq-item { background:var(--panel); border:1px solid var(--border2); border-radius:10px; padding:16px 18px; margin-bottom:16px; }
  .fq-q { font-size:14.5px; font-weight:600; margin-bottom:10px; line-height:1.5; }
  #srModal { display:none; position:fixed; inset:0; z-index:60; background:rgba(5,9,17,0.82); backdrop-filter:blur(4px); align-items:center; justify-content:center; padding:20px; }
  #srModal.open { display:flex; }
  .sr-modal-box { background:var(--panel); border:1px solid var(--border2); border-radius:12px; max-width:720px; width:100%; max-height:86vh; overflow-y:auto; padding:18px 20px; }
</style>
</head>
<body>
<div id="app">
  <aside id="sidebar">
    <div>
      <h1>__TITLE__</h1>
      <div class="sub">__SUBTITLE__</div>
    </div>
    <div class="side-links">
      <a class="pill-btn" href="tutorials.html">&larr; Tutorials</a>
      <button type="button" class="pill-btn" id="srOpenBtn">Review Due: 0</button>
      <button type="button" class="pill-btn" id="srResetBtn">Reset SR</button>
    </div>
    <ul id="moduleList"></ul>
    <div id="controls"></div>
    <div id="hud">
      <div id="hudTitle"></div>
      <div id="hudEq"></div>
      <div id="hudRows"></div>
    </div>
    <div id="sideNote"></div>
    <div id="fileJumpWrap">
      <div class="lbl">Reading Order</div>
      <div id="fileJumpList" style="display:flex;flex-direction:column;gap:4px;"></div>
    </div>
  </aside>
  <main id="stage">
    <div id="visualWrap">
      <div id="threeHost">
        <canvas id="chart" width="320" height="200"></canvas>
        <div id="chartLabel">2D analytical plot</div>
        <div id="stageHint">Drag: rotate | Wheel: zoom | Right-drag: pan</div>
      </div>
      <div id="proseTray">
        <div class="tray-head">
          <strong id="trayTitle">Narrative</strong>
          <button type="button" class="pill-btn" id="trayToggleBtn">Collapse</button>
        </div>
        <div id="trayBody"></div>
      </div>
    </div>
    <div id="literatePane"><div class="lit-inner" id="litInner"></div></div>
    <div id="finalQuizPane"><div class="fq-inner" id="fqInner"></div></div>
  </main>
</div>
<div id="srModal" role="dialog" aria-modal="true">
  <div class="sr-modal-box">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong style="font-size:15px;">Spaced Repetition Review Queue</strong>
      <button type="button" class="pill-btn" id="srCloseBtn">Close</button>
    </div>
    <div id="srModalBody"></div>
  </div>
</div>
<script id="tutorial-data" type="application/json">__DATA_JSON__</script>
<script type="module">
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const DATA = JSON.parse(document.getElementById('tutorial-data').textContent);
const SR_KEY = 'pr_tut_sr::__REPO_NAME__::__SLUG__';
const SR_INT = [0, 3600e3, 86400e3, 3*86400e3, 7*86400e3, 21*86400e3];
const EASY_INT = [0, 4*3600e3, 2*86400e3, 7*86400e3, 14*86400e3, 45*86400e3];

const threeHost = document.getElementById('threeHost');
const visualWrap = document.getElementById('visualWrap');
const literatePane = document.getElementById('literatePane');
const litInner = document.getElementById('litInner');
const finalQuizPane = document.getElementById('finalQuizPane');
const fqInner = document.getElementById('fqInner');
const chartEl = document.getElementById('chart');
const chartLabel = document.getElementById('chartLabel');
const chartCtx = chartEl.getContext('2d');
const proseTray = document.getElementById('proseTray');
const trayTitle = document.getElementById('trayTitle');
const trayBody = document.getElementById('trayBody');
const trayToggleBtn = document.getElementById('trayToggleBtn');
const listEl = document.getElementById('moduleList');
const controlsEl = document.getElementById('controls');
const hudEl = document.getElementById('hud');
const sideNote = document.getElementById('sideNote');
const fileJumpWrap = document.getElementById('fileJumpWrap');
const fileJumpList = document.getElementById('fileJumpList');
const srOpenBtn = document.getElementById('srOpenBtn');
const srResetBtn = document.getElementById('srResetBtn');
const srModal = document.getElementById('srModal');
const srModalBody = document.getElementById('srModalBody');
const srCloseBtn = document.getElementById('srCloseBtn');

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
threeHost.insertBefore(renderer.domElement, threeHost.firstChild);
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x0b1220);
const camera = new THREE.PerspectiveCamera(45, 16/9, 0.1, 200);
camera.position.set(8.5, 6.2, 11.2);
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.dampingFactor = 0.08;
controls.zoomSpeed = 0.8;
scene.add(new THREE.AmbientLight(0xffffff, 0.62));
const keyLight = new THREE.DirectionalLight(0xffffff, 0.92);
keyLight.position.set(8, 12, 9);
scene.add(keyLight);
const fillLight = new THREE.DirectionalLight(0x7fd1ff, 0.35);
fillLight.position.set(-9, 5, -7);
scene.add(fillLight);
const grid = new THREE.GridHelper(18, 18, 0x24344d, 0x131d31);
grid.position.y = -0.02;
scene.add(grid);
const content = new THREE.Group();
scene.add(content);

const KATEX_OPTS = {
  delimiters: [{ left: '$$', right: '$$', display: true }, { left: '$', right: '$', display: false }, { left: '\\(', right: '\\)', display: false }, { left: '\\[', right: '\\]', display: true }],
  throwOnError: false, strict: false
};
function renderMath(el) { if (el && typeof window.renderMathInElement === 'function') window.renderMathInElement(el, KATEX_OPTS); }
function disposeGroup(group) {
  group.traverse((obj) => {
    if (obj.geometry && obj.geometry.dispose) obj.geometry.dispose();
    if (obj.material) (Array.isArray(obj.material) ? obj.material : [obj.material]).forEach((m) => { if (!m) return; if (m.map && m.map.dispose) m.map.dispose(); if (m.dispose) m.dispose(); });
  });
  while (group.children.length) group.remove(group.children[0]);
}
function addArrowField(vectors, color = 0x7fd1ff) {
  const group = new THREE.Group();
  const rebuild = (vecs) => {
    disposeGroup(group);
    for (const v of vecs || []) {
      const len = v.len != null ? v.len : Math.max(v.dir.length(), 0.001);
      const dir = v.dir.clone();
      if (dir.lengthSq() < 1e-6) continue;
      dir.normalize();
      const mat = new THREE.MeshBasicMaterial({ color: v.color != null ? v.color : color });
      const shaft = new THREE.Mesh(new THREE.CylinderGeometry(0.035, 0.035, len, 8), mat);
      shaft.position.copy(v.origin).addScaledVector(dir, len / 2);
      shaft.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir);
      const head = new THREE.Mesh(new THREE.ConeGeometry(0.11, 0.28, 10), mat);
      head.position.copy(v.origin).addScaledVector(dir, len);
      head.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir);
      group.add(shaft, head);
    }
  };
  rebuild(vectors);
  group.setVectors = rebuild;
  return group;
}
function makeBox(w, h, d, color, x, y, z, opacity = 1) {
  const mat = new THREE.MeshStandardMaterial({ color, roughness: 0.42, metalness: 0.12, transparent: opacity < 1, opacity });
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
  mesh.position.set(x, y, z);
  return mesh;
}
function makeLabel(text, color = '#e6edf7', x = 0, y = 0, z = 0, scaleX = 2.6) {
  const cv = document.createElement('canvas'); cv.width = 512; cv.height = 96;
  const c = cv.getContext('2d');
  c.fillStyle = 'rgba(11,18,32,0.78)'; c.fillRect(0, 0, cv.width, cv.height);
  c.strokeStyle = 'rgba(127,209,255,0.35)'; c.lineWidth = 3; c.strokeRect(2, 2, cv.width - 4, cv.height - 4);
  c.fillStyle = color; c.font = '600 32px ui-monospace, SFMono-Regular, Menlo, monospace';
  c.textAlign = 'center'; c.textBaseline = 'middle'; c.fillText(String(text).slice(0, 26), cv.width / 2, cv.height / 2);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(cv), transparent: true }));
  sp.position.set(x, y, z); sp.scale.set(scaleX, scaleX * (96 / 512), 1); return sp;
}
function setHud(titleStr, latexEqStr, rows) {
  document.getElementById('hudTitle').textContent = titleStr;
  const eq = document.getElementById('hudEq'); eq.textContent = latexEqStr || ''; renderMath(eq);
  const rowsEl = document.getElementById('hudRows'); rowsEl.innerHTML = '';
  for (const r of rows || []) {
    const k = document.createElement('div'); k.className = 'k'; k.textContent = r.k;
    const v = document.createElement('div'); v.className = 'v'; v.textContent = r.v;
    rowsEl.appendChild(k); rowsEl.appendChild(v);
  }
}
function beginChart(label) {
  chartLabel.textContent = label || '2D analytical plot';
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  chartEl.width = 320 * dpr; chartEl.height = 200 * dpr;
  chartCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  chartCtx.fillStyle = '#0e1726'; chartCtx.fillRect(0, 0, 320, 200);
  return chartCtx;
}
function appendInlineCode(parent, line) {
  const parts = String(line).split(/(`[^`]+`)/g);
  for (const p of parts) {
    if (!p) continue;
    if (p.length >= 2 && p.startsWith('`') && p.endsWith('`')) {
      const code = document.createElement('code'); code.textContent = p.slice(1, -1); parent.appendChild(code);
    } else parent.appendChild(document.createTextNode(p));
  }
}
function renderProse(container, text) {
  const wrap = document.createElement('div'); wrap.className = 'prose';
  for (const blk of String(text || '').trim().split(/\n{2,}/)) {
    const clean = blk.trim(); if (!clean) continue;
    const p = document.createElement('p'); appendInlineCode(p, clean.replace(/\n+/g, ' ')); wrap.appendChild(p);
  }
  container.appendChild(wrap);
}

let srState = (() => { try { return JSON.parse(localStorage.getItem(SR_KEY) || '{}') || {}; } catch (_) { return {}; } })();
const srCatalog = new Map();
const requeueIds = [];
function saveSr() { try { localStorage.setItem(SR_KEY, JSON.stringify(srState)); } catch (_) {} }
function registerSr(c) { if (c && c.id) srCatalog.set(c.id, c); }
function getDue() {
  const now = Date.now(), due = [];
  for (const [id, c] of srCatalog.entries()) { const r = srState[id]; if (r && r.dueAt != null && r.dueAt <= now) due.push(c); }
  for (const id of requeueIds) { const c = srCatalog.get(id); if (c && !due.includes(c)) due.unshift(c); }
  return due;
}
function updateSrBtn() { const d = getDue().length; srOpenBtn.textContent = `Review Due: ${d}`; srOpenBtn.classList.toggle('due', d > 0); }
function rateSr(card, rating) {
  const now = Date.now(), prev = srState[card.id] || { box: 0, reps: 0 };
  let box = prev.box || 0, dueAt = now;
  if (rating === 'again') { box = 0; dueAt = now; if (!requeueIds.includes(card.id)) requeueIds.push(card.id); }
  else if (rating === 'hard') { box = Math.max(1, box); dueAt = now + 300e3; }
  else if (rating === 'good') { box = Math.min(5, box + 1); dueAt = now + SR_INT[box]; const i = requeueIds.indexOf(card.id); if (i >= 0) requeueIds.splice(i, 1); }
  else { box = Math.min(5, box + 2); dueAt = now + EASY_INT[box]; const i = requeueIds.indexOf(card.id); if (i >= 0) requeueIds.splice(i, 1); }
  srState[card.id] = { box, reps: (prev.reps || 0) + 1, lastRating: rating, dueAt };
  saveSr(); updateSrBtn(); refreshRequeueBox();
}
function buildSrCardEl(card, badge) {
  registerSr(card);
  const el = document.createElement('div'); el.className = 'sr-card';
  const head = document.createElement('div'); head.className = 'sr-head';
  const b1 = document.createElement('span'); b1.className = 'sr-badge'; b1.textContent = badge || 'Recall Check'; head.appendChild(b1);
  if (card.spiralFrom) { const b2 = document.createElement('span'); b2.className = 'sr-badge spiral'; b2.textContent = `Spiral | ${card.spiralFrom}`; head.appendChild(b2); }
  el.appendChild(head);
  const q = document.createElement('div'); q.className = 'sr-q'; appendInlineCode(q, card.q || ''); el.appendChild(q);
  const opts = document.createElement('div'); opts.className = 'sr-opts';
  const fb = document.createElement('div'); fb.className = 'sr-feedback'; fb.style.display = 'none';
  const ans = Number(card.answer ?? card.ans ?? 0), btns = [];
  (card.options || []).forEach((optText, i) => {
    const btn = document.createElement('button'); btn.type = 'button'; appendInlineCode(btn, optText);
    btn.addEventListener('click', () => {
      btns.forEach((b) => { b.disabled = true; });
      if (i === ans) btn.classList.add('correct'); else { btn.classList.add('wrong'); if (btns[ans]) btns[ans].classList.add('correct'); }
      fb.style.display = 'block'; fb.innerHTML = ''; appendInlineCode(fb, card.explain || '');
      if (card.ref) { const r = document.createElement('div'); r.className = 'ref-tag'; r.textContent = `Ref: ${card.ref}`; fb.appendChild(r); }
      const rrow = document.createElement('div'); rrow.className = 'rate-row';
      const lbl = document.createElement('span'); lbl.textContent = 'Confidence:'; rrow.appendChild(lbl);
      const stSpan = document.createElement('span'); stSpan.style.marginLeft = '6px';
      [['again','Again','r-again'],['hard','Hard','r-hard'],['good','Good','r-good'],['easy','Easy','r-easy']].forEach(([k,t,c]) => {
        const rb = document.createElement('button'); rb.type = 'button'; rb.className = `rate-btn ${c}`; rb.textContent = t;
        rb.addEventListener('click', () => { rateSr(card, k); stSpan.textContent = k === 'again' ? 'Queued before Final Quiz.' : `Saved (${t}).`; });
        rrow.appendChild(rb);
      });
      rrow.appendChild(stSpan); fb.appendChild(rrow);
    });
    btns.push(btn); opts.appendChild(btn);
  });
  el.appendChild(opts); el.appendChild(fb); return el;
}

(DATA.overview.srQuizzes || []).forEach(registerSr);
(DATA.edgeSrQuizzes || []).forEach(registerSr);
(DATA.files || []).forEach((f) => (f.srQuizzes || []).forEach(registerSr));

function buildCodeFrame(hunk) {
  const frame = document.createElement('div'); frame.className = 'code-frame';
  const bar = document.createElement('div'); bar.className = 'code-bar';
  const meta = document.createElement('span'); meta.textContent = `${hunk.file}  ${hunk.hunkHeader || ''}`;
  const tgrp = document.createElement('div'); tgrp.className = 'toggle-grp';
  const bDiff = document.createElement('button'); bDiff.type = 'button'; bDiff.textContent = 'Diff'; bDiff.className = 'on';
  const bClean = document.createElement('button'); bClean.type = 'button'; bClean.textContent = 'Clean Final';
  tgrp.appendChild(bDiff); tgrp.appendChild(bClean); bar.appendChild(meta); bar.appendChild(tgrp);
  const body = document.createElement('div'); body.className = 'code-lines';
  const renderLines = (mode) => {
    body.innerHTML = ''; bDiff.classList.toggle('on', mode === 'diff'); bClean.classList.toggle('on', mode === 'clean');
    for (const ln of (mode === 'diff' ? (hunk.diff || '') : (hunk.clean || '')).split('\n')) {
      const div = document.createElement('div'); div.className = 'c-ln';
      if (mode === 'diff') {
        if (ln.startsWith('@@') || ln.startsWith('diff ') || ln.startsWith('+++') || ln.startsWith('---')) div.classList.add('d-hdr');
        else if (ln.startsWith('+')) div.classList.add('d-add');
        else if (ln.startsWith('-')) div.classList.add('d-del');
        else div.classList.add('d-ctx');
      } else div.classList.add('d-ctx');
      div.textContent = ln; body.appendChild(div);
    }
  };
  bDiff.addEventListener('click', () => renderLines('diff'));
  bClean.addEventListener('click', () => renderLines('clean'));
  renderLines('diff'); frame.appendChild(bar); frame.appendChild(body); return frame;
}

let requeueMount = null;
function refreshRequeueBox() {
  if (!requeueMount) return;
  requeueMount.innerHTML = '';
  if (!requeueIds.length) { requeueMount.style.display = 'none'; return; }
  requeueMount.style.display = 'block';
  const h = document.createElement('h3'); h.textContent = `Re-Queue Checkpoints (${requeueIds.length} marked Again)`;
  requeueMount.appendChild(h);
  requeueIds.slice().forEach((id) => { const c = srCatalog.get(id); if (c) requeueMount.appendChild(buildSrCardEl(c, 'Re-Queue Recall')); });
}

let litBuilt = false;
function buildLiteratePane() {
  if (litBuilt) { refreshRequeueBox(); return; }
  litBuilt = true; litInner.innerHTML = ''; fileJumpList.innerHTML = '';
  const intro = document.createElement('div'); intro.className = 'lit-intro';
  const h2 = document.createElement('h2'); h2.textContent = 'Show Me the Code - Literate Code Diffs'; intro.appendChild(h2);
  renderProse(intro, 'Files and hunks are sequenced with implementation files first and tests last.');
  litInner.appendChild(intro);
  const files = DATA.files || [];
  files.forEach((fObj, fi) => {
    const secId = `file-sec-${fi}`, sec = document.createElement('section'); sec.className = 'file-section'; sec.id = secId;
    const jb = document.createElement('button'); jb.type = 'button'; jb.className = 'file-jump';
    jb.textContent = `${fi + 1}. ${fObj.file} (${(fObj.hunks || []).length} hunks)`;
    jb.addEventListener('click', () => { const t = document.getElementById(secId); if (t) t.scrollIntoView({ behavior: 'smooth', block: 'start' }); });
    fileJumpList.appendChild(jb);
    const brief = document.createElement('div'); brief.className = 'file-briefing';
    const btag = document.createElement('div'); btag.className = 'brief-tag'; btag.textContent = `Pre-File Briefing | File ${fi + 1} of ${files.length}`;
    const fp = document.createElement('div'); fp.className = 'file-path'; fp.textContent = fObj.file;
    brief.appendChild(btag); brief.appendChild(fp); renderProse(brief, fObj.briefing || ''); sec.appendChild(brief);
    const srByStep = new Map(), unplaced = [];
    for (const q of fObj.srQuizzes || []) {
      if (q.afterStepId) { if (!srByStep.has(q.afterStepId)) srByStep.set(q.afterStepId, []); srByStep.get(q.afterStepId).push(q); }
      else unplaced.push(q);
    }
    for (const h of fObj.hunks || []) {
      const hb = document.createElement('div'); hb.className = 'hunk-block'; const note = h.note || {};
      if (note.whyNow) { const wn = document.createElement('div'); wn.className = 'why-now'; wn.textContent = `Why now: ${note.whyNow}`; hb.appendChild(wn); }
      if (note.beforeProse) renderProse(hb, note.beforeProse);
      hb.appendChild(buildCodeFrame(h));
      if (note.afterProse) renderProse(hb, note.afterProse);
      (srByStep.get(h.id) || []).forEach((sq) => hb.appendChild(buildSrCardEl(sq, 'Spaced Recall')));
      sec.appendChild(hb);
    }
    unplaced.forEach((sq) => sec.appendChild(buildSrCardEl(sq, 'File Boundary Recall')));
    litInner.appendChild(sec);
  });
  requeueMount = document.createElement('div'); requeueMount.className = 'requeue-box'; requeueMount.style.display = 'none';
  litInner.appendChild(requeueMount); refreshRequeueBox();
}

let fqBuilt = false;
function buildFinalQuizPane() {
  if (fqBuilt) return;
  fqBuilt = true; fqInner.innerHTML = '';
  const items = DATA.finalQuiz || []; let score = 0; const done = new Set();
  const head = document.createElement('div'); head.className = 'fq-head';
  const h2 = document.createElement('h2'); h2.textContent = 'Final Quiz - 5 Questions (Medium Difficulty)';
  const sc = document.createElement('span'); sc.className = 'score-pill'; sc.textContent = `Score: 0 / ${items.length}`;
  head.appendChild(h2); head.appendChild(sc); fqInner.appendChild(head);
  items.forEach((item, qi) => {
    const srCard = { id: `final-q-${qi + 1}`, q: item.q, options: item.options, answer: item.answer, explain: item.explain, ref: item.ref };
    registerSr(srCard);
    const box = document.createElement('div'); box.className = 'fq-item';
    const q = document.createElement('div'); q.className = 'fq-q'; appendInlineCode(q, `${qi + 1}. ${item.q}`); box.appendChild(q);
    const opts = document.createElement('div'); opts.className = 'fq-opts';
    const fb = document.createElement('div'); fb.className = 'sr-feedback'; fb.style.display = 'none';
    const ans = Number(item.answer ?? item.ans ?? 0), btns = [];
    (item.options || []).forEach((oTxt, oi) => {
      const b = document.createElement('button'); b.type = 'button'; appendInlineCode(b, oTxt);
      b.addEventListener('click', () => {
        if (done.has(qi)) return; done.add(qi); btns.forEach((x) => { x.disabled = true; });
        const ok = oi === ans;
        if (ok) { b.classList.add('correct'); score++; } else { b.classList.add('wrong'); if (btns[ans]) btns[ans].classList.add('correct'); rateSr(srCard, 'again'); }
        sc.textContent = `Score: ${score} / ${items.length}`; fb.style.display = 'block'; fb.innerHTML = '';
        appendInlineCode(fb, (ok ? '' : 'Added to SR Review queue. ') + (item.explain || ''));
        if (item.ref) { const r = document.createElement('div'); r.className = 'ref-tag'; r.textContent = `Ref: ${item.ref}`; fb.appendChild(r); }
      });
      btns.push(b); opts.appendChild(b);
    });
    box.appendChild(opts); box.appendChild(fb); fqInner.appendChild(box);
  });
}

const edgeMap = DATA.overview.edgeCases || {};
const edgeKeys = Object.keys(edgeMap);
const commitLabel = DATA.commitSha || '__COMMIT_SHA__';

const modules = [
  {
    id: 'background', title: '1. System Background', kind: 'visual', trayDefaultOpen: true, trayLabel: `System Background (Before ${commitLabel})`,
    controls: [
      { id: 'waveCount', label: 'Pipeline stages', type: 'range', min: 2, max: 6, step: 1, value: Math.min(Math.max((DATA.files || []).length + 2, 3), 6) },
      { id: 'failWave', label: 'Fail at stage (0 = none)', type: 'range', min: 0, max: 6, step: 1, value: 3 }
    ],
    build() { camera.position.set(7.5, 5.5, 9.5); controls.target.set(0, 0.8, 0); this.refs = { group: new THREE.Group(), arrow: addArrowField([], 0xff6b6b) }; content.add(this.refs.group, this.refs.arrow); },
    update() {
      const n = this.state.waveCount, failAt = Math.min(this.state.failWave, n); disposeGroup(this.refs.group);
      this.refs.group.add(makeBox(n * 2.1 + 1, 0.25, 2.2, 0x1b2c47, 0, 0.12, 0));
      this.refs.group.add(makeLabel('change scope (before)', '#8fa3bf', 0, 0.3, 1.85, 4.0));
      for (let i = 1; i <= n; i++) {
        const x = (i - (n + 1) / 2) * 2.0, failed = failAt > 0 && i === failAt, skipped = failAt > 0 && i > failAt;
        this.refs.group.add(makeBox(1.25, failed ? 1.45 : 1.0, 1.25, failed ? 0xff6b6b : (skipped ? 0x334155 : 0x7fd1ff), x, failed ? 0.98 : 0.75, 0, skipped ? 0.55 : 1));
        this.refs.group.add(makeLabel(`step-${i}`, failed ? '#fecaca' : '#e6edf7', x, failed ? 2.0 : 1.55, 0, 1.6));
      }
      if (failAt > 1) {
        const fx = (failAt - (n + 1) / 2) * 2.0, sx = (1 - (n + 1) / 2) * 2.0;
        this.refs.arrow.setVectors([{ origin: new THREE.Vector3(fx, 2.15, 0), dir: new THREE.Vector3(sx - fx, 0, 0), len: Math.abs(fx - sx), color: 0xff6b6b }]);
      } else this.refs.arrow.setVectors([]);
      const lost = failAt > 0 ? (failAt - 1) : 0, tot = n + lost;
      const ctx = beginChart('Rework cost on failure');
      ctx.strokeStyle = '#24344d'; ctx.strokeRect(26, 22, 272, 140);
      for (let i = 1; i <= n; i++) {
        const bw = 240 / n - 8, bx = 36 + (i - 1) * (240 / n);
        ctx.fillStyle = (failAt > 0 && i < failAt) ? '#f59e0b' : (failAt === i ? '#ff6b6b' : '#7fd1ff');
        ctx.fillRect(bx, 84, bw, 68);
        if (failAt > 0 && i < failAt) { ctx.fillStyle = 'rgba(255,107,107,0.45)'; ctx.fillRect(bx, 40, bw, 44); }
        ctx.fillStyle = '#8fa3bf'; ctx.font = '10px monospace'; ctx.fillText(`S${i}`, bx + 4, 178);
      }
      ctx.fillStyle = '#e6edf7'; ctx.font = '11px monospace';
      ctx.fillText(failAt > 0 ? `S${failAt} fails -> re-run S1..S${Math.max(failAt - 1, 1)}` : 'No failure (clean run)', 26, 16);
      setHud(`Before ${commitLabel}`, '$T_{\\text{old}} = \\sum t_i + T_{\\text{redo}}$', [{ k: 'stages', v: String(n) }, { k: 're-run lost', v: `${lost.toFixed(1)}u` }, { k: 'total time', v: `${tot.toFixed(1)}u` }, { k: 'files', v: String((DATA.files || []).length) }]);
      trayBody.innerHTML = ''; renderProse(trayBody, DATA.overview.backgroundProse || '');
      if (DATA.overview.srQuizzes && DATA.overview.srQuizzes[0]) trayBody.appendChild(buildSrCardEl(DATA.overview.srQuizzes[0], 'Background Recall'));
    }
  },
  {
    id: 'intuition', title: '2. Intuition & Trade-Offs', kind: 'visual', trayDefaultOpen: true, trayLabel: 'Intuition & Architectural Trade-Offs',
    controls: [
      { id: 'focusIdx', label: 'Focus file index (0 = all)', type: 'range', min: 0, max: Math.max((DATA.files || []).length, 1), step: 1, value: 0 },
      { id: 'costMult', label: 'Complexity multiplier', type: 'range', min: 2, max: 6, step: 1, value: 4 }
    ],
    build() { camera.position.set(7.8, 5.8, 9.6); controls.target.set(0, 1.2, 0); this.refs = { group: new THREE.Group() }; content.add(this.refs.group); },
    update() {
      const st = this.state, files = DATA.files || []; disposeGroup(this.refs.group);
      const colors = [0x7fd1ff, 0x3ddc84, 0xfbbf24, 0xa78bfa, 0xfb7185, 0x2dd4bf];
      const shown = files.slice(0, 6);
      const span = Math.max((shown.length - 1) * 2.4, 2.4);
      shown.forEach((fObj, idx) => {
        const x = shown.length === 1 ? 0 : (idx * 2.4 - span / 2);
        const h = Math.min(1.4 + (fObj.hunks || []).length * 0.25, 3.6);
        const on = st.focusIdx === 0 || st.focusIdx === idx + 1;
        this.refs.group.add(makeBox(1.6, h, 1.6, colors[idx % colors.length], x, h / 2, 0, on ? 0.95 : 0.25));
        const shortName = String(fObj.file || '').split('/').pop();
        this.refs.group.add(makeLabel(shortName, on ? '#ffffff' : '#64748b', x, h + 0.55, 0, 2.3));
      });
      this.refs.group.add(makeBox(Math.max(span + 3.2, 5.2), 0.24, 3.0, 0x16233a, 0, -0.1, 0));
      const totalHunks = files.reduce((a, f) => a + (f.hunks || []).length, 0);
      const m = st.costMult, beforeC = totalHunks * m, afterC = totalHunks * (m * 0.45), maxC = Math.max(beforeC, afterC, 1);
      const ctx = beginChart('Change footprint'); ctx.fillStyle = '#e6edf7'; ctx.font = '11px monospace'; ctx.fillText(`Hunks across ${files.length} file(s)`, 20, 18);
      ctx.fillStyle = '#ff6b6b'; const bw = (beforeC / maxC) * 195; ctx.fillRect(102, 52, bw, 32);
      ctx.fillStyle = '#cbd5e1'; ctx.fillText('Unstructured', 12, 72); ctx.fillText(`${beforeC.toFixed(0)}`, 108 + Math.min(bw, 165), 72);
      ctx.fillStyle = '#3ddc84'; const aw = (afterC / maxC) * 195; ctx.fillRect(102, 112, aw, 32);
      ctx.fillStyle = '#cbd5e1'; ctx.fillText('Refactored', 12, 132); ctx.fillText(`${afterC.toFixed(0)}`, 108 + aw, 132);
      setHud('Architecture Overview', '$H = \\sum h_i$', [{ k: 'files', v: String(files.length) }, { k: 'hunks', v: String(totalHunks) }, { k: 'focus', v: st.focusIdx === 0 ? 'all' : String(st.focusIdx) }]);
      trayBody.innerHTML = ''; renderProse(trayBody, DATA.overview.intuitionProse || '');
      if ((DATA.overview.alternatives || []).length) {
        const g = document.createElement('div'); g.className = 'tradeoff-grid';
        for (const alt of DATA.overview.alternatives) {
          const c = document.createElement('div'); c.className = 'to-card';
          const h = document.createElement('h4'); h.textContent = `Rejected: ${alt.name}`; c.appendChild(h);
          const p = document.createElement('div'); appendInlineCode(p, alt.whyNot || ''); c.appendChild(p); g.appendChild(c);
        }
        trayBody.appendChild(g);
      }
      if (DATA.overview.srQuizzes && DATA.overview.srQuizzes[1]) trayBody.appendChild(buildSrCardEl(DATA.overview.srQuizzes[1], 'Intuition Recall'));
    }
  },
  { id: 'walkthrough', title: '3. Show Me the Code', kind: 'literate' },
  {
    id: 'edge_cases', title: '4. Edge Cases & Recovery', kind: 'visual', trayDefaultOpen: true, trayLabel: 'Failure Scenario & Recovery Path',
    controls: edgeKeys.length ? [{ id: 'scenario', label: 'Scenario', type: 'select', value: edgeKeys[0], options: edgeKeys.map((k) => ({ value: k, label: (edgeMap[k] && edgeMap[k].title) || k })) }] : [],
    build() { camera.position.set(7.5, 5.2, 10.0); controls.target.set(0, 1.0, 0); this.refs = { group: new THREE.Group(), arrows: addArrowField([], 0xfbbf24) }; content.add(this.refs.group, this.refs.arrows); },
    update() {
      const id = this.state.scenario || edgeKeys[0] || 'default'; disposeGroup(this.refs.group);
      const entry = edgeMap[id] || { title: id, invariant: '', prose: '' };
      const keys = edgeKeys.length ? edgeKeys : [id], arrows = [];
      this.refs.group.add(makeBox(1.5, 0.9, 1.5, 0x7fd1ff, -3.5, 0.9, 0)); this.refs.group.add(makeLabel('trigger', '#7fd1ff', -3.5, 1.8, 0, 1.8));
      const mid = (keys.length - 1) / 2;
      keys.forEach((k, idx) => {
        const z = (idx - mid) * 1.8, on = k === id;
        this.refs.group.add(makeBox(1.4, 0.75, 1.1, on ? 0xfbbf24 : 0x1e2a3d, 0.2, 0.75, z, on ? 0.98 : 0.45));
        this.refs.group.add(makeBox(1.4, 0.75, 1.1, on ? 0x3ddc84 : 0x16233a, 3.6, 0.75, z, on ? 0.98 : 0.4));
        if (on) {
          this.refs.group.add(makeLabel(entry.short || k, '#fde68a', 0.2, 1.55, z, 2.5));
          this.refs.group.add(makeLabel('safe exit', '#3ddc84', 3.6, 1.55, z, 2.0));
          arrows.push({ origin: new THREE.Vector3(-2.6, 0.85, 0), dir: new THREE.Vector3(2.1, 0, z), len: Math.hypot(2.1, z), color: 0xfbbf24 });
          arrows.push({ origin: new THREE.Vector3(1.0, 0.75, z), dir: new THREE.Vector3(1, 0, 0), len: 1.8, color: 0x3ddc84 });
        }
      });
      this.refs.arrows.setVectors(arrows);
      const ctx = beginChart('Recovery state flow');
      [['Trigger','#7fd1ff',14],['Guard','#fbbf24',114],['Recovered','#3ddc84',214]].forEach(([t,c,bx]) => { ctx.strokeStyle = c; ctx.lineWidth = 2; ctx.strokeRect(bx, 72, 92, 46); ctx.fillStyle = c; ctx.font = 'bold 11px monospace'; ctx.fillText(t, bx + 14, 99); });
      ctx.fillStyle = '#cbd5e1'; ctx.font = '10.5px monospace'; ctx.fillText(String(entry.title || id).slice(0, 36), 14, 28); ctx.fillText(String(entry.invariant || '').slice(0, 38), 14, 152);
      setHud(entry.title || id, '', [{ k: 'scenario', v: id }, { k: 'invariant', v: entry.invariant || 'handled' }]);
      trayBody.innerHTML = ''; renderProse(trayBody, entry.prose || '');
      if (DATA.edgeSrQuizzes && DATA.edgeSrQuizzes[0]) trayBody.appendChild(buildSrCardEl(DATA.edgeSrQuizzes[0], 'Edge-Case Spiral Recall'));
    }
  },
  { id: 'final_quiz', title: '5. Final Quiz (5 Medium)', kind: 'quiz' }
];

let activeMod = null;
function buildControls(mod) {
  controlsEl.innerHTML = ''; const list = mod.controls || []; controlsEl.style.display = list.length ? 'flex' : 'none';
  for (const c of list) {
    const wrap = document.createElement('div'); wrap.className = 'ctrl';
    if (c.type === 'range') {
      const top = document.createElement('div'); top.className = 'ctrl-top';
      const lbl = document.createElement('span'); lbl.textContent = c.label;
      const val = document.createElement('strong'); val.textContent = String(mod.state[c.id]);
      top.appendChild(lbl); top.appendChild(val);
      const inp = document.createElement('input'); inp.type = 'range'; inp.min = c.min; inp.max = c.max; inp.step = c.step; inp.value = mod.state[c.id];
      inp.addEventListener('input', () => { mod.state[c.id] = parseFloat(inp.value); val.textContent = String(mod.state[c.id]); mod.update(); });
      wrap.appendChild(top); wrap.appendChild(inp);
    } else if (c.type === 'select') {
      const top = document.createElement('div'); top.className = 'ctrl-top'; const lbl = document.createElement('span'); lbl.textContent = c.label; top.appendChild(lbl);
      const sel = document.createElement('select');
      for (const o of c.options) { const opt = document.createElement('option'); opt.value = o.value; opt.textContent = o.label; sel.appendChild(opt); }
      sel.value = mod.state[c.id]; sel.addEventListener('change', () => { mod.state[c.id] = sel.value; mod.update(); });
      wrap.appendChild(top); wrap.appendChild(sel);
    } else if (c.type === 'check') {
      const lbl = document.createElement('label'); lbl.className = 'chk';
      const inp = document.createElement('input'); inp.type = 'checkbox'; inp.checked = !!mod.state[c.id];
      inp.addEventListener('change', () => { mod.state[c.id] = inp.checked; mod.update(); });
      const txt = document.createElement('span'); txt.textContent = c.label;
      lbl.appendChild(inp); lbl.appendChild(txt); wrap.appendChild(lbl);
    }
    controlsEl.appendChild(wrap);
  }
}
function resize() { const w = Math.max(threeHost.clientWidth, 1), h = Math.max(threeHost.clientHeight, 1); renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix(); }
function setTrayOpen(open) { proseTray.classList.toggle('collapsed', !open); trayToggleBtn.textContent = open ? 'Collapse' : 'Expand'; setTimeout(resize, 20); }
trayToggleBtn.addEventListener('click', () => setTrayOpen(proseTray.classList.contains('collapsed')));

function loadModule(mod) {
  activeMod = mod;
  listEl.querySelectorAll('li').forEach((li) => li.classList.toggle('active', li.dataset.id === mod.id));
  if (mod.kind === 'literate') {
    visualWrap.style.display = 'none'; finalQuizPane.style.display = 'none'; literatePane.style.display = 'block';
    hudEl.style.display = 'none'; controlsEl.style.display = 'none'; fileJumpWrap.style.display = 'flex';
    sideNote.textContent = 'Reading order: implementation files first, tests last.';
    buildLiteratePane(); return;
  }
  if (mod.kind === 'quiz') {
    visualWrap.style.display = 'none'; literatePane.style.display = 'none'; finalQuizPane.style.display = 'block';
    hudEl.style.display = 'none'; controlsEl.style.display = 'none'; fileJumpWrap.style.display = 'none';
    sideNote.textContent = `5 medium-difficulty synthesis questions grounded in ${commitLabel}.`;
    buildFinalQuizPane(); return;
  }
  literatePane.style.display = 'none'; finalQuizPane.style.display = 'none'; visualWrap.style.display = 'flex';
  hudEl.style.display = 'block'; fileJumpWrap.style.display = 'none'; sideNote.textContent = '';
  trayTitle.textContent = mod.trayLabel || mod.title; setTrayOpen(Boolean(mod.trayDefaultOpen));
  disposeGroup(content); mod.state = mod.state || {};
  for (const c of mod.controls || []) { if (!(c.id in mod.state)) mod.state[c.id] = c.value; }
  resize(); mod.build(); buildControls(mod); mod.update();
}
for (const mod of modules) { const li = document.createElement('li'); li.textContent = mod.title; li.dataset.id = mod.id; li.addEventListener('click', () => loadModule(mod)); listEl.appendChild(li); }
srOpenBtn.addEventListener('click', () => {
  srModalBody.innerHTML = ''; const due = getDue();
  if (!due.length) { const p = document.createElement('div'); p.className = 'prose'; p.textContent = 'No cards due right now.'; srModalBody.appendChild(p); }
  else due.forEach((c) => srModalBody.appendChild(buildSrCardEl(c, 'Due Review')));
  srModal.classList.add('open');
});
srCloseBtn.addEventListener('click', () => srModal.classList.remove('open'));
srModal.addEventListener('click', (e) => { if (e.target === srModal) srModal.classList.remove('open'); });
srResetBtn.addEventListener('click', () => { srState = {}; requeueIds.length = 0; saveSr(); updateSrBtn(); refreshRequeueBox(); });
updateSrBtn();
window.addEventListener('resize', resize);
if (typeof ResizeObserver === 'function') new ResizeObserver(resize).observe(threeHost);
loadModule(modules[0]);
let last = performance.now();
function animate(now) {
  const dt = Math.min(((now || performance.now()) - last) / 1000, 0.05); last = now || performance.now();
  if (visualWrap.style.display !== 'none') { if (activeMod && activeMod.tick) activeMod.tick(dt); controls.update(); renderer.render(scene, camera); }
  requestAnimationFrame(animate);
}
requestAnimationFrame(animate);
</script>
</body>
</html>
"""

def run_git(repo_dir: Path, args):
    return subprocess.check_output(
        ["git", *args], cwd=str(repo_dir), text=True, stderr=subprocess.STDOUT
    )

def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "tutorial"

def resolve_ref(repo_dir: Path, ref: str) -> tuple[str, str]:
    """Return (commit_sha_short, commit_range) for a SHA, range A..B, or pr:<num>."""
    if ref.startswith("pr:"):
        pr_num = ref.split(":", 1)[1].strip()
        sha = subprocess.check_output(
            ["gh", "pr", "view", pr_num, "--json", "headRefOid", "-q", ".headRefOid"],
            cwd=str(repo_dir), text=True
        ).strip()[:7]
        return sha, f"pr:{pr_num}"
    if ".." in ref:
        right = ref.split("..", 1)[1].strip() or "HEAD"
        sha = run_git(repo_dir, ["rev-parse", "--short", right]).strip()
        return sha, ref
    sha = run_git(repo_dir, ["rev-parse", "--short", ref]).strip()
    return sha, f"{sha}~1..{sha}"

def _hunk_order_key(file_path, text):
    low = file_path.lower()
    if "test_" in low or low.startswith("tests/") or "/tests/" in low:
        return (50, 0)
    if low.endswith((".md", ".txt", ".json", ".yml", ".yaml")):
        return (40, 0)
    return (10, 0)

def _split_large_hunk(lines, max_lines=110):
    if len(lines) <= max_lines:
        return [lines]
    parts, cur = [], []
    for ln in lines:
        if len(cur) >= 45 and re.match(r"^[+ ]?(?:class |def |async def )", ln):
            parts.append(cur)
            cur = []
        cur.append(ln)
        if len(cur) >= max_lines:
            parts.append(cur)
            cur = []
    if cur:
        parts.append(cur)
    return parts

def extract_files_and_hunks(diff_text):
    raw_hunks, cur_file, cur_hdr, cur_lines = [], "", "", []

    def flush():
        if not cur_file or not cur_lines:
            return
        parts = _split_large_hunk(cur_lines)
        for pi, part in enumerate(parts, start=1):
            hdr = cur_hdr if len(parts) == 1 else f"{cur_hdr} (part {pi}/{len(parts)})"
            diff_str = "\n".join(part)
            clean_lines = [
                ln[1:] if ln.startswith(("+", " ")) else ln
                for ln in part
                if not ln.startswith(("@@", "diff ", "+++", "---", "index ", "-"))
            ]
            raw_hunks.append({
                "file": cur_file,
                "hunkHeader": hdr,
                "diff": diff_str,
                "clean": "\n".join(clean_lines),
                "_key": _hunk_order_key(cur_file, diff_str),
            })

    for ln in diff_text.splitlines():
        if ln.startswith("diff --git "):
            flush()
            cur_lines, cur_hdr = [], ""
            m = re.search(r" b/(.+)$", ln)
            cur_file = m.group(1).strip() if m else ""
        elif ln.startswith("@@ "):
            flush()
            cur_hdr = ln
            cur_lines = [ln]
        elif ln.startswith(("index ", "--- ", "+++ ", "new file mode ")):
            continue
        elif cur_hdr:
            cur_lines.append(ln)
    flush()
    raw_hunks.sort(key=lambda h: (h["_key"][0], h["file"], h["_key"][1]))

    files_ordered, by_file, hid = [], {}, 1
    for rh in raw_hunks:
        fp = rh.pop("file")
        rh.pop("_key", None)
        rh["file"] = fp
        rh["id"] = f"hunk-{hid}"
        hid += 1
        if fp not in by_file:
            by_file[fp] = {"file": fp, "hunks": [], "briefing": "", "srQuizzes": []}
            files_ordered.append(by_file[fp])
        by_file[fp]["hunks"].append(rh)
    return files_ordered

def extract_json_obj(raw):
    txt = re.sub(r"<think>.*?</think>", "", raw.strip(), flags=re.S | re.I)
    txt = re.sub(r"^```(?:json)?\s*", "", txt.strip())
    txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    s = txt.find("{")
    if s < 0:
        raise ValueError(f"No JSON object ({len(txt)} chars)")
    depth, in_s, esc = 0, False, False
    for i in range(s, len(txt)):
        ch = txt[i]
        if in_s:
            esc = (not esc and ch == "\\")
            if ch == '"' and not esc:
                in_s = False
        elif ch == '"':
            in_s = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(txt[s : i + 1])
    raise ValueError("Unclosed JSON object")

def stream_json_raw(sys_p, usr_p, no_think=True):
    hdr = {"Content-Type": "application/json"}
    if API_KEY:
        hdr["Authorization"] = f"Bearer {API_KEY}"
    msgs = [{"role": "system", "content": sys_p},
            {"role": "user", "content": usr_p}]
    if OLLAMA_NO_THINK:
        url = re.sub(r"/v1/?$", "", BASE_URL) + "/api/chat"
        body = {"model": MODEL, "messages": msgs, "format": "json",
                "stream": True,
                "options": {"temperature": 0.2, "num_predict": MAX_TOKENS}}
        if no_think:
            body["think"] = False
        req = urllib.request.Request(url, json.dumps(body).encode(), hdr)
        out, n, t0, dr = [], 0, time.time(), None
        with urllib.request.urlopen(req, timeout=600) as r:
            for raw in r:
                ln = raw.decode("utf-8", "replace").strip()
                if not ln:
                    continue
                obj = json.loads(ln)
                pc = (obj.get("message") or {}).get("content") or ""
                if pc:
                    out.append(pc)
                    n += 1
                    if n % 100 == 0:
                        print(f"    [{n} tok, {n/(time.time()-t0):.1f}/s]", flush=True)
                if obj.get("done"):
                    dr = obj.get("done_reason")
                    break
        if dr == "length":
            raise RuntimeError(f"Truncated at {MAX_TOKENS}")
        return "".join(out)
    url = (BASE_URL if BASE_URL.endswith("/v1") else BASE_URL + "/v1")
    body = {"model": MODEL, "messages": msgs, "temperature": 0.2,
            "max_tokens": MAX_TOKENS, "stream": True}
    if USE_REASONING:
        body["reasoning_effort"] = "low"
        body["reasoning_budget_tokens"] = 128
    req = urllib.request.Request(url + "/chat/completions",
                                 json.dumps(body).encode(), hdr)
    out, n, t0, fr = [], 0, time.time(), None
    with urllib.request.urlopen(req, timeout=600) as r:
        for raw in r:
            ln = raw.decode("utf-8", "replace").strip()
            if not ln.startswith("data: "):
                continue
            if ln[6:] == "[DONE]":
                break
            c0 = json.loads(ln[6:]).get("choices", [{}])[0]
            fr = c0.get("finish_reason") or fr
            pc = c0.get("delta", {}).get("content") or ""
            if pc:
                out.append(pc)
                n += 1
                if n % 100 == 0:
                    print(f"    [{n} tok, {n/(time.time()-t0):.1f}/s]", flush=True)
    if fr == "length":
        raise RuntimeError(f"Truncated at {MAX_TOKENS}")
    return "".join(out)

SYS_JSON = (
    "You are a staff engineer writing a literate code diff tutorial. "
    "Use clear narrative prose grounded strictly in the git diff. "
    "Return ONLY valid JSON matching the schema. No markdown fences."
)

def call_cached_json(cache_dir: Path, name, prompt, validator):
    cache_dir.mkdir(parents=True, exist_ok=True)
    cf = cache_dir / f"{name}.json"
    if cf.exists():
        obj = json.loads(cf.read_text(encoding="utf-8"))
        validator(obj)
        print(f"  [{name}] SKIP (cached)", flush=True)
        return obj
    err = ""
    for k in range(1, 6):
        print(f"  [{name}] attempt {k}/5...", flush=True)
        t0 = time.time()
        try:
            extra = f"\n\n[FIX]: {err}" if err else ""
            obj = extract_json_obj(stream_json_raw(SYS_JSON, prompt + extra))
            validator(obj)
            cf.write_text(json.dumps(obj, indent=2), encoding="utf-8")
            print(f"  [{name}] PASS ({time.time()-t0:.1f}s)", flush=True)
            return obj
        except Exception as exc:
            err = str(exc)
            print(f"  [{name}] FAIL ({time.time()-t0:.1f}s): {err}", flush=True)
    raise RuntimeError(f"{name} failed: {err}")

def _check_quiz_list(items, exact=None, min_n=1):
    if not isinstance(items, list):
        raise ValueError("Quiz must be list")
    if exact is not None and len(items) != exact:
        raise ValueError(f"Need {exact} items, got {len(items)}")
    if len(items) < min_n:
        raise ValueError(f"Need >= {min_n} items")
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise ValueError(f"Item {i} must be an object, got {type(it).__name__}")
        for target, aliases in (
            ("q", ("question", "prompt", "text", "stem", "query", "questionText")),
            ("options", ("choices", "opts", "answers")),
            ("answer", ("ans", "correct", "correctIndex", "correct_index", "answerIndex", "answer_index")),
            ("explain", ("explanation", "rationale", "reason")),
            ("ref", ("reference", "source", "location", "hunk")),
        ):
            if target not in it:
                for a in aliases:
                    if a in it:
                        it[target] = it.pop(a)
                        break
        for k in ("q", "options", "answer", "explain", "ref"):
            if k not in it:
                raise ValueError(
                    f"Item {i} missing '{k}' (got keys: {sorted(it.keys())}). "
                    f"Required keys: q, options, answer, explain, ref."
                )
        if not isinstance(it["options"], list) or len(it["options"]) != 4:
            raise ValueError(f"Item {i} needs 4 options, got {it.get('options')!r}")
        if isinstance(it["answer"], str) and it["answer"].strip().isdigit():
            it["answer"] = int(it["answer"].strip())
        if not isinstance(it["answer"], int) or not (0 <= it["answer"] <= 3):
            raise ValueError(f"Item {i} answer must be 0..3, got {it.get('answer')!r}")

def atomic_write_644(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False
    ) as tf:
        tf.write(text)
        tmp = tf.name
    os.chmod(tmp, 0o644)
    os.replace(tmp, str(path))

def verify_html(ht: str):
    if not ht.startswith("<!DOCTYPE html>"):
        raise AssertionError("Bad DOCTYPE")
    jm = re.search(
        r'<script id="tutorial-data" type="application/json">(.*?)</script>',
        ht, re.S,
    )
    if not jm:
        raise AssertionError("Missing tutorial-data")
    p = json.loads(jm.group(1))
    if len(p.get("finalQuiz", [])) != 5:
        raise AssertionError("finalQuiz must have 5 items")
    sm = re.search(r'<script type="module">(.*?)</script>', ht, re.S)
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", encoding="utf-8") as f:
        f.write(sm.group(1))
        f.flush()
        r = subprocess.run(["node", "--check", f.name],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError(r.stderr.strip())

def update_tutorials_toc(docs_dir: Path, toc_html: Path):
    items = []
    for f in sorted(docs_dir.glob("*.html"), reverse=True):
        if f.name.lower() in {"index.html", "tutorials.html"}:
            continue
        raw = f.read_text("utf-8", errors="ignore")
        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
        t = html_lib.unescape(re.sub(r"\s+", " ", m.group(1))) if m else f.stem
        dm = re.match(r"^(\d{4}-\d{2}-\d{2})-", f.name)
        dt = dm.group(1) if dm else str(datetime.date.today())
        items.append((dt, f.name, t.strip()))
    rows = "\n".join(
        f'<li><a href="{html_lib.escape(fn)}">'
        f'<span>{dt}</span> <strong>{html_lib.escape(ti)}</strong> '
        f'<small>{html_lib.escape(fn)}</small></a></li>'
        for dt, fn, ti in items
    )
    toc = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"/>'
        '<meta name="viewport" content="width=device-width,initial-scale=1"/>'
        '<title>Code Change Tutorials</title><style>'
        'body{margin:0;padding:36px 20px;background:#0b1220;color:#e6edf7;'
        'font-family:system-ui,sans-serif;}a{color:#7fd1ff;}'
        'li{margin:10px 0;padding:12px;background:#111a2b;'
        'border:1px solid #1e2a3d;border-radius:8px;list-style:none;}'
        'ul{padding:0;max-width:860px;}</style></head><body>'
        '<h1>Code Change Tutorials</h1>'
        '<p><a href="index.html">&larr; Home</a></p><ul>'
        + rows + '</ul></body></html>\n'
    )
    atomic_write_644(toc_html, toc)
    print(f"[toc] Updated {toc_html} ({len(items)} items)", flush=True)

def commit_and_push_tutorial(repo_dir: Path, files_to_stage: list[Path], slug: str, target_name: str):
    rel_paths = [str(p.relative_to(repo_dir)) for p in files_to_stage]
    run_git(repo_dir, ["add", "--", *rel_paths])

    # Only commit if there are staged changes
    diff_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(repo_dir),
    )
    if diff_check.returncode == 0:
        print("[git] No changes in tutorial or tutorials.html to commit.", flush=True)
        return

    msg = f"docs: add/update tutorial {target_name} ({slug})"
    run_git(repo_dir, ["commit", "-m", msg])
    branch = run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    run_git(repo_dir, ["push", "origin", branch])
    print(f"[git] Committed and pushed {', '.join(rel_paths)} to origin/{branch}", flush=True)

def main():
    ap = argparse.ArgumentParser(description="Build an interactive literate code diff tutorial for any git commit, range, or PR.")
    ap.add_argument("ref_pos", nargs="?", default=None, help="Commit SHA, range (A..B), or pr:<num>")
    ap.add_argument("--ref", default=None, help="Commit SHA, range (A..B), or pr:<num> (env: TUTORIAL_REF)")
    ap.add_argument("--slug", default=None, help="Output slug (env: TUTORIAL_SLUG)")
    ap.add_argument("--label", "--title", dest="title", default=None, help="Page title override (env: TUTORIAL_TITLE)")
    ap.add_argument("--subtitle", default=None, help="Page subtitle override (env: TUTORIAL_SUBTITLE)")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD prefix (env: TUTORIAL_DATE)")
    ap.add_argument("--repo", default=None, help="Repository path (env: TUTORIAL_REPO)")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args()

    repo_dir = Path(args.repo or os.environ.get("TUTORIAL_REPO", os.getcwd())).resolve()
    ref_raw = (args.ref or args.ref_pos or os.environ.get("TUTORIAL_REF") or "HEAD").strip()
    commit_sha, commit_range = resolve_ref(repo_dir, ref_raw)
    slug = slugify(args.slug or os.environ.get("TUTORIAL_SLUG") or (ref_raw if ref_raw.startswith("pr:") else commit_sha))
    date_str = args.date or os.environ.get("TUTORIAL_DATE") or str(datetime.date.today())
    target_filename = f"{date_str}-{slug}.html"

    docs_dir = repo_dir / "docs"
    live_target = docs_dir / target_filename
    stage_dir = Path(f"/tmp/pr_tut_stage_{slug}")
    stage_html = stage_dir / target_filename
    toc_html = docs_dir / "tutorials.html"
    cache_dir = Path(f"/tmp/pr_tut_cache_{slug}")

    if args.fresh and cache_dir.exists():
        shutil.rmtree(cache_dir)

    print(f"Endpoint {BASE_URL} | Model {MODEL} | Ref {commit_range} -> {target_filename}", flush=True)
    if commit_range.startswith("pr:"):
        pr_num = commit_range.split(":", 1)[1]
        log_s = subprocess.check_output(["gh", "pr", "view", pr_num], cwd=str(repo_dir), text=True)
        diff_s = ""
        full_d = subprocess.check_output(["gh", "pr", "diff", pr_num], cwd=str(repo_dir), text=True)
        subject = f"PR #{pr_num}"
    else:
        log_s = run_git(repo_dir, ["log", "-n", "1", "--stat", commit_sha])
        diff_s = run_git(repo_dir, ["diff", "--stat", commit_range])
        full_d = run_git(repo_dir, ["diff", "-U3", commit_range])
        subject = run_git(repo_dir, ["log", "-n", "1", "--format=%s", commit_sha]).strip()

    files = extract_files_and_hunks(full_d)
    file_list_str = " & ".join(f["file"] for f in files[:3]) + (f" (+{len(files)-3} more)" if len(files) > 3 else "")
    title = args.title or os.environ.get("TUTORIAL_TITLE") or f"Commit {commit_sha} - {subject}"
    subtitle = args.subtitle or os.environ.get("TUTORIAL_SUBTITLE") or f"{repo_dir.name} | {file_list_str}"
    digest = f"{log_s}\n\n{diff_s}\n\n{full_d[:7500]}"
    print(f"Files: {len(files)}, Hunks: {sum(len(f['hunks']) for f in files)}", flush=True)

    ov_p = (
        f"Analyze change {commit_range} ({subject}). Return JSON with keys: "
        "backgroundProse, intuitionProse, alternatives (list of {name,whyNot}), "
        "edgeCases (dict with 3 to 5 snake_case keys representing real failure modes/edge cases in this diff, "
        "each {title,short,invariant,prose}), srQuizzes (2 items), edgeSrQuizzes (1 item). "
        "Quiz items: {id,q,options(4),answer(0..3),explain,ref}.\n\n" + digest
    )
    def val_ov(o):
        for k in ("backgroundProse", "intuitionProse", "alternatives", "edgeCases"):
            if not o.get(k):
                raise ValueError(f"Missing {k}")
        if not isinstance(o["edgeCases"], dict) or not o["edgeCases"]:
            raise ValueError("edgeCases must be a non-empty dict")
        _check_quiz_list(o.get("srQuizzes", []), min_n=2)
        _check_quiz_list(o.get("edgeSrQuizzes", []), min_n=1)
    ov = call_cached_json(cache_dir, "01_overview", ov_p, val_ov)

    for qi, q in enumerate(ov["srQuizzes"], 1):
        q["id"] = f"ov-{slug}-q{qi}"
    for qi, q in enumerate(ov["edgeSrQuizzes"], 1):
        q["id"] = f"edge-{slug}-q{qi}"

    summaries = []
    for fi, fo in enumerate(files):
        hunks = fo["hunks"]
        for bi in range(0, len(hunks), 4):
            batch = hunks[bi : bi + 4]
            is_first = (bi == 0)
            sn = f"02_f{fi+1}_b{bi//4+1}"
            hids = [h["id"] for h in batch]
            hb = "\n\n".join(
                f"=== {h['id']} {h['hunkHeader']} ===\n{h['diff'][:2400]}"
                for h in batch
            )
            br = 'Include "briefing" (2-3 paragraphs). ' if is_first else ""
            bp = (
                f"Literate diff prose for {fo['file']} hunks {hids}. {br}"
                "Return ONLY JSON matching this exact structure:\n"
                '{"briefing": "...", '
                '"hunkNotes": {"hunk-X": {"whyNow": "...", "beforeProse": "...", "afterProse": "..."}}, '
                '"srQuizzes": [{"id": "q1", "afterStepId": "hunk-X", "spiralFrom": "", '
                '"q": "Question text?", "options": ["A", "B", "C", "D"], "answer": 0, '
                '"explain": "Why A is right.", "ref": "hunk-X"}]}\n'
                "Every object in srQuizzes MUST use the exact keys: q, options (4 strings), "
                "answer (integer 0..3), explain, ref.\n\n" + hb
            )
            def val_b(o, eids=hids, nb=is_first):
                if nb and not str(o.get("briefing", "")).strip():
                    raise ValueError("Missing briefing")
                ns = o.get("hunkNotes") or {}
                for hid in eids:
                    if not str((ns.get(hid) or {}).get("afterProse", "")).strip():
                        raise ValueError(f"Missing {hid} afterProse")
                _check_quiz_list(o.get("srQuizzes", []), min_n=1)
            res = call_cached_json(cache_dir, sn, bp, val_b)
            if is_first:
                fo["briefing"] = res["briefing"].strip()
            for h in batch:
                h["note"] = res["hunkNotes"][h["id"]]
                summaries.append(f"- {h['id']}: {h['note'].get('whyNow','')}")
            vids = set(hids)
            for qi, q in enumerate(res["srQuizzes"], 1):
                q["id"] = f"{slug}-{sn}-q{qi}"
                if q.get("afterStepId") not in vids:
                    q["afterStepId"] = hids[-1]
                fo["srQuizzes"].append(q)

    fq_p = (
        f"Write EXACTLY 5 medium Final Quiz questions for {commit_range} ({subject}). "
        "Return JSON: {questions: [{q,options(4),answer(0..3),explain,ref}]}.\n"
        + "\n".join(summaries) + "\n\n" + digest
    )
    fq = call_cached_json(
        cache_dir, "03_final_quiz", fq_p,
        lambda o: _check_quiz_list(o.get("questions", []), exact=5),
    )
    payload = {
        "commitSha": commit_sha,
        "overview": {
            "backgroundProse": ov["backgroundProse"],
            "intuitionProse": ov["intuitionProse"],
            "alternatives": ov["alternatives"],
            "edgeCases": ov["edgeCases"],
            "srQuizzes": ov["srQuizzes"],
        },
        "edgeSrQuizzes": ov["edgeSrQuizzes"],
        "files": files,
        "finalQuiz": fq["questions"],
    }
    sj = json.dumps(payload, ensure_ascii=False).replace("</", r"\u003c/")
    ht = (
        BASELINE_HTML
        .replace("__TITLE__", html_lib.escape(title))
        .replace("__SUBTITLE__", html_lib.escape(subtitle))
        .replace("__REPO_NAME__", html_lib.escape(repo_dir.name))
        .replace("__SLUG__", html_lib.escape(slug))
        .replace("__COMMIT_SHA__", html_lib.escape(commit_sha))
        .replace("__DATA_JSON__", sj)
    )
    verify_html(ht)
    atomic_write_644(stage_html, ht)
    atomic_write_644(live_target, ht)
    update_tutorials_toc(docs_dir, toc_html)
    if not args.no_push:
        commit_and_push_tutorial(repo_dir, [live_target, toc_html], slug, target_filename)
    else:
        print("[git] --no-push set; skipping commit and push.", flush=True)

    print(f"SUCCESS! Wrote {live_target}", flush=True)

if __name__ == "__main__":
    main()
