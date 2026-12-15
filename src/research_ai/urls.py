from django.urls import path

from research_ai.views.agent_file_views import (
    AgentFileCompleteView,
    AgentFileDetailView,
    AgentFileDownloadView,
    AgentFileLimitsView,
    AgentFileListCreateView,
)
from research_ai.views.assistant_chat_views import (
    AssistantChatCancelView,
    AssistantChatDetailView,
    AssistantChatListCreateView,
    AssistantChatMessageView,
)
from research_ai.views.assistant_profile_views import (
    AssistantAuthorSearchView,
    AssistantInstitutionView,
    AssistantOrcidView,
    AssistantProfileView,
    AssistantPublicationsView,
)
from research_ai.views.cover_image_views import (
    CoverImageGenerationCreateView,
    CoverImageGenerationDetailView,
)
from research_ai.views.email_views import (
    BulkGenerateEmailView,
    GeneratedEmailDetailView,
    GeneratedEmailListView,
    GenerateEmailView,
    InviteRfpApplicantsView,
    PreviewEmailView,
    SendEmailView,
)
from research_ai.views.expert_finder_views import (
    ExpertDetailView,
    ExpertListView,
    ExpertSearchAddExpertView,
    ExpertSearchDetailView,
    ExpertSearchListCreateView,
    ExpertSearchProgressStreamView,
    ExpertSearchWorkView,
    InvitedExpertEditorsOverviewView,
    InvitedExpertOverviewView,
)
from research_ai.views.model_views import (
    AvailableModelsView,
    InvitedTierGrantView,
    UsageBudgetStatusView,
)
from research_ai.views.notebook_chat_views import (
    NotebookChatCancelView,
    NotebookChatDetailView,
    NotebookChatListCreateView,
    NotebookChatMessageView,
)
from research_ai.views.proposal_draft_views import (
    ProposalDraftCancelView,
    ProposalDraftCreateView,
    ProposalDraftDetailView,
)
from research_ai.views.prospect_views import (
    ProspectLeadDetailView,
    ProspectLeadListView,
    ProspectPeopleView,
    ProspectPersonView,
    ProspectRunsView,
    ProspectWatchlistAccountView,
    ProspectWatchlistView,
)
from research_ai.views.recruiting_admin_views import (
    RecruitingAdminAccountsView,
    RecruitingAdminGrantView,
    RecruitingAdminInviteDetailView,
    RecruitingAdminInvitesView,
    RecruitingAdminRevokeView,
)
from research_ai.views.recruiting_chat_views import (
    RecruitingAccessView,
    RecruitingChatCancelView,
    RecruitingChatDetailView,
    RecruitingChatListCreateView,
    RecruitingChatMessageView,
    RecruitingFeedbackView,
    RecruitingFilterOptionsView,
    RecruitingFiltersView,
    RecruitingInstitutionSearchView,
    RecruitingListExportView,
    RecruitingListPersonEmailView,
    RecruitingListPersonFeedbackView,
    RecruitingListPersonView,
    RecruitingListView,
    RecruitingPassCheckoutView,
    RecruitingPassPortalView,
    RecruitingRefillView,
)
from research_ai.views.social_share_views import SharePostView
from research_ai.views.template_views import TemplateDetailView, TemplateListView
from research_ai.views.transcription_views import (
    TranscriptionCreateView,
    TranscriptionDetailView,
)

