"""researchhub URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.2/topics/http/urls/
"""

import debug_toolbar
from dj_rest_auth.mfa.views import MFALoginView
from dj_rest_auth.views import (
    LogoutView,
    PasswordChangeView,
    PasswordResetConfirmView,
    PasswordResetView,
)
from django.conf import settings
from django.urls import include, path, re_path
from django_ses.views import SESEventWebhookView
from health_check import Cache, Database
from health_check.views import HealthCheckView
from rest_framework import routers

import hub.views
import invite.views as invite_views
import new_feature_release.views
import note.views as note_views
import notification.views
import oauth.views
import paper.views as paper_views
import purchase.views
import reputation.views
import researchhub.views
import researchhub_document.views as researchhub_document_views
import search.urls
import user.views
from analytics.views import AmplitudeWebhookView
from feed.views import (
    ActivityFeedViewSet,
    FeaturedItemViewSet,
    FeedViewSet,
    FundingFeedViewSet,
    GrantFeedViewSet,
    JournalV2FeedViewSet,
    ModeratorFeedViewSet,
)
from mailing_list.views import EmailUnsubscribeView
from orcid.views import OrcidCallbackView, OrcidConnectView, OrcidFetchView
from organizations.views import NonprofitFundraiseLinkViewSet, NonprofitOrgViewSet
from purchase.views import (
    CircleWebhookView,
    DepositAddressView,
    DonateGgWebhookView,
    EndaomentCallbackView,
    EndaomentConnectView,
    EndaomentDisconnectView,
    EndaomentStatusView,
    EndaomentViewSet,
    stripe_webhook_view,
)
from researchhub.health_check import GitHashHealthCheck
from researchhub.views import AssetUploadView
from researchhub_comment.views.rh_comment_view import RhCommentViewSet
from review.views.review_availability_view import ReviewAvailabilityView
from review.views.review_view import ReviewViewSet
from topic_pool.views import PoolQuestionViewSet, TopicPoolViewSet
from user.views import author_views, editor_views, moderator_view, persona_webhook_view
from user.views.custom_verify_email_view import CustomVerifyEmailView
from user_lists.views import ListItemViewSet, ListViewSet

router = routers.DefaultRouter()


router.register(
    r"new_feature_release",
    new_feature_release.views.NewFeatureViewSet,
    basename="new_feature_release",
)

router.register(r"paper", paper_views.PaperViewSet, basename="paper")


router.register(r"author", author_views.AuthorViewSet, basename="author")

router.register(r"hub", hub.views.HubViewSet, basename="hub")

router.register(r"university", user.views.UniversityViewSet, basename="university")

router.register(r"major", user.views.MajorViewSet, basename="major")

router.register(
    r"organization", user.views.OrganizationViewSet, basename="organization"
)

router.register(r"audit", user.views.AuditViewSet, basename="audit")

router.register(r"leaderboard", user.views.LeaderboardViewSet, basename="leaderboard")

router.register(
    r"payment/coinbase", purchase.views.CoinbaseViewSet, basename="coinbase"
)

router.register(
    r"notification", notification.views.NotificationViewSet, basename="notification"
)

router.register(r"purchase", purchase.views.PurchaseViewSet, basename="purchase")

router.register(
    r"donate_gg_coin",
    purchase.views.DonateGgCoinViewSet,
    basename="donate_gg_coin",
)

router.register(r"endaoment", EndaomentViewSet, basename="endaoment")

router.register(r"transactions", purchase.views.BalanceViewSet, basename="transactions")

router.register(r"user", user.views.UserViewSet)

router.register(r"list", ListViewSet, basename="list")

router.register(r"withdrawal", reputation.views.WithdrawalViewSet)

router.register(r"deposit", reputation.views.DepositViewSet)

router.register(r"bounty", reputation.views.BountyViewSet)

router.register(
    r"staking_yield", reputation.views.StakingYieldViewSet, basename="staking_yield"
)

router.register(r"moderator", moderator_view.ModeratorView, basename="moderator")

router.register(
    r"researchhubpost",
    researchhub_document_views.ResearchhubPostViewSet,
    basename="researchhubpost",
)

router.register(
    r"researchhub_unified_document",
    researchhub_document_views.ResearchhubUnifiedDocumentViewSet,
    basename="researchhub_unified_document",
)

router.register(r"note", note_views.NoteViewSet, basename="notes")

router.register(r"note_content", note_views.NoteContentViewSet, basename="note_content")

router.register(r"note_draft", note_views.NoteDraftViewSet, basename="note_draft")

