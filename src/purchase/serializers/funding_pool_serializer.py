from decimal import Decimal

from rest_framework import serializers

from purchase.models import FundingPool
from purchase.related_models.constants import (
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
)
from purchase.related_models.constants.currency import RSC, USD
from purchase.related_models.constants.fundraise import USD_FUNDRAISE_FEE_PERCENT
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.services.funding_pool_contributors_service import (
    FundingPoolContributorsService,
    FundingPoolContributorsSummary,
)
from researchhub.serializers import DynamicModelFieldSerializer
from user.serializers import DynamicUserSerializer

# The pool shape for a single RFP: what the RFP page renders, contributors
# included. Feeds and list endpoints never name `contributors`, so the
# serializer leaves it out for them (see DynamicFundingPoolSerializer). The
# grant feed ranks a whole page's contributors in one batch instead, and
# writes them with `serialize_funding_pool_contributors`.
FUNDING_POOL_AMOUNT_FIELDS = (
    "id",
    "amount_holding",
    "amount_distributed",
    "amount_raised",
    "amount_refunded",
    "status",
    "accepts_daf",
    "daf_amount_raised",
    "daf_amount_holding",
    "daf_amount_distributed",
)

FUNDING_POOL_DETAIL_FIELDS = (*FUNDING_POOL_AMOUNT_FIELDS, "contributors", "donate_gg")

# The user fields of each listed contributor.
FUNDING_POOL_CONTRIBUTOR_FIELDS = {
    "_include_fields": (
        "id",
        "author_profile",
        "first_name",
        "last_name",
    )
}

# Serializer context that asks for the detail shape above. Spread it in only
# where one document is serialized: today that is the unified document
# detail endpoint, which feeds the RFP page.
FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT = {
    "pch_dgs_get_funding_pool": {"_include_fields": FUNDING_POOL_DETAIL_FIELDS},
    "pch_dfps_get_contributors": FUNDING_POOL_CONTRIBUTOR_FIELDS,
}


class FundingPoolContributionSerializer(serializers.Serializer):
    """Input validation for POST /api/funding_pool/{id}/create_contribution/."""

    amount = serializers.DecimalField(max_digits=19, decimal_places=10)
    amount_currency = serializers.ChoiceField(
        choices=[(RSC, RSC), (USD, USD)], default=RSC
    )
    use_credits = serializers.BooleanField(default=True)
    origin_fund_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Amount must be greater than zero.")
        return value

    def validate(self, data):
        if data.get("amount_currency") == USD and (
            data["amount"] != data["amount"].to_integral_value()
        ):
            raise serializers.ValidationError(
                {"amount": "USD amounts must be whole cents."}
            )
        return data


class FundingPoolDistributeSerializer(serializers.Serializer):
    """Input validation for POST /api/funding_pool/{id}/distribute/."""

    amount = serializers.DecimalField(max_digits=19, decimal_places=10)
    application_id = serializers.IntegerField()

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Amount must be greater than zero.")
        return value


class FundingPoolDistributeDafSerializer(serializers.Serializer):
    """Input validation for POST /api/funding_pool/{id}/distribute_daf/."""

    amount_cents = serializers.IntegerField(
        min_value=MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS
    )
    application_id = serializers.IntegerField()


# Donate.gg reports what it pays an RFP after its own fee. Like DAF gifts, RFP
# pages show what goes to the research, so our USD fee comes off.
DONATE_GG_NET_SHARE = Decimal(100 - USD_FUNDRAISE_FEE_PERCENT) / 100


