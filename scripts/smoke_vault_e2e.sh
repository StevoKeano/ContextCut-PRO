#!/usr/bin/env bash
set -euo pipefail

REPO="${REPO:-/home/steve/dev/ContextCut-PRO}"
ENV_FILE="${ENV_FILE:-/etc/contextcut/anchor-flush.env}"
LEDGER_DB="${LEDGER_DB:-/var/lib/contextcut/ownership_ledger.db}"
AUDIT_DB="${AUDIT_DB:-/var/lib/contextcut/lease_audit.db}"
GATE_URL="${GATE_URL:-http://127.0.0.1:8790}"

DOC_ID="${DOC_ID:-seller.pdf}"
EXPECTED_TX="${EXPECTED_TX:-2ee8b0c00e853f5c6483bc43e8430ae43f8304e6ac638512835c5c0423c2e56e}"
ANCHOR_TXID="${ANCHOR_TXID:-8d7b0babaadfcb86bb7c62a9cf2b54a68040cddd38fd3b69655ccc2e237d06ec}"
EXPECTED_ROOT="${EXPECTED_ROOT:-6a0af1b63cad1500bd42b04ae1b9208ca2a994d38ac38508fd86a2f26f25b1d4}"
OWNER_PUBKEY="${OWNER_PUBKEY:-WA9YEtITOiqQWhhvS6MVAUZ2V/Gf83OTX6WnISUw51Q=}"

need() { command -v "$1" >/dev/null 2>&1 || { echo "FAIL: missing $1" >&2; exit 2; }; }
need sqlite3; need curl; need jq; need python3

[ -r "$LEDGER_DB" ] || { echo "FAIL: unreadable $LEDGER_DB" >&2; exit 2; }
[ -r "$AUDIT_DB" ]  || { echo "FAIL: unreadable $AUDIT_DB" >&2; exit 2; }

if [ -r "$ENV_FILE" ]; then
  set -a; source "$ENV_FILE"; set +a
fi

# 1. Ledger mint + batch_id=3 anchor check
ROW=$(sqlite3 -separator '|' "$LEDGER_DB" \
  "SELECT action, anchor_status, COALESCE(batch_id,''), COALESCE(anchor_txid,'')
   FROM ownership_tx
   WHERE doc_id = '${DOC_ID}' AND tx_hash = '${EXPECTED_TX}'
   ORDER BY id DESC LIMIT 1;")
IFS='|' read -r action status batch_id anchor_txid <<<"$ROW"
[ "$action" = "MINT" ] || { echo "FAIL: expected MINT, got '$action'" >&2; exit 1; }
[ "$status" = "ANCHORED" ] || { echo "FAIL: expected ANCHORED, got '$status'" >&2; exit 1; }
[ "$batch_id" = "3" ] || { echo "FAIL: expected batch_id=3, got '$batch_id'" >&2; exit 1; }
[ "$anchor_txid" = "$ANCHOR_TXID" ] || { echo "FAIL: anchor_txid mismatch" >&2; exit 1; }
echo "OK: ledger MINT+ANCHORED ($DOC_ID, batch_id=3)"

# 2. On-chain Merkle root verification
PYTHONPATH="$REPO" CC_LEDGER_DB="$LEDGER_DB" python3 - <<PY
import sys, bsv_anchor
anchor = bsv_anchor.BsvTestnetAnchor()
res = anchor.verify_anchor_v2("${ANCHOR_TXID}", expected_root_hex="${EXPECTED_ROOT}")
ok = res.get("verified") if isinstance(res, dict) else bool(res)
if not ok:
    print(f"FAIL: verify_anchor_v2 returned {res!r}", file=sys.stderr)
    sys.exit(1)
print("OK: verify_anchor_v2")
PY

# 3. Health + Lease + PNG Tile + Close + Replay Check
curl -fsS "${GATE_URL}/api/health" | jq -e '.ok == true' >/dev/null
echo "OK: tile_gate health"

LEASE_RESP=$(curl -fsS -X POST "${GATE_URL}/api/vault/lease" \
  -H "Content-Type: application/json" \
  -d "{\"doc_id\":\"${DOC_ID}\",\"user_id\":\"${OWNER_PUBKEY}\",\"ttl\":60}")

TOKEN=$(printf '%s' "$LEASE_RESP" | jq -r '.lease_token // empty')
SID=$(printf '%s' "$LEASE_RESP" | jq -r '.session_id // empty')
[ -n "$TOKEN" ] && [ -n "$SID" ] || { echo "FAIL: lease missing token/session_id" >&2; exit 1; }
echo "OK: lease issued (sid=${SID:0:12})"

HDR_FILE=$(mktemp); BODY_FILE=$(mktemp); REPLAY_BODY=$(mktemp)
trap 'rm -f "$HDR_FILE" "$BODY_FILE" "$REPLAY_BODY"' EXIT

CODE=$(curl -sS -o "$BODY_FILE" -D "$HDR_FILE" -w '%{http_code}' \
  -H "Authorization: Bearer ${TOKEN}" \
  "${GATE_URL}/api/vault/tile/${DOC_ID}/0?row=0&col=0")
[ "$CODE" -eq 200 ] || { echo "FAIL: tile HTTP $CODE" >&2; exit 1; }
grep -qi '^content-type: image/png' "$HDR_FILE" || { echo "FAIL: tile not image/png" >&2; exit 1; }
grep -qi '^cache-control:.*no-store' "$HDR_FILE" || { echo "FAIL: missing no-store" >&2; exit 1; }
grep -qi '^x-tile-ref: p0:r0c0' "$HDR_FILE" || { echo "FAIL: missing X-Tile-Ref" >&2; exit 1; }
[ "$(wc -c <"$BODY_FILE")" -gt 1024 ] || { echo "FAIL: PNG payload too small" >&2; exit 1; }
echo "OK: tile p0:r0c0 ($(wc -c <"$BODY_FILE") bytes)"

CLOSE_RESP=$(curl -fsS -X POST "${GATE_URL}/api/vault/lease/close" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"session_id\":\"${SID}\"}")
printf '%s' "$CLOSE_RESP" | jq -e '.status == "closed"' >/dev/null
echo "OK: lease closed"

REPLAY_CODE=$(curl -sS -o "$REPLAY_BODY" -w '%{http_code}' \
  -H "Authorization: Bearer ${TOKEN}" \
  "${GATE_URL}/api/vault/tile/${DOC_ID}/0?row=0&col=0")
[ "$REPLAY_CODE" -eq 401 ] || {
  echo "FAIL: expected 401 on closed lease replay, got $REPLAY_CODE ($(cat "$REPLAY_BODY"))" >&2
  exit 1
}
jq -e '.error == "lease revoked"' "$REPLAY_BODY" >/dev/null || {
  echo "FAIL: expected error=\"lease revoked\", got $(cat "$REPLAY_BODY")" >&2
  exit 1
}
echo "OK: closed lease replay rejected (401 lease revoked)"

# 4. Audit log check for this session
EVENTS=$(sqlite3 "$AUDIT_DB" \
  "SELECT group_concat(event, ',') FROM (
     SELECT event FROM lease_log WHERE session_id = '${SID}' ORDER BY id ASC
   );")
for ev in LEASE_ISSUED TILE_SERVED LEASE_CLOSED; do
  case ",$EVENTS," in
    *",$ev,"*) ;;
    *) echo "FAIL: missing $ev in lease_audit.db (got '$EVENTS')" >&2; exit 1 ;;
  esac
done
echo "OK: lease_audit.db events ($EVENTS)"