router.register(
    r"note_template", note_views.NoteTemplateViewSet, basename="note_template"
)

router.register(
    r"invite/organization",
    invite_views.OrganizationInvitationViewSet,
    basename="organization_invite",
)

router.register(
    r"invite/note", invite_views.NoteInvitationViewSet, basename="note_invite"
)

router.register(r"gatekeeper", user.views.GatekeeperViewSet, basename="gatekeeper")

router.register(
    r"researchhub_unified_document/([0-9]+)/review", ReviewViewSet, basename="review"
)

router.register(
    r"exchange_rate", purchase.views.RscExchangeRateViewSet, basename="exchange_rate"
)
router.register(
    r"(?P<model>\w+)/(?P<model_object_id>[0-9]+)/comments",
    RhCommentViewSet,
    basename="rh_comments",
)

router.register(r"fundraise", purchase.views.FundraiseViewSet, basename="fundraise")

router.register(r"daf_grant", purchase.views.DafGrantViewSet, basename="daf_grant")

router.register(r"funder", purchase.views.FunderViewSet, basename="funder")

router.register(
    r"funding_pool", purchase.views.FundingPoolViewSet, basename="funding_pool"
)

router.register(r"grant", purchase.views.GrantViewSet, basename="grant")

router.register(r"topic_pool", TopicPoolViewSet, basename="topic_pool")

router.register(r"pool_question", PoolQuestionViewSet, basename="pool_question")

router.register(r"activity_feed", ActivityFeedViewSet, basename="activity_feed")

router.register(r"feed", FeedViewSet, basename="feed")

router.register(r"moderator_feed", ModeratorFeedViewSet, basename="moderator_feed")

router.register(r"funding_feed", FundingFeedViewSet, basename="funding_feed")

router.register(r"grant_feed", GrantFeedViewSet, basename="grant_feed")

router.register(r"featured_items", FeaturedItemViewSet, basename="featured_items")

router.register(r"journal_v2_feed", JournalV2FeedViewSet, basename="journal_v2_feed")