urlpatterns = [
    path("models/", AvailableModelsView.as_view()),
    path("usage-budget/", UsageBudgetStatusView.as_view()),
    path("invited-tier/<int:user_id>/", InvitedTierGrantView.as_view()),
    path("expert-finder/searches/", ExpertSearchListCreateView.as_view()),
    path(
        "expert-finder/searches/<int:search_id>/",
        ExpertSearchDetailView.as_view(),
    ),
    path(
        "expert-finder/searches/<int:search_id>/experts/",
        ExpertSearchAddExpertView.as_view(),
    ),
    path(
        "expert-finder/experts/",
        ExpertListView.as_view(),
    ),
    path(
        "expert-finder/experts/<int:expert_id>/",
        ExpertDetailView.as_view(),
    ),
    path(
        "expert-finder/overview/",
        InvitedExpertOverviewView.as_view(),
    ),
    path(
        "expert-finder/editors-overview/",
        InvitedExpertEditorsOverviewView.as_view(),
    ),
    path(
        "expert-finder/work/<int:unified_document_id>/",
        ExpertSearchWorkView.as_view(),
    ),
    path(
        "expert-finder/progress/<int:search_id>/",
        ExpertSearchProgressStreamView.as_view(),
    ),
    path("expert-finder/generate-email/", GenerateEmailView.as_view()),
    path(
        "expert-finder/generate-emails-bulk/",
        BulkGenerateEmailView.as_view(),
    ),
    path(
        "expert-finder/emails/",
        GeneratedEmailListView.as_view(),
    ),
    path(
        "expert-finder/emails/preview/",
        PreviewEmailView.as_view(),
    ),
    path(
        "expert-finder/emails/send/",
        SendEmailView.as_view(),
    ),
    path(
        "expert-finder/emails/<int:email_id>/",
        GeneratedEmailDetailView.as_view(),
    ),
    path("expert-finder/templates/", TemplateListView.as_view()),
    path(
        "expert-finder/templates/<int:template_id>/",
        TemplateDetailView.as_view(),
    ),
    path(
        "expert-finder/rfp/<int:grant_id>/invite-applicants/",
        InviteRfpApplicantsView.as_view(),
    ),
    path(
        "expert-finder/proposal-drafts/",
        ProposalDraftCreateView.as_view(),
    ),
    path(
        "expert-finder/proposal-drafts/<int:draft_id>/",
        ProposalDraftDetailView.as_view(),
    ),
    path(
        "expert-finder/proposal-drafts/<int:draft_id>/cancel/",
        ProposalDraftCancelView.as_view(),
    ),
    path(
        "notebook/notes/<int:note_id>/chats/",
        NotebookChatListCreateView.as_view(),
    ),
    path(
        "notebook/notes/<int:note_id>/chats/<int:conversation_id>/",
        NotebookChatDetailView.as_view(),
    ),
    path(
        "notebook/notes/<int:note_id>/chats/<int:conversation_id>/messages/",
        NotebookChatMessageView.as_view(),
    ),
    path(
        "notebook/notes/<int:note_id>/chats/<int:conversation_id>/cancel/",
        NotebookChatCancelView.as_view(),
    ),
    path("assistant/profile/", AssistantProfileView.as_view()),
    path("assistant/openalex/search/", AssistantAuthorSearchView.as_view()),
    path("assistant/openalex/institutions/", AssistantInstitutionView.as_view()),
    path("assistant/openalex/orcid/", AssistantOrcidView.as_view()),
    path(
        "assistant/openalex/<str:author_id>/publications/",
        AssistantPublicationsView.as_view(),
    ),
    path("assistant/chats/", AssistantChatListCreateView.as_view()),
    path(
        "assistant/chats/<int:conversation_id>/",
        AssistantChatDetailView.as_view(),
    ),
    path(
        "assistant/chats/<int:conversation_id>/messages/",
        AssistantChatMessageView.as_view(),
    ),
    path(
        "assistant/chats/<int:conversation_id>/cancel/",
        AssistantChatCancelView.as_view(),
    ),
    path("prospects/people/", ProspectPeopleView.as_view()),
    path("prospects/people/<str:username>/", ProspectPersonView.as_view()),
    path("prospects/leads/", ProspectLeadListView.as_view()),
    path("prospects/leads/<int:lead_id>/", ProspectLeadDetailView.as_view()),
    path("prospects/watchlist/", ProspectWatchlistView.as_view()),
    path(
        "prospects/watchlist/<int:account_id>/",
        ProspectWatchlistAccountView.as_view(),
    ),
    path("prospects/runs/", ProspectRunsView.as_view()),
    path("recruiting/access/", RecruitingAccessView.as_view()),
    path("recruiting/admin/accounts/", RecruitingAdminAccountsView.as_view()),
    path(
        "recruiting/admin/accounts/<int:user_id>/revoke/",
        RecruitingAdminRevokeView.as_view(),
    ),
    path("recruiting/admin/grants/", RecruitingAdminGrantView.as_view()),
    path("recruiting/admin/invites/", RecruitingAdminInvitesView.as_view()),
    path(
        "recruiting/admin/invites/<int:invite_id>/",
        RecruitingAdminInviteDetailView.as_view(),
    ),
    path("recruiting/pass/checkout/", RecruitingPassCheckoutView.as_view()),
    path("recruiting/pass/portal/", RecruitingPassPortalView.as_view()),
    path("recruiting/institutions/", RecruitingInstitutionSearchView.as_view()),
    path("recruiting/filter-options/", RecruitingFilterOptionsView.as_view()),
    path("recruiting/feedback/", RecruitingFeedbackView.as_view()),
    path("recruiting/chats/", RecruitingChatListCreateView.as_view()),
    path(
        "recruiting/chats/<int:conversation_id>/",
        RecruitingChatDetailView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/messages/",
        RecruitingChatMessageView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/cancel/",
        RecruitingChatCancelView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/filters/",
        RecruitingFiltersView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/refill/",
        RecruitingRefillView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/list/",
        RecruitingListView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/list/export/",
        RecruitingListExportView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/list/people/<str:openalex_id>/",
        RecruitingListPersonView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/list/people/<str:openalex_id>/email/",
        RecruitingListPersonEmailView.as_view(),
    ),
    path(
        "recruiting/chats/<int:conversation_id>/list/people/<str:openalex_id>/feedback/",
        RecruitingListPersonFeedbackView.as_view(),
    ),
    path("share/posts/<int:post_id>/social-post/", SharePostView.as_view()),
    path("cover-images/", CoverImageGenerationCreateView.as_view()),
    path(
        "cover-images/<int:generation_id>/",
        CoverImageGenerationDetailView.as_view(),
    ),
    path("transcriptions/", TranscriptionCreateView.as_view()),
    path(
        "transcriptions/<uuid:transcription_id>/",
        TranscriptionDetailView.as_view(),
    ),
    path("files/", AgentFileListCreateView.as_view()),
    path("files/limits/", AgentFileLimitsView.as_view()),
    path("files/<int:file_id>/", AgentFileDetailView.as_view()),
    path("files/<int:file_id>/complete/", AgentFileCompleteView.as_view()),
    path("files/<int:file_id>/download/", AgentFileDownloadView.as_view()),
]
