"""Adapters: the stub fleet's behaviour, and a real HTTP serving layer behind the same interface."""

from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.helpers import REPO_ROOT  # noqa: F401
from taogate.errors import MinerTimeout, MinerUnavailable
from taogate.miners import (
    HttpJsonMiner,
    InferRequest,
    MinerSpec,
    ScriptedMiner,
    StaticMetagraph,
    StubMiner,
    SubnetSpec,
    arithmetic_reference,
    build_fleet,
    classify_reference,
)


def request(prompt: str = "17*23+4", subnet: int = 19) -> InferRequest:
    return InferRequest(subnet, prompt, "req")


class StubBehaviour(unittest.TestCase):
    def test_good_miner_answers(self):
        miner = StubMiner(1, arithmetic_reference, simulate_delay=False)
        self.assertEqual(miner.infer(request()).answer, "395")

    def test_wrong_miner_is_confidently_wrong(self):
        miner = StubMiner(1, arithmetic_reference, kind="wrong", simulate_delay=False)
        response = miner.infer(request())
        self.assertNotEqual(response.answer, "395")
        self.assertGreater(response.confidence, 0.95)

    def test_echo_miner_repeats_the_prompt(self):
        miner = StubMiner(1, arithmetic_reference, kind="echo", simulate_delay=False)
        self.assertEqual(miner.infer(request()).answer, "17*23+4")

    def test_garbage_miner_returns_nothing(self):
        miner = StubMiner(1, arithmetic_reference, kind="garbage", simulate_delay=False)
        self.assertEqual(miner.infer(request()).answer, "")

    def test_slow_miner_reports_its_latency(self):
        miner = StubMiner(1, arithmetic_reference, kind="slow", latency_ms=1400, simulate_delay=False)
        self.assertGreaterEqual(miner.infer(request()).latency_ms, 1400)

    def test_crash_miner_raises(self):
        miner = StubMiner(1, arithmetic_reference, kind="crash", simulate_delay=False)
        with self.assertRaises(MinerUnavailable):
            miner.infer(request())

    def test_burst_miner_fails_only_on_the_listed_calls(self):
        miner = StubMiner(1, arithmetic_reference, kind="burst", fail_calls=(2, 3), simulate_delay=False)
        self.assertEqual(miner.infer(request()).answer, "395")
        for _ in (2, 3):
            with self.assertRaises(MinerUnavailable):
                miner.infer(request())
        self.assertEqual(miner.infer(request()).answer, "395")

    def test_a_prompt_outside_the_subnet_capability(self):
        miner = StubMiner(1, classify_reference, simulate_delay=False)
        response = miner.infer(request("17*23+4", subnet=7))
        self.assertEqual(response.answer, "")
        self.assertIsNotNone(response.error)

    def test_scripted_miner_replays_and_repeats_its_last_entry(self):
        scripted = ScriptedMiner(9, [MinerUnavailable("down")])
        with self.assertRaises(MinerUnavailable):
            scripted.infer(request())
        with self.assertRaises(MinerUnavailable):
            scripted.infer(request())


class _JsonHandler(BaseHTTPRequestHandler):
    delay = 0.0
    payload: dict = {"answer": "395", "confidence": 0.91, "model": "serving-layer"}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        if self.delay:
            time.sleep(self.delay)
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client stopped waiting on purpose: this is the timeout test

    def log_message(self, *args):
        return


class HttpAdapter(unittest.TestCase):
    def _serve(self, delay: float = 0.0) -> tuple[ThreadingHTTPServer, str]:
        handler = type("H", (_JsonHandler,), {"delay": delay})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host, port = server.server_address[:2]
        return server, f"http://{host}:{port}/infer"

    def test_reads_a_json_answer_from_a_real_endpoint(self):
        server, endpoint = self._serve()
        try:
            miner = HttpJsonMiner(7, endpoint, timeout=2.0)
            response = miner.infer(request())
            self.assertEqual(response.answer, "395")
            self.assertAlmostEqual(response.confidence, 0.91)
            self.assertEqual(response.model, "serving-layer")
            self.assertGreater(response.latency_ms, 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_a_slow_endpoint_becomes_a_timeout(self):
        server, endpoint = self._serve(delay=0.6)
        try:
            miner = HttpJsonMiner(7, endpoint, timeout=0.1)
            with self.assertRaises(MinerTimeout):
                miner.infer(request())
        finally:
            server.shutdown()
            server.server_close()

    def test_a_dead_endpoint_becomes_unavailable(self):
        miner = HttpJsonMiner(7, "http://127.0.0.1:9/infer", timeout=0.5)
        with self.assertRaises(MinerUnavailable):
            miner.infer(request())

    def test_build_fleet_uses_the_http_adapter_when_an_endpoint_is_given(self):
        subnet = SubnetSpec(
            netuid=77,
            name="live",
            description="",
            price_usd="0.02",
            reference=arithmetic_reference,
            miners=(MinerSpec(1, endpoint="http://127.0.0.1:9/infer"), MinerSpec(2)),
        )
        fleet = build_fleet(subnet)
        self.assertIsInstance(fleet[1], HttpJsonMiner)
        self.assertIsInstance(fleet[2], StubMiner)


class MetagraphSnapshot(unittest.TestCase):
    def test_reads_uids_from_a_snapshot(self):
        source = StaticMetagraph({19: [40, 41, 42], 7: [11]})
        self.assertEqual(source.uids(19), [40, 41, 42])
        self.assertEqual(source.uids(7), [11])
        self.assertEqual(source.uids(999), [])


if __name__ == "__main__":
    unittest.main()
