from rest_framework import serializers

from purchase.models import (
    RscExchangeRate,
)


class RscExchangeRateSerializer(serializers.ModelSerializer):
    class Meta:
        model = RscExchangeRate
        fields = "__all__"
