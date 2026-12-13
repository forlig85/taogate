"""Routing: score ordering, cold-start distrust, circuit breaker, and the refusal to guess."""

from __future__ import annotations

import unittest

from tests.helpers import REPO_ROOT  # noqa: F401
from taogate.errors import NoEligibleMiner
from taogate.router import MinerRouter, RouterConfig


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_router(**config) -> tuple[MinerRouter, Clock]:
    clock = Clock()
    return MinerRouter(RouterConfig(**config), clock=clock), clock


class Scoring(unittest.TestCase):
    def test_a_verified_miner_outranks_a_confident_one(self):
        router, _ = make_router()
        router.register(40, weight=0.06)
        router.register(42)
        router.record_gate_verdict(40, quality=0.55, latency_ms=18, passed=False)
        router.record_gate_verdict(42, quality=1.0, latency_ms=41, passed=True)
        self.assertLess(router.score(40), router.score(42))
        self.assertEqual(router.select([40, 42]), 42)

    def test_order_returns_every_eligible_uid_best_first(self):
        router, _ = make_router()
        for uid in (1, 2, 3):
            router.register(uid)
        router.record_success(1, latency_ms=300, quality=0.9)
        router.record_success(2, latency_ms=40, quality=0.99)
        router.record_success(3, latency_ms=40, quality=0.8)
        order = router.order([1, 2, 3])
        self.assertEqual(order[0], 2)
        self.assertEqual(order[-1], 1)

    def test_exclusions_are_respected(self):
        router, _ = make_router()
        for uid in (1, 2):
            router.register(uid)
        router.record_success(1, latency_ms=20, quality=1.0)
        self.assertEqual(router.order([1, 2], exclude=[1])[0], 2)

    def test_operator_weight_breaks_a_tie(self):
        router, _ = make_router()
        router.register(1)
        router.register(2, weight=0.05)
        router.record_success(1, latency_ms=40, quality=0.9)
        router.record_success(2, latency_ms=40, quality=0.9)
        self.assertEqual(router.select([1, 2]), 2)


class ColdStart(unittest.TestCase):
    def test_one_verified_failure_removes_an_unproven_miner(self):
        router, _ = make_router(route_min=0.60)
        router.register(40, weight=0.06)
        router.record_gate_verdict(40, quality=0.55, latency_ms=18, passed=False)
        # its running average (0.67) is still above the floor; the verdict is what matters
        self.assertGreater(router.state(40).quality, 0.60)
        self.assertFalse(router.eligible(40))

    def test_a_proven_miner_is_judged_on_its_average(self):
        router, _ = make_router(route_min=0.60)
        router.register(7)
        for _ in range(3):
            router.record_success(7, latency_ms=30, quality=1.0)
        router.record_gate_verdict(7, quality=0.62, latency_ms=30, passed=False)
        self.assertTrue(router.eligible(7))

    def test_a_miner_below_the_floor_is_never_eligible(self):
        router, _ = make_router(route_min=0.60)
        router.register(9)
        for _ in range(4):
            router.record_gate_verdict(9, quality=0.3, latency_ms=30, passed=False)
        self.assertFalse(router.eligible(9))


class CircuitBreaker(unittest.TestCase):
    def test_opens_after_three_consecutive_failures(self):
        router, _ = make_router(breaker_threshold=3, cooldown_s=30)
        router.register(61)
        router.record_failure(61)
        router.record_failure(61)
        self.assertFalse(router.is_open(61))
        router.record_failure(61)
        self.assertTrue(router.is_open(61))
        self.assertFalse(router.eligible(61))

    def test_a_success_resets_the_counter(self):
        router, _ = make_router(breaker_threshold=3)
        router.register(1)
        router.record_failure(1)
        router.record_failure(1)
        router.record_success(1, latency_ms=30, quality=1.0)
        router.record_failure(1)
        self.assertFalse(router.is_open(1))

    def test_closes_on_its_own_after_the_cooldown(self):
        router, clock = make_router(breaker_threshold=2, cooldown_s=30)
        router.register(1)
        router.record_failure(1)
        router.record_failure(1)
        self.assertTrue(router.is_open(1))
        clock.advance(31)
        self.assertFalse(router.is_open(1))

    def test_selection_refuses_to_guess_when_everything_is_open(self):
        router, _ = make_router(breaker_threshold=1)
        router.register(1)
        router.register(2)
        router.record_failure(1)
        router.record_failure(2)
        with self.assertRaises(NoEligibleMiner):
            router.select([1, 2])

    def test_gate_rejection_counts_as_a_failure_for_the_breaker(self):
        router, _ = make_router(breaker_threshold=2)
        router.register(5)
        router.record_gate_verdict(5, quality=0.2, latency_ms=20, passed=False)
        router.record_gate_verdict(5, quality=0.2, latency_ms=20, passed=False)
        self.assertTrue(router.is_open(5))
        self.assertEqual(router.state(5).gate_rejects, 2)


class Snapshot(unittest.TestCase):
    def test_snapshot_carries_what_an_operator_needs(self):
        router, _ = make_router(breaker_threshold=1)
        router.register(1)
        router.register(2, weight=0.1)
        router.record_success(1, latency_ms=25, quality=0.97)
        router.record_failure(2, error="miner_unavailable")
        rows = {row["uid"]: row for row in router.snapshot([1, 2])}
        self.assertEqual(rows[1]["circuit"], "closed")
        self.assertEqual(rows[1]["success"], 1)
        self.assertEqual(rows[2]["circuit"], "open")
        self.assertIn("score", rows[1])
        self.assertTrue(rows[1]["eligible"])


if __name__ == "__main__":
    unittest.main()
