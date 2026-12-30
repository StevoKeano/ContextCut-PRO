#!/usr/bin/env bash
# demo_tier0.sh — end-to-end demo of tier1_ed25519 / tier0_attested gating.
# Runs a hermetic tile_gate instance on a throwaway temp DB. Nothing persistent.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d /tmp/tier0-demo.XXXXXX)"
PORT=8791
BASE="http://127.0.0.1:${PORT}"

export CC_VAULT_DIR="${TMP}/vault"
export CC_AUDIT_DB="${TMP}/audit.db"
export CC_LEDGER_DB="${TMP}/ledger.db"
export CC_LEASE_SECRET="demo-secret-0123456789abcdef0123456789abcdef"
export CC_TILE_GATE_PORT="${PORT}"
mkdir -p "${CC_VAULT_DIR}"

cleanup() {
  [ -n "${SERVER_PID:-}" ] && kill "${SERVER_PID}" 2>/dev/null
  rm -rf "${TMP}"
}
trap cleanup EXIT

echo "== 0. seeding vault + starting isolated tile_gate on :${PORT} =="
python3 - <<'EOF'
import fitz, os
doc = fitz.open()
page = doc.new_page(width=612, height=792)
page.insert_text((72, 100), "Tier0 demo page", fontsize=14)
doc.save(os.path.join(os.environ["CC_VAULT_DIR"], "sample.pdf"))
doc.close()
EOF

python3 -m tile_gate &
SERVER_PID=$!
for i in $(seq 1 30); do
  curl -sf "${BASE}/" >/dev/null 2>&1 && break
  sleep 0.3
done

# Helper: sign a ledger payload with a fresh Ed25519 key, print JSON body fields.
sign_body() {  # $1=action $2=from_pubkey $3=to_pubkey(or empty) $4=prev_tx_hash
  python3 - "$@" <<'EOF'
import base64, json, sys, os
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import ownership_ledger

action, from_pub, to_pub, prev = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
priv = Ed25519PrivateKey.generate()
pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode()
import hashlib
doc_sha256 = hashlib.sha256(
    open(os.path.join(os.environ["CC_VAULT_DIR"], "sample.pdf"), "rb").read()
).hexdigest()
payload = ownership_ledger.build_sign_payload(
    "sample.pdf", doc_sha256, action, from_pub or pub_b64, to_pub or None, prev)
sig = base64.b64encode(priv.sign(
    ownership_ledger.canonical_json(payload).encode())).decode()
print(json.dumps({"doc_id": "sample.pdf", "doc_sha256": doc_sha256,
                  "owner_pubkey": from_pub or pub_b64,
                  "from_pubkey": from_pub or pub_b64,
                  "to_pubkey": to_pub or None,
                  "signature": sig}))
EOF
}

pass=0; fail=0
check() {  # $1=description $2=expected_code $3=actual_code
  if [ "$2" = "$3" ]; then
    echo "PASS  $1 (HTTP $3)"
    pass=$((pass+1))
  else
    echo "FAIL  $1 (expected $2, got $3)"
    fail=$((fail+1))
  fi
}

echo; echo "== 1. Tier 1 MINT (valid Ed25519 signature) =="
BODY=$(sign_body MINT "" "" "")
CODE=$(curl -s -o "${TMP}/r1.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BODY}")
check "tier1 mint accepted" 200 "$CODE"
python3 -c "import json; t=json.load(open('${TMP}/r1.json'))['tx']; assert t['attestation_mode']=='tier1_ed25519'; print('       attestation_mode =', t['attestation_mode'])"

echo; echo "== 2. Tier 1 negative: corrupted signature (fresh doc) =="
python3 - <<'EOF'
import fitz, os
doc = fitz.open()
page = doc.new_page(width=612, height=792)
page.insert_text((72, 100), "Tier1 tamper demo page", fontsize=14)
doc.save(os.path.join(os.environ["CC_VAULT_DIR"], "sample3.pdf"))
doc.close()
EOF
BODY_TAMPER=$(python3 - <<'EOF'
import base64, json, os, hashlib
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import ownership_ledger
priv = Ed25519PrivateKey.generate()
pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode()
doc_sha256 = hashlib.sha256(
    open(os.path.join(os.environ["CC_VAULT_DIR"], "sample3.pdf"), "rb").read()
).hexdigest()
payload = ownership_ledger.build_sign_payload(
    "sample3.pdf", doc_sha256, "MINT", pub_b64, None, "")
sig = base64.b64encode(priv.sign(
    ownership_ledger.canonical_json(payload).encode())).decode()
print(json.dumps({"doc_id": "sample3.pdf", "doc_sha256": doc_sha256,
                  "owner_pubkey": pub_b64, "signature": sig}))
EOF
)
BAD=$(B="$BODY_TAMPER" python3 -c "import json,os; b=json.loads(os.environ['B']); b['signature']='AAAA'; print(json.dumps(b))")
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BAD}")
check "tampered signature rejected" 403 "$CODE"

