from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from topic_pool.models import PoolRound
from topic_pool.services.commitment_service import FORMAT, commit_to_round


class Command(BaseCommand):
    help = "Promise money to a pool's open round, paid in RSC when it closes."

    def add_arguments(self, parser):
        parser.add_argument("slug", help="The pool")
        parser.add_argument("commitments", nargs="+", metavar=FORMAT)

    @transaction.atomic
    def handle(self, *args, **options):
        pool_round = PoolRound.objects.filter(
            topic_pool__slug=options["slug"], status=PoolRound.Status.OPEN
        ).first()
        if pool_round is None:
            raise CommandError(f"{options['slug']} has no open round")
        try:
            for text in options["commitments"]:
                commitment = commit_to_round(pool_round, text)
                self.stdout.write(self.style.SUCCESS(f"Added {commitment}"))
        except ValueError as error:
            raise CommandError(str(error)) from error
