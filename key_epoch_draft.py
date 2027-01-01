from dataclasses import dataclass, field


@dataclass
class EpochPolicyState:
    doc_id: str
    key_epoch: int = 1
    active_owner_pubkey: str = ""
    recovery_pubkey: str | None = None
    quarantined: bool = False
    retired_devices: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class LeaseToken:
    doc_id: str
    holder_pubkey: str
    device_id: str
    issued_epoch: int


def rotate_key_epoch(
    state: EpochPolicyState,
    new_epoch: int,
    new_owner_pubkey: str,
    retire_device_id: str | None = None,
    *,
    allow_quarantined_recovery: bool = False,
) -> EpochPolicyState:
    if state.quarantined and not allow_quarantined_recovery:
        raise PermissionError("document is quarantined; recovery authority approval required")
    if new_epoch <= state.key_epoch:
        raise ValueError(f"key_epoch must advance monotonically ({new_epoch} <= {state.key_epoch})")
    if not new_owner_pubkey:
        raise ValueError("new_owner_pubkey is required")

    retired = set(state.retired_devices)
    if retire_device_id:
        retired.add(retire_device_id)

    return EpochPolicyState(
        doc_id=state.doc_id,
        key_epoch=new_epoch,
        active_owner_pubkey=new_owner_pubkey,
        recovery_pubkey=state.recovery_pubkey,
        quarantined=False if allow_quarantined_recovery else state.quarantined,
        retired_devices=retired,
    )


def quarantine_document(state: EpochPolicyState) -> EpochPolicyState:
    return EpochPolicyState(
        doc_id=state.doc_id,
        key_epoch=state.key_epoch,
        active_owner_pubkey=state.active_owner_pubkey,
        recovery_pubkey=state.recovery_pubkey,
        quarantined=True,
        retired_devices=set(state.retired_devices),
    )


def validate_lease(state: EpochPolicyState, lease: LeaseToken) -> tuple[bool, str]:
    if lease.doc_id != state.doc_id:
        return False, "DOC_MISMATCH"
    if state.quarantined:
        return False, "QUARANTINED"
    if lease.device_id in state.retired_devices:
        return False, "DEVICE_RETIRED"
    if lease.holder_pubkey != state.active_owner_pubkey:
        return False, "OWNER_MISMATCH"
    if lease.issued_epoch != state.key_epoch:
        return False, "STALE_EPOCH"
    return True, "OK"


if __name__ == "__main__":
    s = EpochPolicyState(doc_id="seller.pdf", key_epoch=1, active_owner_pubkey="owner_v1")
    lease_v1 = LeaseToken("seller.pdf", "owner_v1", "dev_1", issued_epoch=1)
    assert validate_lease(s, lease_v1) == (True, "OK")

    # Quarantine blocks reads even before epoch rotation
    s = quarantine_document(s)
    assert validate_lease(s, lease_v1) == (False, "QUARANTINED")

    # Stale/equal epoch rotation is rejected
    for bad_epoch in (0, 1):
        try:
            rotate_key_epoch(s, bad_epoch, "owner_v2", allow_quarantined_recovery=True)
            raise AssertionError("expected monotonic error")
        except ValueError:
            pass

    # Approved recovery advances epoch and retires old device
    s2 = rotate_key_epoch(s, 2, "owner_v2", retire_device_id="dev_1", allow_quarantined_recovery=True)
    assert validate_lease(s2, lease_v1) == (False, "DEVICE_RETIRED")
    lease_v2 = LeaseToken("seller.pdf", "owner_v2", "dev_2", issued_epoch=2)
    assert validate_lease(s2, lease_v2) == (True, "OK")
    print("GATE03_KEY_EPOCH_DRAFT_PASS")
