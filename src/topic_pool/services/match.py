"""How a round's money is split: quadratic funding with two caps.

A question's weight is the square of the sum of its backers' square roots, less
what they gave, so many small pledges beat one big one. ``person_cap`` limits how
much of one person's pledge counts, and ``share_cap`` how much of the round one
question can take.
"""

from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Basis:
    """What a question's weight is worked out from."""

    root_sum: Decimal
    counted_usd: Decimal

    @property
    def weight(self) -> Decimal:
        # A lone backer adds nothing; rounding must not make that negative.
        return max(self.root_sum**2 - self.counted_usd, Decimal(0)).quantize(
            Decimal("0.000001")
        )


def basis_of(pledges_usd: Iterable[Decimal], person_cap: Decimal) -> Basis:
    """``pledges_usd`` holds one total per person."""
    counted = [min(pledge, person_cap) for pledge in pledges_usd]
    return Basis(
        root_sum=sum((pledge.sqrt() for pledge in counted), Decimal(0)),
        counted_usd=sum(counted, Decimal(0)),
    )


def split[Key: Hashable](
    total_usd: Decimal, weights: Mapping[Key, Decimal], share_cap: Decimal
) -> dict[Key, Decimal]:
    """Dollars per question, in whole cents. What the caps leave over is not split.

    A question over the cap gets exactly the cap, and the rest is shared by the
    others in proportion to their weights.
    """
    cap = total_usd * share_cap
    amounts = dict.fromkeys(weights, Decimal(0))
    waiting = {key: weight for key, weight in weights.items() if weight > 0}
    left = total_usd
    while waiting:
        weight_left = sum(waiting.values())
        over = [
            key for key, weight in waiting.items() if left * weight / weight_left > cap
        ]
        if not over:
            for key, weight in waiting.items():
                amounts[key] = left * weight / weight_left
            break
        for key in over:
            amounts[key] = cap
            left -= cap
            del waiting[key]
    return {
        key: amount.quantize(CENT, rounding=ROUND_DOWN)
        for key, amount in amounts.items()
    }
