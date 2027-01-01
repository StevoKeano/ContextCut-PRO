"""
consent_gate.py — HMAC-signed consent presentation gate.

Issues and verifies short-lived, HMAC-signed presentation requests and
consent responses for tile_gate.py. Design rules:

  * A presentation request binds purpose, audience, a single-use
    challenge nonce, and an absolute expiry, all under an HMAC-SHA256
    signature (secret from CC_CONSENT_SECRET, random per-process if unset).
  * Consent outcomes are explicit and closed: approved, declined,
    not_verified, revoked. There is no implicit "denied" state.
  * predicate_approved and portrait_approved are SEPARATE flags. A
    declined (or not_verified / revoked) outcome never produces a
    negative attribute claim: the flags stay None. Only an approved
    outcome may carry True flags, and each flag is independent.
  * Nonces are single-use: replaying a challenge nonce is rejected.
  * Every verification path enforces expiry.

Stdlib only. Importable by tile_gate.py without modification.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field

CONSENT_GATE_VERSION = "cc-consent-v1"
DEFAULT_REQUEST_TTL = 300
DEFAULT_RESPONSE_TTL = 300

OUTCOME_APPROVED = "approved"
OUTCOME_DECLINED = "declined"
OUTCOME_NOT_VERIFIED = "not_verified"
OUTCOME_REVOKED = "revoked"

CONSENT_OUTCOMES = frozenset(
    {OUTCOME_APPROVED, OUTCOME_DECLINED, OUTCOME_NOT_VERIFIED, OUTCOME_REVOKED}
)

_NONNEGATIVE_OUTCOMES = frozenset(
    {OUTCOME_DECLINED, OUTCOME_NOT_VERIFIED, OUTCOME_REVOKED}
)


class ConsentGateError(ValueError):
    """Raised for malformed tokens, bad signatures, replays, or expiry."""


def _secret() -> str:
    return os.environ.get("CC_CONSENT_SECRET") or _DEFAULT_SECRET


_DEFAULT_SECRET = secrets.token_hex(32)


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign(secret: str, payload: dict) -> str:
    return hmac.new(secret.encode("utf-8"), _canonical(payload),
                    hashlib.sha256).hexdigest()


def _pack(payload: dict, signature: str) -> str:
    body = _b64u_encode(_canonical(payload))
    return f"{CONSENT_GATE_VERSION}.{body}.{signature}"


def _unpack(token: str) -> dict:
    if not isinstance(token, str):
        raise ConsentGateError("token must be a string")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != CONSENT_GATE_VERSION:
        raise ConsentGateError("malformed consent token")
    try:
        payload = json.loads(_b64u_decode(parts[1]))
    except (ValueError, TypeError) as exc:
        raise ConsentGateError("malformed consent token payload") from exc
    if not isinstance(payload, dict):
        raise ConsentGateError("malformed consent token payload")
    payload["signature"] = parts[2]
    return payload


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PresentationRequest:
    """A signed, short-lived request for a consent presentation."""

    purpose: str
    audience: str
    challenge_nonce: str
    issued_at: int
    expires_at: int
    signature: str = field(repr=False)

    def to_token(self) -> str:
        return _pack(
            {
                "purpose": self.purpose,
                "audience": self.audience,
                "challenge_nonce": self.challenge_nonce,
                "issued_at": self.issued_at,
                "expires_at": self.expires_at,
            },
            self.signature,
        )

    def is_expired(self, now: float | None = None) -> bool:
        return self.expires_at <= (time.time() if now is None else now)


@dataclass(frozen=True)
class ConsentResponse:
    """A signed consent decision bound to one challenge nonce.

    Invariant (enforced by build_response): unless outcome == approved,
    predicate_approved and portrait_approved are None. A declined outcome
    is never turned into a negative attribute claim.
    """

    challenge_nonce: str
    outcome: str
    predicate_approved: bool | None
    portrait_approved: bool | None
    decided_at: int
    expires_at: int
    signature: str = field(repr=False)

    def to_token(self) -> str:
        return _pack(
            {
                "challenge_nonce": self.challenge_nonce,
                "outcome": self.outcome,
                "predicate_approved": self.predicate_approved,
                "portrait_approved": self.portrait_approved,
                "decided_at": self.decided_at,
                "expires_at": self.expires_at,
            },
            self.signature,
        )

    def is_expired(self, now: float | None = None) -> bool:
        return self.expires_at <= (time.time() if now is None else now)


@dataclass(frozen=True)
class ConsentDecision:
    """Verification result. `allowed` is True only for an approved,
    unexpired, non-replayed response whose nonce matches the request."""

    allowed: bool
    outcome: str
    predicate_approved: bool | None
    portrait_approved: bool | None
    reason: str


# ---------------------------------------------------------------------------
# Nonce store (single-use challenge nonces)
# ---------------------------------------------------------------------------

class NonceStore:
    """Thread-safe single-use nonce registry with expiry pruning."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def consume(self, nonce: str, expires_at: int) -> bool:
        """Return True if `nonce` is fresh (and record it), False on replay
        or if the nonce is already expired."""
        now = int(time.time())
        if expires_at <= now:
            return False
        with self._lock:
            self._prune_locked(now)
            if nonce in self._seen:
                return False
            self._seen[nonce] = expires_at
            return True

    def _prune_locked(self, now: int) -> None:
        for nonce in [n for n, exp in self._seen.items() if exp <= now]:
            del self._seen[nonce]

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


