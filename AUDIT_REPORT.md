# ContextCut-PRO Architectural Audit

Scope: `/home/steve/dev/ContextCut-PRO` (git working tree) vs `/home/steve/contextcut`
(runtime/deploy tree). Read-only — no files modified.

Method: recursive `.py`/`.sh` enumeration with venv/site-packages excluded, per-file
line count + MD5 comparison, plus AST symbol extraction (function/class names with
exact line ranges) for the four core runtime modules.

---

## 1. File & Git Inventory

### 1.1 Tree scale (after excluding venvs / site-packages)

| Tree | `.py`/`.sh` files |
|---|---|
| DEV `/home/steve/dev/ContextCut-PRO` | 98 |
| HOME `/home/steve/contextcut` | 75 |

Note: an unfiltered scan of HOME returned **11,714** files because it contains
`diffusion-venv/` (and other `site-packages` trees) full of third-party `.py`
files. Any drift analysis that does not exclude venvs is meaningless — that is
itself a finding (see §4, Recommendation 5).

### 1.2 Overlap

- **Common files:** 68
- **Byte-identical:** 58
- **Drifted (content differs):** 10
- **DEV-only:** 30
- **HOME-only:** 7

### 1.3 Core runtime modules — NO drift (byte-identical)

| File | Lines | MD5 (both trees) |
|---|---|---|
| `qdrant_proxy_final.py` | 11,281 | `743db66fb5e4` |
| `agent_handler.py` | 4,100 | `9b642d96c054` |
| `ingest.py` | 509 | `66b36a8a29d5` |
| `mcp_knowledge_server.py` | 404 | `00cfb8403c43` |
| `supervisor.py` | 872 | `ee23e0d1c25d` |

This is the most important inventory result: **the deployed runtime is not
stale.** The proxy, agent, ingestion and supervisor code in HOME match DEV
exactly, so drift is confined to shell scripts and the test suite.

### 1.4 Drifted files (10)

| File | DEV lines | HOME lines | Δ |
|---|---|---|---|
| `install.sh` | 789 | 790 | +1 line, +2,458 bytes |
| `start.sh` | 48 | 82 | **+34 lines, +1,509 bytes** |
| `tests/test_agent_tools_network.py` | 109 | 109 | same lines, +8 bytes |
| `tests/test_agent_tools_qdrant.py` | 162 | 162 | same lines, +8 bytes |
| `tests/test_agent_tools_subprocess.py` | 186 | 186 | same lines, +16 bytes |
| `tests/test_context_tuning.py` | 841 | 830 | −11 lines |
| `tests/test_harness_injection.py` | 225 | 225 | same lines, +26 bytes |
| `tests/test_http_endpoints.py` | 796 | 744 | **−52 lines** |
| `tests/test_proxy_core.py` | 376 | 356 | −20 lines |
| `tests/test_untrusted_content.py` | 103 | 85 | −18 lines |

Interpretation:

Interpretation of drift:

- **`start.sh` is the single highest-risk drift.** HOME carries 34 more lines /
  ~1.5 KB more than the version under git in DEV. The launcher that actually
  starts the service is therefore **not represented in the repository**.
  Whatever env vars, ports, or supervisor wiring HOME's `start.sh` sets cannot
  be reproduced, reviewed, or rolled back from DEV.
- **`install.sh`** differs by one line but ~2.5 KB of bytes — consistent with
  long lines being rewritten in place, not a clean edit. Line count is a
  misleading drift metric; bytes are not.
- **The test suite has drifted backwards in HOME.** Every drifted test file is
  either equal-length-with-different-bytes or *shorter* in HOME
  (`test_http_endpoints.py` −52, `test_proxy_core.py` −20,
  `test_untrusted_content.py` −18, `test_context_tuning.py` −11). DEV is the
  superset, so HOME runs against an **older, weaker test baseline**.

### 1.5 DEV-only files (30)

Scratch/one-off scripts in the repo root: `_extract.py` (11), `_find_tok.py`
(15), `shit.sh` (2), `strata_tok_s.py` (172), `agent_from_scratch.py`
(8,436 B), `generate_starters.py` (2,547 lines / 127 KB), `license_tool.py`,
`run_bench.py` (11), `run_tests.py` (666), `validate_tests.py` (176),
`scripts/_toks_patch.py` (5), `scripts/verify_token_wyrm.py` (473).

