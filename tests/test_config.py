"""Configuration: defaults that run offline, and the four values that make it live."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO_ROOT  # noqa: F401
from taogate.config import GatewayConfig, load_config
from taogate.errors import ConfigError


class Defaults(unittest.TestCase):
    def test_simulator_defaults_need_no_environment(self):
        config = load_config({}, environ={})
        self.assertEqual(config.mode, "simulator")
        self.assertEqual(config.network, "sim:local")
        self.assertEqual(config.asset, "USDC.SIM")
        self.assertEqual(config.pay_to, "sim:taogate-treasury")
        self.assertEqual(config.decimals, 6)
        self.assertEqual(config.split_bps, 9000)
        self.assertEqual(config.pay_min, 0.75)
        self.assertIsNone(config.facilitator_url)
        self.assertEqual([subnet.netuid for subnet in config.subnets], [19, 7, 33, 51])

    def test_environment_overrides(self):
        config = load_config(
            {},
            environ={
                "TAOGATE_NETWORK": "eip155:8453",
                "TAOGATE_ASSET": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                "TAOGATE_PAY_TO": "0xabc",
                "TAOGATE_SPLIT_BPS": "8000",
                "TAOGATE_PAY_MIN": "0.8",
                "TAOGATE_PORT": "9100",
            },
        )
        self.assertEqual(config.network, "eip155:8453")
        self.assertEqual(config.pay_to, "0xabc")
        self.assertEqual(config.split_bps, 8000)
        self.assertEqual(config.pay_min, 0.8)
        self.assertEqual(config.port, 9100)

    def test_live_mode_requires_a_facilitator(self):
        with self.assertRaises(ConfigError):
            load_config({}, environ={"TAOGATE_MODE": "live"})
        config = load_config(
            {}, environ={"TAOGATE_MODE": "live", "TAOGATE_FACILITATOR_URL": "https://facilitator.example"}
        )
        self.assertEqual(config.facilitator_url, "https://facilitator.example")

    def test_bad_numbers_are_refused(self):
        for env in ({"TAOGATE_PAY_MIN": "1.5"}, {"TAOGATE_ROUTE_MIN": "-0.1"}, {"TAOGATE_SPLIT_BPS": "12000"}):
            with self.assertRaises(ConfigError):
                load_config({}, environ=env)

    def test_paths_follow_the_data_dir(self):
        config = GatewayConfig()
        self.assertTrue(str(config.ledger_path).endswith("ledger.jsonl"))
        self.assertTrue(str(config.wallet_store_path).endswith("simulator.json"))

    def test_price_is_normalised_for_display(self):
        config = load_config({}, environ={})
        self.assertEqual(config.usd_price(config.subnet(19)), "0.01")
        self.assertEqual(config.usd_price(config.subnet(7)), "0.005")


class SubnetFile(unittest.TestCase):
    def test_loads_a_custom_topology(self):
        payload = {
            "subnets": [
                {
                    "netuid": 42,
                    "name": "operator-subnet",
                    "description": "my own",
                    "price_usd": "0.02",
                    "reference": "arithmetic",
                    "simulated": False,
                    "miners": [
                        {"uid": 1, "kind": "good", "latency_ms": 25, "name": "m1"},
                        {"uid": 2, "endpoint": "http://127.0.0.1:9000/infer", "name": "m2"},
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subnets.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            config = load_config({}, environ={"TAOGATE_CONFIG": str(path)})
        self.assertEqual(len(config.subnets), 1)
        subnet = config.subnets[0]
        self.assertEqual(subnet.netuid, 42)
        self.assertEqual(subnet.price_usd, "0.02")
        self.assertFalse(subnet.simulated)
        self.assertEqual(subnet.miners[0].name, "m1")
        self.assertEqual(subnet.miners[1].endpoint, "http://127.0.0.1:9000/infer")
        self.assertEqual(subnet.capability, "verifiable")

    def test_rejects_an_unknown_reference(self):
        payload = {"subnets": [{"netuid": 1, "price_usd": "0.01", "reference": "magic"}]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subnets.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config({}, environ={"TAOGATE_CONFIG": str(path)})

    def test_rejects_a_missing_file(self):
        with self.assertRaises(ConfigError):
            load_config({}, environ={"TAOGATE_CONFIG": "/nonexistent/subnets.json"})


if __name__ == "__main__":
    unittest.main()
