"""Payment verification and settlement, in two phases.

A production x402 server verifies an authorization, serves the resource, and settles only if
the resource was actually produced. TaoGate keeps that order and makes it visible, because it
is the point of the product: **an agent is charged for gated answers only**. Verify is
non-consuming; settle is a single locked transaction that consumes the nonce and moves funds.

Two implementations behind one protocol:

``SimFacilitator``
    Local, zero-dependency, zero-chain stand-in. It mirrors USDC's EIP-3009
    ``transferWithAuthorization`` fields (from, to, value, validAfter, validBefore, nonce) and
    checks the same binding, but signs with HMAC-SHA256 against a per-payer secret held in the
    simulator's keystore instead of EIP-712. Running it costs nothing and needs no key.

``HttpFacilitator`` (see ``docs/ADAPTERS.md``)
    Forwards verify/settle to a real x402 facilitator over HTTP. Same protocol methods, so the
    gateway does not change when you move to a live rail.

The receipt's ``transaction`` in simulator mode is a deterministic digest, prefixed ``sim0x`` so
it can never be mistaken for a real chain hash.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from . import x402
from .errors import (
    InsufficientBalance,
    NonceReplayed,
    PaymentInvalid,
    TaoGateError,
)
from .x402 import Requirements

SIM_TX_PREFIX = "sim0x"


@dataclass(frozen=True)
class Authorization:
    """The EIP-3009-shaped authorization a payer signs."""

    payer: str
    pay_to: str
    value: str
    valid_after: int
    valid_before: int
    nonce: str
    resource: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from": self.payer,
            "to": self.pay_to,
            "value": self.value,
            "validAfter": self.valid_after,
            "validBefore": self.valid_before,
            "nonce": self.nonce,
            "resource": self.resource,
        }


@dataclass
class VerifyResult:
    valid: bool
    payer: str | None = None
    authorization: Authorization | None = None
    amount: str | None = None
    reason: str | None = None
    message: str | None = None


@dataclass
class SettleResult:
    success: bool
    transaction: str = ""
    network: str = ""
    payer: str = ""
    amount: str = ""
    reason: str | None = None


class Facilitator(Protocol):
    network: str
    asset: str
    pay_to: str
    decimals: int

    def verify(self, payment: dict[str, Any], requirements: Requirements) -> VerifyResult: ...

    def settle(self, payment: dict[str, Any], requirements: Requirements) -> SettleResult: ...

    def supported(self) -> dict[str, Any]: ...


def signing_message(network: str, scheme: str, authorization: Authorization) -> bytes:
    """The bytes a payer signs. Swapped for EIP-712 typed data on a live EVM rail."""
    body = {
        "authorization": authorization.to_dict(),
        "network": network,
        "scheme": scheme,
    }
    return x402.canonical_json(body).encode("utf-8")


class SimFacilitator:
    """Local settlement engine. Holds the ledger of simulated balances and spent nonces."""

    def __init__(
        self,
        *,
        network: str,
        asset: str,
        pay_to: str,
        decimals: int = 6,
        store_path: str | Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.network = network
        self.asset = asset
        self.pay_to = pay_to
        self.decimals = decimals
        self._clock = clock
        self._lock = threading.RLock()
        self._secrets: dict[str, str] = {}
        self._balances: dict[str, int] = {}
        self._settled: dict[str, dict[str, Any]] = {}
        self._store_path = Path(store_path) if store_path else None
        if self._store_path and self._store_path.exists():
            self._load()

    # ------------------------------------------------------------------ state

    def register_payer(self, address: str, secret: str | None = None, balance_usd: str = "0") -> str:
        """Create (or top up) a simulated account. Returns the secret used for signing."""
        with self._lock:
            secret = secret or secrets.token_hex(16)
            self._secrets[address] = secret
            self._balances[address] = self._balances.get(address, 0) + int(
                x402.to_atomic(balance_usd, self.decimals)
            )
            self._persist()
            return secret

    def secret_for(self, address: str) -> str:
        try:
            return self._secrets[address]
        except KeyError as exc:
            raise PaymentInvalid(
                f"payer {address!r} is not registered with this facilitator",
                reason="unknown_payer",
            ) from exc

    def balance_atomic(self, address: str) -> int:
        with self._lock:
            return self._balances.get(address, 0)

    def balance_usd(self, address: str) -> str:
        return x402.usd(self.balance_atomic(address), self.decimals)

    def settled_nonce(self, nonce: str) -> dict[str, Any] | None:
        with self._lock:
            return self._settled.get(nonce)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "network": self.network,
                "asset": self.asset,
                "payTo": self.pay_to,
                "decimals": self.decimals,
                "balances": {
                    address: x402.usd(value, self.decimals) for address, value in sorted(self._balances.items())
                },
                "settledCount": len(self._settled),
            }

    # -------------------------------------------------------------- protocol

    def supported(self) -> dict[str, Any]:
        return {
            "x402Version": x402.X402_VERSION,
            "kinds": [{"x402Version": x402.X402_VERSION, "scheme": "exact", "network": self.network}],
            "extensions": [],
            "signers": [f"{self.network}:{self.pay_to}"],
        }

    def verify(self, payment: dict[str, Any], requirements: Requirements) -> VerifyResult:
        """Read-only checks. Never consumes the nonce, never moves money."""
        check = self._inspect(payment, requirements)
        if check is not None:
            reason, message, auth = check
            return VerifyResult(
                valid=False,
                payer=auth.payer if auth else None,
                authorization=auth,
                reason=reason,
                message=message,
            )
        auth, payer = self._parse(payment)
        with self._lock:
            if auth.nonce in self._settled:
                return VerifyResult(
                    valid=False,
                    payer=payer,
                    authorization=auth,
                    reason="nonce_already_settled",
                    message="nonce was already settled",
                )
            if self._balances.get(payer, 0) < int(auth.value):
                return VerifyResult(
                    valid=False,
                    payer=payer,
                    authorization=auth,
                    reason="insufficient_balance",
                    message=f"balance {self.balance_usd(payer)} < {x402.usd(auth.value, self.decimals)}",
                )
        return VerifyResult(valid=True, payer=payer, authorization=auth, amount=auth.value)

    def settle(self, payment: dict[str, Any], requirements: Requirements) -> SettleResult:
        """Consume the authorization and move funds. Atomic: one nonce buys one answer."""
        check = self._inspect(payment, requirements)
        if check is not None:
            return SettleResult(success=False, reason=check[0], network=self.network)
        auth, payer = self._parse(payment)

        with self._lock:
            if auth.nonce in self._settled:
                return SettleResult(success=False, reason="nonce_already_settled", network=self.network)
            value = int(auth.value)
            if self._balances.get(payer, 0) < value:
                return SettleResult(success=False, reason="insufficient_balance", network=self.network)

            self._balances[payer] -= value
            self._balances[self.pay_to] = self._balances.get(self.pay_to, 0) + value
            digest = hashlib.sha256(
                f"{self.network}|{payer}|{self.pay_to}|{auth.value}|{auth.nonce}".encode("utf-8")
            ).hexdigest()
            transaction = SIM_TX_PREFIX + digest
            self._settled[auth.nonce] = {
                "tx": transaction,
                "payer": payer,
                "value": auth.value,
                "at": int(self._clock()),
            }
            self._persist()
            return SettleResult(
                success=True,
                transaction=transaction,
                network=self.network,
                payer=payer,
                amount=auth.value,
            )

    # ---------------------------------------------------------------- private

    def _parse(self, payment: dict[str, Any]) -> tuple[Authorization, str]:
        """Structural parse only: no claims, no signature, no clock."""
        body = payment.get("payload") or {}
        auth_raw = body.get("authorization") or body.get("payload") or {}
        if not isinstance(auth_raw, dict) or not auth_raw:
            raise PaymentInvalid("payment.payload.authorization must be an object", reason="malformed_payload")
        try:
            auth = Authorization(
                payer=str(auth_raw["from"]),
                pay_to=str(auth_raw["to"]),
                value=str(auth_raw["value"]),
                valid_after=int(auth_raw.get("validAfter", 0)),
                valid_before=int(auth_raw.get("validBefore", 0)),
                nonce=str(auth_raw["nonce"]),
                resource=str(auth_raw.get("resource", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PaymentInvalid("authorization is missing fields", reason="malformed_payload") from exc
        return auth, auth.payer

    def _signature_ok(self, payment: dict[str, Any], auth: Authorization) -> str | None:
        body = payment.get("payload") or {}
        signature = str(body.get("signature", ""))
        if not signature:
            return "missing_signature"
        if auth.payer not in self._secrets:
            self._reload_keystore()
        secret = self._secrets.get(auth.payer)
        if secret is None:
            return "unknown_payer"
        expected = hmac.new(
            secret.encode("utf-8"),
            signing_message(self.network, str(payment.get("scheme")), auth),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return "bad_signature"
        return None

    def _inspect(
        self, payment: dict[str, Any], requirements: Requirements
    ) -> tuple[str, str, Authorization | None] | None:
        """Every reason this payment cannot satisfy these requirements, in the order that makes
        the error message most useful: claims, then signature, then terms."""
        try:
            auth, _payer = self._parse(payment)
        except PaymentInvalid as exc:
            return (str(exc.details.get("reason", "payment_invalid")), exc.message, None)

        why = self._claims(payment, auth, requirements)
        if why is None:
            why = self._signature_ok(payment, auth)
        if why is None:
            why = self._terms(auth, requirements)
        if why is not None:
            return (why, self._explain(why, auth), auth)
        return None

    @staticmethod
    def _explain(reason: str, auth: Authorization) -> str:
        """A sentence the client can act on, not just a code."""
        return {
            "unknown_payer": (
                f"payer {auth.payer} is not registered with this facilitator; "
                f"create it with: python3 -m taogate fund --address {auth.payer} --usd 1.00"
            ),
            "bad_signature": "the signature does not match the authorization",
            "missing_signature": "the payment payload carries no signature",
            "amount_too_low": f"the authorization is for {auth.value}, below the quoted price",
            "authorization_expired": "the authorization's validBefore has passed",
            "authorization_not_yet_valid": "the authorization's validAfter is in the future",
            "pay_to_mismatch": f"the authorization pays {auth.pay_to}, not this gateway's treasury",
            "resource_mismatch": "the authorization names a different resource",
            "network_mismatch": "the authorization names a different network",
            "scheme_mismatch": "the authorization names a different scheme",
            "malformed_payload": "the authorization is missing required fields",
        }.get(reason, reason)

    def _claims(self, payment: dict[str, Any], auth: Authorization, requirements: Requirements) -> str | None:
        if payment.get("scheme") != requirements.scheme:
            return "scheme_mismatch"
        if payment.get("network") != requirements.network:
            return "network_mismatch"
        if auth.pay_to != requirements.pay_to:
            return "pay_to_mismatch"
        if requirements.resource_url and auth.resource and auth.resource != requirements.resource_url:
            return "resource_mismatch"
        return None

    def _terms(self, auth: Authorization, requirements: Requirements) -> str | None:
        """Amount, window and nonce — the parts that depend on the number, not the identity."""
        try:
            if int(auth.value) < int(requirements.amount):
                return "amount_too_low"
        except ValueError:
            return "malformed_payload"
        now = int(self._clock())
        if auth.valid_before and now > auth.valid_before:
            return "authorization_expired"
        if auth.valid_after and now < auth.valid_after:
            return "authorization_not_yet_valid"
        if not auth.nonce:
            return "malformed_payload"
        return None

    def _reload_keystore(self) -> None:
        """Pick up an account created by `taogate fund` in another process.

        An operator funding a payer while the gateway is serving should not have to restart it.
        Every mutation writes the store, so the file is never behind memory.
        """
        if not self._store_path or not self._store_path.exists():
            return
        with self._lock:
            self._load()

    def _persist(self) -> None:
        if not self._store_path:
            return
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "network": self.network,
            "asset": self.asset,
            "payTo": self.pay_to,
            "decimals": self.decimals,
            "balances": self._balances,
            "secrets": self._secrets,
            "settled": self._settled,
        }
        tmp = self._store_path.with_suffix(self._store_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._store_path)

    def _load(self) -> None:
        try:
            payload = json.loads(self._store_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        except (OSError, json.JSONDecodeError):
            return
        self._balances = {k: int(v) for k, v in (payload.get("balances") or {}).items()}
        self._secrets = dict(payload.get("secrets") or {})
        self._settled = dict(payload.get("settled") or {})


class HttpFacilitator:
    """Adapter sketch for a real facilitator. Same methods, one HTTP hop.

    Left un-wired on purpose: calling a live facilitator is an outbound action with money
    semantics, so the simulator is the default and enabling this is an explicit operator
    choice (``TAOGATE_FACILITATOR_URL``). See ``docs/ADAPTERS.md``.
    """

    def __init__(self, url: str, *, network: str, asset: str, pay_to: str, decimals: int = 6) -> None:
        self.url = url.rstrip("/")
        self.network = network
        self.asset = asset
        self.pay_to = pay_to
        self.decimals = decimals

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - network
        import urllib.request

        data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}{path}", data=data, headers={"content-type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - operator-set URL
            return json.loads(response.read().decode("utf-8"))

    def verify(self, payment: dict[str, Any], requirements: Requirements) -> VerifyResult:  # pragma: no cover
        result = self._post(
            "/verify",
            {"paymentPayload": payment, "paymentRequirements": requirements.challenge()["accepts"][0]},
        )
        return VerifyResult(
            valid=bool(result.get("isValid")),
            payer=(result.get("payer") or None),
            reason=result.get("invalidReason"),
            message=result.get("invalidMessage"),
        )

    def settle(self, payment: dict[str, Any], requirements: Requirements) -> SettleResult:  # pragma: no cover
        result = self._post(
            "/settle",
            {"paymentPayload": payment, "paymentRequirements": requirements.challenge()["accepts"][0]},
        )
        return SettleResult(
            success=bool(result.get("success")),
            transaction=str(result.get("transaction", "")),
            network=str(result.get("network", self.network)),
            payer=str(result.get("payer", "")),
            amount=str(result.get("amount", requirements.amount)),
            reason=result.get("errorReason"),
        )

    def supported(self) -> dict[str, Any]:  # pragma: no cover
        import urllib.request

        with urllib.request.urlopen(f"{self.url}/supported", timeout=15) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))


def make_facilitator(
    *,
    network: str,
    asset: str,
    pay_to: str,
    decimals: int = 6,
    store_path: str | Path | None = None,
    facilitator_url: str | None = None,
    clock: Callable[[], float] = time.time,
) -> Any:
    if facilitator_url:
        return HttpFacilitator(facilitator_url, network=network, asset=asset, pay_to=pay_to, decimals=decimals)
    return SimFacilitator(
        network=network,
        asset=asset,
        pay_to=pay_to,
        decimals=decimals,
        store_path=store_path,
        clock=clock,
    )


__all__ = [
    "Authorization",
    "VerifyResult",
    "SettleResult",
    "Facilitator",
    "SimFacilitator",
    "HttpFacilitator",
    "make_facilitator",
    "signing_message",
    "SIM_TX_PREFIX",
    "TaoGateError",
    "InsufficientBalance",
    "NonceReplayed",
    "Requirements",
]
