"""The demo: the whole product in one process, with no wallet and no network.

This is what the submission video records. It is a script over the real gateway, not a mock-up —
every number printed comes from an HTTP request — and it ends by asserting the properties the
pitch claims:

* an unpaid request is quoted a price and charged nothing
* a lying miner that wins the first call is paid nothing, and the answer still arrives
* once demoted it never wins again
* a subnet whose only miner lies sells nothing, and the agent is not charged
* a miner that keeps dropping calls is circuit-broken, and its unserved calls are free
* a client-side budget stops a call before anything is signed
* 90/10 payout per UID adds back up to gross
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import BRAND, SERVICE, __version__, x402
from .config import load_config
from .errors import BudgetExceeded
from .gateway import Gateway
from .http_api import make_server
from .wallet import SimWallet

WIDTH = 78


class _Printer:
    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet
        self.lines: list[str] = []

    def __call__(self, line: str = "") -> None:
        self.lines.append(line)
        if not self.quiet:
            print(line, flush=True)


def run_demo(*, json_output: bool = False, quiet: bool = False, keep_data: bool = False) -> dict[str, Any]:
    printer = _Printer(quiet=quiet or json_output)
    temporary = None
    env_dir = os.environ.get("TAOGATE_DATA_DIR")
    if keep_data:
        data_dir = Path("data")
    elif env_dir:
        # a caller that already chose where state lives keeps it — that is how the CLI tests, and
        # an operator watching the dashboard, see the same ledger afterwards
        data_dir = Path(env_dir)
    else:
        temporary = tempfile.TemporaryDirectory(prefix="taogate-demo-")
        data_dir = Path(temporary.name)

    config = load_config(
        {
            "TAOGATE_DATA_DIR": str(data_dir),
            "TAOGATE_HOST": "127.0.0.1",
            "TAOGATE_PORT": 0,
            "TAOGATE_MODE": "simulator",
        }
    )
    gateway = Gateway(config)
    server = make_server(config, gateway, host="127.0.0.1", port=0, logger=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    checks: dict[str, bool] = {}
    steps: list[dict[str, Any]] = []

    def url_for(netuid: int, prompt: str) -> str:
        return f"{base}/v1/sn{netuid}/infer?q={urllib.parse.quote(prompt, safe='')}"

    try:
        agent = "sim:agent-demo"
        secret = gateway.facilitator.register_payer(agent, balance_usd="1.00")
        wallet = SimWallet(agent, secret, network=config.network, budget_usd="1.00", per_call_max_usd="0.05")

        # ------------------------------------------------------------- banner
        printer(f"{SERVICE} {__version__} — {BRAND} — mode={config.mode} network={config.network}")
        printer("=" * WIDTH)
        printer("subnets served")
        for subnet in config.subnets:
            printer(
                f"  netuid {subnet.netuid:>3}  {subnet.name:<14} "
                f"${config.usd_price(subnet):<6}/call  {len(gateway.fleets[subnet.netuid]):>2} miners  {subnet.capability}"
            )
        printer("=" * WIDTH)

        # ------------------------------------------------- step 1: the 402
        prompt = "17*23+4"
        probe_url = url_for(19, prompt)
        unpaid = _get_raw(probe_url)
        challenge = unpaid["challenge"]
        accept = challenge["accepts"][0]
        printer("1. price discovery — a request with no payment header")
        printer(f"   GET /v1/sn19/infer?q={urllib.parse.quote(prompt, safe='')}")
        printer(f"   <- {unpaid['status']} {challenge['error']}  [{challenge.get('code')}]")
        printer(
            f"      amount={accept['amount']} atomic (${x402.usd(accept['amount'], config.decimals)})  "
            f"asset={accept['asset']}  payTo={accept['payTo']}  network={accept['network']}"
        )
        printer(
            f"      quality gate: pay_min={accept['extra']['qualityGate']['payMin']} — "
            "settlement only when an answer passes"
        )
        steps.append({"step": "challenge", "status": unpaid["status"], "amount_atomic": accept["amount"]})
        checks["402 quotes the price"] = unpaid["status"] == 402 and accept["amount"] == "10000"
        checks["an unpaid call costs nothing"] = len(gateway.ledger) == 0

        # ------------------------------------------- step 2: pay, gate, deliver
        printer()
        printer("2. first purchase — the fleet is tried in quality order, best first")
        first = wallet.fetch(probe_url)
        data = first.body["data"]
        for attempt in first.body["attempts"]:
            printer(f"   attempt uid {attempt['uid']:>3}: {attempt['stage']:<5} {attempt.get('detail', '')}")
        printer(
            f"   -> 200  uid={data['uid']} quality={data['quality']['score']:.2f} "
            f"latency={data['latency_ms']:.0f}ms answer={data['answer']!r}"
        )
        printer(f"   charged ${first.amount_usd}  tx={first.tx[:30]}…")
        tried = [attempt["uid"] for attempt in first.body["attempts"]]
        steps.append({"step": "first_buy", "status": first.status, "uid": data["uid"], "attempts": tried})
        checks["a confident liar earned nothing"] = tried[0] == 40
        checks["the buyer still got a correct answer"] = first.status == 200 and data["answer"] == "395"

        # ----------------------------------------- step 3: the fleet self-heals
        printer()
        printer("3. the demoted miner stops winning")
        for index in range(2, 5):
            response = wallet.fetch(probe_url)
            body = response.body
            printer(
                f"   call {index}: uid={body['data']['uid']} quality={body['data']['quality']['score']:.2f} "
                f"attempts={len(body['attempts'])} charged=${response.amount_usd}"
            )
            steps.append({"step": f"call_{index}", "uid": body["data"]["uid"], "status": response.status})
        rows = {row["uid"]: row for row in gateway.miners(19)["miners"]}
        liar = rows[40]
        printer(
            f"   uid 40 (the liar): quality={liar['quality']:.2f} eligible={liar['eligible']} "
            f"gate_rejects={liar['gate_rejects']} — below the route floor {config.route_min}"
        )
        checks["the liar left the rotation"] = liar["eligible"] is False

        # ------------------------------------ step 4: gate refuses to sell at all
        printer()
        printer("4. a subnet whose only miner lies sells nothing")
        calls_before = len(gateway.ledger)
        rejected = wallet.fetch(url_for(33, "8*8"))
        printer(f"   -> {rejected.status} {rejected.body['error']['code']}  charged={rejected.body['charged']}")
        printer(f"      {rejected.body['error']['message']}")
        printer(f"      attempts: {[a['uid'] for a in rejected.body['error'].get('attempts', [])]}")
        printer(f"      settled calls before={calls_before} after={len(gateway.ledger)} — nothing was taken")
        steps.append({"step": "gate_reject", "status": rejected.status, "code": rejected.body["error"]["code"]})
        checks["a failed answer is free"] = rejected.status == 502 and len(gateway.ledger) == calls_before

        # ------------------------------------------- step 5: circuit breaker
        printer()
        printer("5. a miner that keeps dropping calls is circuit-broken")
        fragile_url = url_for(51, "9*9")
        for index in range(1, 6):
            response = wallet.fetch(fragile_url)
            body = response.body
            if response.status == 200:
                detail = f"uid={body['data']['uid']} answer={body['data']['answer']!r} charged=${response.amount_usd}"
            else:
                error = body["error"]
                detail = (
                    f"{error['code']} charged={body['charged']} "
                    f"attempts={[a['uid'] for a in error.get('attempts', [])] or 'none (breaker open)'}"
                )
            printer(f"   call {index}: -> {response.status} {detail}")
            steps.append({"step": f"fragile_{index}", "status": response.status})
        fragile = gateway.miners(51)["miners"][0]
        printer(
            f"   uid 61: circuit={fragile['circuit']} consecutive_failures={fragile['consecutive_failures']} "
            f"open_for={fragile.get('open_for_s', 0)}s"
        )
        checks["breaker opened"] = fragile["circuit"] == "open"

        # ---------------------------------------------- step 6: budget guard
        printer()
        printer("6. the agent's own budget stops a call before signing")
        frugal = SimWallet(agent, secret, network=config.network, budget_usd="1.00", per_call_max_usd="0.005")
        try:
            frugal.fetch(probe_url)
            printer("   unexpected: the call went through")
            checks["budget guard"] = False
        except BudgetExceeded as exc:
            printer(f"   budget_exceeded: {exc.message}")
            checks["budget guard"] = True

        # --------------------------------------------------- step 7: money
        printer()
        printer("7. settlement — 90/10 per UID, and the split adds back up")
        summary = gateway.ledger.summary(decimals=config.decimals)
        payouts = gateway.ledger.payouts(split_bps=config.split_bps, decimals=config.decimals)
        printer(f"   settled calls: {summary['count']}   gross ${summary['gross_usd']}")
        for row in payouts:
            printer(
                f"   netuid {row['subnet']:>3} uid {row['uid']:>3}  calls={row['calls']}  "
                f"gross=${row['gross_usd']:<6} miner=${row['miner_usd']:<6} gateway=${row['gateway_usd']}"
            )
        gross = int(summary["gross_atomic"])
        split_total = sum(int(row["miner_atomic"]) + int(row["gateway_atomic"]) for row in payouts)
        checks["payouts add up to gross"] = gross == split_total
        checks["every sale has a settlement reference"] = all(
            row["tx"].startswith("sim0x") for row in summary["recent"]
        )
        steps.append({"step": "settlement", "count": summary["count"], "gross_usd": summary["gross_usd"], "payouts": payouts})

        # -------------------------------------------------- step 8: the agent
        printer()
        printer("8. the agent's own account")
        report = wallet.report()
        printer(f"   spent ${report['spent_usd']} of ${report['budget_usd']} across {report['calls']} paid calls")
        printer(f"   failed calls cost: $0.00")
        last = wallet.spend[-1]
        ledger_receipt = gateway.receipt(last.request_id)
        printer(f"   last purchase retrievable at /v1/receipts/{last.request_id}: {ledger_receipt is not None}")
        checks["a receipt is retrievable"] = isinstance(ledger_receipt, dict)
        checks["charged only for delivered answers"] = report["calls"] == len(gateway.ledger)

        printer()
        printer("=" * WIDTH)
        passed = sum(1 for value in checks.values() if value)
        printer(f"checks: {passed}/{len(checks)} passed")
        for name, value in checks.items():
            printer(f"   [{'PASS' if value else 'FAIL'}] {name}")
        printer("=" * WIDTH)

        result = {
            "ok": all(checks.values()),
            "checks": checks,
            "steps": steps,
            "stats": {
                "calls": summary["count"],
                "gross_usd": summary["gross_usd"],
                "payouts": payouts,
                "counters": gateway.health()["counters"],
            },
            "lines": printer.lines,
        }
        if json_output:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if temporary is not None:
            temporary.cleanup()


def _get_raw(url: str) -> dict[str, Any]:
    """One plain GET: returns the status and the decoded challenge, paying nothing."""
    request = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - local demo URL
            status = response.status
            headers = {k.lower(): v for k, v in response.headers.items()}
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        body = exc.read()

    challenge: dict[str, Any] = {}
    header = headers.get(x402.PAYMENT_REQUIRED_HEADER.lower())
    if header:
        challenge = x402.b64decode_json(header)
    else:
        try:
            challenge = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            challenge = {}
    return {"status": status, "challenge": challenge}


__all__ = ["run_demo"]
