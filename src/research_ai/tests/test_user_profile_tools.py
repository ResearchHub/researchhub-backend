import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import requests
from django.test import SimpleTestCase

from research_ai.services.google_scholar import GoogleScholarClient
from research_ai.services.user_profile_tools import (
    GET_GOOGLE_SCHOLAR_PROFILE,
    GET_ORCID_RECORD,
    GET_USER_PROFILE,
    UserProfileToolset,
)


class UserProfileToolsetTests(SimpleTestCase):
    def test_returns_public_profile_and_normalized_pages(self):
        # Arrange
        author = SimpleNamespace(
            id=42,
            first_name="Ada",
            last_name="Lovelace",
            headline="Research scientist",
            description="Studies analytical engines.",
            university=SimpleNamespace(name="Example University", city="London"),
            country_code="GB",
            education=[{"institution": "Example College"}],
            h_index=12,
            i10_index=7,
            two_year_mean_citedness=2.5,
            orcid_id="https://orcid.org/0000-0001-2345-6789",
            openalex_ids=["A123", "https://api.openalex.org/authors/A456/"],
            linkedin="https://www.linkedin.com/in/ada",
            google_scholar="https://scholar.google.com/citations?user=ada",
            twitter="https://x.com/ada",
            facebook=None,
        )
        user = SimpleNamespace(
            first_name="Account",
            last_name="Name",
            email="private@example.com",
            author_profile=author,
        )
        toolset = UserProfileToolset(user=user).as_toolset()

        # Act
        result, stop = toolset.dispatch(GET_USER_PROFILE, {})

        # Assert
        self.assertFalse(stop)
        self.assertEqual(result["name"], "Ada Lovelace")
        self.assertEqual(result["identifiers"]["orcid"], "0000-0001-2345-6789")
        self.assertEqual(
            result["links"]["orcid"],
            "https://orcid.org/0000-0001-2345-6789",
        )
        self.assertEqual(
            result["links"]["openalex"],
            ["https://openalex.org/A123", "https://openalex.org/A456"],
        )
        self.assertEqual(result["links"]["linkedin"], "https://www.linkedin.com/in/ada")
        self.assertIn("/user/42/overview", result["links"]["researchhub"])
        self.assertEqual(result["profile"]["affiliation"]["city"], "London")
        self.assertNotIn("private@example.com", str(result))

    def test_bounds_each_education_entry_before_dispatch(self):
        # Arrange
        author = SimpleNamespace(
            id=42,
            first_name="Ada",
            last_name="Lovelace",
            headline=None,
            description=None,
            university=None,
            country_code=None,
            education=[
                {
                    "institution": "Huge University",
                    "details": "🔬" * (128 * 1024),
                },
                {"institution": "Small College"},
            ],
            h_index=0,
            i10_index=0,
            two_year_mean_citedness=0,
            orcid_id=None,
            openalex_ids=[],
            linkedin=None,
            google_scholar=None,
            twitter=None,
            facebook=None,
        )
        user = SimpleNamespace(
            first_name="Ada",
            last_name="Lovelace",
            author_profile=author,
        )

        # Act
        result, stop = (
            UserProfileToolset(user=user).as_toolset().dispatch(GET_USER_PROFILE, {})
        )

        # Assert
        self.assertFalse(stop)
        self.assertNotIn("error", result)
        education = result["profile"]["education"]
        self.assertTrue(education[0]["truncated"])
        self.assertGreater(education[0]["original_size_bytes"], 128 * 1024)
        self.assertLessEqual(len(json.dumps(education[0]).encode("utf-8")), 2048)
        self.assertEqual(education[1], {"institution": "Small College"})
        self.assertLess(len(json.dumps(result).encode("utf-8")), 128 * 1024)

    def test_returns_account_name_when_author_profile_is_missing(self):
        # Arrange
        user = SimpleNamespace(
            first_name="Grace",
            last_name="Hopper",
            author_profile=None,
        )

        # Act
        result, stop = (
            UserProfileToolset(user=user).as_toolset().dispatch(GET_USER_PROFILE, {})
        )

        # Assert
        self.assertFalse(stop)
        self.assertEqual(
            result,
            {
                "name": "Grace Hopper",
                "profile": None,
                "identifiers": {},
                "links": {},
            },
        )


