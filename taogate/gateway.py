"""The gateway: one request in, one decision out.

``handle_infer`` is written without any HTTP types so the whole money path can be tested in
process. The order is the product:

1. price the resource (402 with a PAYMENT-REQUIRED challenge)
2. verify the payment — *no money moves yet*
3. route to the best eligible miner, falling back across the fleet
4. score the answer with the quality gate
5. settle **only if** the answer passed, then record the sale
6. answer 200 with a PAYMENT-RESPONSE receipt

Anything that fails before step 5 costs the agent nothing, and every response says so with
``"charged": false`` plus the reason.
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from . import x402
from . import __version__
from .config import GatewayConfig
from .errors import (
    BadRequest,
    ConfigError,
    NoEligibleMiner,
    PaymentInvalid,
    QualityGateRejected,
    TaoGateError,
    UnknownSubnet,
)
from .facilitator import Facilitator, make_facilitator
from .ledger import Entry, Ledger
from .miners import (
    InferRequest,
    MinerAdapter,
    MinerResponse,
    SubnetSpec,
    build_fleet,
    classify_reference,
)
from .quality import QualityGate, Verdict
from .router import MinerRouter


@dataclass
class Outcome:
    """A transport-free response."""

    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Attempt:
    uid: int
    stage: str  # "error" | "gate"
    detail: str = ""
    quality: float | None = None

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"uid": self.uid, "stage": self.stage}
        if self.quality is not None:
            body["quality"] = round(self.quality, 4)
        if self.detail:
            body["detail"] = self.detail
        return body


SAMPLE_PROMPTS = {
    "arithmetic": "17*23+4",
    "sentiment": "classify: the parcel arrived early and the support team was great",
}

#: 402 challenges carry a machine ``code`` next to the human ``error`` text x402 requires.
HUMAN_ERRORS = {
    "payment_required": "Payment required",
    "payment_invalid": "The payment header was rejected",
    "nonce_already_settled": "This authorization was already settled",
    "insufficient_balance": "The payer cannot cover this quote",
    "authorization_expired": "The authorization has expired",
    "amount_too_low": "The authorization is for less than the quoted price",
    "bad_signature": "The signature does not match the authorization",
    "unknown_payer": "The payer is not registered with this facilitator",
    "resource_mismatch": "The authorization names a different resource",
    "pay_to_mismatch": "The authorization pays a different account",
    "scheme_mismatch": "The authorization uses a different scheme",
    "network_mismatch": "The authorization names a different network",
    "malformed_payment": "The payment header could not be decoded",
    "missing_prompt": "The query parameter q is required",
}


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        *,
        facilitator: Facilitator | None = None,
        ledger: Ledger | None = None,
        router: MinerRouter | None = None,
        gate: QualityGate | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.clock = clock
        self.started_at = clock()
        self.ledger = ledger or Ledger(config.ledger_path)
        self.facilitator = facilitator or make_facilitator(
            network=config.network,
            asset=config.asset,
            pay_to=config.pay_to,
            decimals=config.decimals,
            store_path=config.wallet_store_path if config.mode == "simulator" else None,
            facilitator_url=config.facilitator_url,
            clock=clock,
        )
        self.router = router or MinerRouter(config.router_config, clock=clock)
        self.gate = gate or QualityGate(pay_min=config.pay_min, latency_budget_ms=config.latency_budget_ms)

        self.fleets: dict[int, dict[int, MinerAdapter]] = {}
        self.subnets: dict[int, SubnetSpec] = {}
        for subnet in config.subnets:
            self.subnets[subnet.netuid] = subnet
            fleet = build_fleet(subnet)
            self.fleets[subnet.netuid] = fleet
            for spec in subnet.miners:
                self.router.register(spec.uid, weight=spec.weight)

        self._lock = threading.RLock()
        self._counters = {
            "requests": 0,
            "challenges": 0,
            "paid": 0,
            "gated_rejections": 0,
            "failovers": 0,
            "unavailable": 0,
        }
        self._receipts: dict[str, dict[str, Any]] = {}
        self._samples: dict[int, tuple[float, dict[str, Any]]] = {}

    # ------------------------------------------------------------------ core

    def handle_infer(self, netuid: int, prompt: str, *, payment_header: str | None, base_url: str) -> Outcome:
        prompt = (prompt or "").strip()
        with self._lock:
            self._counters["requests"] += 1
        try:
            return self._handle_infer(netuid, prompt, payment_header=payment_header, base_url=base_url)
        except TaoGateError as exc:
            if isinstance(exc, PaymentInvalid):
                requirements = self._requirements_for_safe(netuid, prompt, base_url)
                if requirements is not None:
                    return self._challenge(
                        requirements,
                        str(exc.details.get("reason") or exc.code),
                        detail=exc.message,
                        hint=exc.hint,
                    )
            body = exc.to_dict()
            body["charged"] = False
            if isinstance(exc, (NoEligibleMiner, QualityGateRejected)):
                with self._lock:
                    self._counters["unavailable" if isinstance(exc, NoEligibleMiner) else "gated_rejections"] += 1
            return Outcome(exc.status, body)

    def _handle_infer(self, netuid: int, prompt: str, *, payment_header: str | None, base_url: str) -> Outcome:
        subnet = self._require_subnet(netuid)
        if not prompt:
            raise BadRequest(
                "the query parameter q is required",
                hint="Paid inference takes a prompt: /v1/sn19/infer?q=17*23+4",
            )

        resource_url = self.resource_url(base_url, netuid, prompt)
        requirements = self.requirements_for(subnet, resource_url)

        if not payment_header:
            with self._lock:
                self._counters["challenges"] += 1
            return self._challenge(requirements, "payment_required")

        try:
            payment = x402.decode_payment(payment_header)
        except x402.HeaderError as exc:
            return self._challenge(requirements, "malformed_payment", str(exc))

        verification = self.facilitator.verify(payment, requirements)
        if not verification.valid:
            return self._challenge(
                requirements, str(verification.reason or "payment_invalid"), verification.message
            )

        request_id = uuid.uuid4().hex[:12]
        request = InferRequest(subnet=netuid, prompt=prompt, request_id=request_id)
        order = self.router.order(self.fleets[netuid].keys())
        attempts: list[Attempt] = []
        delivered: tuple[int, MinerResponse, Verdict] | None = None

        for index, uid in enumerate(order[: max(1, self.config.max_attempts)]):
            miner = self.fleets[netuid][uid]
            try:
                response = miner.infer(request)
            except TaoGateError as exc:
                self.router.record_failure(uid, error=exc.code)
                attempts.append(Attempt(uid, "error", exc.code))
                continue
            except Exception as exc:  # noqa: BLE001 - an adapter must never take the gateway down
                self.router.record_failure(uid, error=type(exc).__name__)
                attempts.append(Attempt(uid, "error", f"{type(exc).__name__}: {exc}"))
                continue

            verdict = self.gate.evaluate(request, response, reference_fn=subnet.reference)
            self.router.record_gate_verdict(
                uid, quality=verdict.score, latency_ms=response.latency_ms, passed=verdict.passed
            )
            attempts.append(Attempt(uid, "gate", ", ".join(verdict.reasons) or "passed", verdict.score))
            if verdict.passed:
                delivered = (uid, response, verdict)
                if index > 0:
                    with self._lock:
                        self._counters["failovers"] += 1
                break

        if delivered is None:
            detail = {"attempts": [attempt.to_dict() for attempt in attempts], "subnet": netuid}
            verdicts = [attempt for attempt in attempts if attempt.stage == "gate"]
            if not verdicts:
                raise NoEligibleMiner(
                    "every eligible miner failed before producing an answer",
                    attempts=detail["attempts"],
                )
            worst = min(attempt.quality or 0.0 for attempt in verdicts)
            raise QualityGateRejected(
                f"no answer cleared the pay floor {self.config.pay_min:.2f} (best attempt {max(a.quality or 0 for a in verdicts):.2f})",
                attempts=detail["attempts"],
                pay_min=self.config.pay_min,
                worst_quality=round(worst, 4),
            )

        uid, response, verdict = delivered
        settlement = self.facilitator.settle(payment, requirements)
        if not settlement.success:
            # Lost a race for the same nonce, or the balance moved: still nothing was delivered.
            raise PaymentInvalid(
                f"settlement failed: {settlement.reason}",
                reason=str(settlement.reason),
            )

        receipt = x402.Receipt(
            success=True,
            transaction=settlement.transaction,
            network=settlement.network,
            payer=settlement.payer,
            amount=settlement.amount,
            request_id=request_id,
        )
        entry = Entry(
            id=request_id,
            ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
            subnet=netuid,
            subnet_name=subnet.name,
            uid=uid,
            payer=settlement.payer,
            amount_atomic=settlement.amount,
            asset=self.facilitator.asset,
            network=self.facilitator.network,
            tx=settlement.transaction,
            quality=round(verdict.score, 4),
            latency_ms=round(response.latency_ms, 1),
            request_id=request_id,
            attempts=len(attempts),
            mode=self.config.mode,
        )
        self.ledger.record(entry)

        body = {
            "resource": f"sn{netuid}/infer",
            "subnet": {"netuid": netuid, "name": subnet.name},
            "request_id": request_id,
            "answer": response.answer,
            "data": {
                "answer": response.answer,
                "uid": uid,
                "model": response.model,
                "confidence": round(response.confidence, 3),
                "quality": verdict.to_dict(),
                "latency_ms": round(response.latency_ms, 1),
            },
            "payment": {
                "amount_atomic": settlement.amount,
                "amount_usd": x402.usd(settlement.amount, self.config.decimals),
                "asset": self.facilitator.asset,
                "network": self.facilitator.network,
                "payer": settlement.payer,
                "transaction": settlement.transaction,
            },
            "charged": True,
            "attempts": [attempt.to_dict() for attempt in attempts],
            "gate_version": "1",
        }

        headers = {name: receipt.header() for name in x402.PAYMENT_RESPONSE_HEADERS}
        headers.update(
            {
                "X-TaoGate-Request-Id": request_id,
                "X-TaoGate-Subnet": str(netuid),
                "X-TaoGate-Miner-Uid": str(uid),
                "X-TaoGate-Quality": f"{verdict.score:.3f}",
                "X-TaoGate-Mode": self.config.mode,
            }
        )
        with self._lock:
            self._counters["paid"] += 1
            self._receipts[request_id] = body
        return Outcome(200, body, headers)

    # -------------------------------------------------------------- building

    def resource_url(self, base_url: str, netuid: int, prompt: str) -> str:
        quoted = urllib.parse.quote(prompt, safe="")
        return f"{base_url.rstrip('/')}/v1/sn{netuid}/infer?q={quoted}"

    def requirements_for(self, subnet: SubnetSpec, resource_url: str) -> x402.Requirements:
        return x402.Requirements(
            scheme=self.config.scheme,
            network=self.config.network,
            amount=x402.to_atomic(subnet.price_usd, self.config.decimals),
            asset=self.config.asset,
            pay_to=self.config.pay_to,
            resource_url=resource_url,
            description=subnet.description,
            mime_type="application/json",
            max_timeout_seconds=self.config.max_timeout_seconds,
            extra={
                "qualityGate": {
                    "payMin": self.config.pay_min,
                    "routeMin": self.config.route_min,
                    "charged": "only when the answer passes",
                },
                "mode": self.config.mode,
            },
        )

    def _requirements_for_safe(self, netuid: int, prompt: str, base_url: str) -> x402.Requirements | None:
        subnet = self.subnets.get(netuid)
        if subnet is None:
            return None
        return self.requirements_for(subnet, self.resource_url(base_url, netuid, prompt))

    def _challenge(
        self,
        requirements: x402.Requirements,
        code: str,
        detail: str | None = None,
        hint: str | None = None,
    ) -> Outcome:
        human = HUMAN_ERRORS.get(code, code.replace("_", " ").capitalize())
        challenge = requirements.challenge(human)
        challenge["code"] = code
        if detail:
            challenge["detail"] = detail
        if hint:
            challenge["hint"] = hint
        challenge["charged"] = False
        headers = {
            x402.PAYMENT_REQUIRED_HEADER: x402.b64encode_json(challenge),
            "Cache-Control": "no-store",
            "X-TaoGate-Mode": self.config.mode,
        }
        return Outcome(402, challenge, headers)

    def _require_subnet(self, netuid: int) -> SubnetSpec:
        try:
            return self.subnets[netuid]
        except KeyError as exc:
            raise UnknownSubnet(
                f"subnet {netuid} is not served by this gateway",
                served=sorted(self.subnets),
            ) from exc

    # ------------------------------------------------------------- free reads

    def health(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
        return {
            "status": "ok",
            "service": "taogate",
            "version": __version__,
            "brand": self.config.brand,
            "mode": self.config.mode,
            "network": self.config.network,
            "asset": self.config.asset,
            "pay_to": self.config.pay_to,
            "subnets": sorted(self.subnets),
            "uptime_s": round(self.clock() - self.started_at, 1),
            "counters": counters,
        }

    def meta(self, base_url: str) -> dict[str, Any]:
        return {
            "service": "taogate",
            "version": __version__,
            "brand": self.config.brand,
            "tagline": "Agents pay per call. Miners get paid for answers that pass the gate.",
            "mode": self.config.mode,
            "network": self.config.network,
            "asset": {"symbol": self.config.asset, "decimals": self.config.decimals},
            "pay_to": self.config.pay_to,
            "scheme": self.config.scheme,
            "decimals": self.config.decimals,
            "facilitator": {
                "self_hosted": True,
                "kind": "simulator" if self.config.mode == "simulator" else "http",
                "endpoints": ["/facilitator/supported", "/facilitator/verify", "/facilitator/settle"],
            },
            "quality_gate": {
                "pay_min": self.config.pay_min,
                "route_min": self.config.route_min,
                "latency_budget_ms": self.config.latency_budget_ms,
                "checks": ["schema", "verifiable", "echo", "latency", "repeat"],
                "no_charge_on_reject": True,
            },
            "revenue_split": {"miner_bps": self.config.split_bps, "gateway_bps": 10000 - self.config.split_bps},
            "subnets": [
                {
                    "netuid": subnet.netuid,
                    "name": subnet.name,
                    "description": subnet.description,
                    "price_usd": self.config.usd_price(subnet),
                    "price_atomic": x402.to_atomic(subnet.price_usd, self.config.decimals),
                    "capability": subnet.capability,
                    "miners": len(self.fleets[subnet.netuid]),
                    "infer": f"{base_url.rstrip('/')}/v1/sn{subnet.netuid}/infer?q=17*23%2B4",
                }
                for subnet in self.subnets.values()
            ],
            "notes": [
                "The first request without X-PAYMENT returns the price in PAYMENT-REQUIRED.",
                "A call is settled only when an answer passes the quality gate; failures are free.",
                "Simulator mode: transactions are prefixed sim0x and never touch a chain.",
            ],
        }

    def subnet_catalogue(self, base_url: str) -> dict[str, Any]:
        return {"subnets": self.meta(base_url)["subnets"]}

    def miners(self, netuid: int | None = None) -> dict[str, Any]:
        if netuid is None:
            rows = []
            for uid_netuid, fleet in self.fleets.items():
                rows.extend(self.router.snapshot(fleet.keys()))
            return {"miners": rows}
        self._require_subnet(netuid)
        return {
            "subnet": netuid,
            "miners": self.router.snapshot(self.fleets[netuid].keys()),
            "route_min": self.config.route_min,
            "pay_min": self.config.pay_min,
        }

    def receipt(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._receipts.get(request_id)

    def stats(self) -> dict[str, Any]:
        summary = self.ledger.summary(decimals=self.config.decimals, limit=8)
        with self._lock:
            counters = dict(self._counters)
        subnets = []
        for subnet in self.subnets.values():
            key = str(subnet.netuid)
            revenue = summary["by_subnet"].get(key, {"calls": 0, "gross_atomic": "0", "gross_usd": "0"})
            entries = [entry for entry in self.ledger.entries() if entry.subnet == subnet.netuid]
            quality = round(sum(entry.quality for entry in entries) / len(entries), 4) if entries else None
            latency = round(sum(entry.latency_ms for entry in entries) / len(entries), 1) if entries else None
            subnets.append(
                {
                    "netuid": subnet.netuid,
                    "name": subnet.name,
                    "price_usd": self.config.usd_price(subnet),
                    "calls": revenue["calls"],
                    "gross_usd": revenue["gross_usd"],
                    "gross_atomic": revenue["gross_atomic"],
                    "avg_quality": quality,
                    "avg_latency_ms": latency,
                    "miners": self.router.snapshot(self.fleets[subnet.netuid].keys()),
                }
            )
        return {
            "service": "taogate",
            "mode": self.config.mode,
            "network": self.config.network,
            "asset": self.config.asset,
            "uptime_s": round(self.clock() - self.started_at, 1),
            "totals": {
                "calls": summary["count"],
                "gross_atomic": summary["gross_atomic"],
                "gross_usd": summary["gross_usd"],
                **counters,
            },
            "subnets": subnets,
            "recent": summary["recent"],
            "payouts": self.ledger.payouts(split_bps=self.config.split_bps, decimals=self.config.decimals),
        }

    def sample(self, netuid: int) -> dict[str, Any]:
        """One free, cached answer so a developer can see the shape before paying.

        The sample runs the same gate as a paid call and only shows an answer that would have
        been sellable, so a reader never sees a rejected answer presented as the product.
        """
        subnet = self._require_subnet(netuid)
        now = self.clock()
        cached = self._samples.get(netuid)
        if cached and now - cached[0] < 10:
            return cached[1]
        capability = "sentiment" if subnet.reference is classify_reference else "arithmetic"
        prompt = SAMPLE_PROMPTS[capability]

        chosen: tuple[int, MinerResponse, Verdict] | None = None
        trials = 0
        for uid in self.router.order(self.fleets[netuid].keys())[: max(1, self.config.max_attempts)]:
            trials += 1
            try:
                response = self.fleets[netuid][uid].infer(InferRequest(netuid, prompt, "sample"))
            except TaoGateError:
                continue
            verdict = self.gate.evaluate(
                InferRequest(netuid, prompt, "sample"), response, reference_fn=subnet.reference
            )
            if verdict.passed:
                chosen = (uid, response, verdict)
                break
        if chosen is None:
            raise NoEligibleMiner("no miner can currently produce a sample that would pass the gate", subnet=netuid)

        uid, response, verdict = chosen
        body = {
            "sample": True,
            "charged": False,
            "subnet": {"netuid": netuid, "name": subnet.name},
            "prompt": prompt,
            "answer": response.answer,
            "uid": uid,
            "quality": verdict.to_dict(),
            "miners_tried": trials,
            "price_to_buy": self.config.usd_price(subnet),
        }
        self._samples[netuid] = (now, body)
        return body

    # ----------------------------------------------------------- facilitator

    def facilitator_supported(self) -> dict[str, Any]:
        return self.facilitator.supported()

    def facilitator_verify(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._facilitator_call(body, settle=False)

    def facilitator_settle(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._facilitator_call(body, settle=True)

    def _facilitator_call(self, body: dict[str, Any], *, settle: bool) -> tuple[int, dict[str, Any]]:
        payment = body.get("paymentPayload")
        accept = body.get("paymentRequirements")
        if not isinstance(payment, dict) or not isinstance(accept, dict):
            return 400, {"isValid": False, "success": False, "errorReason": "missing_payload"}
        try:
            requirements = x402.Requirements(
                scheme=str(accept.get("scheme", self.config.scheme)),
                network=str(accept.get("network", self.config.network)),
                amount=str(accept.get("amount", "0")),
                asset=str(accept.get("asset", self.config.asset)),
                pay_to=str(accept.get("payTo", self.config.pay_to)),
                resource_url=str((body.get("resourceUrl") or accept.get("resource") or "")),
                max_timeout_seconds=int(accept.get("maxTimeoutSeconds", self.config.max_timeout_seconds)),
            )
        except (TypeError, ValueError) as exc:
            return 400, {"isValid": False, "success": False, "errorReason": f"bad_requirements: {exc}"}

        if settle:
            result = self.facilitator.settle(payment, requirements)
            return 200, {
                "success": result.success,
                "transaction": result.transaction,
                "network": result.network,
                "payer": result.payer,
                "amount": result.amount,
                "errorReason": result.reason,
            }
        result = self.facilitator.verify(payment, requirements)
        return 200, {
            "isValid": result.valid,
            "payer": result.payer,
            "invalidReason": result.reason,
            "invalidMessage": result.message,
        }


def build_gateway(config: GatewayConfig | None = None, **kwargs: Any) -> Gateway:
    return Gateway(config or GatewayConfig(), **kwargs)


__all__ = ["Gateway", "Outcome", "Attempt", "build_gateway", "SAMPLE_PROMPTS", "ConfigError"]