urlpatterns = [
    # Health check
    path(
        r"health/"
        + (settings.HEALTH_CHECK_TOKEN + "/" if settings.HEALTH_CHECK_TOKEN else ""),
        HealthCheckView.as_view(checks=[Cache, Database, GitHashHealthCheck]),
        name="health_check",
    ),
    path(
        "api/researchhubpost/create_registered_report_draft/",
        researchhub_document_views.RegisteredReportDraftView.as_view(),
        name="registered-report-draft",
    ),
    path(
        "api/email/unsubscribe/",
        EmailUnsubscribeView.as_view(),
        name="email_unsubscribe",
    ),
    path("api/user/", include("user.urls")),
    re_path(r"^api/", include(router.urls)),
    # Nested routes for list items
    path(
        "api/list/default/item/",
        ListItemViewSet.as_view({"post": "create"}),
        name="list-item-favorite-add",
    ),
    path(
        "api/list/<int:list_id>/item/",
        ListItemViewSet.as_view({"get": "list", "post": "create"}),
        name="list-items",
    ),
    path(
        "api/list/<int:list_id>/item/<int:item_id>/",
        ListItemViewSet.as_view({"delete": "destroy"}),
        name="list-item-detail",
    ),
    path("api/orcid/connect/", OrcidConnectView.as_view(), name="orcid_connect"),
    path("api/orcid/callback/", OrcidCallbackView.as_view(), name="orcid_callback"),
    path("api/orcid/fetch/", OrcidFetchView.as_view(), name="orcid_fetch"),
    # Endaoment OAuth endpoints
    path(
        "api/endaoment/connect/",
        EndaomentConnectView.as_view(),
        name="endaoment_connect",
    ),
    path(
        "api/endaoment/disconnect/",
        EndaomentDisconnectView.as_view(),
        name="endaoment_disconnect",
    ),
    path(
        "api/endaoment/callback/",
        EndaomentCallbackView.as_view(),
        name="endaoment_callback",
    ),
    path(
        "api/endaoment/status/",
        EndaomentStatusView.as_view(),
        name="endaoment_status",
    ),
    # TODO: calvinhlee - consolidate all mod views into 1 set
    path("api/get_hub_active_contributors/", editor_views.get_hub_active_contributors),
    path(
        "api/moderators/get_editors_by_contributions/",
        editor_views.get_editors_by_contributions,
    ),
    path("api/search/", include(search.urls)),
    path("api/research_ai/", include("research_ai.urls")),
    path("api/ai_peer_review/", include("ai_peer_review.urls")),
    # Referral endpoints
    path("api/referral/", include("referral.urls")),
    # Organization endpoints
    path(
        "api/organizations/non-profit/search/",
        NonprofitOrgViewSet.as_view({"get": "search"}),
        name="nonprofit-orgs-search",
    ),
    path(
        "api/organizations/non-profit/create/",
        NonprofitFundraiseLinkViewSet.as_view({"post": "create_nonprofit"}),
        name="nonprofit-create",
    ),
    path(
        "api/organizations/non-profit/link_to_fundraise/",
        NonprofitFundraiseLinkViewSet.as_view({"post": "link_to_fundraise"}),
        name="nonprofit-link-to-fundraise",
    ),
    path(
        "api/organizations/non-profit/get_by_fundraise/",
        NonprofitFundraiseLinkViewSet.as_view({"get": "get_by_fundraise"}),
        name="nonprofit-get-by-fundraise",
    ),
    path(
        "api/auth/google/login/", oauth.views.GoogleLogin.as_view(), name="google_login"
    ),
    path("api/auth/x/login/", oauth.views.XLogin.as_view(), name="x_login"),
    path(
        "api/auth/register/verify-email/",
        CustomVerifyEmailView.as_view(),
        name="rest_verify_email",
    ),
    re_path(r"api/auth/register/", include("dj_rest_auth.registration.urls")),
    re_path(r"api/auth/login/", MFALoginView.as_view(), name="rest_login"),
    re_path(r"api/auth/", include("dj_rest_auth.mfa.urls")),
    path("api/auth/passkeys/", include("dj_rest_auth.passkeys.urls")),
    re_path(r"api/auth/logout/", LogoutView.as_view(), name="rest_logout"),
    re_path(
        r"api/auth/password-reset/$", PasswordResetView.as_view(), name="password-reset"
    ),
    re_path(
        r"api/auth/confirm/$",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    re_path(
        r"api/auth/password-change/$",
        PasswordChangeView.as_view(),
        name="password-change",
    ),
    re_path(
        r"^password-reset/confirm/(?P<uidb64>[0-9A-Za-z_\-]+)/(?P<token>[0-9A-Za-z]{1,13}-[0-9A-Za-z]{1,32})/$",
        PasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path("", researchhub.views.index, name="index"),
    path(
        "api/asset/upload/",
        AssetUploadView.as_view(),
        name="asset_upload",
    ),
    path("robots.txt", researchhub.views.robots_txt, name="robots_txt"),
    # OAuth 2.0 authorization server
    path("", include("oauth.urls")),
    #
    # Webhooks
    #
    path(
        "webhooks/amplitude/",
        AmplitudeWebhookView.as_view(),
        name="amplitude_webhook",
    ),
    path(
        "webhooks/circle/",
        CircleWebhookView.as_view(),
        name="circle_webhook",
    ),
    path(
        "webhooks/donate-gg/",
        DonateGgWebhookView.as_view(),
        name="donate_gg_webhook",
    ),
    path(
        "webhooks/persona/",
        persona_webhook_view.PersonaWebhookView.as_view(),
        name="persona_webhook",
    ),
    path(
        "webhooks/ses/",
        SESEventWebhookView.as_view(),
        name="ses_event_webhook",
    ),
    path(
        "webhooks/stripe/",
        stripe_webhook_view.StripeWebhookView.as_view(),
        name="stripe_webhook",
    ),
    path(
        "api/payment/checkout-session/",
        purchase.views.CheckoutView.as_view(),
        name="payment_view",
    ),
    path(
        "api/payment/payment-intent/",
        purchase.views.PaymentIntentView.as_view(),
        name="payment_intent_view",
    ),
    path(
        "api/payment/payment-intent/<str:payment_intent_id>/status/",
        purchase.views.PaymentIntentView.as_view(),
        name="payment_intent_status_view",
    ),
    path(
        "api/wallet/deposit-address/",
        DepositAddressView.as_view(),
        name="deposit_address",
    ),
    path(
        "api/review/availability/",
        ReviewAvailabilityView.as_view(),
        name="review_availability",
    ),
]

if "silk" in settings.INSTALLED_APPS:
    urlpatterns = [
        path("silk/", include("silk.urls", namespace="silk")),
    ] + urlpatterns

if settings.USE_DEBUG_TOOLBAR:
    urlpatterns += [path("__debug__/", include(debug_toolbar.urls))]
