from decimal import Decimal

from topic_pool.models import PoolRound, RoundCommitment
from user.models import User


def commit_to_round(pool_round: PoolRound, text: str) -> RoundCommitment:
    """Promise money to a round from ``KIND|LABEL|USD|EMAIL``.

    Raises ValueError when the text can't be read or names nobody.
    """
    try:
        kind, label, usd, email = text.split("|")
        amount = Decimal(usd)
    except (ValueError, ArithmeticError) as error:
        raise ValueError(f"Can't read {text!r}, expected {FORMAT}") from error
    if kind not in RoundCommitment.Kind.values or not amount.is_finite() or amount <= 0:
        raise ValueError(f"Can't read {text!r}, expected {FORMAT}")
    giver = User.objects.filter(email=email).first()
    if giver is None:
        raise ValueError(f"No user {email}")
    return RoundCommitment.objects.create(
        round=pool_round, kind=kind, label=label, amount_usd=amount, giver=giver
    )


FORMAT = "KIND|LABEL|USD|EMAIL"
