"""The quality gate: the checks, the score, and the two thresholds it feeds."""

from __future__ import annotations

import unittest

from tests.helpers import REPO_ROOT  # noqa: F401  (puts the repo on sys.path)
from taogate.miners import (
    InferRequest,
    MinerResponse,
    arithmetic_reference,
    classify_reference,
)
from taogate.quality import QualityGate, normalize_answer


def response(uid: int = 42, answer: str = "395", confidence: float = 0.9, latency: float = 40.0) -> MinerResponse:
    return MinerResponse(uid=uid, answer=answer, confidence=confidence, model="stub", latency_ms=latency)


class ReferenceAnswers(unittest.TestCase):
    def test_arithmetic(self):
        self.assertEqual(arithmetic_reference("17*23+4"), "395")
        self.assertEqual(arithmetic_reference("what is 17 * 23 + 4?"), "395")
        self.assertEqual(arithmetic_reference("(2+3)^2"), "25")
        self.assertEqual(arithmetic_reference("10/4"), "2.5")
        self.assertEqual(arithmetic_reference("-3 + 1"), "-2")

    def test_arithmetic_is_not_eval(self):
        for prompt in ("__import__('os').system('echo hi')", "17*23+4; drop table", "open('x')"):
            self.assertIsNone(arithmetic_reference(prompt))

    def test_arithmetic_rejects_division_by_zero(self):
        self.assertIsNone(arithmetic_reference("1/0"))

    def test_sentiment(self):
        self.assertEqual(classify_reference("classify: I love this, it is great"), "positive")
        self.assertEqual(classify_reference("classify: broken and slow, refund please"), "negative")
        self.assertEqual(classify_reference("classify: it is a parcel"), "neutral")
        self.assertIsNone(classify_reference("17*23+4"))


class Normalisation(unittest.TestCase):
    def test_numbers_and_punctuation(self):
        self.assertEqual(normalize_answer("395.0"), normalize_answer("395"))
        self.assertEqual(normalize_answer(" Positive. "), normalize_answer('"positive"'))
        self.assertEqual(normalize_answer("2.50000"), "2.5")


class GateScoring(unittest.TestCase):
    def setUp(self):
        self.gate = QualityGate(pay_min=0.75, latency_budget_ms=800)
        self.request = InferRequest(19, "17*23+4", "req-1")

    def test_a_correct_fast_answer_passes_fully(self):
        verdict = self.gate.evaluate(self.request, response(), reference_fn=arithmetic_reference)
        self.assertTrue(verdict.passed)
        self.assertAlmostEqual(verdict.score, 1.0, places=4)
        self.assertEqual(verdict.reasons, [])

    def test_a_confident_wrong_answer_is_rejected(self):
        verdict = self.gate.evaluate(self.request, response(answer="396", confidence=0.99), reference_fn=arithmetic_reference)
        self.assertFalse(verdict.passed)
        # schema .20 + echo .10 + latency .15 + repeat .10 of 1.00
        self.assertAlmostEqual(verdict.score, 0.55, places=4)
        self.assertIn("answer_mismatch: expected '395'", verdict.reasons)

    def test_an_echoed_prompt_is_rejected(self):
        verdict = self.gate.evaluate(self.request, response(answer="17*23+4"), reference_fn=arithmetic_reference)
        self.assertFalse(verdict.passed)
        self.assertIn("echoed_prompt", verdict.reasons)

    def test_an_empty_answer_scores_zero(self):
        verdict = self.gate.evaluate(self.request, response(answer="", confidence=0.1), reference_fn=arithmetic_reference)
        self.assertEqual(verdict.score, 0.0)
        self.assertFalse(verdict.passed)

    def test_latency_degrades_the_score_but_a_late_correct_answer_can_still_sell(self):
        verdict = self.gate.evaluate(
            self.request, response(latency=1400.0), reference_fn=arithmetic_reference
        )
        latency = next(check for check in verdict.checks if check.name == "latency")
        self.assertAlmostEqual(latency.value, 0.25, places=4)
        self.assertTrue(verdict.passed)
        self.assertAlmostEqual(verdict.score, 0.8875, places=4)

    def test_latency_alone_cannot_sink_a_verifiably_correct_answer(self):
        # by design: slowness is a routing signal, not a correctness signal. A miner that is
        # right but 2x over budget keeps the sale and loses traffic instead.
        verdict = self.gate.evaluate(self.request, response(latency=1600.0), reference_fn=arithmetic_reference)
        self.assertTrue(verdict.passed)
        latency = next(check for check in verdict.checks if check.name == "latency")
        self.assertEqual(latency.value, 0.0)

    def test_reusing_an_old_answer_for_a_new_prompt_is_caught(self):
        gate = QualityGate(pay_min=0.75)
        first = InferRequest(7, "classify: I love it", "a")
        second = InferRequest(7, "classify: it is a box", "b")
        gate.evaluate(first, response(answer="positive"), reference_fn=classify_reference)
        verdict = gate.evaluate(second, response(answer="positive"), reference_fn=classify_reference)
        self.assertIn("reused_answer_for_new_prompt", verdict.reasons)
        self.assertFalse(verdict.passed)

    def test_a_subnet_without_a_reference_renormalises(self):
        verdict = self.gate.evaluate(self.request, response(answer="무엇이든"), reference_fn=None)
        verifiable = next(check for check in verdict.checks if check.name == "verifiable")
        self.assertIsNone(verifiable.value)
        self.assertAlmostEqual(verdict.score, 1.0, places=4)

    def test_bad_confidence_value_is_schema_failure(self):
        verdict = self.gate.evaluate(self.request, response(confidence=7.0), reference_fn=arithmetic_reference)
        self.assertIn("confidence_not_a_probability", verdict.reasons)

    def test_verdict_serialises_for_the_wire(self):
        verdict = self.gate.evaluate(self.request, response(), reference_fn=arithmetic_reference)
        payload = verdict.to_dict()
        self.assertEqual(payload["passed"], True)
        self.assertIn("schema", payload["checks"])
        self.assertEqual(payload["checks"]["verifiable"]["value"], 1.0)

    def test_history_is_kept_per_miner(self):
        self.gate.evaluate(self.request, response(uid=42), reference_fn=arithmetic_reference)
        self.gate.evaluate(self.request, response(uid=43), reference_fn=arithmetic_reference)
        self.assertEqual(len(self.gate.history_for(42)), 1)
        self.assertEqual(len(self.gate.history_for(43)), 1)


if __name__ == "__main__":
    unittest.main()
