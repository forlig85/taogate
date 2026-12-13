"""Error taxonomy.

Every way a call can fail has a stable machine code, an HTTP status and a hint written for the
agent developer who has to act on it. The codes are the contract; the hint is the DX.
"""

from __future__ import annotations

from typing import Any


class TaoGateError(Exception):
    """Base class: a failure that maps to one JSON error body."""

    code = "internal_error"
    status = 500
    hint = ""

    def __init__(self, message: str | None = None, *, hint: str | None = None, **details: Any) -> None:
        self.message = message or self.code.replace("_", " ")
        self.hint = hint if hint is not None else self.hint
        self.details = {k: v for k, v in details.items() if v is not None}
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        error.update(self.details)
        return {"error": error}


class PaymentInvalid(TaoGateError):
    """The X-PAYMENT header did not satisfy the quoted requirements."""

    code = "payment_invalid"
    status = 402
    hint = (
        "Read the PAYMENT-REQUIRED header, sign the amount it quotes for the account it names, "
        "and send the result back in X-PAYMENT."
    )


class NonceReplayed(TaoGateError):
    """The authorization nonce was already settled — a payment cannot buy two answers."""

    code = "nonce_already_settled"
    status = 402
    hint = "Sign a fresh authorization for each call; a settled nonce is never reused."


class InsufficientBalance(TaoGateError):
    """The payer's simulated account cannot cover the quote."""

    code = "insufficient_balance"
    status = 402
    hint = "Fund the payer account first: python3 -m taogate fund --address <payTo> --usd 1.00"


class BudgetExceeded(TaoGateError):
    """Client-side policy: this call would spend more than the agent allows itself."""

    code = "budget_exceeded"
    status = 402
    hint = "Raise --budget-usd or --per-call-max-usd on the client, or pick a cheaper subnet."


class UnknownSubnet(TaoGateError):
    code = "unknown_subnet"
    status = 404
    hint = "GET /v1/subnets lists every subnet this gateway serves, with its price."


class BadRequest(TaoGateError):
    """The request is well formed HTTP but does not contain what the endpoint needs."""

    code = "bad_request"
    status = 400
    hint = "Paid inference takes ?q=<prompt>: /v1/sn19/infer?q=17*23+4"


class NoEligibleMiner(TaoGateError):
    """Nothing in the fleet may take the call right now."""

    code = "no_eligible_miner"
    status = 503
    hint = (
        "Every miner is either outside the quality floor or circuit-broken. "
        "The agent was not charged and may retry."
    )


class QualityGateRejected(TaoGateError):
    """An answer came back but scored below the pay floor, so nothing was settled."""

    code = "quality_gate_rejected"
    status = 502
    hint = (
        "The response failed the subnet's quality gate. No settlement was made; retry, or read "
        "GET /v1/miners to see which UIDs are currently trustworthy."
    )


class MinerTimeout(TaoGateError):
    code = "miner_timeout"
    status = 504


class MinerUnavailable(TaoGateError):
    code = "miner_unavailable"
    status = 502


class ConfigError(TaoGateError):
    code = "config_error"
    status = 500
    hint = "Check .env / --config; GET /v1/meta echoes what the gateway actually loaded."


__all__ = [
    "TaoGateError",
    "PaymentInvalid",
    "NonceReplayed",
    "InsufficientBalance",
    "BudgetExceeded",
    "UnknownSubnet",
    "BadRequest",
    "NoEligibleMiner",
    "QualityGateRejected",
    "MinerTimeout",
    "MinerUnavailable",
    "ConfigError",
]
