# Engineering Mandate: pstack Rigor Audit & Hardening for ~/dev/ContextCut-PRO

Execute a disciplined engineering audit and targeted hardening pass on the git repository at `~/dev/ContextCut-PRO` (`qdrant_proxy_final.py`, `agent_handler.py`, `ingest.py`, `mcp_knowledge_server.py`, `coding_agent.py`, `scheduler.py`, and dashboard/proxy handlers) strictly governed by the following `pstack` rules:

1. **Workspace & Deployment Boundary:**
   - Perform all edits, git operations, and test runs strictly inside `~/dev/ContextCut-PRO`. Do NOT modify files in the live runtime directory `~/contextcut` directly.
2. **Understand Existing Flow First (No Blind Edits):**
   - Before modifying any file, map the exact execution path, state ownership, and lock/thread boundaries for the target subsystem.
3. **Fix Root Causes, Not Symptoms (Attack the Premise):**
   - Trace any race condition, stale state, silent exception swallow, or UI/backend desync (`tokBadge`, `/api/strata/metrics`, KaTeX rendering, or session locks) to the first wrong state. Do not add caller-side retries or defensive band-aids over broken state transitions.
4. **Model the Domain & Enforce Boundary Discipline:**
   - Replace fragile multi-boolean state combinations (e.g., session/approval/stream/provider states) with explicit, valid state transitions. Validate inputs and external payloads at HTTP/IPC boundaries (`do_POST`, `_handle_*`, Qdrant/Ollama/Strata responses) and keep internal helpers clean.
5. **Laziness Protocol & Subtract Before Adding:**
   - Produce the smallest diff that solves each verified issue. Remove dead code, redundant fallbacks, or duplicated HTML/handler logic before adding new code. Do not introduce speculative abstractions.
6. **Idempotency & Concurrency Safety:**
   - Ensure startup, `.env` sync, Qdrant collection checks, session persistence (`.contextcut_sessions.db`), and approval gates converge safely under retries, disconnects, or concurrent requests without lock contention or orphaned state.
7. **Prove It Works (Mandatory Verification):**
   - Every change MUST be proven against real behavior: run `pytest` inside `~/dev/ContextCut-PRO` (writing focused behavioral tests for every bug fixed or invariant enforced) and verify HTTP handlers/SSE streams against mocked or isolated test ports without disrupting the live instance on ports 18787/18788. Do not mark any unit complete without captured verification output.

## Deliverables
- Minimal, atomic commits on a dedicated branch (`refactor/pstack-hardening`) in `~/dev/ContextCut-PRO`.
- Behavioral pytest suite covering state transitions, boundary validation, and idempotency.
- A concise verification report (`PSTACK_AUDIT_REPORT.md` in `~/dev/ContextCut-PRO` and orchestration output in `~/.contextcut/orchestrations/`) listing: Root Cause -> Minimal Diff -> Proof Command & Output.
