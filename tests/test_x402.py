"""The wire format: challenge shape, header codecs, atomic arithmetic, payload validation."""

from __future__ import annotations

import unittest

from tests.helpers import x402
from taogate.x402 import HeaderError, Requirements


def sample_requirements() -> Requirements:
    return Requirements(
        scheme="exact",
        network="sim:local",
        amount="10000",
        asset="USDC.SIM",
        pay_to="sim:taogate-treasury",
        resource_url="http://127.0.0.1:8402/v1/sn19/infer?q=17%2A23%2B4",
        description="arithmetic",
        extra={"qualityGate": {"payMin": 0.75}},
    )


class AtomicArithmetic(unittest.TestCase):
    def test_usdc_six_decimals(self):
        self.assertEqual(x402.to_atomic("0.01"), "10000")
        self.assertEqual(x402.to_atomic("$0.005"), "5000")
        self.assertEqual(x402.to_atomic("1"), "1000000")
        self.assertEqual(x402.to_atomic("0.004"), "4000")

    def test_stellar_seven_decimals(self):
        self.assertEqual(x402.to_atomic("0.01", 7), "100000")

    def test_truncates_instead_of_rounding_up(self):
        # rounding up would overcharge; the quote may never exceed the advertised price
        self.assertEqual(x402.to_atomic("0.0000009"), "0")

    def test_rejects_nonsense(self):
        for value in ("", "abc", "-1"):
            with self.assertRaises(ValueError):
                x402.to_atomic(value)

    def test_usd_is_human_readable(self):
        self.assertEqual(x402.usd("10000"), "0.01")
        self.assertEqual(x402.usd("5000"), "0.005")
        self.assertEqual(x402.usd("1000000"), "1")
        self.assertEqual(x402.usd("4000"), "0.004")


class ChallengeShape(unittest.TestCase):
    def test_challenge_matches_x402_v2(self):
        challenge = sample_requirements().challenge()
        self.assertEqual(challenge["x402Version"], 2)
        self.assertEqual(challenge["error"], "Payment required")
        self.assertEqual(challenge["resource"]["url"], sample_requirements().resource_url)
        self.assertEqual(challenge["resource"]["mimeType"], "application/json")
        accept = challenge["accepts"][0]
        self.assertEqual(accept["scheme"], "exact")
        self.assertEqual(accept["network"], "sim:local")
        self.assertEqual(accept["amount"], "10000")
        self.assertEqual(accept["asset"], "USDC.SIM")
        self.assertEqual(accept["payTo"], "sim:taogate-treasury")
        self.assertEqual(accept["maxTimeoutSeconds"], 300)
        self.assertEqual(accept["extra"]["qualityGate"]["payMin"], 0.75)

    def test_header_is_base64_of_the_same_challenge(self):
        requirements = sample_requirements()
        decoded = x402.b64decode_json(requirements.challenge_header())
        self.assertEqual(decoded["accepts"], requirements.challenge()["accepts"])

    def test_base64_round_trip_handles_unicode(self):
        payload = {"resource": {"description": "한글 설명 · ünïcode"}}
        self.assertEqual(x402.b64decode_json(x402.b64encode_json(payload)), payload)

    def test_receipt_header_round_trip(self):
        receipt = x402.Receipt(
            success=True,
            transaction="sim0xabc",
            network="sim:local",
            payer="sim:agent",
            amount="10000",
            request_id="req1",
        )
        decoded = x402.b64decode_json(receipt.header())
        self.assertTrue(decoded["success"])
        self.assertEqual(decoded["transaction"], "sim0xabc")
        self.assertEqual(decoded["requestId"], "req1")


class PaymentPayloadValidation(unittest.TestCase):
    def test_accepts_a_complete_payload(self):
        payload = {
            "x402Version": 2,
            "scheme": "exact",
            "network": "sim:local",
            "payload": {"signature": "x", "authorization": {}},
        }
        self.assertEqual(x402.decode_payment(x402.b64encode_json(payload))["scheme"], "exact")

    def test_rejects_wrong_version(self):
        payload = {"x402Version": 1, "scheme": "exact", "network": "sim:local", "payload": {}}
        with self.assertRaises(HeaderError):
            x402.decode_payment(x402.b64encode_json(payload))

    def test_rejects_missing_keys(self):
        for payload in (
            {"x402Version": 2, "network": "sim:local", "payload": {}},
            {"x402Version": 2, "scheme": "exact", "payload": {}},
            {"x402Version": 2, "scheme": "exact", "network": "sim:local"},
            {"x402Version": 2, "scheme": "exact", "network": "sim:local", "payload": "string"},
        ):
            with self.assertRaises(HeaderError):
                x402.decode_payment(x402.b64encode_json(payload))

    def test_rejects_garbage(self):
        with self.assertRaises(HeaderError):
            x402.decode_payment("not-base64-at-all!!")
        with self.assertRaises(HeaderError):
            x402.decode_payment("")


if __name__ == "__main__":
    unittest.main()
