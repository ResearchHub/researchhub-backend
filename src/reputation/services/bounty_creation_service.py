from django.contrib.contenttypes.models import ContentType
from django.db import connection

from reputation.models import Bounty


def lock_item_for_new_bounty(item_content_type: str, item_object_id) -> bool:
    """
    Whether a bounty can be opened on the item: False if it already has one that
    is open or in assessment.

    Call inside the transaction that creates the bounty. It holds a per-item lock
    until that ends, so that simultaneous requests cannot all find no open bounty
    and each create one.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [f"reputation.bounty:{item_content_type}:{int(item_object_id)}"],
        )
    return not Bounty.objects.filter(
        status__in=(Bounty.OPEN, Bounty.ASSESSMENT),
        item_content_type=ContentType.objects.get(model=item_content_type),
        item_object_id=item_object_id,
    ).exists()
