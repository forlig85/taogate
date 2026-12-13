"""The quality gate: what decides whether an answer is worth money.

Emission rewards miners for consensus. A paid call has a different bar — the answer has to be
*right for this question*, and the buyer should not pay for a confident guess. So the gate scores
each response on five weighted checks and returns one number:

    schema      0.20   the answer has the shape the subnet promised
    verifiable  0.45   the answer matches the subnet's own reference computation
    echo        0.10   the answer is not the question handed back
    latency     0.15   the answer arrived inside the subnet's budget
    repeat      0.10   the miner is not reselling one cached answer for many prompts

Two thresholds use that score:

* **pay floor** (default 0.75) — below this, the gateway does not settle. The agent keeps its
  money. This is the whole commercial promise: *no charge for answers that fail the gate.*
* **route floor** (default 0.60) — below this, the miner stops receiving traffic (see
  ``taogate.router``).

When a subnet has no reference computation, the verifiable check is simply not applicable and
the score renormalises over the remaining weights; the README says plainly that such a subnet
gets a weaker guarantee.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .miners import InferRequest, MinerResponse


def normalize_answer(text: str) -> str:
    lowered = text.strip().lower()
    lowered = re.sub(r"[\s,]+", " ", lowered)
    lowered = re.sub(r"^[\"'`]+|[\"'`]+$", "", lowered)
    lowered = lowered.rstrip(".。")
    numeric = re.fullmatch(r"-?\d+(\.\d+)?", lowered)
    if numeric:
        value = float(lowered)
        if abs(value - round(value)) < 1e-9:
            return str(int(round(value)))
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return lowered


@dataclass
class CheckContext:
    request: InferRequest
    response: MinerResponse
    reference: str | None
    latency_budget_ms: float
    history: list[tuple[str, str]] = field(default_factory=list)

    @property
    def answer(self) -> str:
        return self.response.answer if isinstance(self.response.answer, str) else ""

    @property
    def prompt_hash(self) -> str:
        return hashlib.sha256(normalize_answer(self.request.prompt).encode("utf-8")).hexdigest()[:12]

    @property
    def answer_hash(self) -> str:
        return hashlib.sha256(normalize_answer(self.answer).encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class CheckResult:
    name: str
    weight: float
    value: float | None  # None means "not applicable to this subnet"
    reason: str = ""

    @property
    def applicable(self) -> bool:
        return self.value is not None


def schema_check(context: CheckContext) -> CheckResult:
    answer = context.answer
    if not answer.strip():
        return CheckResult("schema", 0.20, 0.0, "empty_answer")
    if len(answer.strip()) > 4000:
        return CheckResult("schema", 0.20, 0.0, "answer_too_long")
    confidence = context.response.confidence
    if not isinstance(confidence, (int, float)) or not 0.0 <= float(confidence) <= 1.0:
        return CheckResult("schema", 0.20, 0.0, "confidence_not_a_probability")
    return CheckResult("schema", 0.20, 1.0)


def verifiable_check(context: CheckContext) -> CheckResult:
    if context.reference is None:
        return CheckResult("verifiable", 0.45, None, "subnet_has_no_reference")
    expected = normalize_answer(context.reference)
    actual = normalize_answer(context.answer)
    if actual == expected:
        return CheckResult("verifiable", 0.45, 1.0)
    return CheckResult("verifiable", 0.45, 0.0, f"answer_mismatch: expected {expected!r}")


def echo_check(context: CheckContext) -> CheckResult:
    answer = normalize_answer(context.answer)
    prompt = normalize_answer(context.request.prompt)
    if not answer:
        return CheckResult("echo", 0.10, 0.0, "empty_answer")
    if answer == prompt:
        return CheckResult("echo", 0.10, 0.0, "echoed_prompt")
    prompt_tokens = set(prompt.split())
    answer_tokens = set(answer.split())
    if answer_tokens and len(answer_tokens & prompt_tokens) / len(answer_tokens) > 0.8:
        return CheckResult("echo", 0.10, 0.0, "restated_prompt")
    return CheckResult("echo", 0.10, 1.0)


def latency_check(context: CheckContext) -> CheckResult:
    budget = context.latency_budget_ms
    latency = context.response.latency_ms
    if budget <= 0:
        return CheckResult("latency", 0.15, None, "subnet_has_no_latency_budget")
    if latency <= budget:
        return CheckResult("latency", 0.15, 1.0)
    over = (latency - budget) / budget
    value = max(0.0, 1.0 - over)
    return CheckResult("latency", 0.15, value, f"over_latency_budget: {latency:.0f}ms > {budget:.0f}ms")


def repeat_check(context: CheckContext) -> CheckResult:
    """A miner that answers a new question with an old answer is selling a cache, not a model."""
    if not context.answer:
        return CheckResult("repeat", 0.10, 0.0, "empty_answer")
    for prompt_hash, answer_hash in context.history:
        if answer_hash == context.answer_hash and prompt_hash != context.prompt_hash:
            return CheckResult("repeat", 0.10, 0.0, "reused_answer_for_new_prompt")
    return CheckResult("repeat", 0.10, 1.0)


DEFAULT_CHECKS: tuple[Callable[[CheckContext], CheckResult], ...] = (
    schema_check,
    verifiable_check,
    echo_check,
    latency_check,
    repeat_check,
)


@dataclass
class Verdict:
    score: float
    checks: list[CheckResult]
    pay_min: float
    history: int = 0

    @property
    def passed(self) -> bool:
        return self.score >= self.pay_min

    @property
    def reasons(self) -> list[str]:
        return [check.reason for check in self.checks if check.reason]

    def to_dict(self) -> dict:
        return {
            "score": round(self.score, 4),
            "passed": self.passed,
            "pay_min": self.pay_min,
            "checks": {
                check.name: {
                    "weight": check.weight,
                    "value": None if check.value is None else round(check.value, 4),
                    "reason": check.reason,
                }
                for check in self.checks
            },
            "reasons": self.reasons,
        }


class QualityGate:
    def __init__(
        self,
        *,
        pay_min: float = 0.75,
        latency_budget_ms: float = 800.0,
        checks: Iterable[Callable[[CheckContext], CheckResult]] = DEFAULT_CHECKS,
        history_size: int = 8,
    ) -> None:
        self.pay_min = pay_min
        self.latency_budget_ms = latency_budget_ms
        self._checks = tuple(checks)
        self._history: dict[int, deque[tuple[str, str]]] = defaultdict(lambda: deque(maxlen=history_size))

    def evaluate(
        self,
        request: InferRequest,
        response: MinerResponse,
        *,
        reference_fn: Callable[[str], str | None] | None = None,
    ) -> Verdict:
        reference = reference_fn(request.prompt) if reference_fn else None
        context = CheckContext(
            request=request,
            response=response,
            reference=reference,
            latency_budget_ms=self.latency_budget_ms,
            history=list(self._history[response.uid]),
        )
        results = [check(context) for check in self._checks]
        applicable = [result for result in results if result.applicable]
        total_weight = sum(result.weight for result in applicable)

        if total_weight == 0:
            score = 0.0
        else:
            score = sum(result.weight * float(result.value) for result in applicable) / total_weight
            # A missing answer cannot be rescued by being fast.
            if not response.answer.strip():
                score = 0.0

        verdict = Verdict(score=round(score, 6), checks=results, pay_min=self.pay_min)
        self._history[response.uid].append((context.prompt_hash, context.answer_hash))
        return verdict

    def history_for(self, uid: int) -> list[tuple[str, str]]:
        return list(self._history[uid])


__all__ = [
    "CheckContext",
    "CheckResult",
    "Verdict",
    "QualityGate",
    "DEFAULT_CHECKS",
    "normalize_answer",
    "schema_check",
    "verifiable_check",
    "echo_check",
    "latency_check",
    "repeat_check",
]
