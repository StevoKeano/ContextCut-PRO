"""Predicate claims: stdlib-only claim envelopes and evaluators."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

_REDACT_KEYS = {
    "dob",
    "birth_date",
    "passport_number",
    "doc_number",
    "ssn",
    "full_name",
    "address",
    "email",
    "phone",
    "token",
    "secret",
    "biometric",
}

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PredicateError(ValueError):
    """Raised when a predicate claim evaluation fails."""


@dataclass
class ClaimEnvelope:
    issuer: str
    subject_ref: str
    claim_type: str
    predicate: str
    satisfied: bool
    issued_at: str
    expires_at: str
    claims_meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "issuer": self.issuer,
            "subject_ref": self.subject_ref,
            "claim_type": self.claim_type,
            "predicate": self.predicate,
            "satisfied": self.satisfied,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "claims_meta": self.claims_meta,
        }


def _parse_ts(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise PredicateError(f"invalid timestamp for {field_name}: {value!r}") from exc
    else:
        raise PredicateError(f"invalid timestamp for {field_name}: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _effective_birthday(birth: Any, year: int) -> Any:
    """Clamp Feb 29 to Feb 28 in non-leap years."""
    try:
        return birth.replace(year=year)
    except ValueError:
        return birth.replace(year=year, month=2, day=28)


def _civil_birthday_passed(birth_date_iso: str, ref: datetime) -> bool:
    """Return True if the UTC civil birthday of birth_date_iso has occurred by ref."""
    birth = _parse_birth_date(birth_date_iso)
    ref_date = ref.astimezone(timezone.utc).date()
    return ref_date >= _effective_birthday(birth, ref_date.year)


def _parse_birth_date(birth_date_iso: str) -> Any:
    if not isinstance(birth_date_iso, str) or not _ISO_RE.match(birth_date_iso):
        raise PredicateError(f"invalid birth_date_iso: {birth_date_iso!r}")
    try:
        return datetime.strptime(birth_date_iso, "%Y-%m-%d").date()
    except ValueError as exc:
        raise PredicateError(f"invalid birth_date_iso: {birth_date_iso!r}") from exc


def evaluate_age_threshold(
    birth_date_iso: str,
    min_age: int,
    *args: Any,
    issuer: str = "predicate_claims",
    subject_ref: str = "self",
    expires_at: Optional[str] = None,
    **kwargs: Any,
) -> ClaimEnvelope:
    """Evaluate whether the subject meets a minimum age threshold.

    Accepts either positional (birth_date_iso, min_age, ref_ts) or keyword
    arguments. The birth date is never included in the emitted envelope.
    """
    if args:
        if len(args) >= 1:
            kwargs.setdefault("policy_ts", args[0])
        if len(args) >= 2:
            kwargs.setdefault("expires_at", args[1])

    if not isinstance(min_age, int) or isinstance(min_age, bool):
        raise PredicateError(f"min_age must be an int, got {min_age!r}")
    if min_age < 0:
        raise PredicateError("min_age must be non-negative")

    ref = _parse_ts(kwargs.get("policy_ts"), "policy_ts")
    satisfied = _civil_birthday_passed(birth_date_iso, ref) and (
        _years_between(birth_date_iso, ref) >= min_age
    )

    meta: Dict[str, Any] = {
        "min_age": min_age,
        "policy_ts": _iso_utc(ref),
    }
    if kwargs.get("claims_meta"):
        meta.update(kwargs["claims_meta"])

    return ClaimEnvelope(
        issuer=kwargs.get("issuer", issuer),
        subject_ref=kwargs.get("subject_ref", subject_ref),
        claim_type="age_threshold",
        predicate=f"age>={min_age}",
        satisfied=satisfied,
        issued_at=_iso_utc(ref),
        expires_at=expires_at or _iso_utc(ref),
        claims_meta=meta,
    )


def _years_between(birth_date_iso: str, ref: datetime) -> int:
    birth = _parse_birth_date(birth_date_iso)
    ref_date = ref.astimezone(timezone.utc).date()
    years = ref_date.year - birth.year
    if (ref_date.month, ref_date.day) < (
        _effective_birthday(birth, ref_date.year).month,
        _effective_birthday(birth, ref_date.year).day,
    ):
        years -= 1
    return years


def evaluate_role_entitlement(
    role: str,
    allowed_roles: Iterable[str],
    valid_from_ts: Any,
    valid_until_ts: Any,
    *args: Any,
    issuer: str = "predicate_claims",
    subject_ref: str = "self",
    expires_at: Optional[str] = None,
    **kwargs: Any,
) -> ClaimEnvelope:
    """Evaluate whether a role is entitled within a validity window."""
    if args:
        if len(args) >= 1:
            kwargs.setdefault("policy_ts", args[0])
        if len(args) >= 2:
            kwargs.setdefault("expires_at", args[1])

    if not isinstance(role, str) or not role:
        raise PredicateError(f"role must be a non-empty string, got {role!r}")
    allowed = list(allowed_roles)
    if not allowed:
        raise PredicateError("allowed_roles must be a non-empty iterable")

    ref = _parse_ts(kwargs.get("policy_ts"), "policy_ts")
    start = _parse_ts(valid_from_ts, "valid_from_ts")
    end = _parse_ts(valid_until_ts, "valid_until_ts")

    in_window = start <= ref <= end
    has_role = role in allowed
    satisfied = in_window and has_role

    meta: Dict[str, Any] = {
        "role": role,
        "allowed_roles": allowed,
        "valid_from_ts": _iso_utc(start),
        "valid_until_ts": _iso_utc(end),
        "policy_ts": _iso_utc(ref),
    }
    if kwargs.get("claims_meta"):
        meta.update(kwargs["claims_meta"])

    return ClaimEnvelope(
        issuer=kwargs.get("issuer", issuer),
        subject_ref=kwargs.get("subject_ref", subject_ref),
        claim_type="role_entitlement",
        predicate=f"role=={role}",
        satisfied=satisfied,
        issued_at=_iso_utc(ref),
        expires_at=expires_at or _iso_utc(end),
        claims_meta=meta,
    )


def redact_payload(obj: Any) -> Any:
    """Recursively replace sensitive keys with '[REDACTED]'."""
    if isinstance(obj, dict):
        return {
            key: "[REDACTED]" if _is_sensitive(key) else redact_payload(value)
            for key, value in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact_payload(item) for item in obj]
    return obj


def _is_sensitive(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return normalized in _REDACT_KEYS