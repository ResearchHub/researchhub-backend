from unittest import TestCase

from research_ai.services.recruiting_chat.countries import EU, REGIONS
from research_ai.services.recruiting_chat.filters import (
    FilterCheck,
    FiltersError,
    SearchFilters,
    changed_line,
    first_paper_year,
    person_values,
    sector_of,
    shown_sector,
    validate_filters,
)

YEAR = 2026
ALL_KEYS = {
    "countries",
    "sectors",
    "institutions_include",
    "institutions_exclude",
    "published_within_years",
    "experience",
}


def _author(*institutions, years=()):
    return {
        "last_known_institutions": list(institutions),
        "counts_by_year": [{"year": y, "works_count": 1} for y in years],
    }


def _institution(bare, *, country="DE", kind="education", parents=()):
    return {
        "id": f"https://openalex.org/{bare}",
        "country_code": country,
        "type": kind,
        "lineage": [f"https://openalex.org/{p}" for p in (bare, *parents)],
    }


class ValidationTests(TestCase):
    def test_a_full_filters_object_round_trips(self):
        # Arrange
        data = {
            "countries": ["DE", "FR"],
            "sectors": ["industry"],
            "institutions_include": [{"id": "I1234", "name": "Example University"}],
            "institutions_exclude": [
                {"id": "https://openalex.org/i5678", "name": " Example  Corp "}
            ],
            "published_within_years": 3,
            "experience": ["6-10", "0-5"],
        }

        # Act
        filters = validate_filters(data)

        # Assert: ids bare, names tidy, choices in their listed order.
        self.assertEqual(
            filters.as_dict(),
            {
                "countries": ["DE", "FR"],
                "sectors": ["industry"],
                "institutions_include": [{"id": "I1234", "name": "Example University"}],
                "institutions_exclude": [{"id": "I5678", "name": "Example Corp"}],
                "published_within_years": 3,
                "experience": ["0-5", "6-10"],
            },
        )

    def test_omitted_keys_mean_no_filter_and_every_key_is_present(self):
        # Act
        filters = validate_filters({})

        # Assert
        self.assertTrue(filters.is_empty)
        self.assertEqual(set(filters.as_dict()), ALL_KEYS)
        self.assertIsNone(filters.as_dict()["published_within_years"])

    def test_bad_keys_and_values_are_reported_by_field(self):
        # Arrange
        data = {
            "countries": ["DE", "EU", "de"],
            "sectors": ["startups"],
            "institutions_include": [{"id": "A123", "name": "Not an institution"}],
            "institutions_exclude": [{"id": f"I{i}", "name": "X"} for i in range(21)],
            "published_within_years": 4,
            "experience": ["20+"],
            "salary": [1],
        }

        # Act
        with self.assertRaises(FiltersError) as raised:
            validate_filters(data)

        # Assert
        self.assertEqual(set(raised.exception.errors), ALL_KEYS | {"salary"})
        self.assertIn("EU", raised.exception.errors["countries"][0])

    def test_true_is_not_a_year_count(self):
        # Act / Assert
        with self.assertRaises(FiltersError):
            validate_filters({"published_within_years": True})

    def test_the_agent_may_name_regions_which_become_country_codes(self):
        # Act
        values = validate_filters(
            {"countries": ["EU", "uk", "ch"]}, partial=True, regions=True
        )

        # Assert
        self.assertEqual(values["countries"], (*EU, "GB", "CH"))
        self.assertEqual(len(EU), 27)

    def test_region_shortcuts_hold_only_known_codes(self):
        # Arrange
        from research_ai.services.recruiting_chat.countries import COUNTRIES

        # Act
        europe = set(REGIONS["europe"])

        # Assert
        for name, codes in REGIONS.items():
            with self.subTest(region=name):
                self.assertTrue(codes)
                self.assertLessEqual(set(codes), set(COUNTRIES))
        self.assertLessEqual({"GB", "XK"}, europe)
        self.assertFalse({"RU", "BY", "TR"} & europe)

    def test_partial_validation_keeps_only_the_given_keys(self):
        # Act
        values = validate_filters({"sectors": ["academia"]}, partial=True)

        # Assert
        self.assertEqual(values, {"sectors": ("academia",)})

    def test_unreadable_stored_filters_count_as_none(self):
        # Act / Assert
        self.assertTrue(SearchFilters.from_stored({"countries": ["ZZ"]}).is_empty)
        self.assertTrue(SearchFilters.from_stored(None).is_empty)


