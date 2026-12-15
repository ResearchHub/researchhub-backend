"""OpenAlex tool layer for the researcher-profile agent.

The agent owns *judgment* (which author is the expert, which works are worth
citing); these tools own *ground truth*. Every tool returns data read straight
from OpenAlex, so the agent can only select from real records -- it never
invents an author id, a DOI, or a PDF link.

``OpenAlexToolset`` builds neutral core ``Tool`` objects (the
``Tool``/``Toolset`` abstraction) rather than provider-specific Converse specs.
``build_tools()`` returns the list of ``Tool``s; ``as_toolset()`` wraps them in a
core ``Toolset`` ready to hand to an ``Agent``.

The toolset also retains the full ground-truth record of every work it lists,
keyed by ``source_url`` (``returned_works``). The agent materializes the
final profile from these records so a hallucinated citation cannot survive.
"""

import logging
import re
from collections.abc import Callable

import requests

from research_ai.services.agent import Tool, Toolset
from research_ai.services.passage_search import relevant_passages
from research_ai.services.pdf_text import (
    extract_text_from_pdf_bytes,
    get_pdf_bytes_from_url,
)
from utils.openalex import (
    OpenAlex,
    Work,
    author_institution_names,
    normalize_openalex_id,
)

logger = logging.getLogger(__name__)

# Terminal tool the model calls once to hand back the finished profile.
SUBMIT_PROFILE = "submit_profile"

# The proposal agent's profile-scoped full-text tool name. Kept here as the
# shared composition constant; OpenAlex discovery exposes focused passage search.
GET_WORK_FULLTEXT = "get_work_fulltext"
GET_WORK_ABSTRACT = "get_work_abstract"
SEARCH_WORK_FULLTEXT = "search_work_fulltext"

_MAX_AUTHOR_CANDIDATES = 10  # author search results surfaced to the model
_MAX_ALTERNATIVES = 5
_MAX_INSTITUTIONS = 5
_MAX_TOPICS = 8
_MAX_WORKS_PER_CALL = 50  # ceiling on a single get_author_works fetch
_MAX_FULLTEXT_FETCHES = 6  # per-run ceiling on full-text reads
_MAX_FULLTEXT_SOURCE_CHARS = 120000
_MAX_PASSAGES = 5
_MAX_FULLTEXT_QUERY_CHARS = 500
_MAX_CARD_AUTHORS = 3  # authors named per work; author_count covers the rest
_LIST_AUTHORSHIPS_CAP = 100  # OpenAlex list responses truncate authorships here

_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.|www\.)?doi\.org/|doi:)", re.IGNORECASE)
_OPENALEX_WORK_ID = re.compile(r"W\d+", re.IGNORECASE)
_UNKNOWN_WORK_ERROR = (
    "No OpenAlex work matches this source_url; pass the work's DOI or "
    "OpenAlex work URL."
)


def _institution_names(record: dict) -> list[str]:
    """Distinct institution display names for an author, most recent first."""
    names: list[str] = []
    for institution in author_institution_names(record):
        name = institution.strip()
        if name and name not in names:
            names.append(name)
        if len(names) >= _MAX_INSTITUTIONS:
            break
    return names


def author_view(record: dict) -> dict:
    """Compact, model-friendly projection of an OpenAlex author entity."""
    topics = [
        (topic.get("display_name") or "").strip()
        for topic in (record.get("topics") or [])
    ]
    return {
        "openalex_author_id": record.get("id"),
        "display_name": record.get("display_name"),
        "display_name_alternatives": (record.get("display_name_alternatives") or [])[
            :_MAX_ALTERNATIVES
        ],
        "orcid": record.get("orcid"),
        "institutions": _institution_names(record),
        "top_topics": [t for t in topics if t][:_MAX_TOPICS],
        "works_count": record.get("works_count"),
        "cited_by_count": record.get("cited_by_count"),
    }


def _attribution(work: dict) -> dict:
    """What citing a work needs beyond its title and year."""
    authors = list(work.get("authors") or [])
    count = len(authors)
    return {
        "authors": authors[:_MAX_CARD_AUTHORS],
        "author_count": f"{count}+" if count >= _LIST_AUTHORSHIPS_CAP else count,
        "venue": work.get("venue") or "",
    }


def _bare_doi(source_url: str) -> str:
    """The DOI in a doi.org URL, ``doi:`` string, or bare DOI (``""`` otherwise)."""
    doi = _DOI_PREFIX.sub("", source_url)
    return doi if doi.startswith("10.") else ""


