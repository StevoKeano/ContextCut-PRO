"""Tests for keangauss gate/vault/key/SPV/claim subsystems.

Uses pytest + Python stdlib only. Each subsystem is skipped gracefully
if the module is not present in the environment.
"""

import tempfile
import time

import pytest


# ---------------------------------------------------------------------------
# 1. consent_gate
# ---------------------------------------------------------------------------

consent_gate = pytest.importorskip("consent_gate", reason="consent_gate not installed")


class TestConsentGate:
    def test_presentation_request_roundtrip(self):
        req = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
        )
        token = req.to_token()
        verified = consent_gate.verify_presentation_request(token)
        assert verified.purpose == req.purpose
        assert verified.audience == req.audience
        assert verified.challenge_nonce == req.challenge_nonce

    def test_response_binding_and_verification(self):
        req = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
        )
        resp = consent_gate.build_response(
            req,
            outcome="approved",
            predicate_approved=True,
            portrait_approved=True,
        )
        decision = consent_gate.verify_consent_response(
            resp.to_token(),
            req.to_token(),
            nonce_store=consent_gate.NonceStore(),
        )
        assert decision.allowed is True
        assert decision.outcome == "approved"
        assert decision.predicate_approved is True
        assert decision.portrait_approved is True

    def test_declined_outcome_coerces_to_none(self):
        req = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
        )
        resp = consent_gate.build_response(
            req,
            outcome="declined",
            predicate_approved=True,
            portrait_approved=True,
        )
        decision = consent_gate.verify_consent_response(
            resp.to_token(),
            req.to_token(),
            nonce_store=consent_gate.NonceStore(),
        )
        assert decision.allowed is False
        assert decision.outcome == "declined"
        assert decision.predicate_approved is None
        assert decision.portrait_approved is None

    def test_not_verified_and_revoked_coerce_to_none(self):
        for outcome in ("not_verified", "revoked"):
            req = consent_gate.issue_presentation_request(
                purpose="portrait-generation",
                audience="steve",
            )
            resp = consent_gate.build_response(
                req,
                outcome=outcome,
                predicate_approved=True,
                portrait_approved=True,
            )
            decision = consent_gate.verify_consent_response(
                resp.to_token(),
                req.to_token(),
                nonce_store=consent_gate.NonceStore(),
            )
            assert decision.allowed is False
            assert decision.outcome == outcome
            assert decision.predicate_approved is None
            assert decision.portrait_approved is None

    def test_cross_request_mismatch_rejected(self):
        req_a = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
        )
        req_b = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
        )
        resp = consent_gate.build_response(
            req_a,
            outcome="approved",
            predicate_approved=True,
            portrait_approved=True,
        )
        decision = consent_gate.verify_consent_response(
            resp.to_token(),
            req_b.to_token(),
            nonce_store=consent_gate.NonceStore(),
        )
        assert decision.allowed is False
        assert decision.reason == "response not bound to this request"

    def test_nonce_store_replay_rejected(self):
        store = consent_gate.NonceStore()
        nonce = consent_gate.new_challenge_nonce()
        expires_at = int(time.time()) + 300
        assert store.consume(nonce, expires_at) is True
        # second use of the same nonce must be rejected (replay)
        assert store.consume(nonce, expires_at) is False

    def test_response_expiry(self):
        now = time.time()
        req = consent_gate.issue_presentation_request(
            purpose="portrait-generation",
            audience="steve",
            ttl=3600,
        )
        resp = consent_gate.build_response(
            req,
            outcome="approved",
            predicate_approved=True,
            portrait_approved=True,
            ttl=60,
            now=now - 3600,
        )
        decision = consent_gate.verify_consent_response(
            resp.to_token(),
            req.to_token(),
            nonce_store=consent_gate.NonceStore(),
            now=now,
        )
        assert decision.allowed is False
        assert decision.predicate_approved is None
        assert decision.portrait_approved is None


# ---------------------------------------------------------------------------
# 2. receipt_vault
# ---------------------------------------------------------------------------

receipt_vault = pytest.importorskip("receipt_vault", reason="receipt_vault not installed")


class TestReceiptVault:
    def test_hiding_commitment_roundtrip(self):
        claim = "super-secret-receipt-payload"
        opening = receipt_vault.make_hiding_commitment(claim)
        assert receipt_vault.verify_hiding_commitment(opening, claim) is True
        assert receipt_vault.verify_hiding_commitment(opening, "wrong-claim") is False

    def test_record_and_verify_scoped_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = receipt_vault.ReceiptStore(f"{tmp}/vault.db")
            try:
                opening = receipt_vault.make_hiding_commitment("receipt-body")
                rec = store.record_scoped_receipt(
                    "session-1",
                    "doc-1",
                    "aud-1",
                    "holder",
                    opening.commitment_hex,
                    '{"k":1}',
                    "hmac-key-1",
                    "2030-01-01T00:00:00Z",
                )
                assert store.verify_scoped_receipt(rec["receipt_id"], "hmac-key-1") is True
            finally:
                store.close()

    def test_wrong_key_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = receipt_vault.ReceiptStore(f"{tmp}/vault.db")
            try:
                opening = receipt_vault.make_hiding_commitment("receipt-body")
                rec = store.record_scoped_receipt(
                    "session-1",
                    "doc-1",
                    "aud-1",
                    "holder",
                    opening.commitment_hex,
                    '{"k":1}',
                    "hmac-key-1",
                    "2030-01-01T00:00:00Z",
                )
                assert store.verify_scoped_receipt(rec["receipt_id"], "wrong-key") is False
            finally:
                store.close()

    def test_record_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = receipt_vault.ReceiptStore(f"{tmp}/vault.db")
            try:
                opening = receipt_vault.make_hiding_commitment("refusal-body")
                refusal = store.record_refusal(
                    "req-1",
                    "aud-1",
                    "declined",
                    "user-declined",
                    opening.commitment_hex,
                    "hmac-key-1",
                )
                assert refusal["outcome"] == "declined"
                assert refusal["reason_code"] == "user-declined"
            finally:
                store.close()


