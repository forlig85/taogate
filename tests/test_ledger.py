"""Metering: one line per settled call, and payouts that add back up to gross."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO_ROOT  # noqa: F401
from taogate.ledger import Entry, Ledger, split_amounts


def entry(uid: int = 42, subnet: int = 19, amount: str = "10000", payer: str = "sim:agent") -> Entry:
    return Entry(
        id=f"r-{uid}-{amount}",
        ts="2026-12-13T00:00:00Z",
        subnet=subnet,
        subnet_name="sim",
        uid=uid,
        payer=payer,
        amount_atomic=amount,
        asset="USDC.SIM",
        network="sim:local",
        tx="sim0x" + "a" * 64,
        quality=1.0,
        latency_ms=40.0,
        request_id=f"r-{uid}-{amount}",
    )


class Split(unittest.TestCase):
    def test_ninety_ten(self):
        self.assertEqual(split_amounts(10000, 9000), (9000, 1000))

    def test_floor_stays_with_the_gateway(self):
        miner, gateway = split_amounts(10001, 9000)
        self.assertEqual(miner + gateway, 10001)
        self.assertEqual(miner, 9000)

    def test_zero_and_full(self):
        self.assertEqual(split_amounts(10000, 0), (0, 10000))
        self.assertEqual(split_amounts(10000, 10000), (10000, 0))


class LedgerBehaviour(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="taogate-ledger-")
        self.path = Path(self.temp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_records_append_to_disk(self):
        self.ledger.record(entry())
        self.assertEqual(len(self.path.read_text().strip().splitlines()), 1)
        self.assertEqual(len(self.ledger), 1)

    def test_reload_from_disk(self):
        self.ledger.record(entry(uid=1))
        self.ledger.record(entry(uid=2))
        again = Ledger(self.path)
        self.assertEqual(len(again), 2)
        self.assertEqual(again.entries()[1].uid, 2)

    def test_summary_totals_and_grouping(self):
        self.ledger.record(entry(uid=1, amount="10000"))
        self.ledger.record(entry(uid=2, amount="10000"))
        self.ledger.record(entry(uid=1, subnet=7, amount="5000"))
        summary = self.ledger.summary()
        self.assertEqual(summary["count"], 3)
        self.assertEqual(summary["gross_atomic"], "25000")
        self.assertEqual(summary["gross_usd"], "0.025")
        self.assertEqual(summary["by_subnet"]["19"]["calls"], 2)
        self.assertEqual(summary["by_miner"]["19:1"]["calls"], 1)
        self.assertEqual(summary["by_payer"]["sim:agent"]["gross_usd"], "0.025")

    def test_payouts_group_by_subnet_and_uid(self):
        self.ledger.record(entry(uid=1, amount="10000"))
        self.ledger.record(entry(uid=1, amount="10000"))
        self.ledger.record(entry(uid=2, amount="5000"))
        payouts = {row["uid"]: row for row in self.ledger.payouts(split_bps=9000)}
        self.assertEqual(payouts[1]["calls"], 2)
        self.assertEqual(payouts[1]["miner_atomic"], "18000")
        self.assertEqual(payouts[1]["gateway_atomic"], "2000")
        self.assertEqual(payouts[2]["miner_atomic"], "4500")

    def test_payouts_cover_every_atomic_unit(self):
        for amount in ("1", "3", "7", "9999", "10001", "123456"):
            self.ledger.record(entry(uid=5, amount=amount))
        rows = self.ledger.payouts(split_bps=9000)
        total = sum(int(row["miner_atomic"]) + int(row["gateway_atomic"]) for row in rows)
        self.assertEqual(total, self.ledger.gross_atomic())

    def test_csv_export_round_trips(self):
        self.ledger.record(entry(uid=1))
        self.ledger.record(entry(uid=2))
        target = self.path.parent / "out.csv"
        self.ledger.export_csv(target)
        with target.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["uid"], "1")
        self.assertEqual(rows[0]["amount_atomic"], "10000")

    def test_recent_is_newest_first(self):
        for uid in (1, 2, 3):
            self.ledger.record(entry(uid=uid))
        self.assertEqual([row.uid for row in self.ledger.recent(2)], [3, 2])

    def test_math_still_works_after_a_round_trip_with_big_numbers(self):
        self.ledger.record(entry(uid=1, amount="123456789"))
        again = Ledger(self.path)
        self.assertEqual(again.gross_atomic(), 123456789)


if __name__ == "__main__":
    unittest.main()
