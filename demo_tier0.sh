#!/usr/bin/env bash
# demo_tier0.sh — hermetic end-to-end demo of tier1_ed25519 / tier0_attested gating.
# Runs an isolated tile_gate on throwaway temp DBs with BSV disabled and egress blocked.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d /tmp/tier0-demo.XXXXXX)"
PORT=8791
BASE="http://127.0.0.1:${PORT}"

export REPO
export CC_VAULT_DIR="${TMP}/vault"
export CC_AUDIT_DB="${TMP}/audit.db"
export CC_LEDGER_DB="${TMP}/ledger.db"
export CC_LEASE_SECRET="demo-secret-0123456789abcdef0123456789abcdef"
export CC_TILE_GATE_PORT="${PORT}"
export CC_ANCHOR_BACKEND="noop"
export BSV_PENDING_CHANGE_PATH="${TMP}/bsv_pending_change.json"
unset BSV_TESTNET_WIF BSV_WOC_BASE_URL BSV_FEE_RATE
export EGRESS_LOG="${TMP}/blocked_egress.log"
export KEYS_DIR="${TMP}/keys"
export PYTHONPATH="${REPO}${PYTHONPATH:+:${PYTHONPATH}}"

mkdir -p "${CC_VAULT_DIR}" "${KEYS_DIR}"
touch "${EGRESS_LOG}"

cleanup() {
  if [ -n "${SERVER_PID:-}" ]; then
    kill "${SERVER_PID}" 2>/dev/null || true
    wait "${SERVER_PID}" 2>/dev/null || true
  fi
  rm -rf "${TMP}"
}
trap cleanup EXIT

pass=0
fail=0
check() {  # $1=description $2=expected $3=actual
  if [ "$2" = "$3" ]; then
    echo "PASS  $1 ($3)"
    pass=$((pass + 1))
  else
    echo "FAIL  $1 (expected $2, got $3)"
    fail=$((fail + 1))
  fi
}

check_in() {  # $1=description $2=actual $3..=allowed_values
  local desc="$1" actual="$2"
  shift 2
  for allowed in "$@"; do
    if [ "${actual}" = "${allowed}" ]; then
      echo "PASS  ${desc} (${actual})"
      pass=$((pass + 1))
      return
    fi
  done
  echo "FAIL  ${desc} (expected one of [$*], got ${actual})"
  fail=$((fail + 1))
}

check_py() {  # $1=description $2=python_code
  local out
  if out="$(python3 -c "$2" 2>&1)"; then
    echo "PASS  $1${out:+ — ${out}}"
    pass=$((pass + 1))
  else
    echo "FAIL  $1 — ${out}"
    fail=$((fail + 1))
  fi
}

write_pdf() {  # $1=filename $2=label
  python3 - "$1" "$2" <<'EOF'
import fitz, os, sys
doc = fitz.open()
page = doc.new_page(width=612, height=792)
page.insert_text((72, 100), sys.argv[2], fontsize=14)
doc.save(os.path.join(os.environ["CC_VAULT_DIR"], sys.argv[1]))
doc.close()
EOF
}

gen_key() {  # $1=name -> writes 32-byte raw Ed25519 seed, prints base64 pubkey
  python3 - "$1" <<'EOF'
import base64, os, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
priv = Ed25519PrivateKey.generate()
seed_path = os.path.join(os.environ["KEYS_DIR"], f"{sys.argv[1]}.seed")
with open(seed_path, "wb") as f:
    f.write(priv.private_bytes_raw())
os.chmod(seed_path, 0o600)
print(base64.b64encode(priv.public_key().public_bytes_raw()).decode())
EOF
}

