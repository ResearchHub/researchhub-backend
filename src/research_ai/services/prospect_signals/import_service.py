"""Loading what the prospect signals script wrote before the feature moved
into the app: its leads, the people it added to its watchlist, and its
cursors and seen posts. Loading the same files again changes nothing."""

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from research_ai.models import (
    ProspectLead,
    ProspectQueryCursor,
    ProspectSeenPost,
    ProspectWatchlistAccount,
)
from research_ai.models.prospect import AuthorKind
from research_ai.services.prospect_signals.prospect_service import (
    InvalidHandleError,
    normalized_handle,
)
from research_ai.services.prospect_signals.run_service import lead_fields

logger = logging.getLogger(__name__)

_FOUND_BY = {choice.value for choice in ProspectWatchlistAccount.FoundBy}
_KINDS = {choice.value for choice in AuthorKind}
# What a second import may change in a lead it made: not its status.
_UPDATED_FIELDS = [
    "url",
    "text",
    "context",
    "posted_at",
    "likes",
    "source",
    "author_username",
    "author_name",
    "author_bio",
    "author_followers",
    "author_verified",
    "signal",
    "confidence",
    "research_area",
    "summary",
    "evidence_quote",
    "author_kind",
    "score",
    "found_at",
]


@dataclass
class ImportCounts:
    leads_created: int = 0
    leads_updated: int = 0
    accounts_added: int = 0
    cursors_set: int = 0
    posts_seen: int = 0


class ProspectImportService:
    def run(
        self,
        lead_lines: Iterable[str],
        found: dict | None = None,
        state: dict | None = None,
    ) -> ImportCounts:
        """Load the leads file's lines, the found people (handle -> entry) and
        the state (``{"since": ..., "seen": [...]}``) in one transaction."""
        counts = ImportCounts()
        with transaction.atomic():
            seen = self._leads(lead_lines, counts)
            if found:
                self._found(found, counts)
            if state:
                seen.update(str(post_id) for post_id in state.get("seen") or [])
                self._cursors(state.get("since") or {}, counts)
            before = ProspectSeenPost.objects.count()
            ProspectSeenPost.objects.bulk_create(
                [ProspectSeenPost(post_id=post_id) for post_id in seen],
                ignore_conflicts=True,
            )
            counts.posts_seen = ProspectSeenPost.objects.count() - before
        return counts

    def _leads(self, lines: Iterable[str], counts: ImportCounts) -> set[str]:
        """Create or update the imported leads, never their status nor a
        lead a run found; the post ids."""
        by_post: dict[str, dict] = {}
        for line in lines:
            if line.strip():
                lead = json.loads(line)
                by_post[lead["id"]] = lead
        existing = {
            lead.post_id: lead
            for lead in ProspectLead.objects.filter(post_id__in=list(by_post))
        }
        new, changed = [], []
        for post_id, lead in by_post.items():
            fields = lead_fields(lead)
            fields["found_at"] = _time(lead.get("found_at")) or timezone.now()
            row = existing.get(post_id)
            if row is None:
                new.append(ProspectLead(**fields))
            elif row.run_id is None:
                for name, value in fields.items():
                    setattr(row, name, value)
                changed.append(row)
        ProspectLead.objects.bulk_create(new)
        if changed:
            ProspectLead.objects.bulk_update(changed, _UPDATED_FIELDS)
        counts.leads_created = len(new)
        counts.leads_updated = len(changed)
        return set(by_post)

    def _found(self, found: dict, counts: ImportCounts) -> None:
        """Add the people the script found, in its order, unless their handle
        is known already (removed ones included)."""
        known = {
            handle.lower()
            for handle in ProspectWatchlistAccount.all_objects.values_list(
                "handle", flat=True
            )
        }
        accounts = []
        for raw_handle, entry in found.items():
            try:
                handle = normalized_handle(raw_handle)
            except InvalidHandleError:
                logger.warning("prospect import: skipped a malformed handle")
                continue
            if handle.lower() in known:
                continue
            known.add(handle.lower())
            found_by = entry.get("found_by") or ""
            kind = entry.get("kind") or ""
            accounts.append(
                ProspectWatchlistAccount(
                    handle=handle,
                    name=entry.get("name") or "",
                    followers=entry.get("followers") or 0,
                    kind=kind if kind in _KINDS else "",
                    source=ProspectWatchlistAccount.Source.FOUND,
                    found_by=found_by if found_by in _FOUND_BY else "",
                    why=entry.get("why") or "",
                    post_url=entry.get("post") or "",
                    added_at=_time(entry.get("found_at")) or timezone.now(),
                )
            )
        ProspectWatchlistAccount.objects.bulk_create(accounts)
        counts.accounts_added = len(accounts)

    def _cursors(self, since: dict, counts: ImportCounts) -> None:
        """Keep each query's newest post, the script's or ours."""
        stored = {
            cursor.query_key: cursor
            for cursor in ProspectQueryCursor.objects.filter(query_key__in=list(since))
        }
        for key, cursor in since.items():
            newest_id = str(cursor["id"])
            set_at = datetime.fromtimestamp(cursor["at"], tz=UTC)
            row = stored.get(key)
            if row is not None and int(row.newest_id) >= int(newest_id):
                continue
            ProspectQueryCursor.objects.update_or_create(
                query_key=key, defaults={"newest_id": newest_id, "set_at": set_at}
            )
            counts.cursors_set += 1


def _time(value: str | None) -> datetime | None:
    return parse_datetime(value) if value else None
