from .related_models.aggregate_purchase_model import AggregatePurchase
from .related_models.balance_model import Balance
from .related_models.daf_grant_model import DafGrant
from .related_models.donate_gg_coin_model import DonateGgCoin
from .related_models.endaoment_account_model import EndaomentAccount
from .related_models.funding_distribution_model import FundingDistribution
from .related_models.funding_pool_model import FundingPool
from .related_models.fundraise_model import Fundraise
from .related_models.grant_application_model import GrantApplication
from .related_models.grant_model import Grant
from .related_models.payment_model import Payment
from .related_models.purchase_model import Purchase
from .related_models.rsc_exchange_rate_model import RscExchangeRate
from .related_models.rsc_purchase_fee import RscPurchaseFee
from .related_models.subscription_model import StripeCustomer, Subscription
from .related_models.usd_fundraise_contribution_model import UsdFundraiseContribution
from .related_models.wallet_model import Wallet

migratables = (
    AggregatePurchase,
    Balance,
    DafGrant,
    DonateGgCoin,
    EndaomentAccount,
    FundingDistribution,
    FundingPool,
    Fundraise,
    Grant,
    GrantApplication,
    Payment,
    Purchase,
    RscExchangeRate,
    RscPurchaseFee,
    StripeCustomer,
    Subscription,
    UsdFundraiseContribution,
    Wallet,
)
