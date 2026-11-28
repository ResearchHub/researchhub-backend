from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from reputation.services.staking_yield_prepayment_service import (
    StakingYieldPrepaymentError,
    StakingYieldPrepaymentService,
)


class Command(BaseCommand):
    help = (
        "Pay a user's staking yield ahead of time. Daily yield then draws the "
        "prepayment down instead of paying out, until it is used up. Prints "
        "the estimate only unless --confirm is passed."
    )

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, required=True)
        parser.add_argument(
            "--days",
            type=int,
            default=90,
            help="Days of yield to estimate and prepay (default 90).",
        )
        parser.add_argument(
            "--amount",
            type=str,
            help="Prepay this RSC amount instead of the estimate.",
        )
        parser.add_argument("--note", type=str, default="")
        parser.add_argument(
            "--confirm",
            action="store_true",
            help="Actually pay. Without it, only the estimate is printed.",
        )

    def handle(self, *args, **options):
        User = get_user_model()  # noqa: N806
        try:
            user = User.objects.get(pk=options["user_id"])
        except User.DoesNotExist as exc:
            raise CommandError(f"User {options['user_id']} not found") from exc

        try:
            estimate = StakingYieldPrepaymentService.estimate_yield(
                user, options["days"]
            )
            self.stdout.write(
                f"Estimated yield for user {user.pk} over {options['days']} "
                f"days: {estimate} RSC"
            )

            if options["amount"] is not None:
                try:
                    amount = Decimal(options["amount"])
                except InvalidOperation as exc:
                    raise CommandError("--amount must be a number") from exc
            else:
                amount = estimate

            if not options["confirm"]:
                self.stdout.write(
                    f"Dry run: would prepay {amount} RSC. Pass --confirm to pay."
                )
                return

            prepayment = StakingYieldPrepaymentService.create_prepayment(
                user, amount, note=options["note"]
            )
        except StakingYieldPrepaymentError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Prepaid {prepayment.amount} RSC to user {user.pk} "
                f"(prepayment {prepayment.pk}, "
                f"distribution {prepayment.distribution_id})."
            )
        )