# ---------------------------------------------------------------------------
# 3. brc_keys
# ---------------------------------------------------------------------------

brc_keys = pytest.importorskip("brc_keys", reason="brc_keys not installed")


class TestBrcKeys:
    def test_derive_key_determinism(self):
        k1 = brc_keys.derive_brc42_43_key(
            "root-secret-material",
            "02" + "00" * 31,
            "brc42",
            "key-1",
            "1",
        )
        k2 = brc_keys.derive_brc42_43_key(
            "root-secret-material",
            "02" + "00" * 31,
            "brc42",
            "key-1",
            "1",
        )
        assert k1.derived_hex == k2.derived_hex

    def test_derive_key_differs_on_invoice_number(self):
        k1 = brc_keys.derive_brc42_43_key(
            "root-secret-material",
            "02" + "00" * 31,
            "brc42",
            "key-1",
            "1",
        )
        k2 = brc_keys.derive_brc42_43_key(
            "root-secret-material",
            "02" + "00" * 31,
            "brc42",
            "key-1",
            "2",
        )
        assert k1.derived_hex != k2.derived_hex

    def test_retry_registry_claim_or_replay_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = brc_keys.RetryRegistry(f"{tmp}/retry.db")
            try:
                first = registry.claim_or_replay("job-1", "aud", "evt", "ab" * 32, "tx-1")
                second = registry.claim_or_replay("job-1", "aud", "evt", "ab" * 32, "tx-1")
                assert first == (True, "tx-1")
                assert second == (False, "tx-1")
            finally:
                registry.close()

    def test_key_conflict_on_digest_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = brc_keys.RetryRegistry(f"{tmp}/retry.db")
            try:
                registry.claim_or_replay("job-1", "aud", "evt", "ab" * 32, "tx-1")
                with pytest.raises(brc_keys.KeyConflictError):
                    registry.claim_or_replay("job-1", "aud", "evt", "cd" * 32, "tx-1")
            finally:
                registry.close()


# ---------------------------------------------------------------------------
# 4. bsv_script_spv
# ---------------------------------------------------------------------------

bsv_script_spv = pytest.importorskip("bsv_script_spv", reason="bsv_script_spv not installed")

TXID = "ab" * 32


class TestBsvScriptSpv:
    def test_build_per_event_output_disabled_noop(self):
        out = bsv_script_spv.build_per_event_output("ab" * 32)
        assert out.mode == "disabled_noop"
        assert out.satoshis == 1

    def test_build_per_event_output_p2pk_commit_v1(self):
        out = bsv_script_spv.build_per_event_output(
            "ab" * 32,
            satoshis=100,
            per_event_enabled=True,
        )
        assert out.mode == "p2pk_commit_v1"
        assert out.satoshis == 100
        assert out.lock_script_asm

    def test_evaluate_spv_state_reorg_detected(self):
        result = bsv_script_spv.evaluate_spv_state(
            TXID, True, True, 6, reorg_detected=True
        )
        assert result == "reorg_invalidated"

    @pytest.mark.parametrize(
        "merkle_valid,header_valid,confirmations,expected",
        [
            (True, True, 6, "confirmed"),
            (True, True, 0, "pending"),
            (False, True, 6, "not_verified"),
        ],
    )
    def test_evaluate_spv_state(self, merkle_valid, header_valid, confirmations, expected):
        result = bsv_script_spv.evaluate_spv_state(
            TXID, merkle_valid, header_valid, confirmations
        )
        assert result == expected


# ---------------------------------------------------------------------------
# 5. predicate_claims
# ---------------------------------------------------------------------------

predicate_claims = pytest.importorskip(
    "predicate_claims", reason="predicate_claims not installed"
)


class TestPredicateClaims:
    def test_evaluate_age_threshold(self):
        env = predicate_claims.evaluate_age_threshold(
            "1990-01-01", 18, "2024-01-01T00:00:00Z"
        )
        assert env.satisfied is True
        assert env.claim_type == "age_threshold"

        env2 = predicate_claims.evaluate_age_threshold(
            "2010-01-01", 18, "2024-01-01T00:00:00Z"
        )
        assert env2.satisfied is False

    def test_evaluate_role_entitlement(self):
        env = predicate_claims.evaluate_role_entitlement(
            "admin", ["admin"], "2020-01-01T00:00:00Z", "2030-01-01T00:00:00Z",
            "2025-01-01T00:00:00Z",
        )
        assert env.satisfied is True
        assert env.claim_type == "role_entitlement"

        env2 = predicate_claims.evaluate_role_entitlement(
            "viewer", ["admin"], "2020-01-01T00:00:00Z", "2030-01-01T00:00:00Z",
            "2025-01-01T00:00:00Z",
        )
        assert env2.satisfied is False

    def test_redact_payload(self):
        payload = {
            "name": "Steve",
            "email": "steve@example.com",
            "ssn": "123-45-6789",
            "public": "visible",
        }
        redacted = predicate_claims.redact_payload(payload)
        assert redacted["public"] == "visible"
        assert redacted["email"] == "[REDACTED]"
        assert redacted["ssn"] == "[REDACTED]"