# TaoGate

**Agents pay per call. Miners get paid for answers that pass the gate.**

TaoGate is a reverse proxy that stands in front of a Bittensor subnet. An outside agent asks a
question, gets an HTTP `402` with a price, pays that price in USDC per call over
[x402](https://x402.org), and receives an answer — **only if the answer passes the subnet's quality
gate**. Miners earn per answered call instead of depending entirely on emissions. A call that fails
the gate costs the buyer nothing.

- **Track 2 — Developer Tools & Infrastructure**, 2026 Bittensor Global Hackathon
- Brand: **Make A Rich** · no personal data, no wallet, no chain access in this repository
- **Zero install, zero cost, zero network**: `python3 -m taogate demo` runs the whole product locally

```
$ python3 -m taogate demo
TaoGate 0.1.0 — Make A Rich — mode=simulator network=sim:local
==============================================================================
subnets served
  netuid  19  sim-arithmetic $0.01  /call   5 miners  verifiable
  netuid   7  sim-sentiment  $0.005 /call   3 miners  verifiable
  netuid  33  sim-degraded   $0.008 /call   1 miners  verifiable
  netuid  51  sim-fragile    $0.004 /call   1 miners  verifiable
==============================================================================
1. price discovery — a request with no payment header
   GET /v1/sn19/infer?q=17%2A23%2B4
   <- 402 Payment required  [payment_required]
      amount=10000 atomic ($0.01)  asset=USDC.SIM  payTo=sim:taogate-treasury  network=sim:local
      quality gate: pay_min=0.75 — settlement only when an answer passes
2. first purchase — the fleet is tried in quality order, best first
   attempt uid  40: gate  answer_mismatch: expected '395'
   attempt uid  41: error miner_unavailable
   attempt uid  42: gate  passed
   -> 200  uid=42 quality=1.00 latency=41ms answer='395'
...
checks: 12/12 passed
```

---

## 1. The problem this is aimed at

A subnet's revenue is its emission. A miner that produces excellent answers has no way to be paid
by an *outside* customer, and an agent developer who wants one inference has to learn the subnet's
protocol, hold TAO, and pick a miner by hand. There is no standard, per-call buying path — so the
"agent economy" and the "subnet economy" currently meet almost nowhere.

The part that is missing is not another simulator or dashboard. It is a **counter**: a place where a
stranger can pay a small amount, receive something correct, and see a receipt.

### How this differs from existing tools

This matters, because the space is not empty and pretending otherwise is a bad way to start a
submission.

| Existing thing | What it does | Why TaoGate is not that |
|---|---|---|
| [`sontrh/simnet`](https://github.com/sontrh/simnet) (same hackathon) | In-process chain for v11: Yuma/Null epochs, weight copying, collusion checks, 157 tests | TaoGate is not a simulator and has no consensus logic. It is a payment + quality layer in front of a running subnet. Nothing in it models epochs. |
| [Bittensor localnet](https://www.bittensor.com/docs/guides/local-development) | Docker chain, Alice account, faucet | Assumed to exist. TaoGate points *at* a chain or at a serving layer; it never boots one. |
| `bittensor-subnet-template` mocks | `MockSubtensor`, `MockMetagraph` | Unrelated: those test subtensor interactions, this meters sales. |
| taostats and dashboards | Subnet metrics and rankings | Read-only. TaoGate's dashboard is a side effect of the money path, not the product. |

---

## 2. Quick start

Requires **Python 3.10+**. No `pip install`, no API keys, no network access.

```bash
git clone <this repo> && cd taogate-bittensor-2026-12-13

python3 -m taogate demo        # end-to-end walkthrough, asserts 12 properties at the end
python3 -m taogate serve       # HTTP gateway + dashboard on http://127.0.0.1:8402
python3 -m unittest discover -s tests -t .   # 142 tests, ~4 seconds
```

Then, in another terminal:

```bash
curl -si "http://127.0.0.1:8402/v1/sn19/infer?q=17*23%2B4" | head -12   # 402 + price
curl -s  "http://127.0.0.1:8402/v1/sn19/sample"                          # a free, gated sample
open     "http://127.0.0.1:8402/dashboard"                               # live dashboard
```

To pay as an agent would:

```bash
python3 -m taogate fund --address sim:dpa-agent --usd 0.10    # prints a simulator secret
python3 examples/agent_client.py --secret <that secret> --q "17*23+4"
```

---

## 3. Architecture

```
agent ──GET /v1/sn19/infer?q=17*23+4──▶ TaoGate
        ◀── 402 + PAYMENT-REQUIRED (network, asset, amount, payTo, qualityGate) ──
agent ──X-PAYMENT: signed authorization──▶ ┌──────────────┐
                                          │ 1 verify      │ no money moves yet
                                          │ 2 route       │ quality + success rate + latency + breaker
                                          │ 3 quality gate│ 5 weighted checks → score
                                          │ 4 settle      │ only if score ≥ pay floor
                                          │ 5 meter       │ one ledger line, 90/10 split
                                          └──────────────┘
        ◀── 200 + answer + PAYMENT-RESPONSE (receipt) ──
```

The ordering is the product. `verify` is read-only, so a request that never produces a sellable
answer never settles: an agent cannot be charged for a failure, and a miner cannot be paid for a
bad answer.

| File | Job |
|---|---|
| `taogate/gateway.py` | The decision path: price → verify → route → gate → settle → meter |
| `taogate/x402.py` | The x402 v2 wire format (challenge, payment header, receipt, atomic units) — no dependency |
| `taogate/facilitator.py` | `SimFacilitator` (local, zero-chain) and `HttpFacilitator` (real rails), two-phase verify/settle |
| `taogate/quality.py` | The five checks, the score, the pay floor and route floor |
| `taogate/router.py` | UID selection: verified quality, success rate, latency headroom, circuit breaker |
| `taogate/ledger.py` | Append-only metering, per-UID payouts, CSV export |
| `taogate/miners.py` | Adapters: stub fleet, scripted, and a real `HttpJsonMiner` serving layer |
| `taogate/http_api.py` | HTTP surface and the dashboard route |
| `taogate/demo.py`, `cli.py` | The walkthrough and `serve / demo / report / probe / fund / payouts` |

Design notes and the trade-offs behind them: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## 4. The quality gate

This is the part that makes per-call pricing honest. Emission pays for consensus; a paying buyer
wants *this answer, to this question*.

| Check | Weight | What it catches |
|---|---|---|
| `schema` | 0.20 | empty answers, confidence outside 0..1, oversized output |
| `verifiable` | 0.45 | the answer disagrees with the subnet's own reference computation |
| `echo` | 0.10 | the model handed the question back |
| `latency` | 0.15 | answers far over the subnet's budget (degraded, not fatal) |
| `repeat` | 0.10 | one cached answer resold for a different question |

`score ≥ pay_min (0.75)` → settle and answer. Below it → `502 quality_gate_rejected`, `"charged": false`.
A subnet with no reference computation loses the `verifiable` weight and the score renormalises —
which is weaker, and the README says so rather than hiding it. Method, extension points and known
blind spots: [`docs/QUALITY-GATE.md`](docs/QUALITY-GATE.md).

---

## 5. API

| Route | Paid | Purpose |
|---|---|---|
| `GET /v1/sn{netuid}/infer?q=…` | **yes** | Ask a subnet. `402` without payment, gated `200` with it |
| `GET /v1/sn{netuid}/sample` | no | One free, cached, gate-passing sample |
| `GET /v1/meta` | no | Catalogue: subnets, prices, gate policy, split, facilitator |
| `GET /v1/subnets`, `GET /v1/miners[/{netuid}]` | no | Fleet state: quality, score, circuit, earnings |
| `GET /v1/stats`, `GET /v1/ledger`, `GET /v1/payouts` | no | Revenue, settlements, per-UID payouts |
| `GET /v1/receipts/{request_id}` | no | One purchase, as recorded |
| `GET /health`, `GET /`, `GET /dashboard` | no | Liveness, route index, live dashboard |
| `POST /facilitator/verify`, `/settle`, `GET /supported` | no | x402 facilitator endpoints, for inspection |

Status codes: `402` price or payment problem (body is an x402 challenge with a `code`),
`502 quality_gate_rejected`, `503 no_eligible_miner`, `404 unknown_subnet`, `400 bad_request`.
Every non-2xx body carries `"charged": false`.

Headers follow x402 v2, verified against a live testnet response:

```
PAYMENT-REQUIRED: <base64 json>     402 challenge
X-PAYMENT:        <base64 json>     request, signed authorization
PAYMENT-RESPONSE: <base64 json>     200 receipt (X-PAYMENT-RESPONSE is sent too)
X-TaoGate-Quality / -Miner-Uid / -Request-Id / -Mode   debug, non-authoritative
```

---

## 6. Configuration

Copy `.env.example`. Defaults run the simulator; four values make it live.

| Variable | Default | Notes |
|---|---|---|
| `TAOGATE_MODE` | `simulator` | `live` requires `TAOGATE_FACILITATOR_URL` |
| `TAOGATE_NETWORK` | `sim:local` | e.g. `eip155:8453` (Base) on a live rail |
| `TAOGATE_ASSET` | `USDC.SIM` | e.g. the Base USDC contract on a live rail |
| `TAOGATE_PAY_TO` | `sim:taogate-treasury` | the treasury the gateway settles into |
| `TAOGATE_DECIMALS` | `6` | 6 for EVM USDC, 7 for Stellar |
| `TAOGATE_SPLIT_BPS` | `9000` | miner share in basis points |
| `TAOGATE_PAY_MIN` / `TAOGATE_ROUTE_MIN` | `0.75` / `0.60` | gate thresholds |
| `TAOGATE_MAX_ATTEMPTS` | `3` | miners tried per call before refusing to sell |
| `TAOGATE_CONFIG` | — | JSON file defining your own subnets and miners |
| `TAOGATE_FACILITATOR_URL` | — | empty ⇒ the local simulator |

Operator topology example: [`config/example.subnets.json`](config/example.subnets.json).

---

## 7. What this does **not** do

Stated plainly, because a Track 2 judge should be able to check every claim in five minutes:

- **No ML evaluation.** The gate checks correctness for subnets that can define a reference
  computation. For open-ended generation it degenerates to schema + echo + repeat, and that is a
  weaker guarantee.
- **No chain access.** `sim0x…` references are digests, never transactions. Nothing here stakes,
  registers a subnet, or spends TAO. Live settlement is an operator configuration plus a
  facilitator that speaks the same two methods (`HttpFacilitator`).
- **No axon protocol implementation.** `HttpJsonMiner` talks to a JSON serving layer; putting a
  real axon behind it needs a small shim, described in [`docs/ADAPTERS.md`](docs/ADAPTERS.md).
  Claiming otherwise would be the easy lie.
- **No payouts executed.** The ledger computes what each UID is owed; moving money to miners is an
  operator action, not something this repository does on its own.

---

## 8. Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

142 tests, no network, no sleeps in the hot path. They cover the x402 wire format, every rejection
reason in the verifier (wrong amount, tampered signature, expiry, replay, insufficient balance),
one-nonce-one-answer under eight concurrent threads, gate scoring per check, router ordering,
cold-start distrust, circuit-breaker open/close with an injected clock, payout arithmetic (shares
must sum to gross), ledger reload, every HTTP route, the CLI, and a real HTTP miner adapter.

---

## 9. Roadmap

| When | What |
|---|---|
| 2026-12-14 → 12-22 | Prototype checkpoint: gate policies per subnet, dashboard polish |
| 12-23 → 01-03 | Hackathon holiday break — documentation only |
| 01-04 → 01-08 | Demo video (screen recording), one-page pitch, clean-clone check |
| 01-12 16:59 KST | Registration closes |
| 01-13 00:59 KST | Final submission |

Details and the owner-side checklist (registration, KYC, video): `SUBMISSION-CHECKLIST.md`.

## License

MIT © Make A Rich. The simulator exists so that anyone can run this without spending anything.
