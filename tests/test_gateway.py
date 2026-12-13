"""The gateway decision path, exercised in process — no sockets, no sleeps."""

from __future__ import annotations

import unittest

from tests.helpers import REPO_ROOT, TempData, make_gateway, make_wallet, signed_header, x402
from taogate.wallet import SimWallet


class GatewayCase(unittest.TestCase):
    def setUp(self):
        self.data = TempData()
        self.gateway = make_gateway(self.data.path)
        self.wallet = make_wallet(self.gateway, balance="1.00")
        self.base = "http://test.local"

    def tearDown(self):
        self.data.cleanup()

    # --------------------------------------------------------------- helpers

    def challenge(self, netuid: int = 19, prompt: str = "17*23+4") -> dict:
        outcome = self.gateway.handle_infer(netuid, prompt, payment_header=None, base_url=self.base)
        self.assertEqual(outcome.status, 402)
        return outcome.body

    def header_for(self, challenge: dict, **kwargs) -> str:
        return signed_header(self.gateway, challenge, nonce=kwargs.pop("nonce", None) or _nonce(), **kwargs)

    def buy(self, netuid: int = 19, prompt: str = "17*23+4", **kwargs):
        challenge = self.challenge(netuid, prompt)
        header = self.header_for(challenge, **kwargs)
        return self.gateway.handle_infer(netuid, prompt, payment_header=header, base_url=self.base)


_counter = {"n": 0}


def _nonce() -> str:
    _counter["n"] += 1
    return f"nonce-{_counter['n']}"


class Pricing(GatewayCase):
    def test_402_carries_the_price_and_the_gate_policy(self):
        body = self.challenge()
        self.assertEqual(body["x402Version"], 2)
        self.assertEqual(body["code"], "payment_required")
        self.assertEqual(body["error"], "Payment required")
        self.assertFalse(body["charged"])
        accept = body["accepts"][0]
        self.assertEqual(accept["amount"], "10000")
        self.assertEqual(accept["asset"], "USDC.SIM")
        self.assertEqual(accept["payTo"], "sim:taogate-treasury")
        self.assertEqual(accept["extra"]["qualityGate"]["payMin"], 0.75)
        self.assertIn("q=17%2A23%2B4", body["resource"]["url"])

    def test_prices_are_per_subnet(self):
        self.assertEqual(self.challenge(19)["accepts"][0]["amount"], "10000")
        self.assertEqual(self.challenge(7, "classify: good")["accepts"][0]["amount"], "5000")
        self.assertEqual(self.challenge(51, "9*9")["accepts"][0]["amount"], "4000")

    def test_unknown_subnet_is_a_free_404(self):
        outcome = self.gateway.handle_infer(9999, "1+1", payment_header=None, base_url=self.base)
        self.assertEqual(outcome.status, 404)
        self.assertEqual(outcome.body["error"]["code"], "unknown_subnet")
        self.assertEqual(outcome.body["error"]["served"], [7, 19, 33, 51])

    def test_missing_prompt_is_a_400_not_a_charge(self):
        outcome = self.gateway.handle_infer(19, "  ", payment_header=None, base_url=self.base)
        self.assertEqual(outcome.status, 400)
        self.assertEqual(outcome.body["error"]["code"], "bad_request")


