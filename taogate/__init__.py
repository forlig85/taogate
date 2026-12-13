"""TaoGate — pay-per-call x402 access to Bittensor subnets, with a quality gate.

A reverse proxy that stands in front of a subnet's miner fleet. An outside agent asks a
question, gets an HTTP 402 with a price, pays that price in USDC per call, and receives an
answer only if it passes the subnet's quality gate. Miners earn per answered call instead of
depending on emissions.

Brand: Make A Rich. Default mode is a local simulator: no wallet, no chain, no network egress,
no paid API. The HTTP surface is x402 v2 so the same client works against a live facilitator.

    python3 -m taogate demo        # end-to-end walkthrough, no server, no funds
    python3 -m taogate serve       # HTTP gateway + dashboard on http://127.0.0.1:8402
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

__version__ = "0.1.0"
BRAND = "Make A Rich"
SERVICE = "TaoGate"
TAGLINE = "Agents pay per call. Miners get paid for answers that pass the gate."

__all__ = ["BRAND", "SERVICE", "TAGLINE", "__version__"]
