"""The location filter's choices, for the filter rail: ``filter_options``.

Built from ``countries`` so the rail and the agent's ``set_filters`` share
one list of countries and one definition of each region.
"""

from functools import cache

from research_ai.services.recruiting_chat.countries import (
    COUNTRIES,
    RAIL_REGIONS,
    expand_region,
)


@cache
def filter_options() -> dict:
    """Every country code the location filter accepts, sorted by name, and
    the rail's region chips with their codes. Static, so built once."""
    countries = sorted(COUNTRIES.items(), key=lambda item: item[1].casefold())
    return {
        "countries": [{"code": code, "name": name} for code, name in countries],
        "regions": [
            {"id": region_id, "label": label, "countries": list(expand_region(key))}
            for region_id, label, key in RAIL_REGIONS
        ],
    }
