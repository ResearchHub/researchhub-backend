from purchase.serializers.funding_pool_serializer import (
    FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT,
)

POST_FUNDRAISE_FIELDS = [
    "id",
    "status",
    "goal_amount",
    "goal_currency",
    "start_date",
    "end_date",
    "amount_raised",
    "contributors",
]

POST_GRANT_FIELDS = [
    "id",
    "status",
    "amount",
    "currency",
    "organization",
    "description",
    "start_date",
    "end_date",
    "created_by",
    "contacts",
    "applications",
    "application_visibility",
    "funding_mechanism",
    "accepts_daf",
    "funding_pool",
]


# People attached to a post's funding are shown as a name and a profile. The
# user serializer has no default field limit, so anything not listed here
# (email, balances, staff flags) would be sent to every visitor.
FUNDING_PERSON_FIELDS = ["id", "author_profile", "first_name", "last_name"]


def post_funding_context(parent_context: dict) -> dict:
    """Return the serializer context for a post's grant and fundraise.

    Pool contributors cost queries per post, so they are only included when
    the parent context asks for them (the post detail endpoint does).
    """
    context = {
        # Propagate the request so nested serializers resolve the viewer.
        "request": parent_context.get("request"),
        "doc_duds_get_fundraise": {"_include_fields": POST_FUNDRAISE_FIELDS},
        "doc_duds_get_grant": {"_include_fields": POST_GRANT_FIELDS},
        "pch_dfs_get_contributors": {"_include_fields": FUNDING_PERSON_FIELDS},
        "pch_dgs_get_contacts": {"_include_fields": FUNDING_PERSON_FIELDS},
        "pch_dgs_get_created_by": {"_include_fields": FUNDING_PERSON_FIELDS},
    }
    for key in FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT:
        if key in parent_context:
            context[key] = parent_context[key]
    return context
