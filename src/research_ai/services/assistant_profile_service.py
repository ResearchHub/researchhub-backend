"""Private OpenAlex selection and cached research context for assistant turns."""

import re
from datetime import timedelta
from functools import partial

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.orcid.provider import OrcidProvider
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from orcid.identifiers import normalize_orcid
from research_ai.models import AssistantProfile
from research_ai.services.researcher_profile.agent import run_profile_agent
from research_ai.services.researcher_profile.openalex_tools import author_view
from utils.openalex import OpenAlex, normalize_openalex_id

AUTHOR_ID = re.compile(r"\AA[0-9]{1,31}\Z")
MAX_AUTHOR_PAGE = 1000  # OpenAlex basic paging, ten authors per page.
REFRESH_INTERVAL = timedelta(days=30)
RETRY_INTERVAL = timedelta(hours=6)


def _candidate(record):
    if not record:
        return None
    identifier = normalize_openalex_id(record.get("id")).upper()
    if not AUTHOR_ID.fullmatch(identifier) or not record.get("display_name"):
        return None
    result = author_view(record)
    result["openalex_author_id"] = identifier
    return result


class AuthorNotFoundError(Exception):
    pass


class AssistantProfileService:
    def __init__(self, client=None):
        self.client = client or OpenAlex()

    def orcid_suggestion(self, user):
        # Only the linked account establishes a connected ORCID. A public
        # profile link can be edited independently.
        uid = (
            SocialAccount.objects.filter(user=user, provider=OrcidProvider.id)
            .values_list("uid", flat=True)
            .first()
        )
        _, orcid = normalize_orcid(uid)
        if not orcid or not re.fullmatch(
            r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9Xx]", orcid
        ):
            return None
        candidate = _candidate(self.client.get_author_via_orcid(orcid))
        if candidate:
            _, found = normalize_orcid(candidate["orcid"])
            if found and found.upper() == orcid.upper():
                return candidate
        return None

    def recent_publications(self, identifier):
        # Cache only public titles, never the account-to-author link.
        key = f"assistant:recent-publications:{identifier}"
        titles = cache.get(key)
        if titles is None:
            works, _ = self.client.get_works(
                openalex_author_id=identifier,
                batch_size=3,
                sort="publication_date:desc",
            )
            titles = []
            for work in works:
                title = (work.get("display_name") or work.get("title") or "").strip()
                if title and title not in titles:
                    titles.append(title)
                if len(titles) == 3:
                    break
            cache.set(key, titles, timeout=60 * 60)
        return titles

    def search(self, user, q, page=1, institution_id=None):
        identifier = normalize_openalex_id(q).upper()
        if AUTHOR_ID.fullmatch(identifier):
            candidate = _candidate(self.client.get_author(identifier))
            return {"results": [candidate] if candidate else [], "has_more": False}
        response = self.client.search_authors_via_name(
            q, page=page, institution_id=institution_id
        )
        candidates = [
            candidate
            for record in response.get("results") or []
            if (candidate := _candidate(record))
        ]
        author = getattr(user, "author_profile", None)
        orcid = normalize_orcid(getattr(author, "orcid_id", None))[1]
        known = {
            normalize_openalex_id(i).upper()
            for i in getattr(author, "openalex_ids", [])
        }
        institution = getattr(getattr(author, "university", None), "name", "")

        def rank(candidate):
            return (
                bool(orcid and normalize_orcid(candidate["orcid"])[1] == orcid),
                candidate["openalex_author_id"] in known,
                institution in candidate["institutions"],
            )

        meta = response.get("meta") or {}
        page_size = meta.get("per_page") or 10
        count = meta.get("count")
        more = (
            page * page_size < count
            if count is not None
            else len(candidates) == page_size
        )
        return {
            "results": sorted(candidates, key=rank, reverse=True),
            "has_more": bool(candidates) and more and page < MAX_AUTHOR_PAGE,
        }

    def _author(self, identifier):
        candidate = _candidate(self.client.get_author(identifier))
        if not candidate or candidate["openalex_author_id"] != identifier:
            raise AuthorNotFoundError
        return candidate

    def select(self, user, identifier):
        from research_ai.tasks import refresh_assistant_profile

        if identifier is None:
            AssistantProfile.objects.filter(user=user).delete()
            return None
        current = AssistantProfile.objects.filter(
            user=user, openalex_author_id=identifier
        ).first()
        if current:
            return current.author
        author = self._author(identifier)
        selection, _ = AssistantProfile.objects.update_or_create(
            user=user,
            defaults={
                "openalex_author_id": identifier,
                "author": author,
                "profile": {},
                "refresh_at": timezone.now(),
            },
        )
        # A broker outage must not undo a saved choice. Beat also picks up due rows.
        transaction.on_commit(
            partial(refresh_assistant_profile.delay, selection.pk), robust=True
        )
        return author

    def refresh(self, pk):
        # Claim once, without holding a DB transaction over external calls.
        # A failed or lost task leaves the last good profile available for retry.
        now = timezone.now()
        claim = now + RETRY_INTERVAL
        rows = AssistantProfile.objects.filter(pk=pk)
        if not rows.filter(refresh_at__lte=now).update(refresh_at=claim):
            return
        claimed = rows.filter(refresh_at=claim)
        selection = claimed.first()
        if not selection:
            return
        author = self._author(selection.openalex_author_id)
        profile = run_profile_agent(selected_author=author, oa_client=self.client)
        if profile["resolution"]["openalex_author_id"] != selection.openalex_author_id:
            return
        if selection.profile.get("works") and not profile["works"]:
            return
        claimed.filter(openalex_author_id=selection.openalex_author_id).update(
            author=author, profile=profile, refresh_at=now + REFRESH_INTERVAL
        )
