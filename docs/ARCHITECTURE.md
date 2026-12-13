# Architecture and decisions

## 1. Request lifecycle

```
POST/GET /v1/sn{netuid}/infer?q=<prompt>
   │
   ├─ 1  price          subnet price → Requirements → 402 challenge   (free, counted)
   ├─ 2  parse          X-PAYMENT → decode + structural validation
   ├─ 3  verify         claims → signature → terms, then nonce/balance   (no state change)
   ├─ 4  route          router.order(uids) → best first, max 3 attempts
   │      └─ per attempt: adapter.infer → gate.evaluate → record verdict
   │                       gate passes  → deliver
   │                       gate rejects → next miner, nothing settled
   │                       adapter raises → next miner, nothing settled
   ├─ 5  settle         consume the nonce, move simulated funds       (only after delivery)
   ├─ 6  meter          one ledger line with uid, quality, latency, tx
   └─ 7  respond        200 + data + PAYMENT-RESPONSE + X-TaoGate-* headers
```

Failure at any step before 5 returns `"charged": false` with a machine code, and the payer's
authorization is still spendable — the client may retry the same signed authorization inside its
`validBefore` window. Failure *at* 5 (lost a nonce race, balance moved) delivers nothing, which is
why the answer is only released after settlement succeeds rather than before.

## 2. Why verify → deliver → settle

x402's usual shape is verify → serve → settle, with settlement in an `onAfterSettle` hook. Getting
this order right is what turns a paywall into a fair exchange:

* **Charge-on-delivery.** A gate rejection is not a sale. If settlement happened first, the buyer
  would pay for `answer_mismatch` — the exact failure mode that makes agents distrust paid APIs.
* **One nonce, one answer.** `settle` is the only state-changing call, guarded by a single lock over
  (nonce set, balances). Eight concurrent threads with the same payload produce exactly one sale;
  the test asserts it.
* **No over-serving.** A miner that fails a gate verdict is recorded *before* the next attempt, so a
  liar cannot be paid by a later retry in the same call.

## 3. Money is never a float

`Decimal` → integer atomic units → strings on the wire and in the ledger. `to_atomic` truncates
rather than rounds, because rounding up would charge more than the quoted price. Payout splits use
basis points with the remainder assigned to the gateway, so `miner + gateway == gross` for every
amount, including 1 atomic unit.

## 4. Why the simulator signs with HMAC

A live EVM rail signs an EIP-3009 `transferWithAuthorization` (from, to, value, validAfter,
validBefore, nonce) with EIP-712 typed data. Implementing EIP-712 by hand would be a security
hazard, and pulling in `eth-account` would break the "clone and run" promise. So the simulator keeps
the **same authorization fields and the same binding checks** and swaps only the signature
primitive: HMAC-SHA256 over canonical JSON with a per-payer secret held by the simulator's
keystore.

What that preserves: every binding a real verifier enforces (payee, amount, window, nonce, network,
scheme, resource), replay protection, and the two-phase verify/settle contract.
What it does not claim: that HMAC is a signature scheme. `docs/ADAPTERS.md` describes the swap to a
real facilitator.

The simulator's settlement reference is prefixed `sim0x` so no reader can mistake it for a chain
hash, and no explorer URL is ever produced from one.

## 5. Routing: what is in the score, and what is deliberately not

```
score = 0.50 · verified_quality(EWMA)      ← gate verdicts, not self-reported confidence
      + 0.30 · success_rate
      + 0.20 · latency_headroom
      + operator_weight                     ← an operator's nudge, capped small
```

* **Self-reported confidence is not an input.** The misbehaving stub miner advertises 0.99 while
  answering wrong; it wins the first call only because it has no history yet, and never again.
* **Stake is not an input.** Stake buys consensus weight on the chain. It should not buy the right
  to be paid by an outside customer, and a high-stake miner with bad answers sits out.
* **Cold-start distrust.** With fewer than three verified verdicts, a miner whose last verdict is
  below the route floor is excluded outright. One verified failure is enough to remove an unproven
  UID; after three verdicts it is judged on its running average.
* **Circuit breaker.** Three consecutive failures (a dropped call and a failed gate count the same,
  because the buyer experiences both as "no answer") open the breaker for a cooldown. The gateway
  then refuses with `503 no_eligible_miner` rather than sell something it cannot stand behind.

## 6. Module boundaries

| Module | Knows about | Must not know about |
|---|---|---|
| `x402` | headers, atomic units | payments, miners, money |
| `facilitator` | authorizations, balances, nonces | HTTP, subnets |
| `quality` | responses, references, verdicts | payment, routing |
| `router` | UID health, clock | HTTP, money |
| `ledger` | entries, splits | who decided anything |
| `gateway` | the order of the seven steps | sockets, HTML |
| `http_api` | routes, bytes, status codes | business rules |

`gateway.handle_infer` takes no HTTP objects and returns a plain `Outcome`, which is why the whole
money path is testable in process while `http_api` stays thin enough to read in one sitting.

## 7. Determinism

The demo has to produce the same verdicts on every machine so a reviewer can compare output. That
means: no wall-clock in any decision (only in windows and EWMA-free scoring), no randomness in the
fleet (only in nonces, which do not affect verdicts), and stub latencies reported rather than slept.
`simulate_delay` exists for interactive use and is off in the fleet builder.

## 8. Known limits

* The gate is only as good as the subnet's reference computation. `docs/QUALITY-GATE.md` says what
  it cannot catch.
* `HttpJsonMiner` assumes a JSON serving layer; a real axon needs a shim (documented).
* The dashboard polls every 2 s and reads in-memory counters plus the ledger; it is an operator
  convenience, not a time-series store.
* `SimFacilitator` state lives in one JSON file guarded by one lock. That is enough for a demo and
  a single-operator pilot, not for a fleet of gateways sharing a treasury.
