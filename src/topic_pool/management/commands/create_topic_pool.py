from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from hub.models import Hub
from topic_pool.services.commitment_service import FORMAT, commit_to_round
from topic_pool.services.topic_pool_service import TopicPoolService


class Command(BaseCommand):
    help = (
        "Open a funding pool for a topic, with its first round. "
        "It stays hidden from everyone but moderators unless --public is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("slug")
        parser.add_argument("name")
        parser.add_argument("--tagline", default="")
        parser.add_argument("--about", default="")
        parser.add_argument("--image-url", default="")
        parser.add_argument("--hub", help="Slug of the hub whose RFPs are shown")
        parser.add_argument("--opens", required=True, type=date.fromisoformat)
        parser.add_argument("--closes", required=True, type=date.fromisoformat)
        parser.add_argument("--public", action="store_true")
        parser.add_argument(
            "--commit",
            action="append",
            default=[],
            metavar=FORMAT,
            help="Money promised to the round, taken from EMAIL's RSC when it "
            "closes. KIND is PARTNER or RESEARCHHUB. Can be repeated.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        hub = None
        if options["hub"]:
            hub = Hub.objects.filter(slug=options["hub"]).first()
            if hub is None:
                raise CommandError(f"No hub {options['hub']}")
        try:
            pool = TopicPoolService().create_pool(
                slug=options["slug"],
                name=options["name"],
                tagline=options["tagline"],
                about=options["about"],
                image_url=options["image_url"],
                hub=hub,
                is_public=options["public"],
                opens_on=options["opens"],
                closes_on=options["closes"],
            )
        except ValueError as error:
            raise CommandError(str(error)) from error

        pool_round = pool.rounds.get()
        try:
            for commitment in options["commit"]:
                commit_to_round(pool_round, commitment)
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(self.style.SUCCESS(f"Opened {pool.name} ({pool.slug})"))
