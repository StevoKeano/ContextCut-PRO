# Agent Instructions

## Workflow
- Edit files in `~/dev/ContextCut-PRO/` (workspace, git repo)
- After editing, `cp` changed files to `~/contextcut/` (deployed directory)
- Do NOT edit `~/contextcut/` files directly — edit workspace, then copy

## Restart Policy
- After making code changes, ASK the user to restart the proxy.
- Do NOT kill or restart the proxy automatically.
- The user runs `./start.sh` and `./stop.sh` manually.

## Key Files
- `qdrant_proxy_final/` — main PRO server package:
  - `__init__.py` — live façade forwarding reads/writes to `legacy.py`
  - `legacy.py` — core proxy logic, globals, Qdrant/OntoRank helpers, CLI (`--doctor`)
  - `dashboard_handler.py` — HTTP `do_GET` / `do_POST` routes and streaming handlers
  - `pages.py` — embedded HTML/JS/CSS dashboard assets
- `agent_handler.py` — LangChain agent tools + checkpoint system
- `capabilities.py` — self-knowledge: capabilities doc loader, always-on blurb, meta-question router
- `CAPABILITIES.md` — user-facing capabilities/usage doc (single source of truth for self-knowledge)
- `cc-free.py` — free edition
- `ingest.py` — Qdrant file watcher + ingester

## Config
- `.env` overrides defaults in `qdrant_proxy_final/legacy.py`
- `CONTEXTCUT_MODEL` — chat model (default `qwen3:14b-q8_0`)
- `CONTEXTCUT_CTX_LIMIT` — context window (default 32768, now 16384)
- `CONTEXTCUT_SCAN_MODEL` — separate model for confidence scan (default: unset = disabled).
  Must be different from the agent model to avoid self-evaluation.
  E.g. `qwen3:4b` or `llama3.2:1b-instruct-q4_K_M`
- `CONTEXTCUT_CODING_REASONING_BUDGET_TOKENS` — Strata thinking cap for `coding_agent.py` /
  `orchestrator.py` (default 256; `0` disables); CLI: `--reasoning-budget-tokens`.
- `orchestrator.py --parallel-workers N` (default 1, max 4) — cycle-1 multi-mandate prompts are
  split by `plan_subtasks` into N subtasks run concurrently in isolated `git worktree` copies
  (`<cycle-dir>/worktrees/worker-N`); per-worker `git diff` patches are applied to the main
  workspace, worktrees are removed before `collect_git_info`/gate, and a failed apply records
  `CheckResult(name="worktree_merge", passed=False)` so the gate fails closed into a fix cycle.
  Tests: `tests/test_parallel_orchestrator.py`.
- `CONTEXTCUT_REASONING_BUDGET_TOKENS` — Strata thinking cap for dashboard chat/agent requests
  (default 256; `0` disables). Stale browser `cc_maxTok` values below 16384 auto-migrate once.
- Agent-mode `build_agent()` sends `max_tokens` from `CONTEXTCUT_MAX_TOKENS` (fallback 16384);
  `ContextTuningMiddleware` uses the same ceiling for every turn.
