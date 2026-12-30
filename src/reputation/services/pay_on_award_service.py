"""
Review bounties the Foundation opens without paying: the automatic review
bounty on a proposal (``ai_peer_review.services.auto_review_bounty``).

The Foundation pays the full amount and its fees at the first award. A bounty
that closes unpaid refunds nothing, since nobody paid into it.

A paid bounty has its creator's debit row in ``Balance``; an unpaid one has
none, so no field marks it.
"""

from django.contrib.contenttypes.models import ContentType

from purchase.models import Balance
from reputation.models import Bounty, BountyFee
from reputation.utils import calculate_bounty_fees, deduct_bounty_fees
from user.models import User


def is_unpaid(bounty: Bounty) -> bool:
    if bounty.parent_id is not None or bounty.bounty_type != Bounty.Type.REVIEW:
        return False
    if not User.is_rh_community_account(bounty.created_by):
        return False
    return not Balance.objects.filter(
        user_id=bounty.created_by_id,
        content_type=ContentType.objects.get_for_model(Bounty),
        object_id=bounty.id,
    ).exists()


def pay_unpaid_bounty(bounty: Bounty) -> bool:
    """
    Charge the Foundation the bounty's amount and fees. False, with nothing
    charged, when its balance is short. Call inside the award's transaction.
    """
    funder = User.objects.select_for_update().get(pk=bounty.created_by_id)
    fee_amount, rh_fee, dao_fee, current_bounty_fee = calculate_bounty_fees(
        bounty.amount
    )
    if funder.get_balance() < bounty.amount + fee_amount:
        return False
    deduct_bounty_fees(funder, fee_amount, rh_fee, dao_fee, current_bounty_fee)
    Balance.objects.create(
        user=funder,
        content_type=ContentType.objects.get_for_model(BountyFee),
        object_id=current_bounty_fee.id,
        amount=f"-{fee_amount.to_eng_string()}",
    )
    Balance.objects.create(
        user=funder,
        content_type=ContentType.objects.get_for_model(Bounty),
        object_id=bounty.id,
        amount=f"-{bounty.amount.to_eng_string()}",
    )
    return True
