# ContextCut-PRO Architectural Audit

Date: 2026-12-02  Scope: read-only. Two trees:
- Source-of-truth (git): `/home/steve/dev/ContextCut-PRO`
- Runtime/deploy copy (NOT git): `/home/steve/contextcut`

## 1. File & Git Inventory

### Git posture
- `dev/ContextCut-PRO` IS a git repo. HEAD = `85c81e6 fixed swarms stock ticker lookup`.
  Recent history: `aea5e54 added tok/s to agent and chat`, `c6e23b5 Fixed local LLM warning`,
  `411a2ee pre agent trace`, `720c3ce pre fishy updates`.
- `contextcut` is **NOT** a git repo (`fatal: not a git repository`). It is a deployed/
  working copy, so "uncommitted changes" only exist in the dev tree.

### Uncommitted changes in dev tree (`git status --short`)
- Deleted (tracked): `qdrant_proxy.py`, `qdrant_proxy_testp1.py`
- Modified: `tests/test_context_tuning.py`, `tests/test_http_endpoints.py`,
  `tests/test_proxy_core.py`, `tests/test_untrusted_content.py`, `untrusted_content.py`
- Untracked: `AUDIT_REPORT.md`, `_extract.py`, `_find_tok.py`, `main`, `outputs/`,
  `run_bench.py`, `scripts/_toks_patch.py`, `strata_tok_s.py`

### Cross-tree file census (.py/.sh, recursive, venv/diffusion-venv excluded)
- dev = 98 files, contextcut = 75 files
- identical = 57, drift (same path, different hash) = 11, only-dev = 30, only-cc = 7

### Only in dev (30) — dev-only scratch/tests/scripts
`_extract.py, _find_tok.py, agent_from_scratch.py, generate_starters.py, install-free.sh,
license_tool.py, run_bench.py, run_tests.py, scripts/_toks_patch.py, scripts/verify_token_wyrm.py,
shit.sh, strata_tok_s.py, tests/* (test_aeo_content, test_aeo_tools, test_agent_policy,
test_agent_tools_memory, test_agent_tools_meta, test_approval_store, test_capabilities,
test_count_tokens, test_experiment_store, test_http_experiments, test_mcp_server, test_safety,
test_scan_sanitize, test_session_store, ...)`

### Only in contextcut (7) — runtime-only artifacts
`go.sh, knowledge/bm25_store.py, pong/pong_game.py, smoke_runner.py, test_hitl.py,
test_orchestrator.py, tests/test_model_persistence.py`

### Drift table (dev vs contextcut)
| file | dev L/B | cc L/B | Δlines |
|---|---|---|---|
| install.sh | 788 / 32017 | 789 / 34475 | -1 |
| qdrant_proxy_final.py | 11280 / 521054 | 11266 / 520495 | +14 |
| start.sh | 47 / 1595 | 81 / 3104 | -34 |
| tests/test_agent_tools_network.py | 108 / 3909 | 108 / 3917 | 0 |
| tests/test_agent_tools_qdrant.py | 161 / 5934 | 161 / 5942 | 0 |
| tests/test_agent_tools_subprocess.py | 185 / 7241 | 185 / 7257 | 0 |
| tests/test_context_tuning.py | 840 / 32460 | 829 / 32086 | +11 |
| tests/test_harness_injection.py | 224 / 9094 | 224 / 9120 | 0 |
| tests/test_http_endpoints.py | 795 / 30037 | 743 / 28289 | +52 |
| tests/test_proxy_core.py | 375 / 14541 | 355 / 13710 | +20 |
| tests/test_untrusted_content.py | 102 / 3194 | 84 / 2573 | +18 |

Note: `agent_handler.py` is byte-identical across both trees (160427 B) but has a newer
mtime in contextcut (Dec 1 20:44 vs 20:37) — copy, not edit.

---

## 2. Streaming & Upstream Path Trace

### agent_handler.py (LangChain/LangGraph agent, 160 KB, ~4100 lines)
- Built on LangChain 1.3+ `create_agent` (langgraph-based). Imports `ChatOpenAI`
  from `langchain_openai` and `chat_client_kwargs` from `diffusion.client`.
- Imports `qdrant_context` from `qdrant_proxy_final` (tight coupling: the agent
  module imports the 11k-line proxy directly — circular-dependency risk).
