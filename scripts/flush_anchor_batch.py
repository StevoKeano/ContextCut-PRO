#!/usr/bin/env python3
import os
import sqlite3
import sys

import bsv_anchor
import ownership_ledger as ol


def main() -> int:
    db = os.environ.get("CC_LEDGER_DB", "/var/lib/contextcut/ownership_ledger.db")
    os.environ.setdefault("CC_LEDGER_DB", db)
    os.environ.setdefault("CC_ANCHOR_MODE", "batch")

    con = sqlite3.connect(db)
    row = con.execute(
        "SELECT batch_id FROM anchor_batch WHERE anchor_status = 'PENDING' ORDER BY batch_id ASC LIMIT 1"
    ).fetchone()
    if row:
        batch_id = row[0]
        tx_hashes = [
            r[0]
            for r in con.execute(
                "SELECT tx_hash FROM anchor_batch_items WHERE batch_id = ? ORDER BY leaf_index ASC",
                (batch_id,),
            ).fetchall()
        ]
        con.close()
    else:
        con.close()
        claimed = ol.claim_anchor_batch()
        if not claimed:
            print("[anchor-flush] nothing due")
            return 0
        tx_hashes = [item["tx_hash"] for item in claimed]
        con = sqlite3.connect(db)
        batch_id = con.execute(
            "SELECT batch_id FROM anchor_batch_items WHERE tx_hash = ? ORDER BY batch_id DESC LIMIT 1",
            (tx_hashes[0],),
        ).fetchone()[0]
        con.close()

    merkle_root = ol.merkle_root_hex(tx_hashes)
    print(f"[anchor-flush] batch_id={batch_id} count={len(tx_hashes)} root={merkle_root}")

    try:
        anchor = bsv_anchor.BsvTestnetAnchor()
        res = anchor.anchor_merkle_root(merkle_root)
        txid = res.get("txid") if isinstance(res, dict) else str(res)
        if not txid:
            raise RuntimeError(f"anchor_merkle_root returned empty txid: {res!r}")
        ol.finalize_batch(batch_id, txid, "ANCHORED", None, merkle_root)
        print(f"[anchor-flush] ANCHORED batch_id={batch_id} txid={txid}")
        return 0
    except Exception as exc:
        ol.finalize_batch(batch_id, None, "FAILED", str(exc))
        print(f"[anchor-flush] FAILED batch_id={batch_id}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

