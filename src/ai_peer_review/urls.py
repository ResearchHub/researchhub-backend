from django.urls import path

from ai_peer_review.views.editor_flow_views import (
    DecidePointsView,
    KeyInsightFactView,
    KeyInsightItemView,
    ProposalReviewFinishView,
    ProposalReviewReopenView,
    ReviewBountyPointsView,
)
from ai_peer_review.views.editorial_feedback_views import EditorialFeedbackUpsertView
from ai_peer_review.views.proposal_review_views import (
    GrantExecutiveSummaryView,
    ProposalReviewByGrantView,
    ProposalReviewCreateView,
    ProposalReviewDetailView,
    RFPSummaryView,
)

urlpatterns = [
    path("proposal-review/grant/<int:grant_id>/", ProposalReviewByGrantView.as_view()),
    path("proposal-review/<int:review_id>/", ProposalReviewDetailView.as_view()),
    path(
        "proposal-review/<int:review_id>/finish/",
        ProposalReviewFinishView.as_view(),
    ),
    path(
        "proposal-review/<int:review_id>/reopen/",
        ProposalReviewReopenView.as_view(),
    ),
    path("proposal-review/<int:review_id>/facts/", KeyInsightFactView.as_view()),
    path(
        "proposal-review/<int:review_id>/bounty-points/",
        ReviewBountyPointsView.as_view(),
    ),
    path("proposal-review/<int:review_id>/decide/", DecidePointsView.as_view()),
    path("key-insight-items/<int:item_id>/", KeyInsightItemView.as_view()),
    path("proposal-review/", ProposalReviewCreateView.as_view()),
    path(
        "editorial-feedback/<int:unified_document_id>/",
        EditorialFeedbackUpsertView.as_view(),
    ),
    path(
        "rfp/<int:grant_id>/executive-summary/",
        GrantExecutiveSummaryView.as_view(),
    ),
    path("rfp/<int:grant_id>/", RFPSummaryView.as_view()),
]