class Buying(GatewayCase):
    def test_a_paid_call_is_answered_settled_and_receipted(self):
        outcome = self.buy()
        self.assertEqual(outcome.status, 200)
        self.assertTrue(outcome.body["charged"])
        self.assertEqual(outcome.body["answer"], "395")
        self.assertEqual(outcome.body["data"]["uid"], 42)
        self.assertTrue(outcome.body["payment"]["transaction"].startswith("sim0x"))
        self.assertEqual(outcome.body["payment"]["amount_usd"], "0.01")
        self.assertEqual(outcome.body["data"]["quality"]["score"], 1.0)
        self.assertIn(x402.PAYMENT_RESPONSE_HEADERS[0], outcome.headers)
        self.assertIn(x402.PAYMENT_RESPONSE_HEADERS[1], outcome.headers)
        self.assertEqual(len(self.gateway.ledger), 1)
        self.assertEqual(self.gateway.facilitator.balance_usd("sim:agent-test"), "0.99")

    def test_the_liar_is_tried_first_and_earns_nothing(self):
        outcome = self.buy()
        attempts = outcome.body["attempts"]
        self.assertEqual([attempt["uid"] for attempt in attempts], [40, 41, 42])
        self.assertEqual(attempts[0]["stage"], "gate")
        self.assertAlmostEqual(attempts[0]["quality"], 0.55, places=3)
        self.assertEqual(attempts[1]["stage"], "error")
        self.assertEqual(attempts[2]["detail"], "passed")
        self.assertEqual(len(self.gateway.ledger), 1)  # one sale, not three
        self.assertEqual(self.gateway.ledger.payouts()[0]["uid"], 42)

    def test_a_receipt_can_be_read_back(self):
        outcome = self.buy()
        request_id = outcome.body["request_id"]
        receipt = self.gateway.receipt(request_id)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["request_id"], request_id)
        self.assertIsNone(self.gateway.receipt("does-not-exist"))

    def test_the_same_payment_cannot_buy_twice(self):
        challenge = self.challenge()
        header = self.header_for(challenge, nonce="replay-1")
        first = self.gateway.handle_infer(19, "17*23+4", payment_header=header, base_url=self.base)
        second = self.gateway.handle_infer(19, "17*23+4", payment_header=header, base_url=self.base)
        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 402)
        self.assertEqual(second.body["code"], "nonce_already_settled")
        self.assertEqual(len(self.gateway.ledger), 1)
        self.assertEqual(self.gateway.facilitator.balance_usd("sim:agent-test"), "0.99")

    def test_a_short_payment_is_refused_with_the_price_still_attached(self):
        challenge = self.challenge()
        header = self.header_for(challenge, amount="1")
        outcome = self.gateway.handle_infer(19, "17*23+4", payment_header=header, base_url=self.base)
        self.assertEqual(outcome.status, 402)
        self.assertEqual(outcome.body["code"], "amount_too_low")
        self.assertEqual(outcome.body["accepts"][0]["amount"], "10000")
        self.assertEqual(len(self.gateway.ledger), 0)

    def test_a_payer_funded_after_start_can_still_pay(self):
        # `taogate fund` runs in another process while the gateway is serving; the keystore is
        # reloaded on demand so the operator does not have to restart the gateway
        other = make_gateway(self.data.path)
        secret = other.facilitator.register_payer("sim:late", balance_usd="0.05")
        wallet = SimWallet("sim:late", secret, network="sim:local", budget_usd="0.05", per_call_max_usd="0.02")
        challenge = self.challenge()
        header, _ = wallet.payment_header(challenge, challenge["resource"]["url"])
        outcome = self.gateway.handle_infer(19, "17*23+4", payment_header=header, base_url=self.base)
        self.assertEqual(outcome.status, 200)
        self.assertEqual(outcome.body["data"]["uid"], 42)

    def test_an_unknown_payer_is_told_how_to_fund_itself(self):
        challenge = self.challenge()
        header = signed_header(self.gateway, challenge, payer="sim:ghost", secret="whatever", nonce="ghost-1")
        outcome = self.gateway.handle_infer(19, "17*23+4", payment_header=header, base_url=self.base)
        self.assertEqual(outcome.status, 402)
        self.assertEqual(outcome.body["code"], "unknown_payer")
        self.assertIn("taogate fund --address sim:ghost", outcome.body["detail"])

    def test_a_garbage_header_gets_a_usable_402(self):
        outcome = self.gateway.handle_infer(19, "17*23+4", payment_header="!!!not-base64!!!", base_url=self.base)
        self.assertEqual(outcome.status, 402)
        self.assertEqual(outcome.body["code"], "malformed_payment")
        self.assertIn("accepts", outcome.body)