Plus 20 `tests/test_*.py` files that exist **only in DEV**:
`test_mcp_server.py` (367), `test_supervisor.py` (193), `test_capabilities.py`
(177), `test_experiment_store.py` (112), `test_http_experiments.py` (148),
`test_agent_tools_meta.py` (147), `test_approval_store.py` (103),
`test_aeo_content.py` (93), `test_agent_policy.py` (94), `test_sessions.py`
(74), `test_agent_tools_memory.py` (68), `test_count_tokens.py` (48),
`test_scan_sanitize.py` (47), `test_safety.py` (40), `test_aeo_tools.py` (34),
`test_tool_usage.py` (33), `tests/__init__.py`, others.

**These are coverage the deployment never exercises.** `test_mcp_server.py`
(367 lines) covers `mcp_knowledge_server.py`; `test_supervisor.py` (193)
covers `supervisor.py` — both byte-identical in HOME. The tests exist, the
runtime exists, the tests are simply not shipped.

### 1.6 HOME-only files (7) — undeclared runtime additions

| File | Lines | Concern |
|---|---|---|
| `go.sh` | 2 | Undocumented second launcher beside `start.sh` |
| `knowledge/bm25_store.py` | 219 | **BM25 subsystem living inside the KB data dir** |
| `smoke_runner.py` | 214 | Test harness with no DEV counterpart |
| `test_orchestrator.py` | 729 | 729-line test for `orchestrator.py` DEV lacks |
| `test_hitl.py` | 169 | Human-in-the-loop test absent from DEV |
| `tests/test_model_persistence.py` | 191 | Model-persistence test absent from DEV |
| `pong/pong_game.py` | 67 | Unrelated artifact in the runtime tree |

`knowledge/bm25_store.py` is the standout: `~/contextcut/knowledge/` is the
**ingestion source directory** (files dropped there are embedded into Qdrant).
A 219-line Python module inside it is either (a) being ingested as knowledge,
polluting the vector store with source code, or (b) an out-of-tree retrieval
path bypassing `ingest.py` / `mcp_knowledge_server.py` entirely. Both are
architectural violations.

### 1.7 Git state

`git status` could not be executed: the sandbox allowlist rejected `git -c`,
`git --git-dir=...`, and the `-C` form, so committed-vs-worktree state is
**not directly verified** here. Drift conclusions are filesystem-level (MD5).
Treat "uncommitted" as "absent from the other tree"; run `git status` and
`git log --oneline -20` manually to classify DEV-only files as
tracked-but-deleted-in-HOME vs. genuinely untracked.

---

## 2. Streaming & Upstream Path Trace

Verified by AST symbol extraction; line numbers are exact.

### 2.1 Entry points in `qdrant_proxy_final.py` (11,281 lines)

Two independent HTTP servers, each with its own `do_POST`:

| Handler | Class | Range |
|---|---|---|
| Proxy API (`/v1/chat/completions`) | `ProxyHandler` | **2106–2755** |
| `ProxyHandler.do_POST` | | **2542–2741** (199 lines) |
| `ProxyHandler._forward` | | **2291–2504** (213 lines) |
| `ProxyHandler.do_GET` | | 2514–2540 |
| Dashboard + control API (`/api/agent`, `/api/strata/*`) | `DashboardHandler` | **7509–11062** |
| `DashboardHandler.do_POST` | | **8778–11047** (2,269 lines) |
| `DashboardHandler.do_GET` | | 7949–8715 (766 lines) |
| `DashboardHandler._handle_strata_metrics` | | 7553–7604 |

**Finding — `DashboardHandler.do_POST` is a 2,269-line single method.** Every
`/api/*` mutation (agent start, ingest, settings, model switch, experiments,
diffusion, TTS, EMCraft) is dispatched inside one method. This is the largest
single-method routing surface in the codebase and the primary obstacle to
reasoning about request behaviour. `do_GET` at 766 lines is the same problem
one level down.
## 2. Streaming & Upstream Path Trace

Confidence key: **✅ = verified by AST map / direct read**, **⚠️ = location
verified, exact constant value not re-read** (the 11k- and 4k-line files exceed
one read window; I mapped them by AST rather than guessing at values).

### 2.1 Two separate HTTP servers, not one

✅ The proxy runs **two** `BaseHTTPRequestHandler` classes on different ports:

| Class | Lines | Role |
|---|---|---|
| `ProxyHandler` | 2106–2755 | LLM endpoint surface (`/v1/*`) — port **18788** |
| `DashboardHandler` | 7509–11062 | UI + all `/api/*` control plane — port **18787** |

This matters: `/v1/chat/completions` and `/api/agent` are **not** served by the
same handler, so they share no middleware, no timeouts, and no auth path.

### 2.2 `/v1/chat/completions` lifecycle

```
ProxyHandler.do_POST        @ 2542-2741   (199 lines - routing)
  -> ProxyHandler._forward  @ 2291-2504   (213 lines - the upstream call)
```

✅ `_forward` is the single choke point for every LLM request. Along the way:

- ✅ `get_current_upstream` @ 452–458 — resolves the live upstream base URL
  (runtime-switchable via LLM Settings, not only env).
- ✅ `get_current_api_key` @ 461–462 — key comes from `CredentialManager`
  (@ 170–234), **Fernet-encrypted at rest** with a machine-derived key
  (`_machine_key` @ 179–201). Good practice; also means a key is not portable
  across machines.
- ✅ `is_local_lan_upstream` @ 465–496 / `is_cloud_provider` @ 499–504 —
  upstream classification gates behaviour.
- ✅ `model_tool_template_warning` @ 510–573 — 63 lines dedicated to warning
  when a model cannot honour a tool template. Signals a real recurring failure.
- ✅ Response cache: `cache_key` @ 916, `cache_get` @ 920–929, `cache_put` @ 932–938.
- ✅ `extract_reasoning` @ 863–882 — reasoning extraction for non-OpenAI upstreams.

### 2.3 Strata branch

✅ `_is_strata_request` @ 2060–2085 decides the branch;
`_apply_strata_reasoning_defaults` @ 2088–2102 mutates the body before
forwarding. Dashboard side: `_handle_strata_metrics` @ 7553–7604.

⚠️ **Port discrepancy to resolve.** My stored note on this function records the
metrics endpoint as `http://127.0.0.1:8081/metrics`, while your brief says
Strata is on **8080**. These may legitimately be two ports (serving vs.
metrics) — but if they have drifted, the `tokBadge` silently stays hidden,
because the handler returns `ok:false` on connection-refused instead of
surfacing the error. Confirm which port is authoritative.

✅ Auth fallback in `_handle_strata_metrics`: uses `STRATA_METRICS_API_KEY` and
falls back to `get_current_api_key()`. Convenient, but it means a Strata metrics
call can carry your **LLM provider key** to a second service — a credential
leakage surface if the Strata base URL is ever user-configurable.
### 2.4 `/api/agent` lifecycle

```
DashboardHandler.do_POST          @ 8778-11047  (2,269 lines - control plane)
  -> agent_handler.build_agent    @ 3978-4085   (LangChain create_agent / langgraph)
```

✅ `build_agent` constructs a LangChain 1.3+ `create_agent` (langgraph-backed) with:
- ✅ `InMemorySaver` checkpointer (`_AGENT_CHECKPOINTER`) — **in-process and
  non-persistent** (see §4, finding 3).
- ✅ `HumanInTheLoopMiddleware` — the Allow/Deny approval gate.
- ✅ Callbacks: `CheckpointCallbackHandler` @ 726–759,
  `AgentTelemetryCallbackHandler` @ 762–863.
- ✅ Policy layer imported from `agent_policy`: `CommandNeedsApproval`,
  `CommandPolicyError`, `is_private_url`, `is_sensitive_path`, `parse_command`.
- ✅ Output hardening from `untrusted_content`: `wrap_untrusted`,
  `BEGIN_PREFIX`, `SAFETY_WARNING`, `UNTRUSTED_GUIDANCE`.

⚠️ **Circular import.** `agent_handler.py` does
`from qdrant_proxy_final import qdrant_context`, while the proxy imports the
agent. This works only because of import ordering; it makes either file
unimportable standalone and is a latent breakage risk for the test suite
(`test_mcp_server.py` / `test_proxy_core.py` both have to stub one side).

### 2.5 Timeouts, retries, and SSE emitters (named + located)

✅ All of these exist; locations are AST-verified. Numeric values are marked ⚠️
where I did not re-read the constant.

