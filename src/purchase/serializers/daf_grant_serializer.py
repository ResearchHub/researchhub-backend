from rest_framework import serializers

from purchase.models import DafGrant
from purchase.related_models.constants import (
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
)


class DafGrantSerializer(serializers.ModelSerializer):
    grant_purpose = serializers.CharField(read_only=True)

    class Meta:
        model = DafGrant
        fields = [
            "id",
            "fundraise",
            "funding_pool",
            "amount_cents",
            "fee_cents",
            "sponsor",
            "reference_code",
            "grant_purpose",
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

    def validate(self, attrs: dict) -> dict:
        """Require a grant to fund exactly one proposal or RFP."""
        if bool(attrs.get("fundraise")) == bool(attrs.get("funding_pool")):
            raise serializers.ValidationError(
                "Give either a fundraise or a funding pool."
            )
        return attrs


class DafGrantDonorSerializer(serializers.Serializer):
    """The donor's name on their DAF account and address, for the pledge."""

    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    address_line1 = serializers.CharField(max_length=255)
    city = serializers.CharField(max_length=150)


class ModeratorDafGrantSerializer(DafGrantSerializer):
    donor_name = serializers.CharField(source="user.full_name", read_only=True)
    donor_email = serializers.EmailField(source="user.email", read_only=True)
    title = serializers.CharField(
        source="unified_document.get_display_title", read_only=True
    )

    class Meta(DafGrantSerializer.Meta):
        fields = DafGrantSerializer.Meta.fields + [
            "donor_name",
            "donor_email",
            "title",
        ]
