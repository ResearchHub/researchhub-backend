"""
How what is left in a bounty's escrow is split between its funders.

``split_refund_units`` has a formal model in ``proofs/BountyRefund.lean``, which
proves that refunds never add up to more than the escrow holds and that nobody
gets back more than they put in. Change the two together: see
``proofs/README.md``.
"""

from collections.abc import Iterable
from decimal import Decimal

# Matches the decimal_places of Escrow.amount_holding
REFUND_DECIMAL_PLACES = 10


def split_refund(
    remaining: Decimal, contributions: Iterable[tuple[int | None, Decimal]]
) -> dict[int | None, Decimal]:
    """
    Split ``remaining`` between funders in proportion to what each put in.

    ``contributions`` are (user id, amount) pairs, and a user may have several.
    The id is None for an amount nobody paid in, which gets a share of its own.
    Shares are rounded down to the escrow's precision.
    """
    refunds = split_refund_units(
        _to_units(remaining),
        [(user_id, _to_units(amount)) for user_id, amount in contributions],
    )
    return {
        user_id: Decimal(units).scaleb(-REFUND_DECIMAL_PLACES)
        for user_id, units in refunds.items()
    }


def split_refund_units(
    remaining: int, contributions: list[tuple[int | None, int]]
) -> dict[int | None, int]:
    """``split_refund`` in whole units of the escrow's precision."""
    contributed: dict[int | None, int] = {}
    for user_id, amount in contributions:
        contributed[user_id] = contributed.get(user_id, 0) + amount

    paid_in = sum(contributed.values())
    if paid_in == 0:
        return dict.fromkeys(contributed, 0)

    pool = min(remaining, paid_in)
    return {
        user_id: pool * amount // paid_in for user_id, amount in contributed.items()
    }


def _to_units(amount: Decimal) -> int:
    return int(Decimal(amount).scaleb(REFUND_DECIMAL_PLACES))