sign_doc() {
  # $1=doc_id $2=action $3=key_name $4=from_pub $5=to_pub $6=prev_tx_hash $7=sig_mode $8=extra_json
  python3 - "$@" <<'EOF'
import base64, hashlib, json, os, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import ownership_ledger

doc_id, action, key_name, from_pub, to_pub, prev_tx, sig_mode, extra_json = sys.argv[1:9]
seed_path = os.path.join(os.environ["KEYS_DIR"], f"{key_name}.seed")
priv = Ed25519PrivateKey.from_private_bytes(open(seed_path, "rb").read())
doc_sha256 = hashlib.sha256(
    open(os.path.join(os.environ["CC_VAULT_DIR"], doc_id), "rb").read()
).hexdigest()

payload = ownership_ledger.build_sign_payload(
    doc_id, doc_sha256, action, from_pub, to_pub or None, prev_tx
)
raw_sig = priv.sign(ownership_ledger.canonical_json(payload).encode())
if sig_mode == "valid":
    sig = base64.b64encode(raw_sig).decode()
elif sig_mode == "bitflip":
    corrupted = bytearray(raw_sig)
    corrupted[0] ^= 0x01
    sig = base64.b64encode(bytes(corrupted)).decode()
elif sig_mode == "short":
    sig = "AAAA"
elif sig_mode == "empty":
    sig = ""
else:
    raise ValueError(f"unknown sig_mode: {sig_mode}")

body = {
    "doc_id": doc_id,
    "doc_sha256": doc_sha256,
    "owner_pubkey": from_pub,
    "from_pubkey": from_pub,
    "to_pubkey": to_pub or None,
    "signature": sig,
}
body.update(json.loads(extra_json or "{}"))
print(json.dumps(body))
EOF
}

get_tx_hash() {  # $1=resp_json_path $2=doc_id
  python3 - "$1" "$2" "${BASE}" <<'EOF'
import json, sys, urllib.request
resp = json.load(open(sys.argv[1]))
tx = resp.get("tx") or {}
for k in ("tx_hash", "hash"):
    if tx.get(k):
        print(tx[k])
        sys.exit(0)
state = json.loads(urllib.request.urlopen(f"{sys.argv[3]}/api/vault/ownership/{sys.argv[2]}").read())
for k in ("latest_tx_hash", "last_tx_hash", "head_tx_hash", "tx_hash"):
    if state.get(k):
        print(state[k])
        sys.exit(0)
raise SystemExit(f"could not find tx_hash; resp_tx_keys={list(tx.keys())} state_keys={list(state.keys())}")
EOF
}

echo "== 0. seeding vault, keys, and egress-guarded tile_gate on :${PORT} =="
write_pdf "sample.pdf"  "Tier1 lifecycle demo page"
write_pdf "sample2.pdf" "Tier0 attested demo page"
write_pdf "sample3.pdf" "Tier1 tamper demo page"
write_pdf "sample4.pdf" "Tier1 short-sig demo page"

OWNER_PUB="$(gen_key owner)"
BUYER_PUB="$(gen_key buyer)"
ALICE_PUB="$(gen_key alice)"

(
  cd "${REPO}" && exec python3 - <<'EOF'
import ipaddress, os, runpy, socket

log_path = os.environ["EGRESS_LOG"]
def _is_loopback_host(host):
    if host is None or host == "" or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(str(host).split("%", 1)[0]).is_loopback
    except ValueError:
        return False

def _block(op, host, port):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"BLOCKED {op} {host}:{port}\n")
    raise ConnectionError(f"demo egress guard blocked {op} to {host}:{port}")

_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_orig_getaddrinfo = socket.getaddrinfo

def _guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
        if not _is_loopback_host(address[0]):
            _block("connect", address[0], address[1] if len(address) > 1 else "?")
    return _orig_connect(self, address)

def _guarded_connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
        if not _is_loopback_host(address[0]):
            _block("connect_ex", address[0], address[1] if len(address) > 1 else "?")
    return _orig_connect_ex(self, address)

def _guarded_getaddrinfo(host, port, *args, **kwargs):
    if not _is_loopback_host(host):
        _block("getaddrinfo", host, port)
    return _orig_getaddrinfo(host, port, *args, **kwargs)

socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.getaddrinfo = _guarded_getaddrinfo

runpy.run_module("tile_gate", run_name="__main__", alter_sys=True)
EOF
) >"${TMP}/server.log" 2>&1 &
SERVER_PID=$!

READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    echo "FATAL: tile_gate exited early:"
    cat "${TMP}/server.log"
    exit 1
  fi
  PROBE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/ownership/health-probe.pdf" 2>/dev/null || true)"
  if [ -n "${PROBE}" ] && [ "${PROBE}" != "000" ]; then
    READY=1
    break
  fi
  sleep 0.25
done
if [ "${READY}" -ne 1 ]; then
  echo "FATAL: tile_gate did not become ready on :${PORT}"
  cat "${TMP}/server.log"
  exit 1
fi

echo; echo "== 1. Tier 1 MINT (valid Ed25519 signature) =="
BODY="$(sign_doc sample.pdf MINT owner "${OWNER_PUB}" "" "" valid '{}')"
CODE="$(curl -s -o "${TMP}/r1.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BODY}")"
check "tier1 mint accepted" "200" "${CODE}"
[ "${CODE}" != "200" ] && echo "       r1 body: $(cat "${TMP}/r1.json" 2>/dev/null)"
check_py "tier1 mint attestation_mode" \
  "import json; t=json.load(open('${TMP}/r1.json'))['tx']; assert t['attestation_mode']=='tier1_ed25519', t; print(t['attestation_mode'])"
curl -s "${BASE}/api/vault/ownership/sample.pdf" > "${TMP}/s1.json"
check_py "tier1 readback state" \
  "import json; s=json.load(open('${TMP}/s1.json')); assert s['custody_tier']=='tier1_ed25519' and s['owner_pubkey']=='${OWNER_PUB}' and s['status']=='ACTIVE' and s['chain_valid'] is True, s; print(s['custody_tier'], s['status'])"
MINT_TX_HASH="$(get_tx_hash "${TMP}/r1.json" sample.pdf)" || { echo "FAIL  could not read MINT tx hash"; fail=$((fail + 1)); }

echo; echo "== 2. Tier 1 negative: 1-bit flipped 64B sig + short base64 =="
BAD_FLIP="$(sign_doc sample3.pdf MINT owner "${OWNER_PUB}" "" "" bitflip '{}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BAD_FLIP}")"
check "1-bit flipped 64-byte sig rejected" "403" "${CODE}"
BAD_SHORT="$(sign_doc sample4.pdf MINT owner "${OWNER_PUB}" "" "" short '{}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BAD_SHORT}")"
check "short malformed sig ('AAAA') rejected" "403" "${CODE}"
check_py "sample3 stayed unminted" \
  "import json,urllib.request,urllib.error
try:
    d=json.loads(urllib.request.urlopen('${BASE}/api/vault/ownership/sample3.pdf').read())
    raise AssertionError(f'unexpected record: {d}')
except urllib.error.HTTPError as e:
    assert e.code in (400,404), e.code; print(f'HTTP {e.code}')"

echo; echo "== 3. Tier 0 proof gating (3a-3d bad proofs, 3e unsigned rejected, 3f signed mint) =="
T0A="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" valid '{"attestation_mode":"tier0_attested"}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0A}")"
check "3a tier0 without proof rejected (even if signed)" "403" "${CODE}"

T0B="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" valid '{"attestation_mode":"tier0_attested","proof":{"kind":"invite","token":"tok-123"}}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0B}")"
check "3b tier0 without actor_label rejected" "403" "${CODE}"

T0C="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" valid '{"attestation_mode":"tier0_attested","proof":{"kind":"bogus","token":"tok-123"},"actor_label":"alice"}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0C}")"
check "3c tier0 bogus proof.kind rejected" "403" "${CODE}"

T0D="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" valid '{"attestation_mode":"tier0_attested","proof":{"kind":"invite","token":""},"actor_label":"alice"}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0D}")"
check "3d tier0 empty proof.token rejected" "403" "${CODE}"

T0E="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" empty '{"attestation_mode":"tier0_attested","proof":{"kind":"invite","token":"tok-123"},"actor_label":"alice"}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0E}")"
check "3e tier0 unsigned mint rejected (signature still required)" "403" "${CODE}"