class OpenAlexToolset:
    """OpenAlex-backed tools plus the terminal ``submit_profile`` tool.

    Best-effort: known tool failures are returned to the model as
    ``{"error": ...}`` rather than raised, and the core ``Toolset`` also catches
    any unexpected handler exception the same way, so a transient miss does not
    abort the agent run.
    """

    def __init__(
        self,
        *,
        client: OpenAlex | None = None,
        pdf_text_fetcher: Callable[[str], str] | None = None,
        max_fulltext_fetches: int = _MAX_FULLTEXT_FETCHES,
        open_access_only_default: bool = True,
        selected_author_id: str | None = None,
    ):
        self._oa = client or OpenAlex()
        self._selected_author_id = selected_author_id
        self._open_access_only_default = open_access_only_default
        self._pdf_text_fetcher = pdf_text_fetcher or self._fetch_pdf_text
        self._max_fulltext_fetches = max_fulltext_fetches
        self._fulltext_fetches_used = 0
        self._fulltext_cache: dict[str, tuple[str, bool]] = {}
        # Full ground-truth work record for every work handed to the model,
        # keyed by source_url. The profile is materialized from these rather
        # than from the model's (often mangled) copy of each work.
        self.returned_works: dict[str, dict] = {}
        # Unlisted works read by DOI/URL; never in returned_works, which grounds.
        self._resolved_works: dict[str, dict] = {}
        # Captured input of the terminal submit_profile call (None until called).
        self.submitted: dict | None = None

    # -- tool construction ------------------------------------------------

    def build_tools(self) -> list[Tool]:
        """Build the neutral core ``Tool`` objects backed by this toolset."""
        return [
            Tool(
                name="search_institutions",
                description=(
                    "Search OpenAlex institutions by name. Use to turn an "
                    "affiliation string into an institution id that scopes an "
                    "author search."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Affiliation / institution name.",
                        }
                    },
                    "required": ["query"],
                },
                handler=self._search_institutions,
            ),
            Tool(
                name="search_authors",
                description=(
                    "Search OpenAlex authors by name, optionally scoped to an "
                    "institution id. Returns candidate authors with their "
                    "institutions, topics, and citation counts so you can pick "
                    "the right person."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Author full name.",
                        },
                        "institution_id": {
                            "type": "string",
                            "description": (
                                "Optional OpenAlex institution id to scope the "
                                "search (from search_institutions)."
                            ),
                        },
                    },
                    "required": ["name"],
                },
                handler=self._search_authors,
            ),
            Tool(
                name="get_author",
                description=(
                    "Fetch one OpenAlex author by id or ORCID. Use to confirm a "
                    "candidate or to resolve an id/ORCID the expert already cites."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "openalex_author_id": {
                            "type": "string",
                            "description": "OpenAlex author id.",
                        },
                        "orcid": {
                            "type": "string",
                            "description": "Bare ORCID identifier.",
                        },
                    },
                },
                handler=self._get_author,
            ),
            Tool(
                name="get_author_works",
                description=(
                    "List a resolved author's papers as compact cards, most "
                    "recent first. Results are cursor-paginated; follow "
                    "next_cursor when the first page does not give adequate "
                    "candidate coverage. Fetch an abstract or search full text "
                    "separately for promising works. Only works whose source_url "
                    "appears here may be cited in the profile."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "openalex_author_id": {
                            "type": "string",
                            "description": "Author id to list works for.",
                        },
                        "open_access_only": {
                            "type": "boolean",
                            "description": (
                                "Restrict to open-access works (default "
                                f"{str(self._open_access_only_default).lower()})."
                            ),
                        },
                        "max_results": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_WORKS_PER_CALL,
                            "description": "Works per page (default 25, maximum 50).",
                        },
                        "cursor": {
                            "type": "string",
                            "description": (
                                "Opaque next_cursor from the prior page. Omit for "
                                "the first page."
                            ),
                        },
                    },
                    "required": ["openalex_author_id"],
                },
                handler=self._get_author_works,
            ),
            Tool(
                name=GET_WORK_ABSTRACT,
                description=(
                    "Fetch one work's abstract, with its authors, year, and "
                    "venue, by DOI or OpenAlex work URL -- such as the "
                    "source_url of a listed work. Use this inexpensive detail "
                    "read to screen candidate papers before searching full text."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source_url": {
                            "type": "string",
                            "description": "The work's DOI or OpenAlex work URL.",
                        }
                    },
                    "required": ["source_url"],
                },
                handler=self._get_work_abstract,
            ),
            Tool(
                name=SEARCH_WORK_FULLTEXT,
                description=(
                    "Search the readable full text of one work, by DOI or "
                    "OpenAlex work URL, for a focused question, method, "
                    "instrument, model system, or finding. Returns only the most "
                    "relevant passages, never the whole paper. Does not "
                    "substitute the abstract when no PDF is readable; call "
                    "get_work_abstract separately. Limited to "
                    f"{self._max_fulltext_fetches} document fetches per run."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source_url": {
                            "type": "string",
                            "description": "The work's DOI or OpenAlex work URL.",
                        },
                        "query": {
                            "type": "string",
                            "maxLength": _MAX_FULLTEXT_QUERY_CHARS,
                            "description": (
                                "Focused terms or question to locate in the paper."
                            ),
                        },
                        "max_passages": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_PASSAGES,
                            "description": "Maximum passages to return (default 3).",
                        },
                    },
                    "required": ["source_url", "query"],
                },
                handler=self._search_work_fulltext,
            ),
            Tool(
                name=SUBMIT_PROFILE,
                description=(
                    "Submit the finished profile. Call exactly once when done. "
                    "Set resolution.openalex_author_id to null if you could not "
                    "confidently identify the author. Every work must be copied "
                    "from a get_author_works result, and every capability's "
                    "evidence must be source_urls from get_author_works results."
                ),
                input_schema=_SUBMIT_INPUT_SCHEMA,
                handler=self._submit_profile,
                is_terminal=True,
            ),
        ]

    def as_toolset(self) -> Toolset:
        """Wrap ``build_tools()`` in a core ``Toolset`` for the ``Agent``."""
        tools = self.build_tools()
        if self._selected_author_id:
            tools = [
                tool
                for tool in tools
                if tool.name
                not in {"get_author", "search_authors", "search_institutions"}
            ]
        return Toolset(tools)

    # -- handlers ---------------------------------------------------------

    def _submit_profile(self, args: dict) -> dict:
        """Terminal tool: capture the submitted profile and end the run."""
        self.submitted = args or {}
        return {"received": True}

    def _search_institutions(self, args: dict) -> dict:
        query = str(args.get("query") or "").strip()
        if not query:
            return {"results": []}
        resp = self._oa.search_institutions(query)
        results = [
            {
                "id": inst.get("id"),
                "display_name": inst.get("display_name"),
                "country_code": inst.get("country_code"),
            }
            for inst in (resp or {}).get("results") or []
            if inst.get("id")
        ]
        return {"results": results[:_MAX_INSTITUTIONS]}

    def _search_authors(self, args: dict) -> dict:
        name = str(args.get("name") or "").strip()
        if not name:
            return {"results": []}
        institution_id = str(args.get("institution_id") or "").strip() or None
        resp = self._oa.search_authors_via_name(name, institution_id=institution_id)
        results = [
            author_view(rec)
            for rec in (resp or {}).get("results") or []
            if rec.get("id")
        ]
        return {"results": results[:_MAX_AUTHOR_CANDIDATES]}

    def _get_author(self, args: dict) -> dict:
        author_id = str(args.get("openalex_author_id") or "").strip()
        orcid = str(args.get("orcid") or "").strip()
        if orcid:
            record = self._oa.get_author_via_orcid(orcid)
        elif author_id:
            record = self._oa.get_author(author_id)
        else:
            return {"error": "provide openalex_author_id or orcid"}
        if not record:
            return {"error": "author not found"}
        return author_view(record)

    def _get_author_works(self, args: dict) -> dict:
        author_id = str(args.get("openalex_author_id") or "").strip()
        if self._selected_author_id:
            # Only works from this author may enter the grounding set.
            author_id = self._selected_author_id
        if not author_id:
            return {"error": "openalex_author_id is required"}
        try:
            max_results = self._bounded_integer(
                args.get("max_results"), default=25, minimum=1, maximum=50
            )
        except ValueError as exc:
            return {"error": str(exc)}
        cursor = str(args.get("cursor") or "").strip() or "*"
        open_access_only = args.get("open_access_only", self._open_access_only_default)
        raw_works, next_cursor = self._oa.get_works(
            openalex_author_id=author_id,
            next_cursor=cursor,
            batch_size=max_results,
            sort="publication_date:desc",
            open_access_only=bool(open_access_only),
        )
        payload = []
        for entity in raw_works or []:
            work = Work.from_openalex(entity, author_id=author_id)
            if work is None:
                continue
            data = work.as_dict()
            if data["source_url"]:
                self.returned_works[data["source_url"]] = data
            payload.append(self._work_card(data))
            if len(payload) >= max_results:
                break
        return {
            "works": payload,
            "next_cursor": next_cursor,
            "has_more": bool(next_cursor),
        }

    def _get_work_abstract(self, args: dict) -> dict:
        source_url = str((args or {}).get("source_url") or "").strip()
        if not source_url:
            return {"error": "source_url is required"}
        work = self._work(source_url)
        if work is None:
            return {"error": _UNKNOWN_WORK_ERROR}
        detail = {
            "source_url": work["source_url"],
            "title": str(work.get("title") or "").strip(),
            "publication_year": work.get("publication_year"),
            **_attribution(work),
        }
        abstract = str(work.get("abstract") or "").strip()
        if not abstract:
            return {**detail, "error": "No abstract is available for this work."}
        return {**detail, "abstract": abstract}

    def _search_work_fulltext(self, args: dict) -> dict:
        source_url = str((args or {}).get("source_url") or "").strip()
        query = " ".join(str((args or {}).get("query") or "").split())
        if not source_url:
            return {"error": "source_url is required"}
        if not query:
            return {"error": "query is required"}
        if len(query) > _MAX_FULLTEXT_QUERY_CHARS:
            return {"error": f"query exceeds {_MAX_FULLTEXT_QUERY_CHARS} characters"}
        try:
            max_passages = self._bounded_integer(
                (args or {}).get("max_passages"),
                default=3,
                minimum=1,
                maximum=_MAX_PASSAGES,
            )
        except ValueError as exc:
            return {"error": str(exc)}

        work = self._work(source_url)
        if work is None:
            return {"error": _UNKNOWN_WORK_ERROR}
        source_url = work["source_url"]
        text, source_truncated, error = self._fulltext(source_url, work)
        if error is not None:
            return error
        if not text:
            return {
                "source_url": source_url,
                "title": str(work.get("title") or "").strip(),
                "error": (
                    "No readable full text is available for this work. "
                    "Call get_work_abstract to inspect its abstract."
                ),
            }
        passages = self._relevant_passages(text, query, limit=max_passages)
        result = {
            "source_url": source_url,
            "title": str(work.get("title") or "").strip(),
            "query": query,
            "searched_characters": len(text),
            "source_truncated": source_truncated,
            "passages": passages,
            "match_count": len(passages),
        }
        if source_truncated:
            result["warning"] = (
                f"Search covered only the first {_MAX_FULLTEXT_SOURCE_CHARS} "
                "characters of the extracted PDF text."
            )
        return result

    def _work(self, source_url: str) -> dict | None:
        """The work at ``source_url``: one this toolset listed, else looked up."""
        if source_url in self.returned_works:
            return self.returned_works[source_url]
        if self._selected_author_id:
            # A personal profile can only draw on the selected author's works.
            return None
        if source_url not in self._resolved_works:
            work = self._resolve_work(source_url)
            if work is None:
                return None
            self._resolved_works[source_url] = work
        return self._resolved_works[source_url]

    def _resolve_work(self, source_url: str) -> dict | None:
        doi = _bare_doi(source_url)
        work_id = normalize_openalex_id(source_url)
        if doi:
            entity = self._oa.get_work_by_doi(doi)
        elif _OPENALEX_WORK_ID.fullmatch(work_id):
            try:
                entity = self._oa.get_work(work_id.upper())
            except requests.HTTPError as exc:
                if getattr(exc.response, "status_code", None) != 404:
                    raise
                entity = None
        else:
            return None
        work = Work.from_openalex(entity) if isinstance(entity, dict) else None
        return work.as_dict() if work is not None else None

    def _fulltext(self, source_url: str, work: dict) -> tuple[str, bool, dict | None]:
        if source_url in self._fulltext_cache:
            text, source_truncated = self._fulltext_cache[source_url]
            return text, source_truncated, None
        if self._fulltext_fetches_used >= self._max_fulltext_fetches:
            return (
                "",
                False,
                {
                    "error": (
                        "Full-text fetch budget exhausted "
                        f"({self._max_fulltext_fetches} documents). Work from text "
                        "already searched or from separately fetched abstracts."
                    )
                },
            )
        pdf_url = str(work.get("pdf_url") or "").strip()
        if not pdf_url:
            self._fulltext_cache[source_url] = ("", False)
            return "", False, None
        self._fulltext_fetches_used += 1
        source_text = str(self._pdf_text_fetcher(pdf_url) or "")
        source_truncated = len(source_text) > _MAX_FULLTEXT_SOURCE_CHARS
        text = source_text[:_MAX_FULLTEXT_SOURCE_CHARS].strip()
        self._fulltext_cache[source_url] = (text, source_truncated)
        return text, source_truncated, None

    @staticmethod
    def _work_card(work: dict) -> dict:
        return {
            "title": work.get("title"),
            **_attribution(work),
            "publication_date": work.get("publication_date"),
            "publication_year": work.get("publication_year"),
            "source_url": work.get("source_url"),
            "author_position": work.get("author_position"),
            "is_oa": bool(work.get("is_oa")),
            "has_abstract": bool(work.get("abstract")),
            "has_fulltext": bool(work.get("pdf_url")),
        }

    @staticmethod
    def _bounded_integer(value, *, default: int, minimum: int, maximum: int) -> int:
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("numeric bounds must be integers")
        if value < minimum or value > maximum:
            raise ValueError(f"numeric bound must be between {minimum} and {maximum}")
        return value

    @staticmethod
    def _relevant_passages(text: str, query: str, *, limit: int) -> list[dict]:
        return [
            {
                "start_char": passage.start,
                "end_char": passage.end,
                "score": round(passage.score, 4),
                "text": passage.text,
            }
            for passage in relevant_passages([text], query, limit=limit)
        ]

    @staticmethod
    def _fetch_pdf_text(pdf_url: str) -> str:
        """Best-effort PDF text for a URL; ``""`` when unavailable or unreadable."""
        try:
            pdf_bytes = get_pdf_bytes_from_url(pdf_url)
            if not pdf_bytes:
                return ""
            return extract_text_from_pdf_bytes(
                pdf_bytes, max_chars=_MAX_FULLTEXT_SOURCE_CHARS + 1
            )
        except Exception as exc:  # noqa: BLE001 - a bad PDF must not break the loop
            logger.warning(
                "search_work_fulltext: PDF read failed for %s: %s", pdf_url, exc
            )
            return ""


