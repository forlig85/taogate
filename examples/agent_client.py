#!/usr/bin/env python3
"""An outside agent buying answers from a running TaoGate.

This is the shape a real client takes: it discovers the price, decides whether it can afford it,
signs, retries once, and records what it bought. Point the URL at a live gateway and swap
``SimWallet`` for an EIP-3009 signer and nothing else here changes.

    # 1. start the gateway
    python3 -m taogate serve

    # 2. create a simulated payer and copy the secret it prints
    python3 -m taogate fund --address sim:dpa-agent --usd 0.10

    # 3. buy one answer
    python3 examples/agent_client.py --secret <secret> --q "17*23+4"

Exit code is 0 when an answer was bought, 2 when the gateway refused to sell (nothing charged),
and 1 on a transport error.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from taogate.errors import BudgetExceeded, TaoGateError  # noqa: E402
from taogate.wallet import SimWallet  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Buy one gated answer from a TaoGate gateway.")
    parser.add_argument("--url", default="http://127.0.0.1:8402", help="gateway base URL")
    parser.add_argument("--subnet", type=int, default=19)
    parser.add_argument("--q", default="17*23+4", help="the prompt")
    parser.add_argument("--address", default="sim:dpa-agent", help="payer account name")
    parser.add_argument("--secret", required=True, help="simulator secret from `taogate fund`")
    parser.add_argument("--budget-usd", default="0.10", help="lifetime budget for this agent")
    parser.add_argument("--per-call-max-usd", default="0.02", help="hard ceiling per call")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    wallet = SimWallet(
        args.address,
        args.secret,
        budget_usd=args.budget_usd,
        per_call_max_usd=args.per_call_max_usd,
    )
    url = f"{args.url.rstrip('/')}/v1/sn{args.subnet}/infer?q={urllib.parse.quote(args.q, safe='')}"

    try:
        response = wallet.fetch(url)
    except BudgetExceeded as exc:
        print(f"refused locally before signing: {exc.message}", file=sys.stderr)
        return 2
    except TaoGateError as exc:
        print(f"gateway error: {exc.code}: {exc.message}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"status": response.status, "body": response.body, "spent_usd": wallet.spent_usd}, ensure_ascii=False, indent=2))
    elif response.ok:
        data = response.body["data"]
        print(f"bought: {data['answer']!r}")
        print(f"  miner uid {data['uid']}  quality {data['quality']['score']:.2f}  {data['latency_ms']:.0f}ms")
        print(f"  paid ${response.amount_usd}  tx {response.tx}")
        if len(response.body.get("attempts", [])) > 1:
            tried = ", ".join(f"{a['uid']}:{a['stage']}" for a in response.body["attempts"])
            print(f"  the gateway failed over before it sold: {tried}")
        print(f"  budget left ${wallet.report()['remaining_usd']}")
    else:
        body = response.body if isinstance(response.body, dict) else {}
        # 402 bodies are x402 challenges (error is a string, code is the machine name);
        # other failures use {"error": {code, message, hint}}
        nested = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = body.get("code") or nested.get("code") or "error"
        detail = body.get("detail") or nested.get("message") or body.get("error") or ""
        print(f"not sold ({response.status} {code}) — charged nothing")
        if detail:
            print(f"  {detail}")
        hint = body.get("hint") or nested.get("hint")
        if hint:
            print(f"  hint: {hint}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