class PersonValuesTests(TestCase):
    def test_values_come_from_the_author_record(self):
        # Arrange
        author = _author(
            _institution("I1", kind="company", country="us", parents=("I9",)),
            _institution("I2"),
            years=(2012, 2013, 2020, 2025),
        )

        # Act
        values = person_values(author)

        # Assert
        self.assertEqual(values["sector"], "industry")
        self.assertEqual(values["first_paper_year"], 2012)
        self.assertEqual(values["last_paper_year"], 2025)
        self.assertEqual(
            values["current_institutions"][0],
            {
                "id": "I1",
                "name": None,
                "type": "company",
                "country": "US",
                "lineage": ["I1", "I9"],
            },
        )

    def test_a_stray_early_paper_ten_or_more_years_before_the_rest_is_ignored(self):
        # Act / Assert
        self.assertEqual(first_paper_year([1945, 1992, 1993, 2001]), 1992)
        self.assertEqual(first_paper_year([2000, 2010, 2011]), 2010)
        # Nine years apart is still one career.
        self.assertEqual(first_paper_year([2001, 2010, 2011]), 2001)
        self.assertIsNone(first_paper_year([]))

    def test_two_stray_early_years_before_a_gap_are_skipped(self):
        # Act / Assert
        self.assertEqual(first_paper_year([1980, 1982, 2000, 2001, 2010]), 2000)

    def test_a_real_early_career_before_a_pause_keeps_its_start(self):
        # Arrange: published 1990-2005, paused, resumed in 2016.
        years = [1990, 1993, 1997, 2001, 2005, 2016, 2020, 2025]

        # Act / Assert: a senior person must not read as junior.
        self.assertEqual(first_paper_year(years), 1990)
        self.assertEqual(first_paper_year([1990, 1991, 1992, 2016]), 1990)

    def test_years_without_works_do_not_count(self):
        # Arrange
        author = {
            "counts_by_year": [
                {"year": 2005, "works_count": 0},
                {"year": 2014, "works_count": 3},
                {"year": 2016, "works_count": True},
            ]
        }

        # Act
        values = person_values(author)

        # Assert
        self.assertEqual(
            (values["first_paper_year"], values["last_paper_year"]), (2014, 2014)
        )

    def test_unknown_values_are_none(self):
        # Act
        values = person_values(None)

        # Assert
        self.assertEqual(
            values,
            {
                "current_institutions": [],
                "sector": None,
                "first_paper_year": None,
                "last_paper_year": None,
            },
        )

    def test_sector_mapping(self):
        # Assert
        for kind, sector in (
            ("company", "industry"),
            ("education", "academia"),
            ("healthcare", "academia"),
            ("facility", "academia"),
            ("government", "academia"),
            ("nonprofit", "academia"),
            ("archive", "other"),
            ("funder", "other"),
            ("something new", "other"),
            (None, None),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(sector_of(kind), sector)


def _passes(author, **filters):
    return FilterCheck(SearchFilters(**filters), year=YEAR).rejection(author)


class FilterCheckTests(TestCase):
    def test_location_passes_when_any_current_institution_matches(self):
        # Arrange
        author = _author(_institution("I1", country="US"), _institution("I2"))

        # Act / Assert
        self.assertIsNone(_passes(author, countries=("DE",)))
        self.assertEqual(_passes(author, countries=("FR",)), "countries")

    def test_sector_passes_when_any_current_institution_matches(self):
        # Arrange
        author = _author(_institution("I1"), _institution("I2", kind="company"))

        # Act / Assert
        self.assertIsNone(_passes(author, sectors=("industry",)))
        self.assertEqual(_passes(author, sectors=("other",)), "sectors")

    def test_combined_filters_need_one_institution_that_passes_them_all(self):
        # Arrange: a French university and a US company, both current.
        split = _author(
            _institution("I1", country="FR"),
            _institution("I2", country="US", kind="company"),
        )
        joint = _author(
            _institution("I1", country="FR"),
            _institution("I2", country="FR", kind="company"),
        )
        both = {"countries": ("FR",), "sectors": ("industry",)}

        # Act / Assert: no single position of `split` is in France and industry.
        self.assertEqual(_passes(split, **both), "sectors")
        self.assertIsNone(_passes(joint, **both))
        self.assertEqual(
            _passes(split, countries=("FR",), institutions_include=(("I2", "Corp"),)),
            "institutions_include",
        )
        self.assertIsNone(
            _passes(split, countries=("US",), institutions_include=(("I2", "Corp"),))
        )

    def test_institutions_include_subsidiaries(self):
        # Arrange: I1 is part of I9.
        author = _author(_institution("I1", parents=("I9",)))

        # Act / Assert
        self.assertIsNone(_passes(author, institutions_include=(("I9", "Parent"),)))
        self.assertEqual(
            _passes(author, institutions_exclude=(("I9", "Parent"),)),
            "institutions_exclude",
        )
        self.assertEqual(
            _passes(author, institutions_include=(("I5", "Other"),)),
            "institutions_include",
        )

    def test_any_current_institution_in_an_excluded_one_fails(self):
        # Arrange
        author = _author(_institution("I1"), _institution("I2"))

        # Act / Assert
        self.assertEqual(
            _passes(author, institutions_exclude=(("I2", "Example Corp"),)),
            "institutions_exclude",
        )

    def test_last_published_reads_any_paper_in_the_window(self):
        # Arrange
        author = _author(_institution("I1"), years=(2010, 2023))

        # Act / Assert: 2023 is within 3 years of 2026, not within 2.
        self.assertIsNone(_passes(author, published_within_years=3))
        self.assertEqual(
            _passes(author, published_within_years=2), "published_within_years"
        )

    def test_experience_ranges_combine(self):
        # Arrange: first paper 2016, so ten years.
        author = _author(_institution("I1"), years=(2016, 2025))

        # Act / Assert
        self.assertIsNone(_passes(author, experience=("6-10",)))
        self.assertIsNone(_passes(author, experience=("0-5", "6-10")))
        self.assertEqual(_passes(author, experience=("11-15", "16+")), "experience")

    def test_sixteen_plus_is_open_ended(self):
        # Arrange
        author = _author(_institution("I1"), years=range(1980, 2026, 5))

        # Act / Assert
        self.assertIsNone(_passes(author, experience=("16+",)))

    def test_a_person_with_no_value_for_a_set_filter_fails_it(self):
        # Arrange
        bare = _author()

        # Act / Assert
        for filters, key in (
            ({"countries": ("DE",)}, "countries"),
            ({"sectors": ("academia",)}, "sectors"),
            ({"institutions_include": (("I1", "X"),)}, "institutions_include"),
            ({"institutions_exclude": (("I1", "X"),)}, "institutions_exclude"),
            ({"published_within_years": 5}, "published_within_years"),
            ({"experience": ("16+",)}, "experience"),
        ):
            with self.subTest(key=key):
                self.assertEqual(_passes(bare, **filters), key)

    def test_no_filters_pass_everyone(self):
        # Act / Assert
        self.assertIsNone(_passes(_author()))


def _conditions(**filters):
    return FilterCheck(SearchFilters(**filters), year=YEAR).author_conditions()


def _leaf(field, value):
    return {"column_id": f"last_known_institutions.{field}", "value": value}


class AuthorConditionsTests(TestCase):
    def test_one_value_of_one_filter_is_a_single_condition(self):
        # Act / Assert
        self.assertEqual(_conditions(countries=("DE",)), _leaf("country_code", "DE"))
        self.assertEqual(_conditions(sectors=("industry",)), _leaf("type", "company"))
        self.assertEqual(
            _conditions(institutions_include=(("I10", "Example University"),)),
            _leaf("lineage", "I10"),
        )

    def test_values_are_alternatives_and_filters_are_all_required(self):
        # Arrange
        filters = {
            "countries": ("DE", "FR"),
            "sectors": ("industry", "other"),
            "institutions_include": (
                ("I10", "Example University"),
                ("I11", "Example Institute"),
            ),
        }

        # Act
        conditions = _conditions(**filters)

        # Assert
        self.assertEqual(
            conditions,
            {
                "join": "and",
                "filters": [
                    {
                        "join": "or",
                        "filters": [
                            _leaf("country_code", "DE"),
                            _leaf("country_code", "FR"),
                        ],
                    },
                    {
                        "join": "or",
                        "filters": [
                            _leaf("type", kind)
                            for kind in ("company", "archive", "funder", "other")
                        ],
                    },
                    {
                        "join": "or",
                        "filters": [_leaf("lineage", "I10"), _leaf("lineage", "I11")],
                    },
                ],
            },
        )

    def test_not_from_last_published_and_experience_add_no_condition(self):
        # Arrange
        others = {
            "institutions_exclude": (("I20", "Example Corp"),),
            "published_within_years": 3,
            "experience": ("0-5",),
        }

        # Act / Assert
        self.assertIsNone(_conditions(**others))
        self.assertEqual(
            _conditions(countries=("DE",), **others), _leaf("country_code", "DE")
        )

    def test_all_three_sectors_and_no_filters_are_no_condition(self):
        # Act / Assert
        self.assertIsNone(_conditions(sectors=("academia", "industry", "other")))
        self.assertIsNone(_conditions())

    def test_the_conditions_match_the_author_lookup_filters(self):
        # Arrange
        check = FilterCheck(
            SearchFilters(
                countries=("DE", "FR"),
                sectors=("academia",),
                institutions_include=(("I10", "Example University"),),
            ),
            year=YEAR,
        )

        # Act
        conditions = check.author_conditions()

        # Assert: the same fields and values as the /authors filter.
        as_filters = [
            (
                branch["filters"][0]["column_id"],
                "|".join(leaf["value"] for leaf in branch["filters"]),
            )
            if "join" in branch
            else (branch["column_id"], branch["value"])
            for branch in conditions["filters"]
        ]
        self.assertEqual(as_filters, check.author_filters())


class DescribeTests(TestCase):
    def test_the_chat_line_reads_like_the_contract_example(self):
        # Arrange
        filters = SearchFilters(countries=("DE", "FR"), sectors=("industry",))

        # Act / Assert
        self.assertEqual(
            changed_line(filters), "Filters changed: Germany, France; industry only"
        )

    def test_every_filter_reads_in_the_line(self):
        # Arrange
        filters = SearchFilters(
            institutions_include=(("I1", "Example University"),),
            institutions_exclude=(("I2", "Example Corp"),),
            published_within_years=1,
            experience=("0-5", "16+"),
        )

        # Act / Assert
        self.assertEqual(
            changed_line(filters),
            "Filters changed: only at Example University; not from Example Corp; "
            "published in the last year; 0-5 or 16+ years since first paper",
        )
        self.assertEqual(changed_line(SearchFilters()), "Filters changed: none")


class ShownSectorTests(TestCase):
    def test_the_shown_sector_is_the_one_that_passed_the_filter(self):
        # Arrange: first current institution a university, second a company.
        values = person_values(
            _author(_institution("I1"), _institution("I2", kind="company"))
        )

        # Act / Assert
        self.assertEqual(shown_sector(values), "academia")
        self.assertEqual(
            shown_sector(values, SearchFilters(sectors=("industry",))), "industry"
        )
        self.assertEqual(shown_sector(values, SearchFilters()), "academia")


class FilterOptionsTests(TestCase):
    def test_the_chips_are_places_not_continents(self):
        # Arrange
        from research_ai.services.recruiting_chat.filter_options import (
            filter_options,
        )

        # Act
        regions = filter_options()["regions"]

        # Assert
        self.assertEqual(
            [(r["id"], r["countries"]) for r in regions],
            [("us", ["US"]), ("uk", ["GB"]), ("ca", ["CA"]), ("eu", list(EU))],
        )

    def test_every_named_region_is_what_the_agent_gets_for_it(self):
        # Arrange
        from research_ai.services.recruiting_chat.countries import (
            COUNTRIES,
            NAMED_REGIONS,
            expand_region,
        )
        from research_ai.services.recruiting_chat.filter_options import (
            filter_options,
        )

        # Act
        regions = filter_options()["named_regions"]

        # Assert
        self.assertEqual(len(regions), len(NAMED_REGIONS))
        for region, (_id, _label, key) in zip(regions, NAMED_REGIONS, strict=True):
            with self.subTest(region=region["id"]):
                self.assertEqual(tuple(region["countries"]), expand_region(key))
                self.assertLessEqual(set(region["countries"]), set(COUNTRIES))
        europe = set(regions[1]["countries"])
        self.assertLessEqual({"GB", "XK"}, europe)
        self.assertFalse({"RU", "BY", "TR"} & europe)

    def test_countries_are_every_accepted_code_sorted_by_name(self):
        # Arrange
        from research_ai.services.recruiting_chat.countries import COUNTRIES
        from research_ai.services.recruiting_chat.filter_options import (
            filter_options,
        )

        # Act
        countries = filter_options()["countries"]

        # Assert
        names = [country["name"] for country in countries]
        self.assertEqual(names, sorted(names, key=str.casefold))
        self.assertEqual({c["code"] for c in countries}, set(COUNTRIES))
        self.assertIn({"code": "XK", "name": "Kosovo"}, countries)