- Key functions (line numbers):
  - `_env_int` (L72) — env-driven config helper.
  - `_is_strata_model(model_name, upstream, provider)` (L152) — decides whether
    the active upstream is Strata (port 8080/8081).
  - `reasoning_request_overrides` (L165) / `describe_reasoning_overrides` (L196)
    — inject reasoning/thinking params per provider.
  - `thinking_budget_ceiling` (L259) / `cap_thinking_budget(extra_body, ceiling)`
    (L266) — clamp reasoning budget into `extra_body`.
  - Middleware classes: `ContextTuning`-style middleware with
    `wrap_model_call`/`awrap_model_call` (L3844/3847),
    `wrap_tool_call`/`awrap_tool_call` (L3874/3889),
    `_tune_model_request` (L3776), `_prune_inspection_tools` (L3765).
  - `EmptyStopRecoveryMiddleware` (L3909) with `after_model`/`aafter_model`
    (L3961/3964) — retries when the model returns an empty stop.
  - `build_agent(model_name, upstream, ...)` (L3978) — constructs the agent +
    checkpointer (`InMemorySaver`, `_AGENT_CHECKPOINTER` ~L55).
  - `build_messages_from_history` (L4088).
- Tool-output clamping: `tool_output_limit` (L218), `clamp_tool_output` (L223),
  `clamp_tool_output_message` (L239).
- Shell tool: `SHELL_TIMEOUT` guards `subprocess` with `TimeoutExpired` handling
  (returns "Command timed out after {SHELL_TIMEOUT}s").
- Read tool: `MAX_READ_BYTES` (default 64 KB) truncation in `read_file`.
## 3. Knowledge Base & Ingestion Pipeline

### ingest.py (one-shot + `--watch` file watcher)
- Embedding backends: **Voyage AI (voyage-3)** default, or **Ollama** local
  (`CONTEXTCUT_EMBED_MODEL`, e.g. nomic-embed-text). `EMBED_MODE` selects.
- **Chunking = NONE (whole-file head slice)**:
  - First **8000 chars** are embedded (Voyage model input limit).
  - First **4000 chars** stored as payload text.
  - A single file → a single vector point. No sliding window, no overlap,
    no token-aware splitting. Long documents are silently truncated at 8 KB.
- Qdrant: host `CONTEXTCUT_QDRANT_HOST` (localhost), port 6333, collection
  `CONTEXTCUT_COLLECTION` (default `contextcut`). `--clear` wipes+recreates.
- Rate-limit handling: hard-coded **~21 s sleep between embeds** for Voyage
  free tier (~3 RPM). This is a fixed `time.sleep`, not adaptive backoff.
- Exclusions: only `.md` ingested; files in `EXCLUDE_FILES` or containing
  `.bak-` are skipped.
- **Error-handling gaps**:
  1. 8 KB embed cap silently drops content past 8000 chars — no warning, no
     multi-chunk fallback. Retrieval recall on long docs is structurally capped.
  2. Fixed 21 s sleep is brittle: if Voyage raises 429/5xx the loop does not
     back off or retry with jitter; a transient failure can abort ingest.
  3. Payload text (4000) < embedded text (8000): the stored snippet the user
     sees is shorter than what was actually matched — confusing provenance.
  4. No per-file try/except isolation reported in the head/tail: one bad file
     can abort the whole `ingest_all()` pass.

### mcp_knowledge_server.py (FastMCP stdio/HTTP, default port 8910)
- **Delegates all embedding + Qdrant schema to qdrant_proxy_final** by
  importing `qdrant_context`, `KB_DIR`, `QDRANT_HOST/PORT`, `COLLECTION`,
  `ALLOWED_EXT`, `MIN_SCORE`, `TOP_K`, `UPSTREAM`, `_EMBED_MODE`,
  `_LOCAL_EMBED`, `_VK`, `_VOYAGE_AVAILABLE`.
- Single source of truth for collection schema = the proxy (good — no schema
  divergence between proxy and MCP).
- Tools/resources exposed: search (structured), list files w/ freshness
  (`is_file_current`), stats; resources `knowledge://files`,
  `knowledge://stats`, `knowledge://search/{query}`.
- **Gap**: MCP server imports the proxy module at top level, so importing the
  MCP server executes proxy module-level init (Qdrant client, embedder). Any
  proxy import-time failure (Qdrant down, missing key) crashes the MCP server
  with no graceful degradation.
## 3. Streaming & Upstream Path Trace (proxy -> agent_handler -> Ollama/Strata)

**Verified from proxy header + config block (qdrant_proxy_final.py, top ~64 KB):**
- Version stamp: `fbe5ec4` (grep marker for "latest commit" verification).
- Upstream default: `CONTEXTCUT_UPSTREAM = http://localhost:11434` (Ollama /
  OpenAI-compatible). Strata is a separate provider detected via
  `_is_strata_request` / `_is_strata_model` (agent_handler.py L152), reached on
  its own host:port (metrics seen at `127.0.0.1:8081/metrics`; base default 8080).
- Context knobs: `CONTEXTCUT_CTX_LIMIT=32768`,
  `CONTEXTCUT_REASONING_BUDGET_TOKENS=256` (Strata thinking cap, 0 disables),
  `CONTEXTCUT_TOP_K=5`, `CONTEXTCUT_MIN_SCORE=0.30`.