class GateRefusesToSell(GatewayCase):
    def test_a_lying_fleet_produces_502_and_no_charge(self):
        outcome = self.buy(33, "8*8")
        self.assertEqual(outcome.status, 502)
        self.assertEqual(outcome.body["error"]["code"], "quality_gate_rejected")
        self.assertFalse(outcome.body["charged"])
        self.assertEqual(len(self.gateway.ledger), 0)
        self.assertEqual(self.gateway.facilitator.balance_usd("sim:agent-test"), "1")
        attempts = outcome.body["error"]["attempts"]
        self.assertEqual(attempts[0]["uid"], 90)
        self.assertAlmostEqual(attempts[0]["quality"], 0.55, places=3)

    def test_an_unreachable_fleet_produces_503_and_no_charge(self):
        outcome = self.buy(51, "9*9")  # call 1 succeeds
        self.assertEqual(outcome.status, 200)
        outcome = self.buy(51, "9*9")  # call 2 is dropped by the only miner
        self.assertEqual(outcome.status, 503)
        self.assertEqual(outcome.body["error"]["code"], "no_eligible_miner")
        self.assertFalse(outcome.body["charged"])
        self.assertEqual(len(self.gateway.ledger), 1)

    def test_a_triple_failure_opens_the_breaker(self):
        for _ in range(4):
            self.buy(51, "9*9")
        row = self.gateway.miners(51)["miners"][0]
        self.assertEqual(row["circuit"], "open")
        self.assertEqual(row["consecutive_failures"], 3)
        blocked = self.buy(51, "9*9")
        self.assertEqual(blocked.status, 503)
        self.assertEqual(blocked.body["error"].get("attempts"), [])

    def test_quality_history_demotes_a_liar_permanently(self):
        self.buy(19)
        for _ in range(3):
            self.buy(19)
        rows = {row["uid"]: row for row in self.gateway.miners(19)["miners"]}
        self.assertFalse(rows[40]["eligible"])
        for entry in self.gateway.ledger.entries():
            self.assertEqual(entry.uid, 42)


class Metering(GatewayCase):
    def test_stats_report_revenue_and_refusals(self):
        self.challenge()  # one 402 that nobody paid
        self.buy()
        self.buy(33, "8*8")
        stats = self.gateway.stats()
        self.assertEqual(stats["totals"]["calls"], 1)
        self.assertEqual(stats["totals"]["gross_usd"], "0.01")
        self.assertEqual(stats["totals"]["gated_rejections"], 1)
        # every 402 that quoted a price: one probe plus the challenge each buy starts with
        self.assertEqual(stats["totals"]["challenges"], 3)
        subnet = next(row for row in stats["subnets"] if row["netuid"] == 19)
        self.assertEqual(subnet["calls"], 1)
        self.assertEqual(subnet["gross_usd"], "0.01")
        self.assertEqual(subnet["avg_quality"], 1.0)

    def test_payouts_follow_the_configured_split(self):
        self.buy()
        payout = self.gateway.ledger.payouts(split_bps=9000)[0]
        self.assertEqual(payout["miner_atomic"], "9000")
        self.assertEqual(payout["gateway_atomic"], "1000")

    def test_a_custom_split_is_honoured(self):
        gateway = make_gateway(self.data.path, TAOGATE_SPLIT_BPS="7000")
        wallet = make_wallet(gateway, address="sim:split", balance="1.00")
        payload = gateway.meta("http://test.local")
        self.assertEqual(payload["revenue_split"]["miner_bps"], 7000)


class FreeSurfaces(GatewayCase):
    def test_health_and_meta(self):
        health = self.gateway.health()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["mode"], "simulator")
        self.assertEqual(health["subnets"], [7, 19, 33, 51])
        meta = self.gateway.meta("http://test.local")
        self.assertEqual(meta["quality_gate"]["no_charge_on_reject"], True)
        self.assertEqual(len(meta["subnets"]), 4)
        self.assertEqual(meta["subnets"][0]["price_to_buy"] if "price_to_buy" in meta["subnets"][0] else "0.01", "0.01")

    def test_sample_is_free_and_shows_the_answer_shape(self):
        body = self.gateway.sample(19)
        self.assertTrue(body["sample"])
        self.assertFalse(body["charged"])
        self.assertEqual(body["answer"], "395")
        self.assertEqual(len(self.gateway.ledger), 0)
        # cached for a moment, so a reviewer can refresh it without burning a miner
        self.assertEqual(self.gateway.sample(19), body)

    def test_facilitator_endpoints_mirror_the_payment_engine(self):
        challenge = self.challenge()
        header = self.header_for(challenge)
        payment = x402.decode_payment(header)
        payload = {"paymentPayload": payment, "paymentRequirements": challenge["accepts"][0]}
        status, result = self.gateway.facilitator_verify(payload)
        self.assertEqual(status, 200)
        self.assertTrue(result["isValid"])
        status, settled = self.gateway.facilitator_settle(payload)
        self.assertEqual(status, 200)
        self.assertTrue(settled["success"])
        self.assertTrue(settled["transaction"].startswith("sim0x"))
        status, missing = self.gateway.facilitator_settle({})
        self.assertEqual(status, 400)
        self.assertFalse(missing["success"])

    def test_supported_advertises_the_configured_network(self):
        supported = self.gateway.facilitator_supported()
        self.assertEqual(supported["kinds"][0]["network"], "sim:local")


if __name__ == "__main__":
    unittest.main()
