"""Search-as-you-type over OpenAlex institutions, for the institution filters."""

import logging

import requests

from utils.openalex import OpenAlex, normalize_openalex_id

logger = logging.getLogger(__name__)

MIN_QUERY_CHARS = 2
MAX_RESULTS = 10
_MAX_QUERY_CHARS = 100
_FIELDS = "id,display_name,country_code,type"


class InstitutionSearchError(RuntimeError):
    """OpenAlex did not answer."""


class InstitutionSearchService:
    """``search`` finds institutions by name; ``oa_client`` is injectable."""

    def __init__(self, *, oa_client: OpenAlex | None = None):
        self._oa = oa_client

    def search(self, query: str) -> list[dict]:
        """Up to ``MAX_RESULTS`` institutions matching ``query``, best first.

        Raises ``ValueError`` for a query under ``MIN_QUERY_CHARS``, and
        ``InstitutionSearchError`` when OpenAlex fails.
        """
        query = " ".join(str(query or "").split())[:_MAX_QUERY_CHARS]
        if len(query) < MIN_QUERY_CHARS:
            raise ValueError(f"q must be at least {MIN_QUERY_CHARS} characters")
        client = self._oa or OpenAlex()
        try:
            response = client._get(
                "institutions",
                filters={"search": query, "per-page": MAX_RESULTS, "select": _FIELDS},
            )
        except (requests.RequestException, ValueError) as error:
            logger.info("institution search failed: %s", error)
            raise InstitutionSearchError(str(error)) from error
        results = []
        for item in (response or {}).get("results") or []:
            if not isinstance(item, dict):
                continue
            institution_id = normalize_openalex_id(str(item.get("id") or "")).upper()
            if not institution_id.startswith("I"):
                continue
            results.append(
                {
                    "id": institution_id,
                    "name": str(item.get("display_name") or institution_id),
                    "country": item.get("country_code") or None,
                    "type": item.get("type") or None,
                }
            )
        return results[:MAX_RESULTS]