# The parts of a Google Scholar profile page the parser reads, as Scholar marks
# them up (the article list sits inside a form).
SCHOLAR_PAGE = """<html><body>
<div id="gsc_prf_i">
  <div id="gsc_prf_in">Ada Lovelace</div>
  <div class="gsc_prf_il">Professor of computing,
    <a class="gsc_prf_ila" href="/citations?view_op=view_org">Example University</a>
  </div>
  <div class="gsc_prf_il" id="gsc_prf_ivh">Verified email at example.edu -
    <a class="gsc_prf_ila" href="https://ada.example.edu/">Homepage</a></div>
  <div class="gsc_prf_il" id="gsc_prf_int">
    <a class="gsc_prf_inta">Analytical engines</a><a class="gsc_prf_inta">Algorithms</a>
  </div>
</div>
<table id="gsc_rsb_st">
  <thead><tr><th class="gsc_rsb_sth"></th><th class="gsc_rsb_sth">All</th>
    <th class="gsc_rsb_sth">Since 2021</th></tr></thead>
  <tbody>
    <tr><td class="gsc_rsb_sc1"><a>Citations</a></td>
      <td class="gsc_rsb_std">1200</td><td class="gsc_rsb_std">400</td></tr>
    <tr><td class="gsc_rsb_sc1"><a>h-index</a></td>
      <td class="gsc_rsb_std">12</td><td class="gsc_rsb_std">8</td></tr>
  </tbody>
</table>
<form method="post"><table id="gsc_a_t"><tbody id="gsc_a_b">
  <tr class="gsc_a_tr"><td class="gsc_a_t">
    <a class="gsc_a_at"
      href="/citations?view_op=view_citation&amp;citation_for_view=x:1"
      >Notes on the engine</a>
    <div class="gs_gray">A Lovelace, C Babbage</div>
    <div class="gs_gray">Journal of Engines 3 (2), 1-20<span
      class="gs_oph">, 2019</span></div>
  </td><td class="gsc_a_c"><a class="gsc_a_ac gs_ibl" href="#">310</a></td>
  <td class="gsc_a_y"><span class="gsc_a_h gsc_a_hc gs_ibl">2019</span></td></tr>
  <tr class="gsc_a_tr"><td class="gsc_a_t">
    <a class="gsc_a_at"
      href="/citations?view_op=view_citation&amp;citation_for_view=x:2"
      >An unpublished sketch</a>
    <div class="gs_gray">A Lovelace</div><div class="gs_gray"></div>
  </td><td class="gsc_a_c"><a class="gsc_a_ac gs_ibl"></a></td>
  <td class="gsc_a_y"><span class="gsc_a_h gsc_a_hc gs_ibl"></span></td></tr>
</tbody></table></form>
<div id="gsc_rsb_co"><ul class="gsc_rsb_a"><li><span class="gsc_rsb_a_desc">
  <a href="/citations?user=cbabbage01&amp;hl=en">Charles Babbage</a>
  <span class="gsc_rsb_a_ext">Example Institute</span>
  <span class="gsc_rsb_a_ext gsc_rsb_a_ext2">Verified email at example.org</span>
</span></li></ul></div>
</body></html>"""