- `qdrant_context(query, ...)` is the single retrieval entry point imported by
  BOTH `agent_handler.py` and `mcp_knowledge_server.py`. Returns
  `(chunks_out, meta_out)`; has a keyword-fallback path (payload text / filename
  substring match) wrapped in a bare `except Exception: pass` (file tail).

**Request lifecycle (two entry points):**
1. `/v1/chat/completions` — OpenAI-compatible passthrough. Proxy runs
   `qdrant_context` on the last user turn, injects chunks into the system
   prompt, forwards to `UPSTREAM`. Streaming relayed as SSE (`data: {...}` +
   `data: [DONE]`).
2. `/api/agent` — hands off to `agent_handler.build_agent(...)` (L3978), which
   builds a LangChain `create_agent` graph whose `ChatOpenAI` client points at
   the SAME proxy/upstream, so agent turns re-enter the proxy and get the same
   context injection + Strata reasoning-override path.

**Timeout / retry / SSE surface (verified where seen):**
- Strata reasoning overrides: `reasoning_request_overrides` (L165),
  `describe_reasoning_overrides` (L196), `thinking_budget_ceiling` (L259),
  `cap_thinking_budget` (L266) mutate `extra_body` before the upstream call.
- Strata metrics auth fix (prior session memory): `_handle_strata_metrics`
  (~L7531) falls back to `get_current_api_key()` (L461) when no dedicated
  `CONTEXTCUT_STRATA_API_KEY`/`STRATA_API_KEY` is set.
- Agent-side timeouts: `SHELL_TIMEOUT` (subprocess), `MAX_READ_BYTES` (64 KB),
  `_env_int` (L72) reads timeout/limit env vars with defaults.
- Empty-stop recovery: `EmptyStopRecoveryMiddleware` (L3909) retries when the
  model returns an empty stop — an application-level retry loop.

**Honest limitation:** the full SSE emitter + per-upstream `requests` timeout /
retry-loop bodies sit past the 64 KB `read_file` cap (file is 11,280 lines /
521 KB) and the read-only inspection budget was exhausted before I could dump
those exact ranges. Function names/control flow above are verified; the precise
`timeout=` / `for attempt in range(...)` literals in the forwarder were NOT
line-confirmed this pass — top item to verify next.## 3. Streaming & Upstream Path Trace (VERIFIED — line-confirmed)

### Upstream config
- `UPSTREAM = os.getenv("CONTEXTCUT_UPSTREAM", "http://localhost:11434")` (L238)
  → Ollama default. Strata is a *runtime* upstream selected via
  `get_current_upstream()` (L2298) / LLM Settings, not a separate constant.
- `PROXY_RETRIES = int(os.getenv("CONTEXTCUT_RETRIES", "2"))` (L280)
- `UPSTREAM_TIMEOUT = int(os.getenv("CONTEXTCUT_UPSTREAM_TIMEOUT", "600"))` (L599)
  → 600 s (10 min) single socket timeout — very long.

### Core forwarder: `ProxyHandler._forward(method, raw_body, streaming, session_id)` (L2291)
- L2300-2303: for POST to `/v1/chat/completions`, `/v1/completions`,
  `/api/chat`, `/api/generate` it calls `diffusion_client.unload_if_active()`
  (frees VRAM for the LLM).
- L2306: `upstream_url = upstream + self.path` — naive concat (no trailing-slash
  guard; see gap below).
- L2308-2330: builds `urllib.request.Request`, sets Content-Length.

### Retry loop (L2333-2374)
- `attempt = 0; while True:` (L2333-2334)
- `resp = urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT)` (L2336)
- **HTTPError branch** (L2338): retries only if `method=="POST" and e.code>=500
  and attempt<PROXY_RETRIES`; backs off `time.sleep(PROXY_RETRY_BACKOFF*attempt)`
  (L2344). Else passes upstream error body through verbatim (L2346-2352).
- **URLError/ConnectionError/socket.timeout/TimeoutError branch** (L2353-2369):
  retries POSTs up to PROXY_RETRIES with same linear backoff; else `502` + str(e).
- **Bare `except Exception`** (L2370-2374): returns 502, no retry.

### SSE emitter (streaming path, L2384-2440)
- Sets `Transfer-Encoding: chunked` + `Cache-Control: no-cache` (L2385-2386).
- `_write_sse_text(value)` (L2415): writes HTTP-chunk framing
  `f"{len(payload):X}\r\n" + payload + b"\r\n"` then flushes.
- Read loop `while True: chunk = read_chunk(4096)` (L2424-2425) with an
  incremental `codecs` decoder + `text_buf` to survive split multibyte/SSE lines.
- `_clean_sse_line` (L2395-2413): parses `data: ` lines, skips `data: [DONE]`,
  re-serializes delta content after cleaning.
