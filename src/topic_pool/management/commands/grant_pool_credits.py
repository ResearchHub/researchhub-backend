import time
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from purchase.models import Balance, RscExchangeRate
from reputation.distributions import Distribution
from reputation.distributor import Distributor
from user.models import User


class Command(BaseCommand):
    help = (
        "Give chosen people funding credits to back questions with. Credits can't "
        "be withdrawn, but can be spent on any research, and can't be taken back."
    )

    def add_arguments(self, parser):
        parser.add_argument("emails", nargs="+")
        parser.add_argument("--usd", required=True, type=Decimal)
        parser.add_argument("--reason", required=True)

    @transaction.atomic
    def handle(self, *args, **options):
        emails = list(dict.fromkeys(options["emails"]))
        if options["usd"] <= 0:
            raise CommandError("--usd must be more than 0")
        users = {user.email: user for user in User.objects.filter(email__in=emails)}
        if missing := [email for email in emails if email not in users]:
            raise CommandError(f"No account for {', '.join(missing)}")

        amount = Decimal(str(RscExchangeRate.usd_to_rsc(float(options["usd"]))))
        for email in emails:
            timestamp = time.time()
            distributor = Distributor(
                Distribution("GIFT_FOR_FUNDING", amount, give_rep=False),
                users[email],
                None,
                timestamp,
                lock_type=Balance.LockType.FUNDING_CREDIT,
            )
            distributor.proof = {"timestamp": timestamp, "reason": options["reason"]}
            distributor.distribute_locked_balance()
        self.stdout.write(
            self.style.SUCCESS(f"Gave {len(emails)} people {amount:.2f} RSC each")
        )