# JSON Schema for the terminal submit_profile tool's input. Mirrors the profile
# schema the agent assembles (built_at/errors are added server-side).
_WORK_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "publication_date": {"type": "string"},
        "publication_year": {"type": "string"},
        "source_url": {"type": "string"},
        "pdf_url": {"type": "string"},
        "author_position": {"type": ["string", "null"]},
        "is_oa": {"type": "boolean"},
    },
    "required": ["title", "source_url"],
}

# A lab capability the researcher's works evidence: a technique, instrument /
# platform, model system, or dataset the lab can actually work with. ``evidence``
# is the source_urls of the works that demonstrate it (grounded like ``works``).
_CAPABILITY_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["technique", "instrument", "model_system", "dataset"],
            "description": (
                "technique (assay/method), instrument (equipment/platform), "
                "model_system (organism/cell line/cohort), or dataset."
            ),
        },
        "name": {
            "type": "string",
            "description": "Short name, e.g. 'single-cell RNA-seq' or 'cryo-EM'.",
        },
        "note": {
            "type": "string",
            "description": (
                "One phrase on how the lab used it, grounded in the evidence works."
            ),
        },
        "evidence": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "source_urls of get_author_works works that demonstrate this "
                "capability. At least one; weight first/last-author works."
            ),
        },
    },
    "required": ["kind", "name", "evidence"],
}

_SUBMIT_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "resolution": {
            "type": "object",
            "properties": {
                "openalex_author_id": {"type": ["string", "null"]},
                "display_name": {"type": ["string", "null"]},
                "orcid": {"type": ["string", "null"]},
                "confidence": {
                    "type": "number",
                    "description": "0..1 confidence the author was identified.",
                },
                "reasoning": {
                    "type": "string",
                    "description": "Brief justification for the match (or non-match).",
                },
            },
            "required": ["openalex_author_id", "confidence"],
        },
        "works": {"type": "array", "items": _WORK_SCHEMA},
        "capabilities": {"type": "array", "items": _CAPABILITY_SCHEMA},
    },
    "required": ["resolution"],
}
