"""Shared fixtures: a gateway on a temp data dir and a funded simulated payer."""

from __future__ import annotations

import hashlib
import hmac
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from taogate import x402  # noqa: E402
from taogate.config import load_config  # noqa: E402
from taogate.facilitator import Authorization, signing_message  # noqa: E402
from taogate.gateway import Gateway  # noqa: E402
from taogate.wallet import SimWallet  # noqa: E402


class TempData:
    """A temp directory that cleans itself up."""

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="taogate-test-")
        self.path = Path(self._temp.name)

    def cleanup(self) -> None:
        self._temp.cleanup()


def make_gateway(data_dir: Path, **overrides: Any) -> Gateway:
    values: dict[str, Any] = {
        "TAOGATE_DATA_DIR": str(data_dir),
        "TAOGATE_HOST": "127.0.0.1",
        "TAOGATE_PORT": 0,
        "TAOGATE_MODE": "simulator",
        "TAOGATE_WEB_DIR": str(REPO_ROOT / "web"),
    }
    values.update(overrides)
    return Gateway(load_config(values))


def make_wallet(gateway: Gateway, address: str = "sim:agent-test", balance: str = "1.00", **kwargs: Any) -> SimWallet:
    secret = gateway.facilitator.register_payer(address, balance_usd=balance)
    return SimWallet(address, secret, network=gateway.config.network, **kwargs)


def signed_header(
    gateway: Gateway,
    challenge: dict[str, Any],
    *,
    amount: str | None = None,
    payer: str | None = None,
    secret: str | None = None,
    valid_before: int | None = None,
    pay_to: str | None = None,
    resource: str | None = None,
    scheme: str | None = None,
    network: str | None = None,
    nonce: str = "fixed-nonce-for-tests",
    corrupt_signature: bool = False,
) -> str:
    """Build an X-PAYMENT header by hand, with one field bent, to test the verifier's edge cases."""
    accept = challenge["accepts"][0]
    address = payer or "sim:agent-test"
    key = secret if secret is not None else gateway.facilitator.secret_for(address)
    authorization = Authorization(
        payer=address,
        pay_to=pay_to or accept["payTo"],
        value=amount if amount is not None else str(accept["amount"]),
        valid_after=int(time.time()) - 60,
        valid_before=valid_before if valid_before is not None else int(time.time()) + 300,
        nonce=nonce,
        resource=resource if resource is not None else challenge["resource"]["url"],
    )
    message = signing_message(network or accept["network"], scheme or accept["scheme"], authorization)
    signature = hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()
    if corrupt_signature:
        signature = "0" * 64
    payload = {
        "x402Version": x402.X402_VERSION,
        "scheme": scheme or accept["scheme"],
        "network": network or accept["network"],
        "payload": {"signature": signature, "authorization": authorization.to_dict()},
    }
    return x402.b64encode_json(payload)
