"""The HTTP surface: routes, headers, status codes, and the paid round trip over a socket."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from tests.helpers import TempData, make_gateway, make_wallet, x402
from taogate.http_api import make_server


def get(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - local test server
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read()


def post(url: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


class HttpSurface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = TempData()
        cls.gateway = make_gateway(cls.data.path)
        cls.server: ThreadingHTTPServer = make_server(cls.gateway.config, cls.gateway, host="127.0.0.1", port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address[:2]
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.data.cleanup()

    def setUp(self):
        self.wallet = make_wallet(self.gateway, address=f"sim:http-{self._testMethodName}", balance="1.00")

    # ------------------------------------------------------------ free reads

    def test_index_lists_the_routes(self):
        status, _, body = get(f"{self.base}/")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("/v1/meta", payload["free"])
        self.assertTrue(payload["paid"][0].startswith("/v1/sn"))

    def test_health(self):
        status, _, body = get(f"{self.base}/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_meta_describes_the_market(self):
        status, _, body = get(f"{self.base}/v1/meta")
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertEqual(meta["mode"], "simulator")
        self.assertEqual(meta["quality_gate"]["no_charge_on_reject"], True)
        self.assertEqual(len(meta["subnets"]), 4)
        self.assertEqual(meta["subnets"][0]["price_usd"], "0.01")

    def test_stats_and_ledger_are_open(self):
        for path in ("/v1/stats", "/v1/ledger", "/v1/payouts", "/v1/subnets", "/v1/miners"):
            status, _, body = get(f"{self.base}{path}")
            self.assertEqual(status, 200, path)
            json.loads(body)

    def test_miners_for_one_subnet(self):
        status, _, body = get(f"{self.base}/v1/miners/19")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["miners"]), 5)

    def test_dashboard_is_html(self):
        status, headers, body = get(f"{self.base}/dashboard")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn(b"TaoGate", body)

    def test_sample_is_free_over_http(self):
        status, _, body = get(f"{self.base}/v1/sn19/sample")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["sample"])
        self.assertEqual(payload["answer"], "395")

    # ------------------------------------------------------------ paid round trip

    def test_402_then_200_with_a_receipt(self):
        url = f"{self.base}/v1/sn19/infer?q=17*23%2B4"
        status, headers, body = get(url)
        self.assertEqual(status, 402)
        self.assertIn("payment-required", headers)
        challenge = x402.b64decode_json(headers["payment-required"])
        self.assertEqual(challenge["accepts"][0]["amount"], "10000")
        self.assertEqual(json.loads(body)["code"], "payment_required")

        paid = self.wallet.fetch(url)
        self.assertEqual(paid.status, 200)
        self.assertTrue(paid.tx.startswith("sim0x"))
        self.assertEqual(paid.body["answer"], "395")
        response_headers = paid.headers
        self.assertTrue(
            response_headers.get("x-payment-response") or response_headers.get("payment-response")
        )
        receipt = x402.b64decode_json(
            response_headers.get("payment-response") or response_headers["x-payment-response"]
        )
        self.assertTrue(receipt["success"])
        self.assertEqual(receipt["amount"], "10000")
        self.assertGreaterEqual(self.wallet.spent_atomic, 10000)

    def test_quality_headers_are_visible_on_a_paid_response(self):
        paid = self.wallet.fetch(f"{self.base}/v1/sn19/infer?q=17*23%2B4")
        self.assertEqual(paid.headers["x-taogate-miner-uid"], "42")
        self.assertEqual(paid.headers["x-taogate-mode"], "simulator")
        self.assertIn("x-taogate-quality", paid.headers)

    def test_a_replayed_payment_is_refused_over_http(self):
        url = f"{self.base}/v1/sn19/infer?q=17*23%2B4"
        _, headers, _ = get(url)
        challenge = x402.b64decode_json(headers["payment-required"])
        header, _ = self.wallet.payment_header(challenge, challenge["resource"]["url"])
        first = get(url, {"x-payment": header})
        second = get(url, {"x-payment": header})
        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 402)
        self.assertEqual(json.loads(second[2])["code"], "nonce_already_settled")

    def test_a_gate_refusal_returns_502_without_a_receipt(self):
        paid = self.wallet.fetch(f"{self.base}/v1/sn33/infer?q=8*8")
        self.assertEqual(paid.status, 502)
        self.assertFalse(paid.paid)
        self.assertEqual(paid.body["error"]["code"], "quality_gate_rejected")
        self.assertIsNone(paid.headers.get("payment-response"))

    # ------------------------------------------------------------ errors

    def test_unknown_path_is_json_404(self):
        status, _, body = get(f"{self.base}/v1/nope")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")

    def test_wrong_method_is_405(self):
        status, _ = post(f"{self.base}/v1/meta", {})
        self.assertEqual(status, 405)

    def test_missing_prompt_is_400(self):
        status, _, body = get(f"{self.base}/v1/sn19/infer")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "bad_request")

    def test_unknown_subnet_is_404(self):
        status, _, body = get(f"{self.base}/v1/sn1234/infer?q=1%2B1")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "unknown_subnet")

    # ------------------------------------------------------------ facilitator api

    def test_facilitator_supported(self):
        status, _, body = get(f"{self.base}/facilitator/supported")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["kinds"][0]["scheme"], "exact")

    def test_facilitator_verify_and_settle_over_http(self):
        url = f"{self.base}/v1/sn19/infer?q=17*23%2B4"
        _, headers, _ = get(url)
        challenge = x402.b64decode_json(headers["payment-required"])
        header, _ = self.wallet.payment_header(challenge, challenge["resource"]["url"])
        payment = x402.decode_payment(header)
        payload = {
            "paymentPayload": payment,
            "paymentRequirements": challenge["accepts"][0],
            "resourceUrl": challenge["resource"]["url"],
        }
        status, verified = post(f"{self.base}/facilitator/verify", payload)
        self.assertEqual(status, 200)
        self.assertTrue(verified["isValid"])
        status, settled = post(f"{self.base}/facilitator/settle", payload)
        self.assertEqual(status, 200)
        self.assertTrue(settled["success"])

    def test_cors_is_open_for_the_dashboard(self):
        _, headers, _ = get(f"{self.base}/v1/stats")
        self.assertEqual(headers["access-control-allow-origin"], "*")


if __name__ == "__main__":
    unittest.main()
