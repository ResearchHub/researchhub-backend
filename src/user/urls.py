from django.urls import path

from user.views.researcher_profile_views import (
    OpenAlexAuthorSearchView,
    OpenAlexInstitutionView,
    OpenAlexOrcidView,
    OpenAlexPublicationsView,
    ResearcherProfileView,
)

urlpatterns = [
    path("researcher-profile/", ResearcherProfileView.as_view()),
    path("openalex/search/", OpenAlexAuthorSearchView.as_view()),
    path("openalex/institutions/", OpenAlexInstitutionView.as_view()),
    path("openalex/orcid/", OpenAlexOrcidView.as_view()),
    path(
        "openalex/<str:author_id>/publications/",
        OpenAlexPublicationsView.as_view(),
    ),
]
