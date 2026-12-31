# Proofs

[Lean](https://lean-lang.org) proofs about small, pure pieces of money
arithmetic in the backend.

Lean does not read the Python. Each piece has three parts:

1. A model of the Python function in Lean, with the proofs about it.
2. Test cases computed by that model and committed as JSON.
3. A backend test that runs the Python function on those cases.

The proofs hold for every input. The link to the Python is only as good as the
test cases, so keep the Python function close to its model. Queries, locking
and anything else outside the function are not covered.

## Bounty refunds

- Model and proofs: `BountyRefund.lean`
- Test cases: `BountyRefundVectors.lean`, written to
  `src/reputation/tests/data/bounty_refund_vectors.json`
- Python: `split_refund_units` in
  `src/reputation/services/bounty_refund_service.py`

| Theorem | What it says |
| --- | --- |
| `total_split_le` | Refunds never add up to more than the escrow holds. |
| `refund_le_contributed` | Nobody gets back more than they put in. |
| `full_refund` | If nothing was paid out, everyone gets back exactly what they put in. |
| `rounding_loss` | Rounding leaves less than 1e-10 RSC per funder in escrow. |
| `funders_split` | Every funder is in the split, and nobody else is. |
| `nodup_split` | Each funder appears once. |

## Working on them

Install [elan](https://github.com/leanprover/elan), which fetches the version
in `lean-toolchain`. From this folder:

```bash
# Check the proofs
lake build --wfail

# Regenerate the test cases after changing the model
lake exe bounty_refund_vectors > ../src/reputation/tests/data/bounty_refund_vectors.json
```

To change how refunds are split, change the model first, fix the proofs,
regenerate the test cases, then change the Python until its test passes. The
backend tests do not need Lean. The `Proofs` workflow checks the proofs and that
the committed test cases are up to date.
