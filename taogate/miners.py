"""Miner adapters.

A miner in Bittensor is a process that answers a synapse. TaoGate does not care how the answer
is produced — only that there is a UID behind it, a measurable latency, and a shape the quality
gate can judge. So the gateway talks to an adapter, and there are three:

``StubMiner``
    In-process, deterministic, no network. Used by the demo and the tests: ``good`` answers
    correctly, ``wrong`` answers confidently and incorrectly, ``slow`` answers correctly but
    late, ``flaky`` drops a share of calls, ``echo`` repeats the question, ``garbage`` returns
    something that does not match the schema.

``HttpJsonMiner``
    A real serving layer behind one HTTP endpoint: POST ``{"prompt", "subnet"}`` and read
    ``{"answer", "confidence", "model"}``. This is the seam an operator uses to put a subnet's
    axon behind TaoGate (see ``docs/ADAPTERS.md``).

``ScriptedMiner``
    Replays a fixed list of responses; used where a test needs an exact sequence.

The demo subnets are verifiable — arithmetic and sentiment — on purpose. A gateway whose
quality gate can only check a schema is a gateway that pays confident liars; being able to
check the answer is what makes the verdict mean something.
"""

from __future__ import annotations

import hashlib
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

from .errors import MinerTimeout, MinerUnavailable


# --------------------------------------------------------------------- schema


@dataclass(frozen=True)
class InferRequest:
    subnet: int
    prompt: str
    request_id: str

    def key(self) -> str:
        return hashlib.sha256(f"{self.subnet}|{self.prompt}".encode("utf-8")).hexdigest()[:16]


@dataclass
class MinerResponse:
    uid: int
    answer: str
    confidence: float
    model: str
    latency_ms: float
    raw: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "answer": self.answer,
            "confidence": round(self.confidence, 3),
            "model": self.model,
            "latency_ms": round(self.latency_ms, 1),
        }


class MinerAdapter(Protocol):
    uid: int

    def infer(self, request: InferRequest) -> MinerResponse: ...


# ----------------------------------------------------------------- reference


class ExpressionError(ValueError):
    """A prompt that looks arithmetic but is not parseable as one."""


def _tokenise(expression: str) -> list[str]:
    tokens: list[str] = []
    index = 0
    while index < len(expression):
        char = expression[index]
        if char.isspace():
            index += 1
            continue
        if char.isdigit() or char == ".":
            start = index
            while index < len(expression) and (expression[index].isdigit() or expression[index] == "."):
                index += 1
            tokens.append(expression[start:index])
            continue
        if char in "+-*/()^":
            tokens.append(char)
            index += 1
            continue
        raise ExpressionError(f"unexpected character {char!r}")
    return tokens


class _Parser:
    """Recursive descent over + - * / ^ and parentheses. No eval, no names, no calls."""

    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> str:
        token = self.peek()
        if token is None:
            raise ExpressionError("unexpected end of expression")
        self.pos += 1
        return token

    def parse(self) -> float:
        value = self.expression()
        if self.peek() is not None:
            raise ExpressionError(f"trailing token {self.peek()!r}")
        return value

    def expression(self) -> float:
        value = self.term()
        while self.peek() in ("+", "-"):
            operator = self.take()
            right = self.term()
            value = value + right if operator == "+" else value - right
        return value

    def term(self) -> float:
        value = self.power()
        while self.peek() in ("*", "/"):
            operator = self.take()
            right = self.power()
            if operator == "*":
                value *= right
            else:
                if right == 0:
                    raise ExpressionError("division by zero")
                value /= right
        return value

    def power(self) -> float:
        value = self.unary()
        if self.peek() == "^":
            self.take()
            return value ** self.power()
        return value

    def unary(self) -> float:
        if self.peek() in ("+", "-"):
            operator = self.take()
            operand = self.unary()
            return -operand if operator == "-" else operand
        return self.primary()

    def primary(self) -> float:
        token = self.take()
        if token == "(":
            value = self.expression()
            if self.take() != ")":
                raise ExpressionError("missing closing parenthesis")
            return value
        try:
            return float(token)
        except ValueError as exc:
            raise ExpressionError(f"not a number: {token!r}") from exc