ORCID_RECORD = {
    "orcid-identifier": {"uri": "https://orcid.org/0000-0001-2345-6789"},
    "person": {
        "name": {
            "given-names": {"value": "Ada"},
            "family-name": {"value": "Lovelace"},
        },
        "biography": {"content": "Studies analytical engines."},
        "keywords": {"keyword": [{"content": "computing"}]},
        "emails": {"email": [{"email": "private@example.com"}]},
    },
    "activities-summary": {
        "employments": {
            "affiliation-group": [
                {
                    "summaries": [
                        {
                            "employment-summary": {
                                "organization": {"name": "Example University"},
                                "department-name": "Computing",
                                "role-title": "Professor",
                                "start-date": {
                                    "year": {"value": "2018"},
                                    "month": {"value": "09"},
                                },
                                "end-date": None,
                            }
                        }
                    ]
                }
            ]
        },
        "fundings": {
            "group": [
                {
                    "funding-summary": [
                        {
                            "title": {"title": {"value": "Engine studies"}},
                            "type": "grant",
                            "organization": {"name": "Example Foundation"},
                            "external-ids": {
                                "external-id": [
                                    {
                                        "external-id-type": "grant_number",
                                        "external-id-value": "EF-42",
                                    }
                                ]
                            },
                            "start-date": {"year": {"value": "2020"}},
                        }
                    ]
                }
            ]
        },
        "works": {
            "group": [
                {
                    "external-ids": {
                        "external-id": [
                            {
                                "external-id-type": "doi",
                                "external-id-value": "10.1234/engine",
                            }
                        ]
                    },
                    "work-summary": [
                        {
                            "title": {"title": {"value": "Notes on the engine"}},
                            "type": "journal-article",
                            "publication-date": {"year": {"value": "2019"}},
                            "journal-title": {"value": "Journal of Engines"},
                        }
                    ],
                }
            ]
        },
    },
}


def _author(**links):
    return SimpleNamespace(
        orcid_id=links.get("orcid_id"),
        google_scholar=links.get("google_scholar"),
    )


def _dispatch(toolset, tool, args=None):
    result, stop = toolset.as_toolset().dispatch(tool, args or {})
    assert not stop
    return result


class _Fallback:
    def __init__(self, *, configured=True, text="Ada Lovelace - Google Scholar ..."):
        self.configured = configured
        self._text = text
        self.urls = []

    def text(self, url, *, max_chars, timeout):
        self.urls.append(url)
        return "Ada Lovelace - Google Scholar", self._text


class GoogleScholarProfileToolTests(SimpleTestCase):
    def _toolset(self, handler, *, google_scholar, fallback=None):
        requests_seen = []

        def record(request):
            requests_seen.append(request)
            return handler(request)

        client = GoogleScholarClient(
            http=httpx.Client(transport=httpx.MockTransport(record)),
            fallback=fallback or _Fallback(configured=False),
        )
        user = SimpleNamespace(author_profile=_author(google_scholar=google_scholar))
        toolset = UserProfileToolset(user=user, scholar_client=client)
        return toolset, requests_seen

    def test_reads_the_linked_profile_with_its_articles(self):
        # Arrange
        toolset, seen = self._toolset(
            lambda request: httpx.Response(200, text=SCHOLAR_PAGE),
            google_scholar="https://scholar.google.co.uk/citations?hl=en&user=ada123",
        )

        # Act
        result = _dispatch(toolset, GET_GOOGLE_SCHOLAR_PROFILE, {"sort": "recent"})

        # Assert
        self.assertEqual(seen[0].url.host, "scholar.google.com")
        self.assertEqual(seen[0].url.params["user"], "ada123")
        self.assertEqual(seen[0].url.params["sortby"], "pubdate")
        self.assertEqual(seen[0].url.params["pagesize"], "100")
        self.assertNotIn("cstart", seen[0].url.params)
        profile = result["profile"]
        self.assertEqual(profile["source"], "google_scholar")
        self.assertEqual(profile["name"], "Ada Lovelace")
        self.assertEqual(
            profile["affiliation"], "Professor of computing, Example University"
        )
        self.assertEqual(profile["interests"], ["Analytical engines", "Algorithms"])
        self.assertEqual(profile["homepage"], "https://ada.example.edu/")
        self.assertEqual(
            profile["metrics"],
            {
                "citations": {"all": 1200, "since_2021": 400},
                "h_index": {"all": 12, "since_2021": 8},
            },
        )
        self.assertEqual(
            profile["articles"][0],
            {
                "title": "Notes on the engine",
                "authors": "A Lovelace, C Babbage",
                "venue": "Journal of Engines 3 (2), 1-20",
                "year": 2019,
                "cited_by": 310,
                "url": (
                    "https://scholar.google.com/citations?view_op=view_citation"
                    "&citation_for_view=x:1"
                ),
            },
        )
        self.assertEqual(profile["articles"][1]["year"], None)
        self.assertEqual(profile["articles"][1]["cited_by"], None)
        self.assertEqual(
            profile["co_authors"],
            [
                {
                    "name": "Charles Babbage",
                    "affiliation": "Example Institute",
                    "profile": "https://scholar.google.com/citations?user=cbabbage01",
                }
            ],
        )

    def test_falls_back_to_the_fetch_service_when_google_refuses(self):
        # Arrange
        fallback = _Fallback()
        toolset, _ = self._toolset(
            lambda request: httpx.Response(
                302, headers={"location": "https://www.google.com/sorry/index"}
            ),
            google_scholar="https://scholar.google.com/citations?user=ada123",
            fallback=fallback,
        )

        # Act
        result = _dispatch(toolset, GET_GOOGLE_SCHOLAR_PROFILE)

        # Assert
        self.assertEqual(result["profile"]["source"], "fetch_service_text")
        self.assertIn("Ada Lovelace", result["profile"]["text"])
        self.assertIn("user=ada123", fallback.urls[0])

    def test_reports_an_error_when_no_source_serves_the_profile(self):
        # Arrange
        toolset, _ = self._toolset(
            lambda request: httpx.Response(429),
            google_scholar="https://scholar.google.com/citations?user=ada123",
        )

        # Act
        result = _dispatch(toolset, GET_GOOGLE_SCHOLAR_PROFILE)

        # Assert
        self.assertIn("HTTP 429", result["error"])
        self.assertNotIn("profile", result)

    def test_makes_no_request_without_a_scholar_profile_link(self):
        # Arrange
        toolset, seen = self._toolset(
            lambda request: httpx.Response(200, text=SCHOLAR_PAGE),
            google_scholar="https://scholar.google.com/scholar?q=lovelace",
        )

        # Act
        result = _dispatch(toolset, GET_GOOGLE_SCHOLAR_PROFILE)

        # Assert
        self.assertEqual(result["status"], "no_google_scholar")
        self.assertEqual(seen, [])