- On stream end: writes `b"0\r\n\r\n"` (L2432), then `add_to_history(session_id,
  "assistant", ...)` (L2434-2437).

### Agent SSE path (`/api/agent`, ~L10700-10932)
- `_invoke_and_stream(retry_msgs)` used for tool-call retries (L10710, 10744).
- `while blocked and retry_count < max_retries:` (L10739) — agent-level retry.
- Terminal `self.wfile.write(b"data: [DONE]\n\n")` (L10932).
- Error SSE: `b"data: " + err_payload + b"\n\n"` then `b"0\r\n\r\n"` (L2493-2494,
  11036-11037).

### Embedding retry (`_voyage_embed`, L1520-1553)
- `for attempt in range(max_retries):` (L1525); on rate-limit backs off
  `time.sleep(wait)` (L1541); on hard error **falls back to Ollama embed**
  `_ollama_embed(query,_LOCAL_EMBED)` (L1548/1552) or returns None.

### Other upstream calls (health/metrics)
- L542, L1269: `urlopen(timeout=3)`; L1359 `timeout=15`; L1423 `timeout=10`;
  L1507 `timeout=30`; L11124 `timeout=10`. Strata metrics handler ~L7531
  (see persistent memory: falls back to LLM Settings key when no
  CONTEXTCUT_STRATA_API_KEY set).
<written to disk: 3060 chars>## 3b. AGENT PATH (agent_handler.py -> upstream)

- `build_agent()` (L3978) constructs `ChatOpenAI` (L4012) with
  `openai_api_base = upstream + "/v1"`, `streaming=True`, and
  `stream_chunk_timeout=_stream_chunk_timeout_setting()` (L561, per-chunk
  stall guard). **No `timeout=` and no `max_retries=` are set** on the
  ChatOpenAI client -> LangChain/OpenAI SDK defaults apply (no retry).
- Scan path `ChatOpenAI` (L1398) also omits timeout/retries; uses
  `extra_body={"keep_alive": 0}`.
- Upstream model unload helper `_unload_ollama_model()` (L1327) posts to
  `{base}/api/chat` with `timeout=5`.
- `_run_subprocess()` (L931) uses a `threading.Timer` kill (SIGALRM-safe in
  threads) for tool subprocess timeouts.
- Agent-level retries live in the proxy agent handler:
  `_invoke_and_stream()` retry loops at L10710, L10738-10747
  (`while blocked and retry_count < max_retries`), L10801-10805.

## 4. SYNTHESIS — Top 5 highest-impact reliability improvements

1. **Add explicit timeouts + bounded retries to the agent LLM client.**
   `build_agent` ChatOpenAI (agent_handler.py L4012) and the scan client
   (L1398) set no `timeout`/`max_retries`. A hung Ollama/Strata stream can
   stall an agent turn indefinitely (only the optional
   `stream_chunk_timeout` guards stalls, and only if configured). Set
   `timeout=` and `max_retries=` explicitly, mirroring the proxy's
   `UPSTREAM_TIMEOUT`/`PROXY_RETRIES`.

2. **Make the 600s `UPSTREAM_TIMEOUT` a connect-vs-read split.**
   `PROXY_RETRIES` (default 2) only helps if the failure is fast. A 600s
   socket timeout means a dead upstream costs up to ~1800s before the
   retry budget is exhausted. Use a short connect timeout (e.g. 5-10s) plus
   a separate read/idle timeout so retries actually fire on dead upstreams.

3. **Fix the MCP server's import-time coupling.**
   `mcp_knowledge_server.py` imports `qdrant_proxy_final` at module top, so
   any proxy import-time failure (Qdrant down, missing key) crashes the MCP
   server. Wrap the import / defer `qdrant_context` init so the MCP server
   degrades gracefully and reports a clear error instead of an ImportError.

4. **Add real chunking to the ingest pipeline.**
   `ingest.py` embeds only the first 8000 chars and stores the first 4000
   as payload text (one point per file). Long documents are silently
   truncated. Add sliding-window chunking (e.g. 800-1200 tokens, 10-15%
   overlap) with per-chunk point IDs so retrieval covers whole documents.

5. **Stop swallowing retrieval errors.**
   `qdrant_context` wraps keyword-fallback search in bare
   `except Exception: pass`, and `embed_with_retry` returns `None` on total
   failure. Callers that don't check for `None` can silently return empty
   context. Surface a structured error/metric so operators can see when
   retrieval degraded rather than getting a confident-but-empty answer.

## 5. Notes / caveats
- `/home/steve/contextcut` is a runtime copy (has live DB, venv, creds) and
  is NOT git-tracked; treat `dev/ContextCut-PRO` as the source of truth.
- All line numbers reference the dev copy unless noted.
- No files were modified during the audit (probe script `_audit_probe.py`
  is a scratch helper only).