T0F="$(sign_doc sample2.pdf MINT alice "${ALICE_PUB}" "" "" valid '{"attestation_mode":"tier0_attested","proof":{"kind":"invite","token":"tok-123"},"actor_label":"alice"}')"
CODE="$(curl -s -o "${TMP}/r3e.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0F}")"
check "3f tier0 signed mint with proof+actor_label accepted" "200" "${CODE}"
[ "${CODE}" != "200" ] && echo "       3f body: $(cat "${TMP}/r3e.json" 2>/dev/null)"
check_py "3f tier0 tx attestation_mode+actor_label" \
  "import json; t=json.load(open('${TMP}/r3e.json'))['tx']; assert t['attestation_mode']=='tier0_attested' and t['actor_label']=='alice', t; print(t['attestation_mode'], 'actor='+t['actor_label'])"
curl -s "${BASE}/api/vault/ownership/sample2.pdf" > "${TMP}/s2.json"
check_py "3f tier0 readback state" \
  "import json; s=json.load(open('${TMP}/s2.json')); assert s['custody_tier']=='tier0_attested' and s['chain_valid'] is True, s; print(s['custody_tier'], s['status'])"

echo; echo "== 4. Ownership gating: Tier 0 & Tier 1 owner (200) vs non-owner (403) =="
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${BUYER_PUB}\",\"doc_id\":\"sample2.pdf\"}")"
check "tier0 non-owner lease rejected" "403" "${CODE}"

CODE="$(curl -s -o "${TMP}/t0_lease.json" -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${ALICE_PUB}\",\"doc_id\":\"sample2.pdf\"}")"
check "tier0 owner lease issued" "200" "${CODE}"
T0_TOKEN="$(python3 -c "import json; print(json.load(open('${TMP}/t0_lease.json')).get('lease_token',''))")"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/tile/sample2.pdf/0" -H "Authorization: Bearer ${T0_TOKEN}")"
check "tier0 owner tile served" "200" "${CODE}"

CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${BUYER_PUB}\",\"doc_id\":\"sample.pdf\"}")"
check "tier1 non-owner lease rejected" "403" "${CODE}"

CODE="$(curl -s -o "${TMP}/t1_lease.json" -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${OWNER_PUB}\",\"doc_id\":\"sample.pdf\"}")"
check "tier1 owner lease issued" "200" "${CODE}"
T1_OWNER_TOKEN="$(python3 -c "import json; print(json.load(open('${TMP}/t1_lease.json')).get('lease_token',''))")"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/tile/sample.pdf/0" -H "Authorization: Bearer ${T1_OWNER_TOKEN}")"
check "tier1 owner tile served" "200" "${CODE}"

echo; echo "== 5. Tier 1 TRANSFER: wrong-key (403), valid (200), owner handoff =="
BAD_XFER="$(sign_doc sample.pdf TRANSFER buyer "${OWNER_PUB}" "${BUYER_PUB}" "${MINT_TX_HASH}" valid '{}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/transfer" \
  -H 'Content-Type: application/json' -d "${BAD_XFER}")"
check "wrong-key transfer rejected" "403" "${CODE}"

GOOD_XFER="$(sign_doc sample.pdf TRANSFER owner "${OWNER_PUB}" "${BUYER_PUB}" "${MINT_TX_HASH}" valid '{}')"
CODE="$(curl -s -o "${TMP}/xfer.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/transfer" \
  -H 'Content-Type: application/json' -d "${GOOD_XFER}")"
check "valid signed transfer accepted" "200" "${CODE}"

curl -s "${BASE}/api/vault/ownership/sample.pdf" > "${TMP}/s1_xfer.json"
check_py "post-transfer owner=buyer & chain_valid" \
  "import json; s=json.load(open('${TMP}/s1_xfer.json')); assert s['owner_pubkey']=='${BUYER_PUB}' and s['custody_tier']=='tier1_ed25519' and s['chain_valid'] is True, s; print(s['status'], 'owner=buyer')"
