# Agent Instructions

## Workflow
- Edit files ONLY in `~/dev/ContextCut-PRO/` (git repo).
- After editing, `cp` changed files to `~/contextcut/`. Never edit `~/contextcut/` directly.
- After code changes, ASK the user to restart the proxy (`./start.sh` / `./stop.sh`). Do NOT kill or restart it automatically.

## Tool Discipline (Important: 16K context)
- Do NOT run broad `ls` or repo-wide `.` `Grep` calls. Always scope `Grep` to a specific directory or file.
- Never read full files over 200 lines; always use `offset` and `limit` (especially on `qdrant_proxy_final/legacy.py`).
- Check **Key Files** below first. Only read `docs/` or `CAPABILITIES.md` when the task requires that subsystem.

## Key Files
- `qdrant_proxy_final/` — main PRO server package:
  - `__init__.py` — façade forwarding reads/writes to `legacy.py`
  - `legacy.py` — core proxy, globals, Qdrant/OntoRank helpers, CLI (`--doctor`)
  - `dashboard_handler.py` — HTTP `do_GET` / `do_POST` routes & streaming
  - `pages.py` — embedded dashboard HTML/JS/CSS
- `jepa_protocol.py` — JEPA visual memory (ingest, lazy decode, recall formatting)
- `agent_handler.py` — LangChain agent tools, `ContextTuningMiddleware`, HITL approval list
- `capabilities.py` / `CAPABILITIES.md` — self-knowledge doc & meta-question router
- `ingest.py` — Qdrant file watcher + ingester
- `orchestrator.py` — multi-cycle coding orchestrator (parallel worktrees, TTS handoffs)
- `diffusion/worker.py` — Windows RTX 4090 image worker (`192.168.137.1:8189`)
- `tts/client.py` / `tts/tools.py` — BlueTTS client & agent tools
- `scheduler.py` — recurring/webhook jobs & unified inbox
- `cc-free.py` — free edition

## Critical Rules
- `.env` overrides defaults in `qdrant_proxy_final/legacy.py`.
- HITL approval list lives ONLY in `HumanInTheLoopMiddleware(interrupt_on=...)` inside `build_agent()` (`agent_handler.py`).
- Ollama runs on Windows at `http://192.168.137.1:11434`.
- Subsystem details (Diffusion, TTS, Checkpoints, Scheduler, Config vars): see `CAPABILITIES.md` or `docs/`.
