"""Command line: serve, demo, report, probe, fund, payouts.

Nothing here reaches the network unless you point it at a URL yourself; every command works on
a fresh clone with no install step.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import BRAND, SERVICE, __version__, x402
from .config import load_config
from .demo import run_demo
from .errors import TaoGateError
from .gateway import Gateway
from .http_api import serve as serve_http
from .miners import InferRequest
from .quality import QualityGate


def _print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_serve(args: argparse.Namespace) -> int:
    config = load_config({"TAOGATE_PORT": args.port} if args.port is not None else None)
    if args.host:
        config.host = args.host
    serve_http(config, quiet=args.quiet)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    result = run_demo(json_output=args.json, quiet=args.quiet, keep_data=args.keep_data)
    return 0 if result["ok"] else 1


def cmd_report(args: argparse.Namespace) -> int:
    config = load_config()
    gateway = Gateway(config)
    summary = gateway.ledger.summary(decimals=config.decimals, limit=args.limit)
    payouts = gateway.ledger.payouts(split_bps=args.split_bps or config.split_bps, decimals=config.decimals)
    if args.csv:
        path = gateway.ledger.export_csv(args.csv)
        print(f"exported {len(gateway.ledger)} entries to {path}")
    if args.json:
        _print_json({"summary": summary, "payouts": payouts})
        return 0
    print(f"{SERVICE} ledger — {config.ledger_path}")
    print(f"calls {summary['count']}   gross ${summary['gross_usd']}")
    for key, row in sorted(summary["by_subnet"].items()):
        print(f"  subnet {key:>3}  calls {row['calls']:>3}  gross ${row['gross_usd']}")
    if payouts:
        print("payouts (split %d/%d bps):" % (args.split_bps or config.split_bps, 10000 - (args.split_bps or config.split_bps)))
        for row in payouts:
            print(
                f"  netuid {row['subnet']:>3} uid {row['uid']:>4}  calls {row['calls']:>3}  "
                f"gross ${row['gross_usd']:<7} miner ${row['miner_usd']:<7} gateway ${row['gateway_usd']}"
            )
    else:
        print("no settled calls yet — run: python3 -m taogate demo")
    return 0


def cmd_subnets(args: argparse.Namespace) -> int:
    config = load_config()
    gateway = Gateway(config)
    meta = gateway.meta(f"http://{config.host}:{config.port}")
    if args.json:
        _print_json(meta["subnets"])
        return 0
    for subnet in meta["subnets"]:
        print(f"netuid {subnet['netuid']:>3}  {subnet['name']:<16} ${subnet['price_usd']:<7} "
              f"{subnet['miners']} miners  {subnet['capability']}")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    """Ask every miner in a subnet the same question and print what the gate decided.

    No payment, no server, no state: a fleet health check an operator can run before switching
    traffic on.
    """
    config = load_config()
    gateway = Gateway(config)
    prompt = args.prompt or ("17*23+4" if args.subnet == 19 else "classify: support was slow and rude")
    gate = QualityGate(pay_min=config.pay_min, latency_budget_ms=config.latency_budget_ms)
    rows = []
    for uid, miner in sorted(gateway.fleets[args.subnet].items()):
        request = InferRequest(args.subnet, prompt, "probe")
        try:
            response = miner.infer(request)
        except TaoGateError as exc:
            rows.append({"uid": uid, "status": exc.code, "quality": None, "answer": ""})
            continue
        verdict = gate.evaluate(request, response, reference_fn=gateway.subnets[args.subnet].reference)
        rows.append(
            {
                "uid": uid,
                "status": "passed" if verdict.passed else "rejected",
                "quality": round(verdict.score, 4),
                "answer": response.answer,
                "reasons": verdict.reasons,
                "latency_ms": round(response.latency_ms, 1),
            }
        )
    if args.json:
        _print_json({"subnet": args.subnet, "prompt": prompt, "miners": rows})
        return 0
    print(f"probe subnet {args.subnet}  prompt={prompt!r}  pay_min={config.pay_min}")
    for row in rows:
        quality = "n/a" if row["quality"] is None else f"{row['quality']:.2f}"
        print(f"  uid {row['uid']:>4}  {row['status']:<9} quality={quality:<5} answer={row['answer']!r} "
              f"{','.join(row.get('reasons', []))}")
    return 0


def cmd_fund(args: argparse.Namespace) -> int:
    config = load_config()
    gateway = Gateway(config)
    facilitator = gateway.facilitator
    if not hasattr(facilitator, "register_payer"):
        print("fund only works in simulator mode (the payer keystore lives here)")
        return 2
    secret = facilitator.register_payer(args.address, balance_usd=args.usd)
    print(f"funded {args.address} with ${args.usd} (simulator balance)")
    print(f"  secret: {secret}")
    print("  this secret only exists in this simulator; it is not a chain key")
    print(f"  balance: ${facilitator.balance_usd(args.address)}")
    return 0


def cmd_payouts(args: argparse.Namespace) -> int:
    config = load_config()
    gateway = Gateway(config)
    rows = gateway.ledger.payouts(split_bps=args.split_bps or config.split_bps, decimals=config.decimals)
    if args.json:
        _print_json({"split_bps": args.split_bps or config.split_bps, "payouts": rows})
        return 0
    total = sum(int(row["miner_atomic"]) for row in rows)
    for row in rows:
        print(f"netuid {row['subnet']:>3} uid {row['uid']:>4}  calls {row['calls']:>3}  miner ${row['miner_usd']}")
    print(f"miner total ${x402.usd(total, config.decimals)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taogate",
        description=f"{SERVICE} {__version__} ({BRAND}) — pay-per-call x402 access to Bittensor subnets, with a quality gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP gateway and dashboard")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--quiet", action="store_true", help="no per-request log lines")
    serve.set_defaults(func=cmd_serve)

    demo = sub.add_parser("demo", help="run the end-to-end walkthrough in one process")
    demo.add_argument("--json", action="store_true", help="print one JSON document instead of the transcript")
    demo.add_argument("--quiet", action="store_true")
    demo.add_argument("--keep-data", action="store_true", help="write the ledger to ./data instead of a temp dir")
    demo.set_defaults(func=cmd_demo)

    report = sub.add_parser("report", help="revenue and per-UID payouts from the ledger")
    report.add_argument("--json", action="store_true")
    report.add_argument("--csv", default=None, help="also export the raw entries to this path")
    report.add_argument("--split-bps", type=int, default=None)
    report.add_argument("--limit", type=int, default=10)
    report.set_defaults(func=cmd_report)

    subnets = sub.add_parser("subnets", help="list the subnets this gateway serves")
    subnets.add_argument("--json", action="store_true")
    subnets.set_defaults(func=cmd_subnets)

    probe = sub.add_parser("probe", help="score every miner in a subnet on one prompt")
    probe.add_argument("--subnet", type=int, default=19)
    probe.add_argument("--prompt", default=None)
    probe.add_argument("--json", action="store_true")
    probe.set_defaults(func=cmd_probe)

    fund = sub.add_parser("fund", help="create or top up a simulated payer account")
    fund.add_argument("--address", default="sim:agent-demo")
    fund.add_argument("--usd", default="1.00")
    fund.set_defaults(func=cmd_fund)

    payouts = sub.add_parser("payouts", help="what each UID is owed")
    payouts.add_argument("--split-bps", type=int, default=None)
    payouts.add_argument("--json", action="store_true")
    payouts.set_defaults(func=cmd_payouts)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except TaoGateError as exc:
        print(f"error: {Path(str(exc.details.get('reason', exc.code))).name}: {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"hint: {exc.hint}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