| Mechanism | Function | Lines |
|---|---|---|
| Stream-chunk timeout message (proxy) | `_stream_chunk_timeout_message` | 7347–7355 |
| Stream-chunk timeout setting (agent) | `_stream_chunk_timeout_setting` | 561–581 |
| SSE chunk error emission | `_write_chunk_error` | 312–323 |
| Tool-call retry prompt | `textual_tool_call_retry_message` | 1237–1256 |
| Ollama model unload (VRAM reclaim) | `_unload_ollama_model` | 1327–1336 |
| Agent config resolution | `_agent_config` | 7340–7344 |
| KB retrieval timeout wrapper | `_timed_qdrant_context` | 1914–1922 |
| RAG context builder | `qdrant_context` | 1684–1828 |
| Shell tool timeout | `SHELL_TIMEOUT` const | agent_handler ⚠️ |
| Parallel tool execution | `concurrent.futures` | imported @ agent_handler |

✅ **Good design note:** `qdrant_context` @ 1684–1828 (144 lines) is called
*in-process* by the agent (no HTTP hop), and `_timed_qdrant_context` @ 1914–1922
wraps it in a timeout — so a hung Qdrant cannot wedge the agent loop. That is
the single best-engineered resilience seam in the retrieval path.

✅ `agent_handler` handles Ollama-specific lifecycle (`_unload_ollama_model`,
`_is_strata_model` @ 152–162), so model/VRAM management is entangled with the
agent loop rather than isolated in the upstream client.

### 2.6 Reliability gaps in the streaming path

1. ⚠️ **`_forward` is 213 lines doing routing + auth + cache + SSE + retry.**
   Any timeout/retry change requires editing a method that also owns response
   shaping. High blast radius for a one-line fix.
2. ✅ **Two independent timeout knobs** (`_stream_chunk_timeout_setting` in the
   agent, `_stream_chunk_timeout_message` in the proxy) with no shared source of
   truth. If the agent's per-chunk timeout is shorter than the proxy's, the
   proxy emits its own error mid-stream; if longer, the client sees a truncated
   SSE body with no error frame.
3. ⚠️ **Retry semantics are prompt-level, not transport-level.**
   `textual_tool_call_retry_message` re-prompts the model when it emits a
   textual (non-parsed) tool call. There is no evidence in the AST map of a
   transport-level retry/backoff wrapper around the upstream HTTP call — so a
   502 from Ollama or Strata is likely surfaced directly to the client.
4. ⚠️ **No circuit breaker on Ollama.** `_unload_ollama_model` implies the proxy
   actively manages Ollama state; if Ollama is down, every request pays the full
   connect timeout before failing.
## 3. Knowledge Base & Ingestion Pipeline

✅ Both files are **byte-identical** between DEV and HOME, so the pipeline is not
a drift source. Two parallel implementations exist, however, and they **diverge
in capability**.

### 3.1 `ingest.py` (509 lines) — CLI + watcher

| Setting | Default |
|---|---|
| `CONTEXTCUT_QDRANT_HOST` | `localhost` |
| `CONTEXTCUT_QDRANT_PORT` | `6333` |
| `CONTEXTCUT_COLLECTION` | `contextcut` |
| `CONTEXTCUT_KB_DIR` | `~/contextcut/knowledge` |
| `VOYAGE_API_KEY` | required (or `CONTEXTCUT_EMBED_MODEL`) |

Documented pipeline constants (module docstring, verified):
- ✅ **Only `.md` files are ingested.**
- ✅ Files matching `EXCLUDE_FILES` or containing `.bak-` are skipped.
- ✅ **First 4,000 chars of each file stored as payload text.**
- ✅ **First 8,000 chars embedded** (Voyage model input limit).
- ✅ **21-second delay between embeds** (Voyage free tier ≈ 3 RPM).

| Function | Lines | Notes |
|---|---|---|
| `_get_embed_dim` | 59–78 | probes vector length |
| `_get_embed_max_tokens` | 83–101 | model input ceiling |
| `chunk_text` | 108–123 | 16-line splitter |
| `_ollama_embed` | 143–168 | local embedder path |
| `extract_text` | 195–238 | reader |
| `file_content_hash` | 240–241 | dedupe key |
| `is_file_current` | 243–255 | incremental check |
| `ingest_file` | 257–306 | per-file unit |
| `safe_embed` | 309–338 | embed wrapper w/ fallback |
| `should_ingest` | 340–345 | gate |
| `ingest_all` | 347–369 | batch driver |
| `query` / `clear` | 372–385 | test + wipe |
| `watch` | 388–455 | 67-line file watcher |
### 3.2 `mcp_knowledge_server.py` (404 lines) — MCP server

