from rest_framework import serializers

from purchase.models import DafGrant
from purchase.related_models.constants import (
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
)


class DafGrantSerializer(serializers.ModelSerializer):
    class Meta:
        model = DafGrant
        fields = [
            "id",
            "fundraise",
            "amount_cents",
            "fee_cents",
            "sponsor",
            "reference_code",
            "status",
            "created_date",
        ]
        read_only_fields = ["fee_cents", "reference_code", "status", "created_date"]
        extra_kwargs = {
            "amount_cents": {
                "min_value": MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
                "max_value": MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
            }
        }