def _fmt_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def arithmetic_reference(prompt: str) -> str | None:
    """Answer an arithmetic prompt, or None if the prompt is not arithmetic."""
    cleaned = prompt
    for word in ("what", "is", "compute", "calculate", "please", "?", "=", "how", "much"):
        cleaned = cleaned.replace(word, " ")
    cleaned = cleaned.replace("×", "*").replace("÷", "/")
    if re.search(r"[A-Za-z가-힣]", cleaned):
        # an expression is digits and operators; anything else is not our business
        return None
    cleaned = re.sub(r"[^0-9+\-*/().^ ]", " ", cleaned)
    if not re.search(r"\d", cleaned) or not re.search(r"[+\-*/^]", cleaned):
        return None
    try:
        value = _Parser(_tokenise(cleaned)).parse()
    except ExpressionError:
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return _fmt_number(value)


_POSITIVE = {
    "love", "loved", "great", "good", "excellent", "amazing", "awesome", "happy", "best",
    "perfect", "nice", "fast", "reliable", "recomend", "recommend", "satisfied", "wonderful",
    "최고", "좋아", "좋아요", "만족", "훌륭", "빠르", "편해", "감사",
}
_NEGATIVE = {
    "hate", "hated", "bad", "terrible", "awful", "broken", "slow", "worst", "useless",
    "refund", "scam", "disappointed", "angry", "buggy", "expensive", "별로", "싫어", "최악",
    "불만", "실망", "느려", "고장", "환불", "비싸",
}
_CLASSES = ("positive", "negative", "neutral")


def classify_reference(prompt: str) -> str | None:
    """Three-way sentiment for ``classify: <text>`` prompts."""
    lowered = prompt.lower()
    if "classify" not in lowered and "sentiment" not in lowered:
        return None
    body = re.sub(r"^\s*(please\s+)?(classify|sentiment)\s*:?", " ", lowered).strip()
    if not body:
        return None
    words = re.findall(r"[0-9a-z가-힣]+", body)
    positive = sum(1 for word in words if word in _POSITIVE)
    negative = sum(1 for word in words if word in _NEGATIVE)
    if positive > negative:
        return "positive"
    if negative > positive:
        return "negative"
    return "neutral"


# --------------------------------------------------------------------- stubs


def _corrupt(reference: str) -> str:
    """A confident wrong answer that is not accidentally right."""
    if re.fullmatch(r"-?\d+(\.\d+)?", reference):
        return _fmt_number(float(reference) + 1)
    for candidate in ("neutral", "negative", "positive"):
        if candidate != reference:
            return candidate
    return reference + "-ish"


class StubMiner:
    """Deterministic miner behaviour, with no network and no model."""

    def __init__(
        self,
        uid: int,
        reference: Callable[[str], str | None],
        *,
        kind: str = "good",
        latency_ms: float = 45.0,
        name: str | None = None,
        seed: int = 7,
        simulate_delay: bool = True,
        flaky_failures: int = 2,
        flaky_then_good: bool = False,
        fail_calls: tuple[int, ...] = (),
    ) -> None:
        self.uid = uid
        self.kind = kind
        self.latency_ms = latency_ms
        self.name = name or f"stub-{kind}-{uid}"
        self._reference = reference
        self._rng = random.Random(seed)
        self._simulate_delay = simulate_delay
        self._calls = 0
        self._flaky_failures = flaky_failures
        self._flaky_then_good = flaky_then_good
        self._fail_calls = frozenset(fail_calls)

    def infer(self, request: InferRequest) -> MinerResponse:
        self._calls += 1
        if self._simulate_delay and self.latency_ms:
            time.sleep(self.latency_ms / 1000.0)
        started = time.perf_counter()
        reference = self._reference(request.prompt)

        if self.kind == "crash":
            raise MinerUnavailable(f"miner {self.uid} dropped the connection")
        if self.kind == "burst" and self._calls in self._fail_calls:
            raise MinerUnavailable(f"miner {self.uid} timed out on call {self._calls}")
        if self.kind == "flaky":
            failing = self._calls <= self._flaky_failures if self._flaky_then_good else self._rng.random() < 0.4
            if failing:
                raise MinerUnavailable(f"miner {self.uid} timed out on this epoch slot")
        if reference is None:
            return MinerResponse(
                uid=self.uid,
                answer="",
                confidence=0.0,
                model=self.name,
                latency_ms=self.latency_ms,
                error="prompt outside this subnet's capability",
            )

        if self.kind == "wrong":
            answer, confidence = _corrupt(reference), 0.99  # confident and wrong: the expensive kind
        elif self.kind == "echo":
            answer, confidence = request.prompt, 0.95
        elif self.kind == "garbage":
            answer, confidence = "", 0.4
        elif self.kind == "slow":
            answer, confidence = reference, 0.88
        else:
            answer, confidence = reference, 0.92

        elapsed_ms = (time.perf_counter() - started) * 1000
        return MinerResponse(
            uid=self.uid,
            answer=answer,
            confidence=confidence,
            model=self.name,
            latency_ms=max(self.latency_ms, elapsed_ms),
        )