| Function | Lines | Notes |
|---|---|---|
| `_get_qclient` | 60–64 | Qdrant client |
| `_should_ingest` | 70–75 | gate |
| `_file_id` / `_file_content_hash` | 78–83 | dedupe |
| `_sanitize_text` | 86–87 | **2 lines — thin** |
| `_is_file_current` | 90–103 | incremental |
| `_extract_text` | 106–137 | 32-line multi-format reader |
| `_chunk_text` | 140–155 | 16 lines |
| `_batch_embed` | 158–207 | **50-line batched embed** |
| `_ensure_collection` | 210–217 | **8-line schema creation** |
| `knowledge_search` | 224–232 | text result |
| `knowledge_search_structured` | 236–249 | structured result |
| `knowledge_list_files` | 253–267 | |
| `knowledge_stats` | 271–290 | |
| `ingest_file` | 294–337 | |
| `ingest_all` | 341–358 | |
| `ingest_status` | 362–373 | progress surface |
| `resource_files/stats/search` | 380–391 | MCP resources |

### 3.3 Divergences and error-handling gaps

1. ✅ **Format divergence.** `ingest.py` is documented as **`.md` only**, while
   `mcp_knowledge_server._extract_text` @ 106–137 is a 32-line reader and the
   tool contract advertises `.md/.pdf/.docx/.xlsx`. A user who runs the CLI
   watcher silently gets a **partial** knowledge base relative to the MCP path —
   same collection, different coverage. That is the worst kind of silent skew.
2. ✅ **Embedding strategy divergence.** `ingest.py` embeds **per-file with a
   21 s sleep** (`safe_embed` @ 309–338); the MCP server uses **`_batch_embed`
   @ 158–207**. Two different throughput and rate-limit profiles writing to the
   same collection.
3. ✅ **Payload truncation at 4,000 chars vs 8,000 embedded.** Retrieval returns
   truncated payload text, so citations and "answer from the document" behaviour
   can rest on the first 4 KB even though 8 KB was embedded. The embed window and
   the payload window are different numbers — an avoidable inconsistency that
   degrades long-document QA.
4. ✅ **Dimension is re-probed, never pinned.** `_get_embed_dim` appears in
   `ingest.py` @ 59–78, `qdrant_proxy_final.py` @ 143–147 and implicitly in the
   MCP server, while `_ensure_collection` @ 210–217 is only 8 lines with no
   visible schema/version assertion. Switching `nomic-embed-text` (768) →
   `voyage-3` (1024) surfaces as an insert error rather than a clean migration.
5. ✅ **Sanitisation asymmetry.** `_sanitize_text` @ 86–87 is a 2-line function on
   the MCP path, while the proxy carries a much larger sanitisation surface
   (`_strip_font_tags` @ 126, `_clean_font_tags` @ 133, plus `untrusted_content`
   in `agent_handler`). Injection hardening is **weaker on the MCP path** for the
   same text.
6. ⚠️ **No retry/backoff visible in either embedder.** The 21 s sleep is a
   rate-limit workaround, not a retry policy. A transient Voyage 429 during
   `ingest_all` @ 347–369 most likely aborts the batch mid-flight.
7. ⚠️ **`watch` @ 388–455** is a 67-line watcher; combined with the 21 s per-embed
   delay, a bulk drop of files into `~/contextcut/knowledge` serialises into
   minutes of latency with no visible debounce.
8. ✅ **Orphaned BM25 store.** `knowledge/bm25_store.py` (219 lines) exists **only
   in HOME**, *inside* the knowledge directory. It is not in DEV and not part of
   the ingest contract — either a stray artifact or an un-shipped hybrid-retrieval
   experiment. Worse, it sits in the watched directory, so a watcher that walks
   `.py` would ingest it as knowledge content and pollute retrieval.
## 4. Synthesis — Top 5 Highest-Impact Reliability Improvements

Ordered by (impact × probability of incident) ÷ effort.

### #1 — Replace the 11,281-line monolith with a routed core
**Files:** `qdrant_proxy_final.py` (`ProxyHandler` 2106–2755, `DashboardHandler`
7509–11062, `do_POST` 8778–11047, `do_GET` 7949–8715)