# ---------------------------------------------------------------------------
# Request issuance / verification
# ---------------------------------------------------------------------------

def new_challenge_nonce() -> str:
    return secrets.token_urlsafe(24)


def issue_presentation_request(
    purpose: str,
    audience: str,
    challenge_nonce: str | None = None,
    ttl: int = DEFAULT_REQUEST_TTL,
    secret: str | None = None,
    now: float | None = None,
) -> PresentationRequest:
    """Create an HMAC-signed presentation request bound to a fresh nonce."""
    if not isinstance(purpose, str) or not purpose.strip():
        raise ConsentGateError("purpose must be a non-empty string")
    if not isinstance(audience, str) or not audience.strip():
        raise ConsentGateError("audience must be a non-empty string")
    issued = int(time.time() if now is None else now)
    payload = {
        "purpose": purpose.strip(),
        "audience": audience.strip(),
        "challenge_nonce": challenge_nonce or new_challenge_nonce(),
        "issued_at": issued,
        "expires_at": issued + max(1, int(ttl)),
    }
    return PresentationRequest(
        signature=_sign(secret or _secret(), payload), **payload
    )


def verify_presentation_request(
    token: str,
    secret: str | None = None,
    now: float | None = None,
) -> PresentationRequest:
    """Verify signature and expiry. Raises ConsentGateError otherwise."""
    payload = _unpack(token)
    signature = payload.pop("signature")
    if not hmac.compare_digest(
        signature, _sign(secret or _secret(), payload)
    ):
        raise ConsentGateError("invalid request signature")
    request = PresentationRequest(signature=signature, **payload)
    if request.is_expired(now):
        raise ConsentGateError("presentation request expired")
    return request


# ---------------------------------------------------------------------------
# Response construction / verification
# ---------------------------------------------------------------------------

def build_response(
    request: PresentationRequest,
    outcome: str,
    predicate_approved: bool | None = None,
    portrait_approved: bool | None = None,
    ttl: int = DEFAULT_RESPONSE_TTL,
    secret: str | None = None,
    now: float | None = None,
) -> ConsentResponse:
    """Build a signed consent response bound to the request's nonce.

    Enforces the closed outcome set and the no-negative-attribute rule:
    any outcome other than approved forces both flags to None.
    """
    if outcome not in CONSENT_OUTCOMES:
        raise ConsentGateError(f"unknown consent outcome: {outcome!r}")
    if outcome != OUTCOME_APPROVED:
        predicate_approved = None
        portrait_approved = None
    else:
        predicate_approved = bool(predicate_approved)
        portrait_approved = bool(portrait_approved)
    decided = int(time.time() if now is None else now)
    payload = {
        "challenge_nonce": request.challenge_nonce,
        "outcome": outcome,
        "predicate_approved": predicate_approved,
        "portrait_approved": portrait_approved,
        "decided_at": decided,
        "expires_at": decided + max(1, int(ttl)),
    }
    return ConsentResponse(
        signature=_sign(secret or _secret(), payload), **payload
    )


def verify_consent_response(
    response_token: str,
    request_token: str,
    secret: str | None = None,
    nonce_store: NonceStore | None = None,
    now: float | None = None,
) -> ConsentDecision:
    """Verify a signed consent response against its presentation request.

    Checks: response signature, request signature, nonce binding, response
    expiry, and single-use nonce replay (when a nonce_store is supplied).
    """
    secret = secret or _secret()
    try:
        request = verify_presentation_request(request_token, secret, now)
    except ConsentGateError as exc:
        return ConsentDecision(False, "", None, None, str(exc))
    payload = _unpack(response_token)
    signature = payload.pop("signature")
    if not hmac.compare_digest(signature, _sign(secret, payload)):
        return ConsentDecision(False, payload.get("outcome", ""), None, None,
                               "invalid response signature")
    if payload.get("challenge_nonce") != request.challenge_nonce:
        return ConsentDecision(False, payload.get("outcome", ""), None, None,
                               "response not bound to this request")
    try:
        response = ConsentResponse(signature=signature, **payload)
    except TypeError:
        return ConsentDecision(False, "", None, None,
                               "malformed response payload")
    if response.is_expired(now):
        return ConsentDecision(False, response.outcome, None, None,
                               "consent response expired")
    if nonce_store is not None and not nonce_store.consume(
        request.challenge_nonce, request.expires_at
    ):
        return ConsentDecision(False, response.outcome, None, None,
                               "challenge nonce replayed")
    if response.outcome == OUTCOME_APPROVED:
        return ConsentDecision(
            True,
            response.outcome,
            response.predicate_approved,
            response.portrait_approved,
            "approved",
        )
    # declined / not_verified / revoked: explicit non-approval, and the
    # attribute flags stay None — never a negative attribute claim.
    return ConsentDecision(
        False, response.outcome, None, None, response.outcome
    )