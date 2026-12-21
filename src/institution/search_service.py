"""Search-as-you-type over OpenAlex institutions, for the institution filters.

OpenAlex's ``/institutions?search=`` matches whole words only, so a name
typed halfway ("Glaxo", "Heidel") finds nothing. ``search`` asks the
type-ahead endpoint (``/autocomplete/institutions``), which matches prefixes,
and falls back to ``search=`` when it has nothing (it misses some multi-word
queries). Autocomplete hits carry no country or type, so one batched
``/institutions`` request fills those in, keeping autocomplete's order; if it
fails, the hits go out with ``country`` and ``type`` null.
"""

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


def _bare(value: object) -> str:
    bare = normalize_openalex_id(str(value or "")).upper()
    return bare if bare.startswith("I") and bare[1:].isdigit() else ""


def _result(institution_id: str, item: dict, details: dict | None = None) -> dict:
    details = details or {}
    return {
        "id": institution_id,
        "name": str(
            item.get("display_name") or details.get("display_name") or institution_id
        ),
        "country": details.get("country_code") or None,
        "type": details.get("type") or None,
    }


class InstitutionSearchService:
    """``search`` finds institutions by name; ``oa_client`` is injectable."""

    def __init__(self, *, oa_client: OpenAlex | None = None):
        self._oa = oa_client

    def search(self, query: str) -> list[dict]:
        """Up to ``MAX_RESULTS`` institutions matching ``query``, best first.

        Raises ``ValueError`` for a query under ``MIN_QUERY_CHARS``, and
        ``InstitutionSearchError`` when OpenAlex fails both ways.
        """
        query = " ".join(str(query or "").split())[:_MAX_QUERY_CHARS]
        if len(query) < MIN_QUERY_CHARS:
            raise ValueError(f"q must be at least {MIN_QUERY_CHARS} characters")
        client = self._oa or OpenAlex()
        hits = self._autocomplete(client, query)
        if hits:
            return self._with_details(client, hits)
        try:
            response = client._get(
                "institutions",
                filters={"search": query, "per-page": MAX_RESULTS, "select": _FIELDS},
            )
        except (requests.RequestException, ValueError) as error:
            logger.info("institution search failed: %s", error)
            if hits is None:
                raise InstitutionSearchError(str(error)) from error
            return []
        items = [
            item
            for item in (response or {}).get("results") or []
            if isinstance(item, dict) and _bare(item.get("id"))
        ]
        return [_result(_bare(item["id"]), item, item) for item in items][:MAX_RESULTS]

    @staticmethod
    def _autocomplete(client, query: str) -> list[tuple[str, dict]] | None:
        """Prefix matches as ``(id, item)``; ``None`` when the request failed."""
        try:
            response = client._get("autocomplete/institutions", filters={"q": query})
        except (requests.RequestException, ValueError) as error:
            logger.info("institution autocomplete failed: %s", error)
            return None
        hits: dict[str, dict] = {}
        for item in (response or {}).get("results") or []:
            if not isinstance(item, dict):
                continue
            if item.get("entity_type") not in (None, "institution"):
                continue
            institution_id = _bare(item.get("id"))
            if institution_id:
                hits.setdefault(institution_id, item)
        return list(hits.items())[:MAX_RESULTS]

    @staticmethod
    def _with_details(client, hits: list[tuple[str, dict]]) -> list[dict]:
        """``hits`` in their order, with country and type when OpenAlex has them."""
        ids = [institution_id for institution_id, _item in hits]
        details: dict[str, dict] = {}
        try:
            response = client._get(
                "institutions",
                filters={
                    "filter": "openalex:" + "|".join(ids),
                    "per-page": len(ids),
                    "select": _FIELDS,
                },
            )
            for item in (response or {}).get("results") or []:
                if isinstance(item, dict) and (institution_id := _bare(item.get("id"))):
                    details[institution_id] = item
        except (requests.RequestException, ValueError) as error:
            logger.info("institution details failed: %s", error)
        return [
            _result(institution_id, item, details.get(institution_id))
            for institution_id, item in hits
        ]