XFER_TX_HASH="$(get_tx_hash "${TMP}/xfer.json" sample.pdf)" || { echo "FAIL  could not read TRANSFER tx hash"; fail=$((fail + 1)); }

CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${OWNER_PUB}\",\"doc_id\":\"sample.pdf\"}")"
check "old owner lease rejected after transfer" "403" "${CODE}"

CODE="$(curl -s -o "${TMP}/buyer_lease.json" -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${BUYER_PUB}\",\"doc_id\":\"sample.pdf\"}")"
check "new owner (buyer) lease issued after transfer" "200" "${CODE}"
BUYER_TOKEN="$(python3 -c "import json; print(json.load(open('${TMP}/buyer_lease.json')).get('lease_token',''))")"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/tile/sample.pdf/0" -H "Authorization: Bearer ${BUYER_TOKEN}")"
check "new owner (buyer) tile served" "200" "${CODE}"

echo; echo "== 6. Tier 1 FREEZE & post-freeze assertions =="
BAD_FREEZE="$(sign_doc sample.pdf FREEZE owner "${OWNER_PUB}" "" "${XFER_TX_HASH}" valid '{}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/freeze" \
  -H 'Content-Type: application/json' -d "${BAD_FREEZE}")"
check "former owner freeze rejected" "403" "${CODE}"

GOOD_FREEZE="$(sign_doc sample.pdf FREEZE buyer "${BUYER_PUB}" "" "${XFER_TX_HASH}" valid '{}')"
CODE="$(curl -s -o "${TMP}/freeze.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/freeze" \
  -H 'Content-Type: application/json' -d "${GOOD_FREEZE}")"
check "current owner freeze accepted" "200" "${CODE}"

curl -s "${BASE}/api/vault/ownership/sample.pdf" > "${TMP}/s1_frz.json"
check_py "post-freeze status=FROZEN & chain_valid" \
  "import json; s=json.load(open('${TMP}/s1_frz.json')); assert s['status']=='FROZEN' and s['chain_valid'] is True, s; print(s['status'])"
FREEZE_TX_HASH="$(get_tx_hash "${TMP}/freeze.json" sample.pdf)" || { echo "FAIL  could not read FREEZE tx hash"; fail=$((fail + 1)); }

CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${BUYER_PUB}\",\"doc_id\":\"sample.pdf\"}")"
check "post-freeze lease rejected" "403" "${CODE}"

CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/tile/sample.pdf/0" -H "Authorization: Bearer ${BUYER_TOKEN}")"
check "post-freeze pre-issued tile rejected" "403" "${CODE}"

BAD_PF_XFER="$(sign_doc sample.pdf TRANSFER owner "${OWNER_PUB}" "${OWNER_PUB}" "${FREEZE_TX_HASH}" valid '{}')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/transfer" \
  -H 'Content-Type: application/json' -d "${BAD_PF_XFER}")"
check "post-freeze former owner transfer rejected" "403" "${CODE}"

POST_FREEZE_XFER="$(sign_doc sample.pdf TRANSFER buyer "${BUYER_PUB}" "${OWNER_PUB}" "${FREEZE_TX_HASH}" valid '{}')"
CODE="$(curl -s -o "${TMP}/pf_xfer.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/transfer" \
  -H 'Content-Type: application/json' -d "${POST_FREEZE_XFER}")"
check "post-freeze owner escrow transfer accepted" "200" "${CODE}"

curl -s "${BASE}/api/vault/ownership/sample.pdf" > "${TMP}/s1_pf_xfer.json"
check_py "post-freeze transfer re-activates for owner" \
  "import json; s=json.load(open('${TMP}/s1_pf_xfer.json')); assert s['owner_pubkey']=='${OWNER_PUB}' and s['status']=='ACTIVE' and s['chain_valid'] is True, s; print(s['status'], 'owner=owner')"

echo; echo "== 6b. Salted commitment hashes & offline receipt verification =="
check_py "commitment_hash is 64-hex and differs from tx_hash" \
  "import json; tx=json.load(open('${TMP}/pf_xfer.json'))['tx']; assert len(tx['commitment_hash'])==64 and tx['commitment_hash']!=tx['tx_hash'] and len(tx['salt'])==64, tx; print('commitment', tx['commitment_hash'][:16], '!= tx_hash', tx['tx_hash'][:16])"

