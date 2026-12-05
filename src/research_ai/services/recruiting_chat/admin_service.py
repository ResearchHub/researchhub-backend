"""Scientist Finder accounts and hand grants, for moderators and hub editors.

- **Accounts**: everyone who opened a recruiting chat or ever had a pass, most
  recently active first, with their searches and how they get access
  (``access``): ``staff`` (moderators, editors, staff), ``subscription``,
  ``pass`` (a pass covering now that is not a subscription's), or ``free``.
- **Granting**: by account id, or by email. An email with no account leaves a
  ``RecruitingPassInvite`` that becomes the pass when someone verifies that
  email (``RecruitingPassService.claim_invites``).
- **Revoking** ends an account's hand grants now; a subscription is cancelled
  in Stripe instead. An unclaimed invite is withdrawn by deleting it.
"""

from dataclasses import dataclass

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import (
    Count,
    DateTimeField,
    Exists,
    OuterRef,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    RecruitingPass,
    RecruitingPassInvite,
)
from research_ai.services.recruiting_chat.limits import RECRUITING_WORKFLOW
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.services.usage_budget import resolve_ai_tier

PAGE_SIZE = 50
MAX_GRANT_DAYS = 365


class AmbiguousEmailError(ValueError):
    """More than one account has the email."""

    def __init__(self, email: str, user_ids: list[int]):
        super().__init__(f"{email} matches several accounts ({user_ids})")
        self.user_ids = user_ids


@dataclass(frozen=True)
class GrantResult:
    """What a grant did: a pass for an account, or an invite left for an email."""

    recruiting_pass: RecruitingPass | None = None
    invite: RecruitingPassInvite | None = None


def _display_name(user) -> str:
    return f"{user.first_name} {user.last_name}".strip() if user else ""


class RecruitingAdminService:
    """Lists Scientist Finder accounts and grants and revokes passes by hand."""

    def __init__(self, *, pass_service: RecruitingPassService | None = None):
        self.passes = pass_service or RecruitingPassService()

    # -- reads ----------------------------------------------------------------

    def accounts(self, *, query: str = "", page: int = 1) -> dict:
        """One page of accounts, as ``{count, page, page_size, results}``."""
        users = self._annotated_accounts()
        query = query.strip()
        if query:
            users = users.filter(
                Q(email__icontains=query)
                | Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
            )
        paginator = Paginator(users, PAGE_SIZE)
        page_obj = paginator.get_page(page)
        return {
            "count": paginator.count,
            "page": page_obj.number,
            "page_size": PAGE_SIZE,
            "results": [self._row(user) for user in page_obj.object_list],
        }

    def account(self, user) -> dict:
        """One account's row, with the same activity figures as the list."""
        annotated = self._annotated_accounts().filter(pk=user.pk).first()
        return self._row(annotated or user)

    @staticmethod
    def _annotated_accounts():
        user_model = get_user_model()
        chats = AgentConversation.objects.filter(
            user=OuterRef("pk"), workflow=RECRUITING_WORKFLOW
        )
        searches = (
            AgentConversation.objects.filter(
                user=OuterRef("pk"),
                workflow=RECRUITING_WORKFLOW,
                chat_messages__role=AgentConversationMessage.Role.USER,
            )
            .values("user")
            .annotate(total=Count("id", distinct=True))
            .values("total")
        )
        return (
            user_model.objects.filter(
                Exists(chats)
                | Exists(RecruitingPass.objects.filter(user=OuterRef("pk")))
            )
            .annotate(
                searches=Coalesce(Subquery(searches), Value(0)),
                first_seen_at=Subquery(
                    chats.order_by("created_date").values("created_date")[:1]
                ),
                last_active_at=Subquery(
                    chats.order_by("-updated_date").values("updated_date")[:1]
                ),
            )
            .annotate(
                activity=Coalesce(
                    "last_active_at", "date_joined", output_field=DateTimeField()
                )
            )
            .select_related("author_profile")
            .order_by("-activity", "-id")
        )

    def _row(self, user) -> dict:
        cover_until = self.passes.active_until(user)
        subscription = self.passes.subscription(user)
        elevated = resolve_ai_tier(user).name == "privileged"
        if elevated:
            access = "staff"
        elif subscription is not None and cover_until is not None:
            access = "subscription"
        elif cover_until is not None:
            access = "pass"
        else:
            access = "free"
        last_grant = (
            RecruitingPass.objects.filter(
                user=user, source=RecruitingPass.Source.MANUAL
            )
            .select_related("granted_by")
            .order_by("-id")
            .first()
        )
        return {
            "id": user.pk,
            "name": _display_name(user),
            "author_id": getattr(getattr(user, "author_profile", None), "pk", None),
            "email": user.email,
            "date_joined": user.date_joined,
            "first_seen_at": getattr(user, "first_seen_at", None),
            "last_active_at": getattr(user, "last_active_at", None),
            "searches": getattr(user, "searches", 0),
            "access": access,
            "pass_expires_at": cover_until,
            "has_hand_grant": self._has_live_hand_grant(user),
            "last_granted_by": _display_name(last_grant.granted_by)
            if last_grant and last_grant.granted_by
            else None,
        }

    def invites(self) -> list[RecruitingPassInvite]:
        """Invites nobody has claimed yet, newest first."""
        return list(
            RecruitingPassInvite.objects.filter(claimed_at__isnull=True)
            .select_related("created_by")
            .order_by("-id")
        )

    @staticmethod
    def invite_row(invite: RecruitingPassInvite) -> dict:
        return {
            "id": invite.pk,
            "email": invite.email,
            "days": invite.days,
            "created_date": invite.created_date,
            "created_by": _display_name(invite.created_by) or None,
        }

    def accounts_for_email(self, email: str) -> list:
        """Accounts whose email, or a verified address, is ``email``."""
        email = email.strip().lower()
        verified_owners = EmailAddress.objects.filter(
            email__iexact=email, verified=True
        ).values("user_id")
        return list(
            get_user_model()
            .objects.filter(Q(email__iexact=email) | Q(pk__in=verified_owners))
            .distinct()
            .order_by("pk")
        )

    # -- writes -----------------------------------------------------------------

    def grant(self, *, days: int, by, user=None, email: str = "") -> GrantResult:
        """Grant ``user``, or the account with ``email``, a pass of ``days``.

        With an email no account has, leaves an invite instead. Raises
        ``AmbiguousEmailError`` when several accounts have the email.
        """
        if user is None:
            matches = self.accounts_for_email(email)
            if len(matches) > 1:
                raise AmbiguousEmailError(email, [match.pk for match in matches])
            if not matches:
                invite = self.passes.invite(email, days=days, created_by=by)
                return GrantResult(invite=invite)
            user = matches[0]
        recruiting_pass = self.passes.grant_manual(user, days=days, granted_by=by)
        return GrantResult(recruiting_pass=recruiting_pass)

    def revoke(self, user) -> int:
        """End ``user``'s hand grants now; how many passes it changed."""
        return self.passes.revoke_manual(user)

    @staticmethod
    def withdraw_invite(invite_id: int) -> bool:
        """Delete an unclaimed invite; whether there was one."""
        deleted, _ = RecruitingPassInvite.objects.filter(
            pk=invite_id, claimed_at__isnull=True
        ).delete()
        return bool(deleted)

    def _has_live_hand_grant(self, user) -> bool:
        return RecruitingPass.objects.filter(
            user=user,
            source=RecruitingPass.Source.MANUAL,
            expires_at__gt=timezone.now(),
        ).exists()