echo; echo "== 3a. Tier 0 without proof =="
# Use a fresh doc (sample2.pdf) so the mint-history check doesn't 400 first.
python3 - <<'EOF'
import fitz, os
doc = fitz.open()
page = doc.new_page(width=612, height=792)
page.insert_text((72, 100), "Tier0 demo page 2", fontsize=14)
doc.save(os.path.join(os.environ["CC_VAULT_DIR"], "sample2.pdf"))
doc.close()
EOF
sign_body2() {  # same as sign_body but for sample2.pdf
  python3 - <<'EOF'
import base64, json, os, hashlib
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import ownership_ledger
priv = Ed25519PrivateKey.generate()
pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode()
doc_sha256 = hashlib.sha256(
    open(os.path.join(os.environ["CC_VAULT_DIR"], "sample2.pdf"), "rb").read()
).hexdigest()
payload = ownership_ledger.build_sign_payload(
    "sample2.pdf", doc_sha256, "MINT", pub_b64, None, "")
sig = base64.b64encode(priv.sign(
    ownership_ledger.canonical_json(payload).encode())).decode()
print(json.dumps({"doc_id": "sample2.pdf", "doc_sha256": doc_sha256,
                  "owner_pubkey": pub_b64, "signature": sig}))
EOF
}
BODY2=$(sign_body2)
T0=$(BODY2="$BODY2" python3 -c "import json,os; b=json.loads(os.environ['BODY2']); b['attestation_mode']='tier0_attested'; print(json.dumps(b))")
CODE=$(curl -s -o "${TMP}/r3a.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0}")
check "tier0 without proof rejected" 403 "$CODE"

echo; echo "== 3b. Tier 0 with proof but no actor_label =="
T0B=$(BODY2="$BODY2" python3 -c "import json,os; b=json.loads(os.environ['BODY2']); b['attestation_mode']='tier0_attested'; b['proof']={'kind':'invite','token':'tok-123'}; print(json.dumps(b))")
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0B}")
check "tier0 without actor_label rejected" 403 "$CODE"

echo; echo "== 3c. Tier 0 with invalid proof kind =="
T0C=$(BODY2="$BODY2" python3 -c "import json,os; b=json.loads(os.environ['BODY2']); b['attestation_mode']='tier0_attested'; b['proof']={'kind':'bogus','token':'tok-123'}; b['actor_label']='alice'; print(json.dumps(b))")
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${T0C}")
check "tier0 with bogus proof kind rejected" 403 "$CODE"

echo; echo "== 3d. Tier 0 with valid proof + actor_label =="
BODY2=$(BODY2="$BODY2" python3 -c "import json,os; b=json.loads(os.environ['BODY2']); b['attestation_mode']='tier0_attested'; b['proof']={'kind':'invite','token':'tok-123'}; b['actor_label']='alice'; print(json.dumps(b))")
CODE=$(curl -s -o "${TMP}/r3d.json" -w '%{http_code}' -X POST "${BASE}/api/vault/ownership/mint" \
  -H 'Content-Type: application/json' -d "${BODY2}")
check "tier0 attested mint accepted" 200 "$CODE"
python3 -c "import json; t=json.load(open('${TMP}/r3d.json'))['tx']; assert t['attestation_mode']=='tier0_attested'; print('       attestation_mode =', t['attestation_mode'], '| actor_label =', t['actor_label'])"

echo; echo "== 4. Custody tier readback =="
curl -s "${BASE}/api/vault/ownership/sample2.pdf" | python3 -c "
import json,sys
s=json.load(sys.stdin)
print('       custody_tier =', s['custody_tier'], '| chain_valid =', s['chain_valid'], '| status =', s['status'])
assert s['custody_tier']=='tier0_attested' and s['chain_valid'] is True"

echo; echo "== 5. Ownership gating: lease+tile as owner, freeze blocks =="
PUB=$(python3 -c "import json; print(json.load(open('${TMP}/r3d.json'))['tx']['from_pubkey'])")
CODE=$(curl -s -o "${TMP}/lease.json" -w '%{http_code}' -X POST "${BASE}/api/vault/lease" \
  -H 'Content-Type: application/json' -d "{\"user_id\":\"${PUB}\",\"doc_id\":\"sample2.pdf\"}")
check "owner lease issued" 200 "$CODE"
TOKEN=$(python3 -c "import json; print(json.load(open('${TMP}/lease.json'))['lease_token'])")
CODE=$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/vault/tile/sample2.pdf/0" \
  -H "Authorization: Bearer ${TOKEN}")
check "owner tile served" 200 "$CODE"

echo; echo "== 6. Automated regression =="
(cd "${REPO}" && python3 -m pytest tests/test_tile_gate.py tests/test_ownership_ledger.py -q)

echo; echo "================================"
echo "demo checks: ${pass} passed, ${fail} failed"
echo "================================"
[ "${fail}" -eq 0 ]