CODE="$(curl -s -o "${TMP}/receipt.json" -w '%{http_code}' \
  "${BASE}/api/vault/ownership/sample.pdf/receipt/$(get_tx_hash "${TMP}/pf_xfer.json" sample.pdf)" \
  -H "Authorization: Bearer ${T1_OWNER_TOKEN}")"
check "receipt endpoint returns 200 with owner lease" "200" "${CODE}"

python3 - "${TMP}/receipt.json" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))["receipt"]
assert r["receipt_version"] == "cc-receipt-v1"
assert r["commit_version"] == "cc-commit-v1"
assert "seal_digest" not in r and "proof" not in r
json.dump(r, open(sys.argv[1] + ".receipt_only", "w"))
print("receipt_version", r["receipt_version"], "action", r["action"])
EOF
check "receipt JSON shape (no seal_digest/proof.token)" "0" "$?"

python3 "${REPO}/scripts/verify_receipt.py" "${TMP}/receipt.json.receipt_only" \
  --pdf "${CC_VAULT_DIR}/sample.pdf"
check "verify_receipt.py accepts the receipt" "0" "$?"

python3 - "${TMP}/receipt.json.receipt_only" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))
r["salt"] = ("00" if r["salt"][0] != "0" else "11") + r["salt"][2:]
json.dump(r, open(sys.argv[1] + ".tampered", "w"))
EOF
python3 "${REPO}/scripts/verify_receipt.py" "${TMP}/receipt.json.receipt_only.tampered" >/dev/null 2>&1
check "verify_receipt.py rejects tampered salt" "1" "$?"

echo; echo "== 6c. Batch anchoring: claim, merkle root, inclusion proof, finalize =="
CC_ANCHOR_MODE=batch CC_ANCHOR_BACKEND="noop" python3 - <<'EOF'
import os
import ownership_ledger as ol

claimed = ol.claim_anchor_batch()
assert claimed, "expected at least one claimed tx in batch"
tx_hashes = [item["tx_hash"] for item in claimed]
root = ol.merkle_root_hex(tx_hashes)
assert len(root) == 64, root

proof = ol.get_batch_proof(tx_hashes[0])
assert proof is not None, "expected merkle proof for first claimed tx"
assert ol.verify_batch_inclusion(tx_hashes[0], proof["merkle_proof"], root), "inclusion verify failed"

batch_id = proof["batch_id"]
ol.finalize_batch(batch_id, None, "ANCHORED", None)
print(f"batch {batch_id}: {len(tx_hashes)} tx, root {root[:16]}, inclusion verified")
EOF
check "batch claim + merkle inclusion + finalize" "0" "$?"

echo; echo "== 7. Outbound egress audit (bsv_testnet check) =="
if [ -s "${EGRESS_LOG}" ]; then
  echo "WARN  tile_gate attempted outbound network calls (blocked by demo guard):"
  sed 's/^/       /' "${EGRESS_LOG}"
else
  echo "PASS  zero outbound network calls attempted during demo"
  pass=$((pass + 1))
fi

echo; echo "== 8. Automated regression =="
if [ -f "${REPO}/tests/test_tile_gate.py" ]; then
  TEST_FILES=(tests/test_tile_gate.py tests/test_ownership_ledger.py)
  [ -f "${REPO}/tests/test_bsv_anchor.py" ] && TEST_FILES+=(tests/test_bsv_anchor.py)
  if (cd "${REPO}" && python3 -m pytest "${TEST_FILES[@]}" -q); then
    check "pytest regression suite" "0" "0"
  else
    check "pytest regression suite" "0" "1"
  fi
else
  echo "SKIP  pytest (tests/ not present under ${REPO})"
fi

echo; echo "================================"
echo "demo checks: ${pass} passed, ${fail} failed"
echo "================================"
[ "${fail}" -eq 0 ]
