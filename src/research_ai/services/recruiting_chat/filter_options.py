"""The location filter's choices, for the filter rail: ``filter_options``.

Built from ``countries`` so the rail and the agent's ``set_filters`` share
one list of countries and one definition of each region.
"""

from functools import cache

from research_ai.services.recruiting_chat.countries import (
    COUNTRIES,
    NAMED_REGIONS,
    RAIL_SHORTCUTS,
    expand_region,
)


@cache
def filter_options() -> dict:
    """Every country code the location filter accepts, sorted by name, the
    rail's chips (``regions``) and the regions it shows by name
    (``named_regions``), with their codes. Static, so built once."""
    countries = sorted(COUNTRIES.items(), key=lambda item: item[1].casefold())
    return {
        "countries": [{"code": code, "name": name} for code, name in countries],
        "regions": [
            {"id": shortcut_id, "label": label, "countries": list(codes)}
            for shortcut_id, label, codes in RAIL_SHORTCUTS
        ],
        "named_regions": [
            {"id": region_id, "label": label, "countries": list(expand_region(key))}
            for region_id, label, key in NAMED_REGIONS
        ],
    }
