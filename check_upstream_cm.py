#!/usr/bin/env python3
import subprocess
from pathlib import Path

UPSTREAM_DIR = Path.home() / "dev" / "upstream-context-mode"
REPO_URL = "https://github.com/mksglu/context-mode.git"
STATE_FILE = Path.home() / "dev" / "ContextCut-PRO" / ".upstream_context_mode_sha"
OUT_PROMPT = Path("/tmp/cm_upstream_update.md")


def run(cmd: list[str], cwd: Path | None = None) -> str:
    return subprocess.check_output(cmd, cwd=cwd, text=True).strip()


def main() -> None:
    if not UPSTREAM_DIR.exists():
        run(["git", "clone", "--depth=50", REPO_URL, str(UPSTREAM_DIR)])
    else:
        run(["git", "fetch", "origin", "--depth=50"], cwd=UPSTREAM_DIR)
        run(["git", "reset", "--hard", "origin/main"], cwd=UPSTREAM_DIR)

    head_sha = run(["git", "rev-parse", "HEAD"], cwd=UPSTREAM_DIR)
    last_sha = STATE_FILE.read_text().strip() if STATE_FILE.exists() else ""

    if head_sha == last_sha:
        print(f"Up to date with mksglu/context-mode @ {head_sha[:8]}")
        return

    log_range = f"{last_sha}..{head_sha}" if last_sha else "-n 10"
    commits = run(["git", "log", "--oneline", log_range], cwd=UPSTREAM_DIR)
    stat = run(["git", "diff", "--stat", log_range], cwd=UPSTREAM_DIR) if last_sha else ""
    diff = run(["git", "diff", log_range, "--", "src/"], cwd=UPSTREAM_DIR)[:14000] if last_sha else ""

    lines = [
        f"# Upstream Context-Mode Sync ({last_sha[:8] or 'initial'} -> {head_sha[:8]})",
        "",
        "Review the upstream `mksglu/context-mode` changes below and port any **relevant architectural or behavioral improvements** (FTS5 ranking, truncation thresholds, compaction priority rules, or tool schemas) into our native Python implementation (`context_mode_store.py`, `context_mode_sandbox.py`, `agent_handler.py`, `qdrant_proxy_final.py`).",
        "",
        "Skip TypeScript/Node-only packaging, MCP transport boilerplate, or IDE-specific hooks that do not apply to ContextCut-PRO.",
        "",
        "## Upstream Commits",
        "```text",
        commits,
        "```",
        "",
        "## Changed Files",
        "```text",
        stat,
        "```",
        "",
        "## Upstream `src/` Diff (Truncated)",
        "```diff",
        diff,
        "```",
        "",
        "## Verification",
        "1. Update or add unit tests in `tests/test_context_mode_*.py` covering any ported behavior.",
        "2. Run `python3 -m pytest -q` and verify 0 failures.",
        "",
    ]
    OUT_PROMPT.write_text("\n".join(lines), encoding="utf-8")
    print(f"New upstream changes detected ({last_sha[:8] or 'none'} -> {head_sha[:8]}).")
    print(f"Generated orchestrator prompt at {OUT_PROMPT}")


if __name__ == "__main__":
    main()
