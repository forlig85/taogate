"""The payment engine: what verify accepts, what settle refuses to do twice."""

from __future__ import annotations

import threading
import unittest

from tests.helpers import TempData, make_gateway, make_wallet, signed_header, x402


class FacilitatorRules(unittest.TestCase):
    def setUp(self):
        self.data = TempData()
        self.gateway = make_gateway(self.data.path)
        self.facilitator = self.gateway.facilitator
        self.wallet = make_wallet(self.gateway, balance="1.00")
        self.requirements = self.gateway.requirements_for(
            self.gateway.subnets[19], "http://test.local/v1/sn19/infer?q=17%2A23%2B4"
        )
        self.challenge = self.requirements.challenge()

    def tearDown(self):
        self.data.cleanup()

    def payment(self, **kwargs):
        return x402.decode_payment(signed_header(self.gateway, self.challenge, **kwargs))

    # ----------------------------------------------------------- happy path

    def test_verify_then_settle_moves_funds_once(self):
        payment = self.payment(nonce="n-1")
        verdict = self.facilitator.verify(payment, self.requirements)
        self.assertTrue(verdict.valid)
        self.assertEqual(verdict.payer, "sim:agent-test")
        self.assertEqual(self.facilitator.balance_usd("sim:agent-test"), "1")

        settled = self.facilitator.settle(payment, self.requirements)
        self.assertTrue(settled.success)
        self.assertTrue(settled.transaction.startswith("sim0x"))
        self.assertEqual(self.facilitator.balance_usd("sim:agent-test"), "0.99")
        self.assertEqual(self.facilitator.balance_usd("sim:taogate-treasury"), "0.01")

    def test_verify_is_non_consuming(self):
        payment = self.payment(nonce="n-2")
        for _ in range(3):
            self.assertTrue(self.facilitator.verify(payment, self.requirements).valid)
        self.assertEqual(self.facilitator.balance_usd("sim:agent-test"), "1")

    def test_second_settle_of_the_same_nonce_fails(self):
        payment = self.payment(nonce="n-3")
        self.assertTrue(self.facilitator.settle(payment, self.requirements).success)
        second = self.facilitator.settle(payment, self.requirements)
        self.assertFalse(second.success)
        self.assertEqual(second.reason, "nonce_already_settled")
        self.assertEqual(self.facilitator.balance_usd("sim:agent-test"), "0.99")

    # ------------------------------------------------------------ rejections

    def test_rejects_unknown_payer(self):
        payment = self.payment(payer="sim:stranger", secret="whatever")
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "unknown_payer")

    def test_rejects_tampered_signature(self):
        payment = self.payment(corrupt_signature=True)
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "bad_signature")

    def test_rejects_a_tampered_amount_even_with_a_valid_looking_header(self):
        payment = self.payment(amount="1")
        payment["payload"]["authorization"]["value"] = "99999"  # bump it after signing
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "bad_signature")

    def test_rejects_amount_below_quote(self):
        payment = self.payment(amount="1")
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "amount_too_low")

    def test_rejects_expired_authorization(self):
        payment = self.payment(valid_before=1)
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "authorization_expired")

    def test_rejects_other_payee(self):
        payment = self.payment(pay_to="sim:someone-else")
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "pay_to_mismatch")

    def test_rejects_other_network(self):
        payment = self.payment(network="eip155:8453")
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "network_mismatch")

    def test_rejects_other_resource(self):
        payment = self.payment(resource="http://test.local/v1/sn7/infer?q=x")
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "resource_mismatch")

    def test_rejects_when_balance_is_short(self):
        poor = make_wallet(self.gateway, address="sim:poor", balance="0.001")
        payment = x402.decode_payment(
            signed_header(self.gateway, self.challenge, payer=poor.address, nonce="n-poor")
        )
        self.assertEqual(self.facilitator.verify(payment, self.requirements).reason, "insufficient_balance")

    def test_rejects_malformed_payload(self):
        result = self.facilitator.verify(
            {"x402Version": 2, "scheme": "exact", "network": "sim:local", "payload": {}}, self.requirements
        )
        self.assertFalse(result.valid)
        self.assertEqual(result.reason, "malformed_payload")

    # ---------------------------------------------------------- concurrency

    def test_one_nonce_buys_exactly_one_answer_under_contention(self):
        payment = self.payment(nonce="race")
        results = []
        barrier = threading.Barrier(8)

        def attempt():
            barrier.wait()
            results.append(self.facilitator.settle(payment, self.requirements))

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sum(1 for result in results if result.success), 1)
        self.assertEqual(self.facilitator.balance_usd("sim:agent-test"), "0.99")

    # ---------------------------------------------------------- persistence

    def test_state_survives_a_restart(self):
        make_wallet(self.gateway, address="sim:keeper", balance="0.50")
        self.gateway.facilitator._persist()
        again = make_gateway(self.data.path)
        self.assertEqual(again.facilitator.balance_usd("sim:keeper"), "0.5")

    def test_supported_advertises_the_scheme(self):
        supported = self.facilitator.supported()
        self.assertEqual(supported["x402Version"], 2)
        self.assertEqual(supported["kinds"][0]["scheme"], "exact")
        self.assertEqual(supported["kinds"][0]["network"], "sim:local")


if __name__ == "__main__":
    unittest.main()
