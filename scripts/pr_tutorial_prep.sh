#!/usr/bin/env bash
set -euo pipefail

RANGE="${1:-HEAD~1..HEAD}"
SLUG="${2:-$(echo "$RANGE" \vert{} tr -c 'a-zA-Z0-9._-' '-' \vert{} sed 's/-\+/-/g; s/^-//; s/-$//')}"
DATE_STR="$(date +%Y-%m-%d)"
TARGET_HTML="${DATE_STR}-${SLUG}.html"
REPO_NAME="$(basename "$PWD")"
OUT_PROMPT="/tmp/tutorial-${SLUG}.md"
OUT_CTX="/tmp/pr_context_${SLUG}.md"

# 1. Capture real git context (zero-read input for Chat-mode Lab Factory)
{
  echo "# Git Context for ${RANGE}"
  echo ""
  echo "## git log --stat"
  echo '```text'
  git log --stat "${RANGE}"
  echo '```'
  echo ""
  echo "## git diff --stat"
  echo '```text'
  git diff --stat "${RANGE}"
  echo '```'
  echo ""
  echo "## git diff (full)"
  echo '```diff'
  git diff "${RANGE}"
  echo '```'
} > "${OUT_CTX}"

# 2. Render template safely via Python (no sed &, |, or \ issues)
python3 - <<PY
from pathlib import Path
tpl = Path("templates/pr_tutorial_prompt.md").read_text(encoding="utf-8")
repls = {
    "{{REPO_NAME}}": "${REPO_NAME}",
    "{{COMMIT_SHA_OR_PR_RANGE}}": "${RANGE}",
    "{{SLUG}}": "${SLUG}",
    "{{TARGET_HTML}}": "${TARGET_HTML}",
}
for k, v in repls.items():
    tpl = tpl.replace(k, v)
Path("${OUT_PROMPT}").write_text(tpl, encoding="utf-8")
PY

echo "Ready!"
echo "  Target HTML : docs/${TARGET_HTML}"
echo "  Prompt file : ${OUT_PROMPT}"
echo "  Git context : ${OUT_CTX} ($(wc -l < "${OUT_CTX}") lines)"
echo ""
echo "Next: paste/upload ${OUT_PROMPT} + ${OUT_CTX} into ContextCut-PRO Chat mode"
echo "(do NOT run orch_manager.py), save the emitted /tmp/build_pr_${SLUG}.py,"
echo "and launch it in tmux."