- `CONTEXTCUT_USE_OPENCODE` / dashboard ⌨ OpenCode toggle — route Agent runs through `opencode run`.
- `CONTEXTCUT_OPENCODE_AUTO` — pass `--auto` to `opencode run` (default **1**). Without it,
  non-interactive runs auto-REJECT every permission prompt ("The user rejected permission to
  use this specific tool call") and the agent dies mid-task. Editable via the dashboard
  "auto-approve" checkbox next to `-c cache`.
- `CONTEXTCUT_OPENCODE_CACHE` — pass `-c` (continue last OpenCode session).
- `CONTEXTCUT_AGENT_RECURSION_LIMIT` — LangGraph graph step ceiling for dashboard agent runs
  (default 150, minimum 25). Raise it for long multi-tool builds; a friendly step-limit error
  is shown when reached. Used by `build_agent()` and all `/api/agent` invoke/stream paths.

## Local Diffusion (separate GPU worker)
- `diffusion/worker.py` runs on the Windows RTX 4090 host in native Windows Python (`Z:\contextcut\diffusion-venv`), not on Ubuntu; stdlib `http.server` binds `DIFFUSION_HOST:DIFFUSION_PORT` (default `0.0.0.0:8189`).
- Ubuntu proxy setting `DIFFUSION_WORKER_URL` must be `http://192.168.137.1:8189`; `DIFFUSION_ENABLED` (default true) is editable under Settings → LLM Provider.
- Remote workers return absolute image URLs (`http://192.168.137.1:8189/outputs/images/<name>`); override with `DIFFUSION_IMAGE_BASE_URL`. The worker serves those files from its own `DIFFUSION_OUTPUT_DIR` (default `.\outputs\images`).
- Worker-side `DIFFUSION_PUBLIC_HOST` controls the host in generated URLs (default `127.0.0.1`; Windows start script sets `192.168.137.1`).
- `DIFFUSION_IDLE_TIMEOUT` (default 300s) unloads the single active pipeline when idle and no generation lock is held.
- Before image requests the proxy evicts all loaded Ollama models; before any LLM chat/completion request (including agent turns) it calls `POST /internal/unload`. Both now act on the same Windows 4090.
- Settings → LLM Provider has a Test Worker button (`GET /api/diffusion/test?url=...`) that probes `/health` from the proxy host; dashboard chat renders `/outputs/images/*.png` inline when the URL origin is the proxy or configured image base.
- Image tool calls show an indeterminate progress card in dashboard chat (model, prompt, elapsed timer); worker-driven real step progress is deferred.
- Worker `/health` samples `nvidia-smi` every 5s (`DIFFUSION_GPU_SAMPLE_INTERVAL`) for GPU util/memory/temp/power; dashboard polls `/api/diffusion/status` every 5s during image generation.
- Scripts: PowerShell `install-diffusion.ps1` (admin; one combined `pip install` with matched `torch`/`torchvision` cu126 pair plus unpinned diffusers stack, CUDA assert + import smoke test, `pip freeze > requirements-diffusion.lock.txt`, inbound firewall rule for TCP 8189 from `192.168.137.0/24`), `start-diffusion.ps1`, `stop-diffusion.ps1`. Stop falls back to a command-line/port scan when the PID file is stale; start checks port 8189 before launching, waits for a Python worker process to own that port instead of probing HTTP (the first `nvidia-smi` sample can be slow), and rewrites the PID file to the actual owner. Python 3.13.5 is supported. Linux bash scripts remain for local/WSL use.
- Stage 1 model keys: `z-image-turbo`, `flux2-klein`, `flux1-dev`, `flux1-kontext`, `auto`; FP8 single-file, GGUF, and other quantized variants are intentionally out of scope.
- Worker `DIFFUSION_MODEL_ROOT` (default `Z:\contextcut\models\official`, set by `start-diffusion.ps1`) points to self-contained diffusers directories; a missing directory falls back to the HF repo ID.
- Z-Image source is separate from `DIFFUSION_MODEL_ROOT`: `DIFFUSION_Z_IMAGE_MODEL` defaults to `Z:\models\Z-Image-Turbo-Heretic`; when that directory exists the worker loads it directly, otherwise it falls back to `Tongyi-MAI/Z-Image-Turbo`. Flux models continue to use `DIFFUSION_MODEL_ROOT`.
- Worker `DIFFUSION_AUTO_TEXT_MODEL`, `DIFFUSION_AUTO_EDIT_MODEL`, `DIFFUSION_AUTO_INPAINT_MODEL`, and `DIFFUSION_AUTO_MULTIREF_MODEL` override `auto`; defaults are text/inpaint `z-image-turbo`, edits/multi-reference `flux2-klein`.
- Proxy `diffusion_client.model_ids()` caches worker `/v1/models` for 30s so dashboard and `/v1/models` lists follow the worker without code edits; fallback list is used if the worker is offline.

## Local TTS (always-on BlueTTS service)
- `tts/client.py` is an async client for BlueTTS (BlueV3 ONNX) at `TTS_BASE_URL` (default `http://localhost:8000/v1`), auth `Bearer TTS_API_KEY` (default `local`). ContextCut never starts or manages the server process; `GET /health` is probed on demand only, so an offline service degrades gracefully.
- The worker runs a single ONNX engine, so all synthesis is serialized with an `asyncio.Lock` on a dedicated loop thread; sync callers use `_run(...)`. Inputs longer than 4000 chars are split at sentence boundaries; multiple WAV chunks are merged while preserving the worker's header (this service reports 44.1 kHz mono 16-bit), and PCM chunks are concatenated.
- `TTS_DEFAULT_VOICE` (default `noa`), `TTS_FORMAT` (default `wav`), `TTS_ENABLED` (default true), `TTS_OUTPUT_DIR` (default `outputs/audio`). Settings → LLM Provider can change these at runtime; values persist via `CredentialManager`.
- OpenAI-compatible routes: `POST /v1/audio/speech` on the proxy (full file or `stream_format="audio"` chunked), `GET /v1/audio/voices`, `GET /v1/models` (adds `bluev3`); dashboard proxies the same routes and adds `/api/tts/status`, `/api/tts/test`, `/api/tts/voices`, `/api/tts/speak`. Audio is served from `/outputs/audio/<name>`.
- Agent tools: `make_tts_tools()` in `tts/tools.py` adds `speak` and `audio_briefing` via `build_agent(extra_tools=...)` when `TTS_ENABLED`. Distinct female role voices: orchestrator/planner → `lily`, implementer/coder → `maya`, verifier/reviewer → `noa`, execution/gate/errors → `shira`, researcher/RAG → `tamar`, assistant → `emma`; `ROLE_LABELS` prepends a spoken role tag. `[voice]` markers and `<en>/<he>/...` spans are preserved; markdown/URLs are stripped.
- `orchestrator.py` synthesizes role-tagged handoffs by default (`--no-tts-live` disables) and POSTs each segment to the dashboard via `/api/tts/announce` for live browser playback; click the 🎧 Live button once to unlock Chrome/Edge autoplay and start polling `/api/tts/events`. Each run also writes `audio/handoff.jsonl`, per-segment WAVs, and `audio/handoff.wav` plus `/outputs/audio/handoff-<id>.wav` replay URL into each artifact dir. The final report prints a full `http://<host>:<dashboard-port>/outputs/audio/...` replay URL (`CONTEXTCUT_DASHBOARD_HOST`/`CONTEXTCUT_DASHBOARD_PORT` override host/port). Host-local `aplay` playback is opt-in via `--tts-local-play`; `CONTEXTCUT_TTS_PLAYER` overrides that player (`aplay -q` by default). Use `python3 orchestrator.py --replay <artifact-dir>` to replay the combined log on the host.
- Dashboard 🔊 button speaks the last reply; successful `/api/embed/reingest` emits a short spoken alert. `verify_tts.py` is the live smoke test (health + multi-voice `.wav` + non-empty check); `tests/test_tts.py` covers units with mocked HTTP.

## Context Tuning
- `ContextTuningMiddleware` (`agent_handler.py`) head+tail clamps tool output and shrinks the model call that follows a tool result.
- `CONTEXTCUT_TOOL_OUTPUT_MAX_CHARS` — default tool output clamp (default 4000; 0 disables)
- `CONTEXTCUT_READ_FILE_OUTPUT_MAX_CHARS` — `read_file` clamp (default 12000)
- `CONTEXTCUT_SEARCH_OUTPUT_MAX_CHARS` — `vector_search` clamp (default 6000)
- `CONTEXTCUT_TOOL_TURN_REASONING` — reasoning effort on tool-result turns (default `none`; `off`/`none` disables; STRATA always disables `<think>` after tool results; skipped for Ollama)
 - `CONTEXTCUT_TOOL_TURN_MAX_TOKENS` — `max_tokens` cap on tool-result turns (default 8192; 0 disables)
 - `CONTEXTCUT_AGENT_KB` — automatic KB retrieval on Agent runs (default `0`/off; dashboard 📚 KB toggle or `/api/agent` `kb:true` opts in; explicit `vector_search` unaffected). Enabled lookups are recorded in Context Usage immediately, not only at run completion.



## Self-Knowledge (capabilities)
- Single source of truth: `CAPABILITIES.md`; loaded by `capabilities.py` (`capabilities_text()`, cached).
- Always-on: `CAPABILITIES_BLURB` is appended to the agent system prompt (`get_system_prompt()`)
  and to normal-chat `SYSTEM_BASE` (`qdrant_proxy_final/legacy.py`).
- On-demand: agent tool `contextcut_help()` returns the full doc; `is_meta_question()` in
  `capabilities.py` routes meta questions to a trusted capabilities block in `inject_context()`
  (normal chat) and in the `/api/agent` path.
- Deep-dive RAG: `ContextCut_README.md`, `ContextCut_USER_GUIDE.md`, `ContextCut_CUSTOMER_SETUP.md`
  are ingested into the KB under distinct filenames (the KB's own `README.md` is unrelated).

## Approval (HITL)
- The approval list is defined in exactly one place: `HumanInTheLoopMiddleware(interrupt_on=...)`
  in `build_agent()` (`agent_handler.py`). There is no `.env` var or second definition.
- Tools that pause for Allow/Deny: `shell_exec`, `content_write`, `publish_content`,
  `delete_knowledge`, `git_commit_verified`, `gh_create_pr`
  (all `allowed_decisions: ["approve", "reject"]`).
- `run_python`, `write_file`, `append_file`, and `git_create_branch` do NOT prompt.
- Git tools: `git_create_branch` / `git_commit_verified` / `gh_create_pr` run in
  `AGENT_WORKSPACE`; commits skip secret files (`.env`, `*.key`/`*.pem`, `.ssh`, ...).
- `_shell_is_safe()` (`agent_handler.py`) + `agent_policy.py` are an extra safety gate that
  applies only to `shell_exec`, independent of the approval list.
- The dashboard **Unattended** toggle sets `shell_confirm_mode="always"`, which auto-approves
  ALL HITL actions (not just shell). Default is `ask`.
- `content_write`/`publish_content` come from `aeo/tools.py` (added via `build_agent(extra_tools=...)`).

## Fullscreen Behavior
- When shell_exec permission is requested (Allow/Deny), the code auto-exits fullscreen mode and scrolls to show the buttons.
- Fullscreen toggle: `.right` element gets/removes `fullscreen` class.

## Ollama
- Runs on Windows at `http://192.168.137.1:11434`
- Custom model `qwen2.5-coder:14b-16k` with `PARAMETER num_ctx 16384` created via Modelfile

## Checkpoint System

Every agent tool invocation is checkpointed to disk at `~/.contextcut/checkpoints/{task_id}/{step}.json`.

### Resume After Crash
1. The dashboard shows a **Task:** badge with the current task_id after each agent run.
2. Click **↩ Resume** to auto-fill `/resume <task_id>` or type it manually.
3. On resume, the server injects prior step results as a system message so the agent continues where it left off without re-doing work.

### Dashboard Routes
- `GET /api/checkpoints` — list all task_ids with checkpoint data
- `GET /api/checkpoints/{task_id}` — step details, resume token estimate

### Retention
- Stale checkpoints (>24h) are purged on proxy startup.
- The `CheckpointManager.cleanup(max_age_hours=24)` method can be called ad-hoc.

### Tests
- Unit: `tests/test_checkpoints.py` (23 tests, always run)
- Live: `tests/test_integration.py::TestLiveCheckpointIntegration` (4 tests, `--live` flag)

## Scheduler (scheduled + webhook jobs)
- `scheduler.py` — `JobScheduler` backed by `.contextcut_sessions.db` tables
  `scheduled_jobs` (job_id, name, workspace, prompt, trigger, interval_seconds,
  enabled, last_run) and `scheduled_runs` (run_id, job_id, trigger, started,
  finished, exit_code, pid, log, event_payload).
- `interval_seconds > 0` = recurring; `0` = webhook-only (triggers `github_issue`,
  `ci_failure`; time-based jobs use trigger label `cron`). A daemon thread started
  in `__main__` polls every 15s and spawns
  `python3 orchestrator.py --mode run --workspace <ws> --prompt <prompt>` via
  `subprocess.Popen` (log at `outputs/scheduler/<job_id>-<run_id>.log`);
  a per-run watcher thread records exit codes. Active jobs are not double-spawned.
- Dashboard routes: `GET /api/schedules` (jobs + last 25 runs),
  `POST /api/schedules` (`{"action":"toggle"|"delete"}` or create/upsert),
  `POST /api/webhooks/trigger` `{"job_id", "event_payload"}` → immediate run.
- Unified inbox: `GET /api/inbox` aggregates live `_APPROVALS` agent gates +
  `Supervisor().approvals.list(status="pending")` + finished `scheduled_runs`
  awaiting review (failed until `ack`, successes drop out after 24h;
  `mark_run_reviewed`/`reviewed_at` column). `POST /api/inbox` actions:
  `agent_decision`, `experiment_decision`, `ack_run`;
  `GET /api/inbox/artifacts?run_id=N` previews the matched
  `~/.contextcut/orchestrations/<id>` dir (override:
  `CONTEXTCUT_ORCH_ARTIFACTS_DIR`). Dashboard 📥 Inbox badge polls every 5s.
  Tests: `tests/test_inbox_api.py`.
- `CONTEXTCUT_WEBHOOK_SECRET`: when set, the webhook route verifies
  header `X-Webhook-Token` (or body `secret`) with `hmac.compare_digest`;
  unset = unauthenticated.
- Tests: `tests/test_scheduler.py` (31 tests, mocked `Popen`).
