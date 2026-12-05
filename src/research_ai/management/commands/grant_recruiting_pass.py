"""Grant someone the Scientist Finder pass by hand, with or without an account.

python manage.py grant_recruiting_pass someone@example.com            # dry run
python manage.py grant_recruiting_pass someone@example.com --days 14 --confirm

With an account whose email matches, the pass starts now (or where the current
cover ends). Without one, an invite waits and becomes the pass when an account
verifies that email, by confirming it or signing up with Google.
"""

from django.core.management.base import BaseCommand, CommandError

from research_ai.models import RecruitingPassInvite
from research_ai.services.recruiting_chat.admin_service import (
    RecruitingAdminService,
)
from research_ai.services.recruiting_chat.pass_service import (
    MANUAL_PASS_DAYS,
    RecruitingPassService,
)


class Command(BaseCommand):
    help = "Grant the Scientist Finder pass by email, now or once they sign up."

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument(
            "--days",
            type=int,
            default=MANUAL_PASS_DAYS,
            help=f"Length of the pass (default {MANUAL_PASS_DAYS}).",
        )
        parser.add_argument(
            "--confirm", action="store_true", help="Grant; without it, a dry run."
        )

    def handle(self, *args, **options):
        email = options["email"].strip().lower()
        days = options["days"]
        if days < 1:
            raise CommandError("--days must be at least 1")
        service = RecruitingPassService()
        users = RecruitingAdminService(pass_service=service).accounts_for_email(email)
        if len(users) > 1:
            ids = ", ".join(str(user.pk) for user in users)
            raise CommandError(f"{email} matches several accounts ({ids})")

        if users:
            user = users[0]
            self.stdout.write(
                f"account {user.pk} ({user.email}), pass cover until "
                f"{service.active_until(user) or 'none'}"
            )
            if not options["confirm"]:
                self.stdout.write(f"dry run: would grant {days} days now")
                return
            granted = service.grant_manual(user, days=days)
            self.stdout.write(
                f"granted pass {granted.id}: "
                f"{granted.starts_at} to {granted.expires_at}"
            )
            return

        waiting = RecruitingPassInvite.objects.filter(
            email=email, claimed_at__isnull=True
        ).count()
        self.stdout.write(
            f"no account for {email}; {waiting} invite(s) already waiting"
        )
        if not options["confirm"]:
            self.stdout.write(f"dry run: would leave an invite for {days} days")
            return
        invite = service.invite(email, days=days)
        self.stdout.write(
            f"invite {invite.id} left: {days} days from when they sign up "
            f"(delete the invite to withdraw it)"
        )
