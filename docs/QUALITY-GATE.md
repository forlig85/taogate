# The quality gate

## Why a gate at all

Emission rewards a miner for agreeing with the consensus of its peers. A paying customer wants a
different thing: **the right answer to this question**, and no charge when it is not. Without a gate,
per-call pricing turns every confident miner into a paid random number generator, and the first bad
answer kills the marketplace.

The gate returns a single number in `[0, 1]` and hands it to two thresholds.

| Threshold | Default | Effect |
|---|---|---|
| `pay_min` | 0.75 | below it the call is **not settled**; the buyer keeps the money |
| `route_min` | 0.60 | below it the miner **stops receiving traffic** |

## The five checks

| Check | Weight | Scored 1.0 when | Reasons emitted |
|---|---|---|---|
| `schema` | 0.20 | answer is non-empty, ≤ 4000 chars, confidence is a probability | `empty_answer`, `answer_too_long`, `confidence_not_a_probability` |
| `verifiable` | 0.45 | normalised answer equals the subnet's reference answer | `answer_mismatch: expected …` |
| `echo` | 0.10 | the answer is not the question (or a >80 % restatement of it) | `echoed_prompt`, `restated_prompt` |
| `latency` | 0.15 | inside the subnet's latency budget; decays linearly to 0 at 2× budget | `over_latency_budget: …` |
| `repeat` | 0.10 | the answer hash has not been used for a *different* prompt by this UID | `reused_answer_for_new_prompt` |

`score = Σ(weight × value) / Σ(weight of applicable checks)`. A check that does not apply is dropped
from the denominator, not scored as zero — so a subnet without a reference computation can still
reach 1.0 on the remaining four, and the documentation says that guarantee is weaker.

Normalisation (`normalize_answer`) lower-cases, collapses whitespace, strips quotes and trailing
punctuation, and canonicalises numbers, so `"395.0"`, `" 395 "` and `395` are the same answer while
`"3 9 5"` is not.

### Two deliberate asymmetries

* **An empty answer scores 0, whatever else it passes.** Being fast and novel is not an answer.
* **Latency alone cannot sink a verifiably correct answer.** A miner that is right but 2× over
  budget keeps the sale (score 0.85) and loses *traffic* instead, because slowness is a routing
  signal and correctness is a payment signal. Mixing them would let a slow network stop a correct
  vendor from being paid.

## Worked example

Subnet 19, prompt `17*23+4`, reference `395`:

| Miner | Answer | schema | verifiable | echo | latency | repeat | score | outcome |
|---|---|---|---|---|---|---|---|---|
| good | `395` | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | **1.00** | sold, paid |
| confident liar | `396` | 1.0 | 0.0 | 1.0 | 1.0 | 1.0 | **0.55** | refused, unpaid, demoted |
| parrot | `17*23+4` | 1.0 | 0.0 | 0.0 | 1.0 | 1.0 | **0.45** | refused |
| slow but right | `395` @ 1400 ms | 1.0 | 1.0 | 1.0 | 0.25 | 1.0 | **0.89** | sold, ranked lower |

The `.55` liar is the case that matters: confident, well-formed, fast, and wrong. It is only
catchable because the subnet can define what "right" means.

## Adding a policy for your subnet

A gate check is any callable `CheckContext → CheckResult`. Register your own set:

```python
from taogate.quality import CheckContext, CheckResult, QualityGate

def citation_check(context: CheckContext) -> CheckResult:
    """Answers must cite a source id this subnet can resolve."""
    cited = context.response.raw.get("sources", [])
    if not cited:
        return CheckResult("citation", 0.15, 0.0, "no_sources_cited")
    return CheckResult("citation", 0.15, 1.0)

gate = QualityGate(pay_min=0.75, checks=[...default checks..., citation_check])
```

Attach it to the gateway (`Gateway(config, gate=gate)`) and the threshold applies to every call on
every subnet it serves. Per-subnet thresholds are the next step in the roadmap (checkpoint 2).

## Blind spots, stated

* **Open-ended generation.** With no reference computation, `verifiable` drops out and a fluent
  wrong answer can score 1.0 on the other four. Such subnets should supply their own policy —
  retrieval overlap, unit tests for code, schema + refusal checks — or accept a weaker gate.
* **Subtle wrongness.** `value + 1` is caught; an answer that is right for the wrong reason is not.
* **Collusion across UIDs.** The `repeat` check is per UID. Two UIDs sharing one cache would need a
  cross-UID fingerprint, which is on the roadmap.
* **Adversarial timing.** A miner can stay just inside the latency budget forever; that is fine,
  latency is not a correctness proxy.