class OrcidRecordToolTests(SimpleTestCase):
    def _toolset(self, client, *, orcid_id):
        user = SimpleNamespace(author_profile=_author(orcid_id=orcid_id))
        return UserProfileToolset(user=user, orcid_client=client)

    def test_reads_the_linked_record(self):
        # Arrange
        client = Mock()
        client.get_record.return_value = ORCID_RECORD
        toolset = self._toolset(
            client, orcid_id="https://orcid.org/0000-0001-2345-6789"
        )

        # Act
        result = _dispatch(toolset, GET_ORCID_RECORD)

        # Assert
        client.get_record.assert_called_once_with("0000-0001-2345-6789")
        self.assertEqual(
            result["record"],
            {
                "orcid": "https://orcid.org/0000-0001-2345-6789",
                "name": "Ada Lovelace",
                "biography": "Studies analytical engines.",
                "keywords": ["computing"],
                "employment": [
                    {
                        "organization": "Example University",
                        "department": "Computing",
                        "role": "Professor",
                        "start": "2018-09",
                    }
                ],
                "funding": [
                    {
                        "title": "Engine studies",
                        "type": "grant",
                        "funder": "Example Foundation",
                        "grant_number": "EF-42",
                        "start": "2020",
                    }
                ],
                "works": [
                    {
                        "title": "Notes on the engine",
                        "type": "journal-article",
                        "year": 2019,
                        "journal": "Journal of Engines",
                        "doi": "10.1234/engine",
                    }
                ],
            },
        )

    def test_reports_an_error_when_orcid_fails(self):
        # Arrange
        client = Mock()
        client.get_record.side_effect = requests.ConnectionError("down")
        toolset = self._toolset(client, orcid_id="0000-0001-2345-6789")

        # Act
        result = _dispatch(toolset, GET_ORCID_RECORD)

        # Assert
        self.assertIn("could not be read", result["error"])

    def test_makes_no_request_without_a_valid_orcid(self):
        # Arrange
        client = Mock()
        toolset = self._toolset(client, orcid_id="../../oauth/token")

        # Act
        result = _dispatch(toolset, GET_ORCID_RECORD)

        # Assert
        self.assertEqual(result["status"], "no_orcid")
        client.get_record.assert_not_called()