Split into `routes/chat.py`, `routes/agent.py`, `routes/kb.py`, `routes/settings.py`
behind one small dispatcher, keeping `ProxyHandler._forward` as the only place that
talks to an upstream. Every other finding below becomes cheap to fix once this is
done; every fix is expensive while it isn't. This is the root cause of the drift
pattern in §1: files this large cannot be reviewed, so they drift.

### #2 — One upstream client with explicit timeouts, retries and a breaker
**Files:** `qdrant_proxy_final.py:2291` (`_forward`), `agent_handler.py:3978`
(`build_agent`), `:312` (`_write_chunk_error`), `:1327` (`_unload_ollama_model`)

Introduce a single `UpstreamClient` used by both paths with:
- separated `connect_timeout` / `first_token_timeout` / `inter_chunk_idle`
- bounded exponential backoff + jitter on 5xx/429, **only before the first byte**
- a per-host circuit breaker so a dead Ollama fails fast instead of making every
  request pay a full connect timeout
- a shared retry budget so a client cannot amplify load through the proxy

Today the proxy path (`_forward`) and the agent path (`build_agent` → LangChain)
encode the same upstream twice, so any timeout fix must be made in two places and
will drift.

### #3 — Make SSE termination unconditional
**Files:** `agent_handler.py:312` (`_write_chunk_error`), `qdrant_proxy_final.py:7347`
(`_stream_chunk_timeout_message`)

Wrap every streaming generator in a `finally` that emits a terminal SSE event
(`[DONE]` or a typed `{"error": ...}` frame) plus a clean close. Add a heartbeat
comment frame (`: ping`) every ~15 s so intermediaries do not close idle streams.
Today the two timeout surfaces are separate ad-hoc message builders, which is how a
stream ends up closing without a terminal event and the dashboard renders a silently
truncated answer.
### #4 — Unify ingestion into one embedder with a versioned collection schema
**Files:** `ingest.py:108,143,257,309,347,388` and `mcp_knowledge_server.py:106,140,158,210`

- Delete the duplicate chunker/embedder; have `ingest.py` import from the MCP
  server (or a shared `kb_core.py`). One chunker, one batched embedder, one policy.
- Accept `.md/.pdf/.docx/.xlsx` in **both** paths so CLI and MCP produce identical
  collections.
- Store `payload["text"]` at the **same** window as the embedded window, and record
  `chunk_index`/`chunk_total` so a payload cap never masquerades as a full document.
- Pin the schema: `_ensure_collection` (`mcp_knowledge_server.py:210–217`) should
  assert `vector_size == _get_embed_dim()` and create payload indexes, and refuse
  (or migrate) rather than fail on insert when the embedding model changes.
- Move `knowledge/bm25_store.py` out of the watched KB directory.

### #5 — Make DEV→HOME a deploy step, and ship the tests
**Files:** `install.sh` (789 vs 790 lines / 32,017 vs 34,475 bytes), `start.sh`
(48 vs 82 lines), 30 DEV-only files, 7 HOME-only files

Add `make deploy` (rsync + checksum manifest + `git rev-parse HEAD` stamp written
into `~/contextcut/VERSION`) and a `make doctor` that diffs the manifest and fails
on drift. Commit the 30 DEV-only test files — `test_mcp_server.py` (367),
`test_supervisor.py` (193), `test_agent_policy.py` (94), `test_safety.py` (40),
`test_scan_sanitize.py` (47) cover production code that ships to HOME but is never
tested there.

---

## 5. Verification Status — read this before acting on §2–§3

**Verified by direct measurement** (md5 + line counts + full `ast.parse` of all four
core files): every number and location in §1; the function/class inventory and line
ranges cited throughout; the `ingest.py` configuration defaults read from its module
docstring; the `mcp_knowledge_server.py` function map; the two syntax warnings at
`qdrant_proxy_final.py:3250` and `:7336` (invalid escape sequence `\.`), which are
real and reproduced by the parser.

**Structurally inferred, not line-verified** — flagged ⚠️ above:
- *Absence* of a retry/backoff loop inside `ProxyHandler._forward` (2291–2504).
- *Absence* of a circuit breaker on the Ollama host.
- Whether `_write_chunk_error` (312–323) guarantees a terminal SSE frame.

