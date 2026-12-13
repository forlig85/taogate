"""Routing: which UID gets the next call, and when a UID stops getting calls at all.

Score = 0.50 verified quality + 0.30 success rate + 0.20 latency headroom + operator weight.

Three deliberate choices:

* **Verified quality, not self-reported confidence.** A miner that claims 0.99 confidence and
  answers wrong loses traffic; the fleet's advertised confidence never enters this number.
* **Stake is not in the score.** Stake buys consensus weight on the chain; it does not buy the
  right to be paid by an outside customer. A high-stake miner with bad answers still sits out.
* **Cold-start distrust.** A miner with fewer than three verified verdicts must have its last
  verdict above the route floor. One verified failure is enough to remove an unproven UID;
  after three good verdicts it is judged on its running average like everyone else.

A circuit breaker opens after ``breaker_threshold`` consecutive failures and closes on its own
after ``cooldown_s``. A gate rejection counts as a failure: from the buyer's side, an unpayable
answer and a dropped connection are the same event.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable

from .errors import NoEligibleMiner


@dataclass
class MinerState:
    uid: int
    weight: float = 0.0
    success: int = 0
    failure: int = 0
    gate_rejects: int = 0
    consecutive_failures: int = 0
    quality: float = 0.85
    last_quality: float | None = None
    verdicts: int = 0
    latency_ewma_ms: float | None = None
    open_until: float = 0.0
    last_error: str | None = None

    def to_dict(self, now: float | None = None) -> dict:
        data = asdict(self)
        data["quality"] = round(self.quality, 4)
        data["score"] = None
        data["circuit"] = "closed"
        if now is not None and self.open_until > now:
            data["circuit"] = "open"
            data["open_for_s"] = round(self.open_until - now, 1)
        return data


@dataclass
class RouterConfig:
    route_min: float = 0.60
    breaker_threshold: int = 3
    cooldown_s: float = 30.0
    latency_scale_ms: float = 1600.0
    quality_alpha: float = 0.6
    latency_alpha: float = 0.4
    cold_start_verdicts: int = 3
    quality_weight: float = 0.50
    success_weight: float = 0.30
    latency_weight: float = 0.20


class MinerRouter:
    def __init__(
        self,
        config: RouterConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or RouterConfig()
        self._clock = clock
        self._states: dict[int, MinerState] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------- registry

    def register(self, uid: int, *, weight: float = 0.0, prior_quality: float | None = None) -> MinerState:
        with self._lock:
            state = self._states.get(uid)
            if state is None:
                state = MinerState(uid=uid, weight=weight)
                if prior_quality is not None:
                    state.quality = prior_quality
                self._states[uid] = state
            else:
                state.weight = weight
            return state

    def state(self, uid: int) -> MinerState:
        with self._lock:
            if uid not in self._states:
                self.register(uid)
            return self._states[uid]

    # --------------------------------------------------------------- scoring

    def score(self, uid: int) -> float:
        state = self.state(uid)
        attempts = state.success + state.failure
        success_rate = state.success / attempts if attempts else 1.0
        latency = state.latency_ewma_ms
        latency_headroom = 1.0 if latency is None else max(
            0.0, min(1.0, 1.0 - latency / self.config.latency_scale_ms)
        )
        return (
            self.config.quality_weight * state.quality
            + self.config.success_weight * success_rate
            + self.config.latency_weight * latency_headroom
            + state.weight
        )

    def is_open(self, uid: int) -> bool:
        return self.state(uid).open_until > self._clock()

    def eligible(self, uid: int) -> bool:
        state = self.state(uid)
        if state.open_until > self._clock():
            return False
        if state.quality < self.config.route_min:
            return False
        if state.verdicts < self.config.cold_start_verdicts:
            if state.last_quality is not None and state.last_quality < self.config.route_min:
                return False
        return True

    def order(self, uids: Iterable[int], *, exclude: Iterable[int] = ()) -> list[int]:
        """Every eligible UID, best first. Used for fallback as well as for the first pick."""
        blocked = set(exclude)
        candidates = [uid for uid in uids if uid not in blocked and self.eligible(uid)]
        return sorted(
            candidates,
            key=lambda uid: (
                -self.score(uid),
                -(self.state(uid).quality),
                self.state(uid).latency_ewma_ms if self.state(uid).latency_ewma_ms is not None else 1e9,
                uid,
            ),
        )

    def select(self, uids: Iterable[int], *, exclude: Iterable[int] = ()) -> int:
        ordered = self.order(uids, exclude=exclude)
        if not ordered:
            raise NoEligibleMiner(
                "no miner in this subnet is both above the route floor and outside a circuit breaker",
                route_min=self.config.route_min,
            )
        return ordered[0]

    # --------------------------------------------------------------- outcomes

    def record_success(self, uid: int, *, latency_ms: float, quality: float) -> MinerState:
        with self._lock:
            state = self.state(uid)
            state.success += 1
            state.consecutive_failures = 0
            state.verdicts += 1
            state.last_quality = quality
            state.quality = _ewma(state.quality, quality, self.config.quality_alpha)
            state.latency_ewma_ms = (
                latency_ms
                if state.latency_ewma_ms is None
                else _ewma(state.latency_ewma_ms, latency_ms, self.config.latency_alpha)
            )
            return state

    def record_failure(self, uid: int, *, gate: bool = False, error: str | None = None) -> MinerState:
        with self._lock:
            state = self.state(uid)
            state.failure += 1
            if gate:
                state.gate_rejects += 1
            state.consecutive_failures += 1
            state.last_error = error
            if state.consecutive_failures >= self.config.breaker_threshold:
                state.open_until = self._clock() + self.config.cooldown_s
            return state

    def record_gate_verdict(self, uid: int, *, quality: float, latency_ms: float, passed: bool) -> MinerState:
        """One call, one verdict: passing pays and counts as success; failing charges nothing."""
        if passed:
            return self.record_success(uid, latency_ms=latency_ms, quality=quality)
        with self._lock:
            state = self.state(uid)
            state.verdicts += 1
            state.last_quality = quality
            state.quality = _ewma(state.quality, quality, self.config.quality_alpha)
            if state.latency_ewma_ms is None:
                state.latency_ewma_ms = latency_ms
            else:
                state.latency_ewma_ms = _ewma(state.latency_ewma_ms, latency_ms, self.config.latency_alpha)
        return self.record_failure(uid, gate=True, error=f"quality {quality:.2f} below pay floor")

    # -------------------------------------------------------------- reporting

    def snapshot(self, uids: Iterable[int] | None = None) -> list[dict]:
        now = self._clock()
        selected = list(uids) if uids is not None else list(self._states)
        rows = []
        for uid in selected:
            state = self.state(uid)
            row = state.to_dict(now=now)
            row["score"] = round(self.score(uid), 4)
            row["eligible"] = self.eligible(uid)
            rows.append(row)
        rows.sort(key=lambda row: (-row["score"], row["uid"]))
        return rows


def _ewma(previous: float, observed: float, alpha: float) -> float:
    return (1.0 - alpha) * previous + alpha * observed


__all__ = ["MinerRouter", "MinerState", "RouterConfig"]
