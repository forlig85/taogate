# Connecting real miners, and going live

Everything here is configuration plus one small piece of code at the edge. The gateway's contract
with a miner is deliberately narrow.

## 1. The adapter contract

```python
class MinerAdapter(Protocol):
    uid: int
    def infer(self, request: InferRequest) -> MinerResponse: ...
```

`InferRequest` is `{subnet, prompt, request_id}`. `MinerResponse` is
`{uid, answer, confidence, model, latency_ms, raw}`. Raise `MinerUnavailable` or `MinerTimeout` for
transport failures; the router treats both as a failed attempt, moves to the next miner, and nothing
is settled.

## 2. Put a serving layer in front of your axon

Bittensor axons speak the substrate/dendrite protocol, and a synapse's fields are defined by the
subnet. Rather than pretend to implement every synapse, TaoGate talks JSON to a shim you control —
about 30 lines, and it can reuse the subnet's own validator logic to fill `confidence`.

```python
# shim.py — run beside your miner, e.g. on 127.0.0.1:9000
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, time

class Shim(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
        started = time.perf_counter()
        answer, confidence = run_my_synapse(payload["prompt"])   # your miner
        body = json.dumps({
            "answer": answer,
            "confidence": confidence,
            "model": "my-subnet-netuid19",
            "latency_ms": (time.perf_counter() - started) * 1000,
        }).encode()
        self.send_response(200); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)

ThreadingHTTPServer(("127.0.0.1", 9000), Shim).serve_forever()
```

Then describe the topology:

```json
{
  "subnets": [{
    "netuid": 19,
    "name": "my-subnet",
    "description": "what this subnet answers",
    "price_usd": "0.01",
    "reference": "none",
    "simulated": false,
    "miners": [
      {"uid": 41, "endpoint": "http://127.0.0.1:9000/infer", "name": "miner-41"},
      {"uid": 42, "endpoint": "http://10.0.0.12:9000/infer", "name": "miner-42"}
    ]
  }]
}
```

```bash
TAOGATE_CONFIG=subnets.json python3 -m taogate serve
python3 -m taogate probe --subnet 19          # score the fleet without selling anything
```

`"reference": "none"` is honest: with no reference computation the gate renormalises onto schema,
echo, latency and repeat. If your subnet can define correctness (unit tests, exact values, a
validator's own score), write a policy — see `docs/QUALITY-GATE.md` — and keep the strong gate.

## 3. Reading the metagraph instead of typing UIDs

`StaticMetagraph` loads a snapshot:

```python
from taogate.miners import StaticMetagraph
metagraph = StaticMetagraph({19: [41, 42, 43]})   # netuid → uids
metagraph.uids(19)
```

A live source is a `MetagraphSource` with one method, `uids(netuid)`. With the Bittensor SDK
installed (optional, never imported by the core):

```python
import bittensor as bt

class ChainMetagraph:
    def __init__(self, network="finney"):
        self.subtensor = bt.subtensor(network=network)
    def uids(self, netuid):
        return [n.uid for n in self.subtensor.metagraph(netuid).neurons
                if n.axon_info.is_serving]
```

Why the SDK stays out of the core: the gateway must run on a machine with no TAO, no node, and no
SDK version conflicts. A one-method seam keeps that true.

## 4. Going live on a payment rail

The simulator exists so the money path can be judged without a wallet. To settle for real:

1. Choose a rail and asset. Base USDC is the well-trodden x402 path:
   `TAOGATE_NETWORK=eip155:8453`, `TAOGATE_ASSET=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`,
   `TAOGATE_DECIMALS=6`, `TAOGATE_PAY_TO=<treasury address>`.
2. Point `TAOGATE_FACILITATOR_URL` at a facilitator that implements `POST /verify` and
   `POST /settle` (self-hosted or a hosted one). `HttpFacilitator` in `taogate/facilitator.py` is the
   adapter; it is deliberately not exercised by the default test run because it spends money.
3. Replace the client-side signer. `SimWallet.payment_header` builds the payload envelope; the
   signature step becomes EIP-712 typed data over the same six authorization fields. The wallet's
   budget and spend log stay as they are.
4. Keep the pay floor. A live rail makes it *more* important, not less: real money for a wrong
   answer is worse than a simulated one.

Nothing in this repository moves funds. Enabling a live facilitator is an operator decision with
its own key management, and the code says so at the call site.

## 5. Paying miners

The ledger records `{netuid, uid, amount, quality, tx}` per sale and `payouts()` computes each UID's
share at `TAOGATE_SPLIT_BPS` (default 90 %). Moving that money is an operator action:

* **Per-sale transfer** — one on-chain transfer per call. Simple, expensive, auditable.
* **Batched epoch** — sum per UID for an epoch, one transfer per miner, keep the ledger as the
  receipt trail. This is what `python3 -m taogate payouts --json | your-payout-script` is for.
* **Hot-wallet allowance** — a miner registers an address and the treasury pays on a schedule.

TaoGate stops at "what is owed". Custody, addresses and key material stay with the operator.

## 6. Operator runbook

```bash
python3 -m taogate probe --subnet 19          # before switching traffic on
curl -s localhost:8402/v1/miners/19 | jq '.miners[] | {uid, quality, eligible, circuit}'
python3 -m taogate report --csv out.csv       # reconcile with your chain records
```

| Symptom | Where to look |
|---|---|
| `503 no_eligible_miner` | `GET /v1/miners/{netuid}`: everything below the route floor or breaker-open |
| `502 quality_gate_rejected` | the response's `attempts[]` names the reason per UID |
| `402 nonce_already_settled` | the client is retrying a spent authorization; sign a fresh one |
| `402 insufficient_balance` | the payer's simulated balance, or the real wallet's USDC |
| Revenue not growing | `GET /v1/stats` totals vs `challenges`: quotes are being issued and not paid |
