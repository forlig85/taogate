"""The CLI: every command a reviewer will type in the first five minutes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import REPO_ROOT  # noqa: F401
from taogate.cli import main


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="taogate-cli-")
        self.env = mock.patch.dict(
            os.environ,
            {"TAOGATE_DATA_DIR": self.temp.name, "TAOGATE_WEB_DIR": str(Path(__file__).resolve().parent.parent / "web")},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_demo_passes_all_checks(self):
        code, out, _ = run("demo", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"], payload["checks"])
        self.assertEqual(len(payload["checks"]), 12)
        self.assertGreater(payload["stats"]["calls"], 0)

    def test_demo_writes_a_readable_transcript(self):
        code, out, _ = run("demo")
        self.assertEqual(code, 0)
        self.assertIn("1. price discovery", out)
        self.assertIn("checks:", out)
        self.assertIn("PASS", out)

    def test_demo_keeps_the_configured_data_dir(self):
        code, _, _ = run("demo", "--json")
        self.assertEqual(code, 0)
        self.assertTrue((Path(self.temp.name) / "ledger.jsonl").exists())

    def test_subnets(self):
        code, out, _ = run("subnets", "--json")
        self.assertEqual(code, 0)
        rows = json.loads(out)
        self.assertEqual([row["netuid"] for row in rows], [19, 7, 33, 51])
        self.assertEqual(rows[0]["price_usd"], "0.01")

    def test_probe_scores_every_miner(self):
        code, out, _ = run("probe", "--subnet", "19", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        by_uid = {row["uid"]: row for row in payload["miners"]}
        self.assertEqual(by_uid[40]["status"], "rejected")
        self.assertEqual(by_uid[42]["status"], "passed")
        self.assertIn("answer_mismatch", " ".join(by_uid[40]["reasons"]))

    def test_fund_creates_a_payer(self):
        code, out, _ = run("fund", "--address", "sim:cli-agent", "--usd", "2.50")
        self.assertEqual(code, 0)
        self.assertIn("funded sim:cli-agent with $2.50", out)
        self.assertIn("secret", out)

    def test_report_on_an_empty_ledger_explains_itself(self):
        code, out, _ = run("report")
        self.assertEqual(code, 0)
        self.assertIn("calls 0", out)
        self.assertIn("python3 -m taogate demo", out)

    def test_report_after_a_demo_with_the_same_data_dir(self):
        code, _, _ = run("demo", "--json")
        self.assertEqual(code, 0)
        code, out, _ = run("report", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertGreater(payload["summary"]["count"], 0)
        self.assertTrue(payload["payouts"])

    def test_unknown_command_exits_nonzero(self):
        with self.assertRaises(SystemExit):
            run("nonsense")


if __name__ == "__main__":
    unittest.main()
