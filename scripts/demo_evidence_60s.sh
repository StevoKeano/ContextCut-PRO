#!/usr/bin/env bash
set -euo pipefail

REPO="${REPO:-/home/steve/dev/ContextCut-PRO}"
TXID="f6a534ae9e2959cb0f511726305722cf8cb2303bcb917677555b10923a479aef"
ROOT_HEX="e1c56320f0cc487e882169a46c2147aa7d9abaa384557b74c110976ab3348270"
TOTAL=8

failures=0

run_step() {
  local label="$1"
  shift
  echo
  echo "=== ${label} ==="
  set +e
  "$@"
  local rc=$?
  set -e
  if [ "$rc" -eq 0 ]; then
    echo "[PASS] ${label} (exit=0)"
  else
    echo "[FAIL] ${label} (exit=${rc})"
    failures=$((failures + 1))
  fi
}

check_health_and_timer() {
  curl -fsS --max-time 5 http://127.0.0.1:8790/api/health && echo
  systemctl list-timers --no-pager contextcut-anchor-flush.timer
}

check_register_head() {
  git -C "$REPO" tag -l "evidence-*" --sort=-creatordate
  head -n 5 "$REPO/docs/evidence-register.md"
}

run_step "1/${TOTAL} CC-E04: Live tile_gate health & anchor flush timer" check_health_and_timer
run_step "2/${TOTAL} CC-E05: Dual-path bsv_testnet anchor verification" \
  env PYTHONPATH="$REPO" python3 "$REPO/scripts/dual_provider_verify_poc.py" \
    --txid "$TXID" --expected-root-hex "$ROOT_HEX" --min-confirmations 1
run_step "3/${TOTAL} CC-E06: Real-clock timed-loan expiry (TTL=2s)" \
  python3 "$REPO/scripts/timed_loan_expiry_poc.py" --ttl-seconds 2
run_step "4/${TOTAL} CC-E07: Multi-party custody & return-only revalidation" \
  python3 "$REPO/scripts/multi_party_custody_poc.py"
run_step "5/${TOTAL} CC-E08: Adversarial refusal (replay, rollback, transfer, retirement)" \
  env PYTHONPATH="$REPO" python3 "$REPO/scripts/adversarial_refusal_poc.py"
run_step "6/${TOTAL} CC-E09: Independent-observer STATE_UNCERTAIN gating" \
  python3 "$REPO/scripts/independent_observer_poc.py"
run_step "7/${TOTAL} CC-E10: 2-of-3 Shamir threshold committee & binding" \
  python3 "$REPO/scripts/threshold_committee_poc.py"
run_step "8/${TOTAL} CC-E01..E03: Evidence tags & register header" check_register_head

echo
if [ "$failures" -eq 0 ]; then
  echo "SUMMARY: ALL ${TOTAL} DEMO CHECKS PASSED (exit=0)"
  exit 0
else
  echo "SUMMARY: ${failures} DEMO CHECK(S) FAILED (exit=1)"
  exit 1
fi
