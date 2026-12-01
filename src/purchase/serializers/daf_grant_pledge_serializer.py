from rest_framework import serializers

from purchase.related_models.constants.daf import (
    DAF_GRANT_FUND_NAME,
    DAF_GRANT_RECIPIENT_EIN,
    DAF_GRANT_RECIPIENT_NAME,
    daf_grant_purpose,
)
from purchase.related_models.daf_grant_pledge_model import DafGrantPledge


class DafGrantPledgeSerializer(serializers.ModelSerializer):
    """A pledge as its donor sees it, with the fields to copy into the grant."""

    provider_label = serializers.CharField(
        source="get_provider_display", read_only=True
    )
    grant_amount_cents = serializers.IntegerField(read_only=True)
    grant_purpose = serializers.SerializerMethodField()
    recipient_name = serializers.SerializerMethodField()
    recipient_ein = serializers.SerializerMethodField()
    fund_name = serializers.SerializerMethodField()

    class Meta:
        model = DafGrantPledge
        fields = [
            "id",
            "fundraise",
            "provider",
            "provider_label",
            "amount_cents",
            "fee_cents",
            "grant_amount_cents",
            "reference_code",
            "status",
            "grant_purpose",
            "recipient_name",
            "recipient_ein",
            "fund_name",
            "created_date",
            "confirmed_date",
            "received_date",
            "cancelled_date",
        ]
        read_only_fields = fields

    def get_grant_purpose(self, obj: DafGrantPledge) -> str:
        return daf_grant_purpose(obj.reference_code)

    def get_recipient_name(self, obj: DafGrantPledge) -> str:
        return DAF_GRANT_RECIPIENT_NAME

    def get_recipient_ein(self, obj: DafGrantPledge) -> str:
        return DAF_GRANT_RECIPIENT_EIN

    def get_fund_name(self, obj: DafGrantPledge) -> str:
        return DAF_GRANT_FUND_NAME


class ModeratorDafGrantPledgeSerializer(DafGrantPledgeSerializer):
    """Adds who pledged and for which proposal, for staff matching grants."""

    user = serializers.SerializerMethodField()
    document_title = serializers.SerializerMethodField()
    contribution = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta(DafGrantPledgeSerializer.Meta):
        fields = DafGrantPledgeSerializer.Meta.fields + [
            "user",
            "document_title",
            "contribution",
        ]
        read_only_fields = fields

    def get_user(self, obj: DafGrantPledge) -> dict:
        user = obj.user
        return {
            "id": user.id,
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
        }

    def get_document_title(self, obj: DafGrantPledge) -> str:
        unified_document = obj.fundraise.unified_document
        return unified_document.get_display_title() if unified_document else ""


class DafGrantPledgeCreateSerializer(serializers.Serializer):
    fundraise_id = serializers.IntegerField()
    amount_cents = serializers.IntegerField(min_value=1)
    provider = serializers.ChoiceField(choices=DafGrantPledge.Provider.choices)
