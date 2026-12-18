#!/usr/bin/env bash
set -euo pipefail
TARGET="${1:?Usage: ./tut.sh <commit-sha | pr-number> [--no-push] [--fresh]}"
shift || true
REPO="$(cd "$(dirname "$0")" && pwd)"
cd "$REPO"

if [[ "$TARGET" =~ ^[0-9]+$ ]]; then
  SLUG="pr-${TARGET}"
  REF="pr:${TARGET}"
  LABEL="PR #${TARGET}"
else
  SHA="$(git rev-parse --short "$TARGET")"
  SLUG="${SHA}"
  REF="$SHA"
  LABEL="Commit ${SHA}"
fi

LOG="/tmp/build_tut_${SLUG}.log"
python3 -m py_compile scripts/build_pr_tutorial.py
tmux kill-session -t "tut-${SLUG}" 2>/dev/null || true
tmux new -s "tut-${SLUG}" \
  "TUTORIAL_BASE_URL='${TUTORIAL_BASE_URL:-http://192.168.137.1:11434}' \
   TUTORIAL_MODEL='${TUTORIAL_MODEL:-qwen4-cc:latest}' \
   OLLAMA_NO_THINK='${OLLAMA_NO_THINK:-1}' \
   TUTORIAL_MAX_TOKENS='${TUTORIAL_MAX_TOKENS:-8192}' \
   python3 scripts/build_pr_tutorial.py --ref '${REF}' --slug '${SLUG}' --label '${LABEL}' $* \
   2>&1 | tee -a '${LOG}'"
