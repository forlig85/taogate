"""The agent side: read a 402, decide whether to pay, sign, retry, and record what was bought.

An agent that can pay per call also needs three controls before every call or it becomes a
money leak: what does this cost, may I spend it, and what did I actually receive. The wallet
enforces a per-call ceiling and a lifetime budget, and keeps an append-only spend log so the
purchase is auditable after the fact.

``SimWallet`` signs with the simulator's HMAC keystore. The protocol flow — challenge, price
selection among ``accepts``, budget gate, signed authorization, retry with the payment header —
is the same code path a live EIP-3009 signer would use, which is why the demo client works
unchanged against a production facilitator.
"""

from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from . import x402
from .errors import BudgetExceeded, PaymentInvalid
from .facilitator import signing_message

_JSON_HEADERS = {"accept": "application/json", "user-agent": "taogate-agent/0.1"}


@dataclass
class SpendRecord:
    ts: float
    url: str
    amount: str  # atomic
    amount_usd: str
    asset: str
    network: str
    tx: str
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "url": self.url,
            "amount_atomic": self.amount,
            "amount_usd": self.amount_usd,
            "asset": self.asset,
            "network": self.network,
            "tx": self.tx,
            "request_id": self.request_id,
        }


@dataclass
class PaidResponse:
    status: int
    headers: dict[str, str]
    body: Any
    paid: bool = False
    amount_usd: str = "0"
    tx: str = ""
    challenge: dict[str, Any] | None = None
    records: list[SpendRecord] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class SimWallet:
    """A payer with a budget, a signing secret, and a spend log."""

    def __init__(
        self,
        address: str,
        secret: str,
        *,
        network: str = "sim:local",
        decimals: int = 6,
        budget_usd: str = "1.00",
        per_call_max_usd: str = "0.05",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.address = address
        self._secret = secret
        self.network = network
        self.decimals = decimals
        self.budget_atomic = int(x402.to_atomic(budget_usd, decimals))
        self.per_call_atomic = int(x402.to_atomic(per_call_max_usd, decimals))
        self._clock = clock
        self.spend: list[SpendRecord] = []

    # ----------------------------------------------------------------- budget

    @property
    def spent_atomic(self) -> int:
        return sum(int(record.amount) for record in self.spend)

    @property
    def spent_usd(self) -> str:
        return x402.usd(self.spent_atomic, self.decimals)

    @property
    def remaining_atomic(self) -> int:
        return max(self.budget_atomic - self.spent_atomic, 0)

    def choose(self, challenge: dict[str, Any]) -> dict[str, Any]:
        """Pick the acceptable payment option this wallet can serve, cheapest first."""
        accepts = challenge.get("accepts") or []
        options = [a for a in accepts if a.get("scheme") == "exact" and a.get("network") == self.network]
        options = [a for a in options if int(a.get("amount", "0")) <= self.remaining_atomic]
        if not options:
            quoted = [x402.usd(a.get("amount", "0"), self.decimals) for a in accepts]
            cheapest = min(quoted) if quoted else "n/a"
            raise BudgetExceeded(
                f"no acceptable option within budget: remaining {x402.usd(self.remaining_atomic, self.decimals)} USD, "
                f"cheapest quote {cheapest} USD",
                remaining_usd=x402.usd(self.remaining_atomic, self.decimals),
                cheapest_usd=cheapest,
            )
        return min(options, key=lambda a: int(a["amount"]))

    # ---------------------------------------------------------------- signing

    def payment_header(self, challenge: dict[str, Any], resource_url: str) -> tuple[str, str]:
        accept = self.choose(challenge)
        amount = str(accept["amount"])
        if int(amount) > self.per_call_atomic:
            raise BudgetExceeded(
                f"call costs {x402.usd(amount, self.decimals)} USD, above the per-call ceiling "
                f"{x402.usd(self.per_call_atomic, self.decimals)} USD",
                amount_usd=x402.usd(amount, self.decimals),
                per_call_max_usd=x402.usd(self.per_call_atomic, self.decimals),
            )
        now = int(self._clock())
        timeout = int(accept.get("maxTimeoutSeconds", 300))
        from .facilitator import Authorization

        authorization = Authorization(
            payer=self.address,
            pay_to=str(accept["payTo"]),
            value=amount,
            valid_after=now - 5,
            valid_before=now + timeout,
            nonce=secrets.token_hex(16),
            resource=resource_url,
        )
        message = signing_message(self.network, str(accept["scheme"]), authorization)
        import hashlib
        import hmac

        signature = hmac.new(self._secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
        payload = {
            "x402Version": x402.X402_VERSION,
            "scheme": accept["scheme"],
            "network": accept["network"],
            "payload": {"signature": signature, "authorization": authorization.to_dict()},
        }
        return x402.b64encode_json(payload), amount

    # ------------------------------------------------------------------ fetch

    def fetch(self, url: str, *, timeout: float = 15.0, method: str = "GET") -> PaidResponse:
        """GET a resource, paying once if it answers 402. Never pays twice."""
        first = self._request(url, headers=dict(_JSON_HEADERS), method=method, timeout=timeout)
        if first[0] != 402:
            return PaidResponse(status=first[0], headers=first[1], body=_parse_body(first[2]))

        challenge = _challenge_from(first[1], first[2])
        # sign the resource the server named, not the string we happen to have typed: query
        # encoding differences must not look like a different resource
        resource = str((challenge.get("resource") or {}).get("url") or url)
        header, amount = self.payment_header(challenge, resource)
        headers = dict(_JSON_HEADERS)
        headers["x-payment"] = header
        status, response_headers, raw = self._request(url, headers=headers, method=method, timeout=timeout)
        body = _parse_body(raw)
        response = PaidResponse(
            status=status,
            headers=response_headers,
            body=body,
            paid=status < 300,
            amount_usd=x402.usd(amount, self.decimals),
            challenge=challenge,
        )
        if response.paid:
            receipt = _receipt_from(response_headers)
            request_id = str(body.get("request_id", "")) if isinstance(body, dict) else ""
            response.tx = str(receipt.get("transaction", ""))
            self.spend.append(
                SpendRecord(
                    ts=self._clock(),
                    url=url,
                    amount=amount,
                    amount_usd=response.amount_usd,
                    asset=str(response.challenge["accepts"][0].get("asset", "")),  # type: ignore[index]
                    network=str(response.challenge["accepts"][0].get("network", "")),  # type: ignore[index]
                    tx=response.tx,
                    request_id=request_id,
                )
            )
        return response

    def _request(self, url: str, *, headers: dict[str, str], method: str, timeout: float) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - caller-supplied local URL
                return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read()

    # -------------------------------------------------------------- reporting

    def report(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "budget_usd": x402.usd(self.budget_atomic, self.decimals),
            "spent_usd": self.spent_usd,
            "remaining_usd": x402.usd(self.remaining_atomic, self.decimals),
            "calls": len(self.spend),
            "purchases": [record.to_dict() for record in self.spend],
        }


def _parse_body(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", "replace")


def _challenge_from(headers: dict[str, str], raw: bytes) -> dict[str, Any]:
    header = headers.get(x402.PAYMENT_REQUIRED_HEADER.lower())
    if header:
        try:
            return x402.b64decode_json(header)
        except x402.HeaderError as exc:
            raise PaymentInvalid(f"PAYMENT-REQUIRED is unreadable: {exc}", reason="bad_challenge") from exc
    body = _parse_body(raw)
    if isinstance(body, dict) and "accepts" in body:
        return body
    raise PaymentInvalid("402 response carried no PAYMENT-REQUIRED challenge", reason="bad_challenge")


def _receipt_from(headers: dict[str, str]) -> dict[str, Any]:
    for name in x402.PAYMENT_RESPONSE_HEADERS:
        value = headers.get(name.lower())
        if value:
            try:
                return x402.b64decode_json(value)
            except x402.HeaderError:
                return {}
    return {}


def budget_from_args(budget: str | None, per_call: str | None) -> tuple[str, str]:
    return (budget or "1.00", per_call or "0.05")


__all__ = ["SimWallet", "SpendRecord", "PaidResponse", "budget_from_args"]
