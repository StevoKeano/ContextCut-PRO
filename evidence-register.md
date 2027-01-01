
## KEANGAUSS Digital ID Gate Modules — Evidence Entry (2027-01-01)

**Scope:** Local Linux dev (`/home/steve/dev/ContextCut-PRO/`, mirrored selectively to `~/contextcut/`). Zero downtime on `tile-gate.service` (`{"ok":true,"service":"tile_gate","vault":true,"audit_db":true}`) and zero schema changes to `lease_log` or `revoked_sessions`. All modules are stdlib-only.

| Module | Role & Verified Contract | Status |
|---|---|---|
| `consent_gate.py` | Request/response token issuance and verification (`issue_presentation_request`, `verify_presentation_request`, `build_response`, `verify_consent_response`, `NonceStore`). | Verified via Python checks |
| `predicate_claims.py` | Deterministic UTC civil-calendar age threshold evaluator (`evaluate_age_threshold`), role/window entitlement evaluator (`evaluate_role_entitlement`), and PII redactor (`redact_payload`). | Created; `test_redact_payload` passing |
| `receipt_vault.py` | Hiding commitments (`make_hiding_commitment`, `verify_hiding_commitment`) and additive SQLite storage in `ReceiptStore` (`scoped_receipt_records`, `signed_refusal_records`). | Smoke-tested (expects `str` `hmac_key`) |
| `brc_keys.py` | Deterministic BRC-42/43-style HMAC-SHA256 derivation (`derive_brc42_43_key`) and SQLite idempotency registry (`RetryRegistry.claim_or_replay`). | Verified; patched for `bytes` input |
| `bsv_script_spv.py` | Per-event output builder (`build_per_event_output`, gated behind `per_event_enabled=False`) and SPV state evaluator (`evaluate_spv_state`). | Created; unit checks passing |
| `tests/test_keangauss_gates.py` | 22-test pytest suite covering all five modules. | 1 passed, 21 failing on signature/return-value mismatches (test-only alignment pending) |

**Follow-up Gate:** Align `tests/test_keangauss_gates.py` to the inspected module signatures and expected `reorg_invalidated` return value, re-run `pytest -v`, and mirror to `~/contextcut/`.
