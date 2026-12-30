"""Search OpenAlex and manage an authenticated account’s researcher identity."""

import re

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.orcid.provider import OrcidProvider
from django.core.cache import cache
from django.db import transaction

from orcid.identifiers import normalize_orcid
from user.models import ResearcherProfile, User
from utils.openalex import OpenAlex, author_view, normalize_openalex_id

AUTHOR_ID = re.compile(r"\AA\d{1,31}\Z", re.ASCII)
MAX_AUTHOR_PAGE = 1000  # OpenAlex basic paging, ten authors per page.
# OpenAlex can split one person across records; an account may select several.
MAX_SELECTED_AUTHORS = 10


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


class SelectionConflictError(Exception):
    """The account changed while a picker was open."""


class SelectionLimitError(Exception):
    pass


class ResearcherProfileService:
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
            r"\d{4}-\d{4}-\d{4}-\d{3}[\dXx]", orcid, re.ASCII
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
        key = f"user:recent-publications:{identifier}"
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

    def fetch_author(self, identifier):
        """The current record for ``identifier``.

        OpenAlex answers an ID it has merged away with the record it was merged
        into, so the result can carry a different ID.
        """
        candidate = _candidate(self.client.get_author(identifier))
        if not candidate:
            raise AuthorNotFoundError
        return candidate

    def fetch_authors(self, identifiers):
        """The current records for ``identifiers`` in order, each once."""
        authors = {}
        for identifier in identifiers:
            author = self.fetch_author(identifier)
            authors.setdefault(author["openalex_author_id"], author)
        return list(authors.values())

    def select(self, user, identifiers, *, append=False, expected_ids=None):
        """Append suggestions or replace a selection the user has reviewed.

        Resolve new records before locking. Re-read the current selection under
        the account lock, including when there is no profile row to lock yet.
        """
        if not append:
            current = ResearcherProfile.objects.filter(
                user=user, openalex_author_ids=identifiers
            ).first()
            if current:
                return current.authors
        resolved = self.fetch_authors(identifiers)
        return self.apply_resolved(
            user, resolved, append=append, expected_ids=expected_ids
        )

    def apply_resolved(
        self, user, resolved, *, append, expected_ids=None, remove_ids=()
    ):
        """Apply server-resolved additions and explicit removals without network I/O."""
        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            current = (
                ResearcherProfile.objects.select_for_update().filter(user=user).first()
            )
            current_ids = current.openalex_author_ids if current else []
            if expected_ids is not None and expected_ids != current_ids:
                raise SelectionConflictError

            # Preserve existing order and primary, even if another tab added
            # records while OpenAlex was answering.
            records = (
                dict(zip(current_ids, current.authors, strict=True))
                if append and current
                else {}
            )
            for identifier in remove_ids:
                records.pop(identifier, None)
            for author in resolved:
                records.setdefault(author["openalex_author_id"], author)
            if len(records) > MAX_SELECTED_AUTHORS:
                raise SelectionLimitError
            if list(records) == current_ids:
                return current.authors if current else []
            if not records:
                current.delete()
                return []
            selection = current or ResearcherProfile(user=user)
            selection.openalex_author_ids = list(records)
            selection.authors = list(records.values())
            selection.save()
            return selection.authors