class ScriptedMiner:
    """Replays a fixed sequence. Exhausted scripts repeat their last entry."""

    def __init__(self, uid: int, script: Iterable[MinerResponse | Exception]) -> None:
        self.uid = uid
        self._script = list(script)
        self._index = 0

    def infer(self, request: InferRequest) -> MinerResponse:
        entry = self._script[min(self._index, len(self._script) - 1)]
        self._index += 1
        if isinstance(entry, Exception):
            raise entry
        return entry


class HttpJsonMiner:
    """Talk to a real serving layer over HTTP JSON.

    The subnet operator runs a shim in front of the axon (or points this at the axon's own HTTP
    surface if the synapse is JSON). Timeouts are mapped to ``MinerTimeout`` so the router can
    treat a slow miner exactly like a dropped one.
    """

    def __init__(self, uid: int, endpoint: str, *, timeout: float = 3.0, name: str | None = None) -> None:
        self.uid = uid
        self.endpoint = endpoint
        self.timeout = timeout
        self.name = name or f"http-{uid}"

    def infer(self, request: InferRequest) -> MinerResponse:
        import json

        body = json.dumps({"prompt": request.prompt, "subnet": request.subnet}).encode("utf-8")
        http_request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"content-type": "application/json", "accept": "application/json"},
            method="POST",
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(http_request, timeout=self.timeout) as response:  # noqa: S310 - operator-set endpoint
                payload = json.loads(response.read().decode("utf-8"))
        except TimeoutError as exc:
            raise MinerTimeout(f"miner {self.uid} exceeded {self.timeout}s") from exc
        except urllib.error.URLError as exc:
            raise MinerUnavailable(f"miner {self.uid} unreachable: {exc.reason}") from exc
        except json.JSONDecodeError as exc:
            raise MinerUnavailable(f"miner {self.uid} returned non-JSON") from exc
        latency_ms = (time.perf_counter() - started) * 1000
        return MinerResponse(
            uid=self.uid,
            answer=str(payload.get("answer", "")),
            confidence=float(payload.get("confidence", 0.0)),
            model=str(payload.get("model", self.name)),
            latency_ms=float(payload.get("latency_ms", latency_ms)),
            raw=payload,
        )


# ------------------------------------------------------------------ topology


@dataclass(frozen=True)
class MinerSpec:
    uid: int
    kind: str = "good"
    latency_ms: float = 45.0
    endpoint: str | None = None
    name: str | None = None
    weight: float = 0.0
    flaky_failures: int = 2
    flaky_then_good: bool = False
    fail_calls: tuple[int, ...] = ()


@dataclass(frozen=True)
class SubnetSpec:
    netuid: int
    name: str
    description: str
    price_usd: str
    reference: Callable[[str], str | None] | None
    miners: tuple[MinerSpec, ...] = ()
    simulated: bool = True

    @property
    def capability(self) -> str:
        return "verifiable" if self.reference else "schema-only"


class MetagraphSource(Protocol):
    def uids(self, netuid: int) -> list[int]: ...


