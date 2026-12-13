# Evidence — local run, 2026-12-13

Everything in this folder was produced on 2026-12-13 KST on a machine with **no wallet, no
network egress, and no paid API**. Nothing here is a chain transaction; every settlement reference
is prefixed `sim0x` and is a digest of the sale, not a hash on a network.

| File | What it is |
|---|---|
| `demo-run-2026-12-13.log` | Full transcript of `python3 -m taogate demo` (12/12 checks) |
| `402-challenge.txt` | A real 402 response over HTTP: raw headers, body, decoded `PAYMENT-REQUIRED` |
| `stats-after-3-calls.json` | `/v1/stats` after three paid calls: totals, per-miner state, payouts |
| `report.json` | `python3 -m taogate report --json` on the demo ledger |
| `payouts-ledger.csv` | The same ledger as CSV, one row per settled call |
| `state/` | The demo's data dir: `ledger.jsonl` and the simulator keystore |

## Reproduce

```bash
cd taogate-bittensor-2026-12-13
python3 -m unittest discover -s tests -t .        # 142 tests, OK, ~4 s
TAOGATE_DATA_DIR=$PWD/evidence/state python3 -m taogate demo
TAOGATE_DATA_DIR=$PWD/evidence/state python3 -m taogate report --json
```

## What the run shows

* `402` with `amount=10000` atomic ($0.01), `asset=USDC.SIM`, `payTo=sim:taogate-treasury`,
  `qualityGate.payMin=0.75`, `"charged": false`.
* The confident liar (`uid 40`, self-reported confidence 0.99) wins the first call, scores **0.55**,
  is paid nothing, and is below the route floor afterwards.
* A miner that drops three calls opens its circuit breaker; the calls it could not serve were free.
* Subnet 33, whose only miner lies, returns `502 quality_gate_rejected` with `"charged": false` and
  the ledger does not grow.
* Payouts: 90 % to the UID, 10 % to the gateway, and the parts sum to gross exactly.

## Environment

```
python 3.12.16 · no third-party packages · git 2.47.3 · executed 2026-12-13 11:35 KST
```
