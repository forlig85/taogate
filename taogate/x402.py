"""The x402 v2 wire format, without a dependency.

x402 puts a price on an HTTP resource:

    GET /v1/sn19/infer?q=17*23+4
    <- 402  PAYMENT-REQUIRED: <base64 json>
    GET /v1/sn19/infer?q=17*23+4   X-PAYMENT: <base64 json>
    -> 200  data + PAYMENT-RESPONSE: <base64 json>

This module only builds and parses those three headers, plus atomic-unit arithmetic. It is
deliberately transport- and chain-agnostic: the scheme implementations live in
``taogate.facilitator`` (server side) and ``taogate.wallet`` (client side). The field names and
the shape of the challenge were checked against a live x402 v2 response captured from a
Stellar testnet deployment, so an agent written for this gateway speaks the same protocol as
one written for a production facilitator.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

X402_VERSION = 2

#: 402 response header carrying the challenge (v2 name; the legacy alias is also accepted).
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
#: Request header carrying the signed payment. ``PAYMENT-SIGNATURE`` is the newer spelling.
PAYMENT_HEADERS = ("X-PAYMENT", "PAYMENT-SIGNATURE")
#: 200 response header carrying the settlement receipt.
PAYMENT_RESPONSE_HEADERS = ("X-PAYMENT-RESPONSE", "PAYMENT-RESPONSE")


class HeaderError(ValueError):
    """A header did not decode into an x402 message."""


def canonical_json(value: Any) -> str:
    """Byte-stable JSON used for signing and hashing."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def b64encode_json(value: Any) -> str:
    return base64.b64encode(canonical_json(value).encode("utf-8")).decode("ascii")


def b64decode_json(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise HeaderError("empty header")
    try:
        decoded = base64.b64decode(text + "=" * (-len(text) % 4), validate=False)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - defensive
        raise HeaderError(f"header is not base64: {exc}") from exc
    try:
        value = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HeaderError(f"header is not JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise HeaderError("header JSON must be an object")
    return value


def to_atomic(amount: Any, decimals: int = 6) -> str:
    """``"$0.01" -> "10000"`` (USDC has 6 decimals on EVM rails, 7 on Stellar)."""
    raw = str(amount).strip()
    if raw.startswith("$"):
        raw = raw[1:]
    if not raw:
        raise ValueError("amount is empty")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"amount {amount!r} is not a decimal number") from exc
    if value < 0:
        raise ValueError("amount must not be negative")
    scaled = (value * (Decimal(10) ** decimals)).quantize(Decimal(1), rounding=ROUND_DOWN)
    return str(int(scaled))


def from_atomic(atomic: str | int, decimals: int = 6) -> Decimal:
    return Decimal(str(atomic)) / (Decimal(10) ** decimals)


def usd(atomic: str | int, decimals: int = 6) -> str:
    """Human string for a receipt or a dashboard: ``"0.01"`` rather than ``"10000"``."""
    value = from_atomic(atomic, decimals)
    text = format(value.quantize(Decimal(1) / (Decimal(10) ** min(decimals, 6))), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class Requirements:
    """One acceptable way to pay for one resource."""

    scheme: str
    network: str
    amount: str  # atomic units, as a string
    asset: str
    pay_to: str
    resource_url: str
    description: str = ""
    mime_type: str = "application/json"
    max_timeout_seconds: int = 300
    extra: dict[str, Any] = field(default_factory=dict)

    def challenge(self, error: str = "Payment required") -> dict[str, Any]:
        accept: dict[str, Any] = {
            "scheme": self.scheme,
            "network": self.network,
            "amount": self.amount,
            "asset": self.asset,
            "payTo": self.pay_to,
            "maxTimeoutSeconds": self.max_timeout_seconds,
        }
        if self.extra:
            accept["extra"] = dict(self.extra)
        return {
            "x402Version": X402_VERSION,
            "error": error,
            "resource": {
                "url": self.resource_url,
                "description": self.description,
                "mimeType": self.mime_type,
            },
            "accepts": [accept],
        }

    def challenge_header(self, error: str = "Payment required") -> str:
        return b64encode_json(self.challenge(error))


@dataclass(frozen=True)
class Receipt:
    """What the client gets back once money moved."""

    success: bool
    transaction: str
    network: str
    payer: str
    amount: str
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "success": self.success,
            "transaction": self.transaction,
            "network": self.network,
            "payer": self.payer,
            "amount": self.amount,
        }
        if self.request_id:
            body["requestId"] = self.request_id
        return body

    def header(self) -> str:
        return b64encode_json(self.to_dict())


def decode_payment(header_value: str) -> dict[str, Any]:
    """Parse and structurally validate an X-PAYMENT header."""
    payload = b64decode_json(header_value)
    version = payload.get("x402Version")
    if version != X402_VERSION:
        raise HeaderError(f"x402Version must be {X402_VERSION}, got {version!r}")
    for key in ("scheme", "network", "payload"):
        if key not in payload:
            raise HeaderError(f"payment payload is missing {key!r}")
    if not isinstance(payload["payload"], dict):
        raise HeaderError("payment payload.payload must be an object")
    return payload


__all__ = [
    "X402_VERSION",
    "PAYMENT_REQUIRED_HEADER",
    "PAYMENT_HEADERS",
    "PAYMENT_RESPONSE_HEADERS",
    "HeaderError",
    "Requirements",
    "Receipt",
    "canonical_json",
    "b64encode_json",
    "b64decode_json",
    "to_atomic",
    "from_atomic",
    "usd",
    "decode_payment",
]
