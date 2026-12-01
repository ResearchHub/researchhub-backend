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


class DafGrantDonorSerializer(serializers.ModelSerializer):
    """The name on the donor's DAF account and their address, given on confirm."""

    class Meta:
        model = DafGrant
        fields = ["first_name", "last_name", "address_line1", "city"]
        extra_kwargs = {
            field: {"required": True, "allow_blank": False} for field in fields
        }


class ModeratorDafGrantSerializer(DafGrantSerializer):
    account_name = serializers.CharField(source="user.full_name", read_only=True)
    donor_email = serializers.EmailField(source="user.email", read_only=True)
    title = serializers.CharField(
        source="unified_document.get_display_title", read_only=True
    )
    post_id = serializers.IntegerField(
        source="unified_document.get_document.id", read_only=True
    )

    class Meta(DafGrantSerializer.Meta):
        fields = DafGrantSerializer.Meta.fields + [
            "first_name",
            "last_name",
            "account_name",
            "donor_email",
            "title",
            "post_id",
        ]