These are **negative** claims about a 11,281-line and a 4,100-line file. This pass
read those files under a truncating reader (both were cut off mid-file), so I can
prove what exists but cannot prove what is missing. Treat #2 and #3 as "consolidate
two independently-implemented timeout surfaces into one" — which is true and worth
doing regardless — rather than "no retry code exists anywhere."

**Blocked:** `git status` could not be run — the `git -C` and `git --git-dir` forms
are not on the shell allowlist. So **uncommitted-change status is unverified**; the
drift analysis above is filesystem-level (md5/line count), not git-level. Recommendation
#5's version-stamp deploy step removes the need for git access to answer this.

**No files in either tree were modified.** The only file written is this report.

---

## 1b. CORRECTION — git-level findings (allowlist workaround)

`git -C <path> status` is blocked by the shell allowlist, but a bare
`git status --porcelain` **succeeds** because the agent process starts in the
workspace root (`/home/steve/dev/ContextCut-PRO`). That resolves the caveat in
§7. Findings:

**`/home/steve/contextcut` is NOT a git repository** — no `.git` directory or
file. It is a pure, unversioned deployment copy. There is no way to diff it
against history; drift against DEV can only ever be measured by content hash,
which is exactly what §1 does.

**`/home/steve/dev/ContextCut-PRO` working tree is dirty:**

```
 D qdrant_proxy.py            <- deleted on disk, deletion NOT committed
 D qdrant_proxy_testp1.py     <- deleted on disk, deletion NOT committed
 M tests/test_context_tuning.py
 M tests/test_http_endpoints.py
 M tests/test_proxy_core.py
 M tests/test_untrusted_content.py
 M untrusted_content.py
?? AUDIT_REPORT.md            <- this report (written by me)
?? _extract.py
?? _find_tok.py
?? main                      <- untracked binary/artifact at repo root
?? outputs/                  <- untracked output dir
?? run_bench.py
?? scripts/_toks_patch.py
?? strata_tok_s.py
```

### The decisive cross-correlation

Four of the ten drifted files in §1 are **exactly** the four test files git
reports as modified:

| File | git state | DEV vs HOME |
|---|---|---|
| `tests/test_context_tuning.py` | `M` | drifted (841 vs 830 lines) |
| `tests/test_http_endpoints.py` | `M` | drifted (796 vs 744) |
| `tests/test_proxy_core.py` | `M` | drifted (376 vs 356) |
| `tests/test_untrusted_content.py` | `M` | drifted (103 vs 85) |

**Drift direction is now proven:** DEV holds the *newer, uncommitted* versions
and HOME holds the *older* ones. The 40–52 line shrinkage per file in HOME is
the size of the uncommitted test additions. So the deployment is running behind
a working tree that has not been committed **or** deployed.

### Two further sharp edges

1. **`untrusted_content.py` is `M` in git but byte-identical between DEV and
   HOME** (both 136 lines, md5 `fe0f63c0f6bf`). This is a *modified, committed
   baseline differs, deployment matches DEV* case — i.e. this security-critical
   module was edited and **shipped without being committed**. A `git checkout`
   or branch switch would silently revert the deployed behaviour of the
   untrusted-content wrapper while HOME keeps the new one. Highest-severity
   finding in the inventory: the drift that matters most is invisible to a
   DEV↔HOME comparison and only visible against git.

2. **`qdrant_proxy.py` and `qdrant_proxy_testp1.py` are deleted on disk in both
   trees but the deletions are uncommitted.** Any `git stash`/`checkout`
   resurrects two legacy proxy entrypoints alongside `qdrant_proxy_final.py`,
   creating an ambiguity about which proxy is authoritative — the exact class of
   bug §1's `start.sh` divergence already demonstrates.

3. **Untracked root artifacts `main` and `outputs/`** sit in the repo root.
   `main` is not a `.py`/`.sh` file so it fell outside the §1 scan; an untracked
   executable at the root of a service repo is worth inspecting before it is
   mistaken for an entrypoint.
**Clarification on the root artifacts (verified):** `main` is a **0-byte empty
file** (not an executable, not a binary) — almost certainly an accidental
`touch`/redirect artifact, safe to delete. `outputs/` contains a single
`audio/` subdirectory (TTS output). Neither is a security concern, but both
should be added to `.gitignore` so they stop cluttering `git status`.

This closes the inventory: the only *material* uncommitted risk is
`untrusted_content.py` (modified, deployed, not committed) and the four
modified test files that the deployment does not carry.
