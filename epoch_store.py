import json
import sqlite3
from pathlib import Path
from key_epoch_draft import (
    EpochPolicyState,
    LeaseToken,
    quarantine_document,
    rotate_key_epoch,
    validate_lease,
)

DEFAULT_EPOCH_DB = Path("/tmp/gate01_sandbox/key_epochs.sqlite3")


class EpochStore:
    def __init__(self, db_path: Path | str = DEFAULT_EPOCH_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.db_path)) as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS epoch_state (
                    doc_id TEXT PRIMARY KEY,
                    key_epoch INTEGER NOT NULL,
                    active_owner_pubkey TEXT NOT NULL,
                    recovery_pubkey TEXT,
                    quarantined INTEGER NOT NULL DEFAULT 0,
                    retired_devices_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            con.commit()

    def save(self, state: EpochPolicyState) -> None:
        with sqlite3.connect(str(self.db_path)) as con:
            con.execute(
                """
                INSERT INTO epoch_state (
                    doc_id, key_epoch, active_owner_pubkey, recovery_pubkey,
                    quarantined, retired_devices_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    key_epoch=excluded.key_epoch,
                    active_owner_pubkey=excluded.active_owner_pubkey,
                    recovery_pubkey=excluded.recovery_pubkey,
                    quarantined=excluded.quarantined,
                    retired_devices_json=excluded.retired_devices_json
                """,
                (
                    state.doc_id,
                    state.key_epoch,
                    state.active_owner_pubkey,
                    state.recovery_pubkey,
                    1 if state.quarantined else 0,
                    json.dumps(sorted(state.retired_devices)),
                ),
            )
            con.commit()

    def load(self, doc_id: str) -> EpochPolicyState | None:
        with sqlite3.connect(str(self.db_path)) as con:
            row = con.execute(
                """
                SELECT doc_id, key_epoch, active_owner_pubkey, recovery_pubkey,
                       quarantined, retired_devices_json
                FROM epoch_state WHERE doc_id = ?
                """,
                (doc_id,),
            ).fetchone()
        if not row:
            return None
        return EpochPolicyState(
            doc_id=row[0],
            key_epoch=int(row[1]),
            active_owner_pubkey=row[2],
            recovery_pubkey=row[3],
            quarantined=bool(row[4]),
            retired_devices=set(json.loads(row[5] or "[]")),
        )


def authorize_sandbox_lease(store: EpochStore, lease: LeaseToken) -> tuple[int, str]:
    state = store.load(lease.doc_id)
    if state is None:
        return 404, "MISSING_EPOCH_STATE"
    ok, reason = validate_lease(state, lease)
    return (200, "OK") if ok else (403, reason)


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        store = EpochStore(Path(tmp) / "epochs.sqlite3")
        store.save(EpochPolicyState("seller.pdf", key_epoch=1, active_owner_pubkey="owner_v1"))
        assert authorize_sandbox_lease(
            store, LeaseToken("seller.pdf", "owner_v1", "dev_1", 1)
        ) == (200, "OK")

        s1 = quarantine_document(store.load("seller.pdf"))
        s2 = rotate_key_epoch(
            s1, 2, "owner_v2", retire_device_id="dev_1", allow_quarantined_recovery=True
        )
        store.save(s2)

        assert authorize_sandbox_lease(
            store, LeaseToken("seller.pdf", "owner_v1", "dev_1", 1)
        ) == (403, "DEVICE_RETIRED")
        assert authorize_sandbox_lease(
            store, LeaseToken("seller.pdf", "owner_v2", "dev_2", 2)
        ) == (200, "OK")
        print("GATE03_EPOCH_STORE_PASS")