class DynamicFundingPoolSerializer(DynamicModelFieldSerializer):
    donate_gg = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    amount_holding = serializers.SerializerMethodField()
    amount_distributed = serializers.SerializerMethodField()
    amount_raised = serializers.SerializerMethodField()
    amount_refunded = serializers.SerializerMethodField()
    accepts_daf = serializers.SerializerMethodField()
    daf_amount_raised = serializers.SerializerMethodField()
    daf_amount_holding = serializers.SerializerMethodField()
    daf_amount_distributed = serializers.SerializerMethodField()
    contributors = serializers.SerializerMethodField()

    class Meta:
        model = FundingPool
        exclude = ("donate_gg_raised_usd", "donate_gg_live", "donate_gg_checked_at")

    def __init__(self, *args, **kwargs):
        # `contributors` runs queries per pool, so a caller has to name it in
        # `_include_fields` to get it. The `__all__` default leaves it out,
        # which keeps list endpoints and feeds from paying for it by accident.
        requested = kwargs.get("_include_fields")
        super().__init__(*args, **kwargs)
        if requested is None or requested == "__all__":
            self.fields.pop("contributors", None)
            self.fields.pop("donate_gg", None)

    def get_donate_gg(self, pool):
        if pool.donate_gg_live is None:
            return None
        to_rsc = _usd_to_rsc_or_none()
        request = self.context.get("request")
        is_moderator = bool(request and getattr(request.user, "moderator", False))
        coins, named_usd = [], Decimal(0)
        for coin in pool.donate_gg_coins.all():
            unnamed = not (coin.name or coin.symbol)
            if unnamed or not coin.raised_usd or (coin.hidden and not is_moderator):
                continue
            usd = coin.raised_usd * DONATE_GG_NET_SHARE
            if not coin.hidden:
                named_usd += usd
            coins.append(
                {
                    "id": coin.id,
                    "name": coin.name,
                    "symbol": coin.symbol,
                    "hidden": coin.hidden,
                    "amount": _amount(usd, to_rsc),
                }
            )
        coins.sort(key=lambda c: -c["amount"]["usd"])
        total = pool.donate_gg_raised_usd * DONATE_GG_NET_SHARE
        # The total is its coins' sum; this only guards against a mismatch.
        other = max(Decimal(0), total - named_usd)
        return {
            "live": pool.donate_gg_live,
            **_amount(total, to_rsc),
            "coins": coins,
            "other": _amount(other, to_rsc),
        }

    def get_created_by(self, pool):
        context = self.context
        _context_fields = context.get("pch_dfps_get_created_by", {})
        serializer = DynamicUserSerializer(
            pool.created_by, context=context, **_context_fields
        )
        return serializer.data

    @staticmethod
    def _amount_currency_dict(rsc_amount):
        if rsc_amount == 0:
            usd_amount = 0
        else:
            try:
                usd_amount = RscExchangeRate.rsc_to_usd(float(rsc_amount))
            except AttributeError:
                usd_amount = None
        return {
            "rsc": rsc_amount,
            "usd": usd_amount,
        }

    def get_amount_holding(self, pool):
        return self._amount_currency_dict(pool.amount_holding)

    def get_amount_distributed(self, pool):
        return self._amount_currency_dict(pool.amount_distributed)

    def get_amount_refunded(self, pool):
        return self._amount_currency_dict(pool.amount_refunded)

    def get_amount_raised(self, pool):
        """RSC raised plus DAF dollars, as one total in both currencies."""
        return self._with_daf_usd(
            self._amount_currency_dict(pool.amount_raised),
            pool.daf_raised_cents(),
        )

    @staticmethod
    def _with_daf_usd(total: dict, daf_cents: int) -> dict:
        """Fold DAF dollars into an RSC/USD total.

        Without an exchange rate the DAF dollars can't be expressed in RSC, so
        the total keeps its RSC figure and reports ``usd`` as unknown, the same
        as the RSC-only missing-rate path. A zero RSC amount skips the rate
        lookup in ``_amount_currency_dict``, so a DAF-only pool reaches the
        conversion here even when no rate exists.
        """
        daf_usd = daf_cents / 100
        if not daf_usd or total["usd"] is None:
            return total
        try:
            daf_rsc = RscExchangeRate.usd_to_rsc(daf_usd)
        except AttributeError:
            return {"rsc": total["rsc"], "usd": None}
        return {
            "rsc": total["rsc"] + Decimal(str(daf_rsc)),
            "usd": total["usd"] + daf_usd,
        }

    def get_accepts_daf(self, pool):
        return pool.accepts_daf

    @staticmethod
    def _usd_dict(cents: int) -> dict:
        return {"usd": cents / 100}

    def get_daf_amount_raised(self, pool):
        return self._usd_dict(pool.daf_raised_cents())

    def get_daf_amount_holding(self, pool):
        return self._usd_dict(pool.daf_holding_cents())

    def get_daf_amount_distributed(self, pool):
        return self._usd_dict(pool.daf_distributed_cents())

    def get_contributors(self, pool):
        """
        Every contributor with their RSC/USD totals, largest first, plus the count.
        """
        return serialize_funding_pool_contributors(
            FundingPoolContributorsService().get_summary(pool.id), self.context
        )


def serialize_funding_pool_contributors(
    summary: FundingPoolContributorsSummary, context: dict
) -> dict:
    """A pool's `contributors` field: how many contributed, and each listed
    contributor with their RSC/USD total, DAF dollars included.

    The RFP page and the grant feed both use it, so they ship one shape. Name
    the user fields in the context's `pch_dfps_get_contributors`.
    """
    fields = context.get("pch_dfps_get_contributors", {})
    top = []
    for contributor in summary["top"]:
        user_result = DynamicUserSerializer(
            contributor["user"], context=context, **fields
        ).data
        user_result["total_contribution"] = DynamicFundingPoolSerializer._with_daf_usd(
            DynamicFundingPoolSerializer._amount_currency_dict(
                contributor["total_rsc"]
            ),
            contributor["total_daf_usd_cents"],
        )
        top.append(user_result)

    return {"total": summary["total"], "top": top}


def _usd_to_rsc_or_none():
    """A USD to RSC converter, or one that gives None without an exchange rate."""

    def convert(usd):
        try:
            return RscExchangeRate.usd_to_rsc(usd) if usd else 0
        except AttributeError:
            return None

    return convert


def _amount(usd, to_rsc):
    usd = float(usd)
    return {"usd": usd, "rsc": to_rsc(usd)}