class StaticMetagraph:
    """A metagraph snapshot from a file — what ``--metagraph snapshot.json`` loads."""

    def __init__(self, mapping: dict[int, list[int]]) -> None:
        self._mapping = {int(k): [int(v) for v in vals] for k, vals in mapping.items()}

    def uids(self, netuid: int) -> list[int]:
        return list(self._mapping.get(netuid, []))


def build_fleet(spec: SubnetSpec) -> dict[int, MinerAdapter]:
    fleet: dict[int, MinerAdapter] = {}
    for miner in spec.miners:
        if miner.endpoint:
            fleet[miner.uid] = HttpJsonMiner(miner.uid, miner.endpoint, name=miner.name)
        else:
            fleet[miner.uid] = StubMiner(
                miner.uid,
                spec.reference or (lambda _prompt: None),
                kind=miner.kind,
                latency_ms=miner.latency_ms,
                name=miner.name,
                seed=miner.uid,
                flaky_failures=miner.flaky_failures,
                flaky_then_good=miner.flaky_then_good,
                fail_calls=miner.fail_calls,
                simulate_delay=False,
            )
    return fleet


def default_subnets() -> tuple[SubnetSpec, ...]:
    """Three simulated subnets whose fleet misbehaves the way real fleets do.

    ``uid 40`` in subnet 19 is a confident liar with a small operator boost, so it wins the very
    first call and then falls below the route floor for good. ``uid 41`` answers correctly but
    drops its first three offers, which opens its circuit breaker. ``uid 42`` is unremarkable
    and ends up carrying the subnet. Subnet 33 has a single miner that is lying, so it is the
    case where the gate refuses to sell anything at all — and the agent is not charged.
    """
    return (
        SubnetSpec(
            netuid=19,
            name="sim-arithmetic",
            description="Deterministic arithmetic answers. Every response is checkable, so the gate can verify rather than trust.",
            price_usd="0.010",
            reference=arithmetic_reference,
            miners=(
                MinerSpec(40, kind="wrong", latency_ms=18, name="confident-liar", weight=0.06),
                MinerSpec(
                    41,
                    kind="flaky",
                    latency_ms=32,
                    name="drops-41",
                    flaky_failures=3,
                    flaky_then_good=True,
                ),
                MinerSpec(42, kind="good", latency_ms=41, name="steady-42"),
                MinerSpec(43, kind="slow", latency_ms=1400, name="slow-43"),
                MinerSpec(44, kind="echo", latency_ms=25, name="parrot-44"),
            ),
        ),
        SubnetSpec(
            netuid=7,
            name="sim-sentiment",
            description="Three-way sentiment classification with a fixed lexicon, so quality is auditable.",
            price_usd="0.005",
            reference=classify_reference,
            miners=(
                MinerSpec(11, kind="good", latency_ms=22, name="steady-11"),
                MinerSpec(12, kind="wrong", latency_ms=19, name="confident-liar", weight=0.05),
                MinerSpec(13, kind="garbage", latency_ms=15, name="empty-13"),
            ),
        ),
        SubnetSpec(
            netuid=33,
            name="sim-degraded",
            description="A subnet whose only miner is currently lying. TaoGate sells nothing here rather than sell a bad answer.",
            price_usd="0.008",
            reference=arithmetic_reference,
            miners=(MinerSpec(90, kind="wrong", latency_ms=20, name="rogue-90"),),
        ),
        SubnetSpec(
            netuid=51,
            name="sim-fragile",
            description="One miner: correct, but it drops calls in bursts. Shows what a circuit breaker is for and that a call it cannot serve is free.",
            price_usd="0.004",
            reference=arithmetic_reference,
            miners=(MinerSpec(61, kind="burst", latency_ms=30, name="burst-61", fail_calls=(2, 3, 4)),),
        ),
    )


__all__ = [
    "InferRequest",
    "MinerResponse",
    "MinerAdapter",
    "StubMiner",
    "ScriptedMiner",
    "HttpJsonMiner",
    "MinerSpec",
    "SubnetSpec",
    "StaticMetagraph",
    "MetagraphSource",
    "build_fleet",
    "default_subnets",
    "arithmetic_reference",
    "classify_reference",
]
