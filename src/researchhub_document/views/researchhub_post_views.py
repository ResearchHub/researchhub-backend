import logging

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import OuterRef, Prefetch, Subquery
from django.http import Http404
from django.utils.text import slugify
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import (
    AllowAny,
    IsAuthenticated,
    IsAuthenticatedOrReadOnly,
)
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from ai_peer_review.models import ProposalReview
from ai_peer_review.signals import preregistration_substantively_updated
from analytics.amplitude import track_event
from discussion.models import Flag
from discussion.views import ReactionViewActionMixin
from feed.views.grant_cache_mixin import GrantCacheMixin
from purchase.models import Fundraise, Grant, GrantApplication
from purchase.related_models.constants.currency import USD
from purchase.serializers.funding_pool_serializer import (
    FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT,
)
from purchase.serializers.fundraise_create_serializer import FundraiseCreateSerializer
from purchase.serializers.fundraise_serializer import DynamicFundraiseSerializer
from purchase.serializers.grant_create_serializer import GrantCreateSerializer
from purchase.serializers.grant_serializer import DynamicGrantSerializer
from purchase.services.donate_gg_service import DonateGgService
from purchase.services.fundraise_service import FundraiseService
from purchase.tasks import refresh_donate_gg_rfp
from researchhub.settings import TESTING
from researchhub_document.models import (
    ResearchhubPost,
    ResearchhubPostAuthor,
    ResearchhubUnifiedDocument,
)
from researchhub_document.permissions import HasDocumentEditingPermission
from researchhub_document.related_models.constants.document_type import (
    CHANGELOG,
    FILTER_BOUNTY_OPEN,
    FILTER_HAS_BOUNTY,
    GRANT,
    PREREGISTRATION,
    REGISTERED_REPORT,
    RESEARCHHUB_POST_DOCUMENT_TYPES,
    SORT_BOUNTY_EXPIRATION_DATE,
    SORT_BOUNTY_TOTAL_AMOUNT,
)
from researchhub_document.related_models.constants.editor_type import CK_EDITOR
from researchhub_document.serializers.registered_report_work_serializer import (
    RegisteredReportWorkSerializer,
)
from researchhub_document.serializers.researchhub_post_serializer import (
    RegisteredReportPublishSerializer,
    ResearchhubPostSerializer,
    ResearchhubPostSitemapSerializer,
)
from researchhub_document.services.journal_entry_service import JournalEntryService
from researchhub_document.services.journey_service import JourneyService
from researchhub_document.services.note_publication_service import (
    NotePublicationService,
)
from researchhub_document.services.proposal_visibility_service import (
    ProposalVisibilityService,
)
from researchhub_document.services.registered_report_work_service import (
    RegisteredReportWorkService,
)
from researchhub_document.services.unified_document_share_link_service import (
    get_shared_unified_document_id,
)
from review.models import Review
from user.content_moderation_mixin import ContentModerationActionsMixin
from user.models import Author, User
from user.services.risk_score_service import RiskScoreService

logger = logging.getLogger(__name__)

MIN_POST_TITLE_LENGTH = 20
MIN_POST_BODY_LENGTH = 50


AUTHOR_LINKS_PREFETCH = Prefetch(
    "author_links",
    queryset=ResearchhubPostAuthor.objects.select_related(
        "author__user__userverification"
    ),
)

# A post's reviews with everything shown about their authors.
REVIEWS_PREFETCH = Prefetch(
    "unified_document__reviews",
    queryset=Review.objects.select_related("created_by__author_profile"),
)


class ChangelogPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class SitemapPagination(PageNumberPagination):
    page_size = 1000
    page_size_query_param = "page_size"
    max_page_size = 1000


class ResearchhubPostViewSet(
    ContentModerationActionsMixin, ReactionViewActionMixin, ModelViewSet
):
    ordering = "-created_date"
    queryset = ResearchhubUnifiedDocument.objects.all()
    permission_classes = [IsAuthenticatedOrReadOnly, HasDocumentEditingPermission]
    serializer_class = ResearchhubPostSerializer
    moderation_model = ResearchhubPost

    def get_serializer_context(self):
        context = super().get_serializer_context()
        # The RFP page reads the grant's funding pool off the post detail
        # response, contributors included. List responses keep the lighter
        # pool shape.
        if self.action == "retrieve":
            context.update(FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT)
        return context

    def get_permissions(self):
        if self.action in ("create", "update"):
            permission_classes = [
                IsAuthenticatedOrReadOnly,
                HasDocumentEditingPermission,
            ]
        else:
            permission_classes = self.permission_classes

        return [permission() for permission in permission_classes]

    def retrieve(self, request, *args, **kwargs):
        post = self.get_object()
        # Queued, so the page never waits on Donate.gg: this response carries
        # the stored total and the next one the refreshed total.
        if DonateGgService.needs_refresh(post):
            refresh_donate_gg_rfp.delay(post.pk)
        return Response(self.get_serializer(post).data)

    @track_event
    def create(self, request, *args, **kwargs):
        return self.upsert_researchhub_posts(request)

    def update(self, request, *args, **kwargs):
        return self.upsert_researchhub_posts(request)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated],
        url_path="make_public",
    )
    def make_public(self, request: Request, pk: str | None = None) -> Response:
        """Permanently make a private proposal public."""
        proposal = self.get_object()
        try:
            proposal = ProposalVisibilityService().make_public(
                proposal.id,
                request.user,
            )
        except PermissionError as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_403_FORBIDDEN,
            )
        except ValueError as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            ResearchhubPostSerializer(
                proposal,
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get"],
        permission_classes=[AllowAny],
        pagination_class=ChangelogPagination,
    )
    def changelog(self, request: Request) -> Response:
        """List published changelog posts, newest first."""
        posts = (
            ResearchhubPost.objects.public_changelogs()
            .with_funding_flags()
            .select_related(
                "note",
                "next_version",
                "unified_document",
                "created_by__author_profile",
                "created_by__userverification",
            )
            .prefetch_related(
                AUTHOR_LINKS_PREFETCH,
                REVIEWS_PREFETCH,
                # Ordered, so ResearchhubUnifiedDocument.created_by reads it.
                Prefetch(
                    "unified_document__posts",
                    queryset=ResearchhubPost.objects.select_related(
                        "created_by__author_profile"
                    ).order_by("id"),
                ),
                # The viewer's own flag, read by get_user_flag.
                Prefetch(
                    "flags",
                    queryset=Flag.objects.filter(created_by_id=request.user.id),
                    to_attr="flag_created_by",
                ),
            )
        )
        page = self.paginate_queryset(posts)
        serializer = self.get_serializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    @action(
        detail=False,
        methods=["get"],
        permission_classes=[AllowAny],
        url_path="changelog/latest",
    )
    def changelog_latest(self, request: Request) -> Response:
        """Identify the newest changelog, for "new changelog" indicators."""
        latest = (
            ResearchhubPost.objects.public_changelogs()
            .values("id", "created_date")
            .first()
        )
        return Response(latest)

    @action(
        detail=False,
        methods=["get"],
        permission_classes=[AllowAny],
        pagination_class=SitemapPagination,
    )
    def sitemap(self, request: Request) -> Response:
        """List public posts of one document type with only their URL fields."""
        document_type = request.query_params.get("document_type")
        if document_type not in RESEARCHHUB_POST_DOCUMENT_TYPES:
            return Response(
                {"detail": "A valid post document_type is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        posts = ResearchhubPost.objects.public_sitemap_entries(document_type).only(
            "id", "slug", "updated_date"
        )
        page = self.paginate_queryset(posts)
        serializer = ResearchhubPostSitemapSerializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    @action(detail=True, methods=["get"])
    def registered_report_work(
        self, request: Request, pk: str | None = None
    ) -> Response:
        """Return registered report work-page data and tracker post references."""
        if pk is None:
            raise Http404

        try:
            payload = RegisteredReportWorkService().get_work_payload(pk, request.user)
        except ResearchhubPost.DoesNotExist as error:
            raise Http404 from error
        if payload.report.document_type != REGISTERED_REPORT:
            raise Http404

        serializer = RegisteredReportWorkSerializer(
            payload,
            context={"request": request},
        )
        return Response(serializer.data, status=200)

    def validate_post_content(
        self, title: object, renderable_text: object
    ) -> Response | None:
        """Return an error response when post title or body content is invalid."""
        if type(title) is not str or len(title) < MIN_POST_TITLE_LENGTH:
            return Response(
                {
                    "msg": (
                        f"Title cannot be less than {MIN_POST_TITLE_LENGTH} characters"
                    )
                },
                400,
            )
        if (
            type(renderable_text) is not str
            or len(renderable_text) < MIN_POST_BODY_LENGTH
        ):
            return Response(
                {
                    "msg": (
                        f"Post body cannot be less than "
                        f"{MIN_POST_BODY_LENGTH} characters"
                    )
                },
                400,
            )
        return None

    def _validate_author_ids(self, author_ids: list[int]) -> None:
        """Reject author identifiers that do not belong to an existing author."""
        known_ids = Author.objects.filter(id__in=author_ids).values_list(
            "id", flat=True
        )
        if missing_ids := sorted(set(author_ids) - set(known_ids)):
            raise serializers.ValidationError(f"Unknown author IDs: {missing_ids}")

    def get_queryset(self):
        request = self.request
        # Deliberately not applied to the registered-report subquery below: a
        # share token covers its own proposal, not other works in the journey.
        shared_unified_document_id = get_shared_unified_document_id(request)
        try:
            registered_reports = (
                ResearchhubPost.objects.visible_to(request.user)
                .filter(
                    document_type=REGISTERED_REPORT,
                    journey_id=OuterRef("journey_id"),
                )
                .order_by("id")
            )
            query_set = (
                ResearchhubPost.objects.visible_to(
                    request.user, shared_unified_document_id
                )
                .annotate(
                    registered_report_id=Subquery(registered_reports.values("id")[:1]),
                )
                .with_funding_flags()
                .select_related(
                    "note__organization",
                    "unified_document",
                    "created_by__author_profile",
                    "created_by__userverification",
                )
                .prefetch_related(
                    AUTHOR_LINKS_PREFETCH,
                    REVIEWS_PREFETCH,
                    Prefetch(
                        "grant_applications",
                        queryset=GrantApplication.objects.select_related(
                            "grant", "grant__funding_pool"
                        ),
                    ),
                    Prefetch(
                        "unified_document__proposal_reviews",
                        queryset=ProposalReview.objects.filter(
                            grant__isnull=False,
                        )
                        .select_related(
                            "grant",
                            "grant__funding_pool",
                            "unified_document",
                            "key_insight",
                        )
                        .prefetch_related(
                            "unified_document__"
                            "ai_peer_review_editorial_feedback__categories",
                            "key_insight__items",
                            "key_insight__items__checks__user__author_profile",
                        ),
                    ),
                )
            )
            query_params = request.query_params
            created_by_id = query_params.get("created_by")
            post_id = query_params.get("post_id")
            document_type = query_params.get("document_type")

            if created_by_id is not None:
                query_set = query_set.filter(created_by__id=created_by_id)
            if post_id is not None:
                query_set = query_set.filter(id=post_id)
            if document_type is not None:
                query_set = query_set.filter(document_type=document_type)
            # Removed posts stay reachable by id so moderators and authors can
            # still open and act on them; only listings leave them out.
            if self.action == "list":
                query_set = query_set.filter(unified_document__is_removed=False)

            return query_set.order_by("-created_date")
        except (KeyError, TypeError) as exception:
            return Response(exception, status=400)

    def upsert_researchhub_posts(self, request):
        try:
            if request.data.get("post_id") is not None:
                return self.update_existing_researchhub_posts(request)
            else:
                return self.create_researchhub_post(request)
        except (KeyError, TypeError) as exception:
            return Response(exception, status=400)

    def create_researchhub_post(self, request):
        data = request.data
        authors = data.get("authors", [])
        note_id = data.get("note_id", None)
        document_type = data.get("document_type")
        editor_type = data.get("editor_type")
        image = data.get("image")
        preview_img = data.get("preview_img")
        title = data.get("title", "")
        renderable_text = data.get("renderable_text", "")
        grant_amount = data.get("grant_amount")
        grant_id = data.get("grant_id")

        if (
            document_type == REGISTERED_REPORT
            and not request.user.is_moderator_or_editor()
        ):
            raise PermissionDenied(
                "Only moderators or hub editors can publish registered reports."
            )
        if document_type == CHANGELOG and not request.user.moderator:
            raise PermissionDenied("Only moderators can publish changelogs.")

        if (
            document_type != REGISTERED_REPORT
            and authors
            and request.user.author_profile.id not in authors
        ):
            return Response(
                {"msg": "You must include yourself in the authors list"},
                status=400,
            )

        validation_response = self.validate_post_content(title, renderable_text)
        if validation_response is not None:
            return validation_response

        try:
            with transaction.atomic():
                created_by = request.user
                note = None
                if note_id is not None and document_type != REGISTERED_REPORT:
                    note = NotePublicationService().get_note_for_publication(
                        note_id, created_by
                    )
                    note_id = note.pk
                journey_service = JourneyService()
                registered_report_proposal = None
                journal_entry_service = None
                if document_type == REGISTERED_REPORT:
                    serializer = RegisteredReportPublishSerializer(data=data)
                    serializer.is_valid(raise_exception=True)
                    journal_entry_service = JournalEntryService(
                        journey_service=journey_service
                    )
                    registered_report_proposal = (
                        journal_entry_service.get_registered_report_proposal(
                            serializer.validated_data["proposal_id"],
                        )
                    )
                    registered_report_note = (
                        journal_entry_service.get_registered_report_note(
                            created_by,
                            serializer.validated_data["note_id"],
                            registered_report_proposal,
                        )
                    )
                    note_id = serializer.validated_data["note_id"]
                    journal_entry_service.persist_registered_report_content(
                        registered_report_note,
                        serializer.validated_data["renderable_text"],
                        serializer.validated_data["full_json"],
                        created_by=created_by,
                    )
                    authors = serializer.validated_data.get(
                        "authors"
                    ) or journal_entry_service.get_registered_report_author_ids(
                        registered_report_proposal
                    )
                    if image is None:
                        image = registered_report_proposal.image
                    if preview_img is None:
                        preview_img = registered_report_proposal.preview_img

                risk_score_service = RiskScoreService()

                # Risk-score gating: trusted users auto-approve, everyone else
                # enters the moderation queue as PENDING. Grants (RFPs) gate via
                # their own Grant.status, which always starts PENDING for
                # moderator review, so the post itself stays APPROVED. Registered
                # Reports will always be auto approved, as they require the attached
                # completed proposal. Changelogs are published by moderators.
                if document_type in (CHANGELOG, GRANT, REGISTERED_REPORT):
                    work_status = ResearchhubUnifiedDocument.APPROVED
                else:
                    work_status = risk_score_service.initial_work_status(created_by)

                # Resolve the target grant up front when applying to one so
                # that create_unified_doc can honor the grant's privacy
                # requirement before the post (and its action signal) fires.
                target_grant = None
                if grant_id and document_type == PREREGISTRATION:
                    try:
                        target_grant = Grant.objects.get(id=grant_id)
                    except Grant.DoesNotExist, ValueError, TypeError:
                        raise serializers.ValidationError("Grant not found")
                    if not target_grant.is_active():
                        raise serializers.ValidationError(
                            "Grant is no longer accepting applications"
                        )

                # logical ordering & not using signals to avoid race-conditions
                access_group = self.create_access_group(request)
                unified_document = self.create_unified_doc(
                    request, target_grant=target_grant
                )
                # The unified document owns moderation status; record the
                # risk-score gating decision before the post is created.
                unified_document.status = work_status
                if access_group is not None:
                    unified_document.access_groups = access_group
                unified_document.save()
                slug = slugify(title)
                rh_post = ResearchhubPost.objects.create(
                    created_by=created_by,
                    document_type=document_type,
                    slug=slug,
                    editor_type=CK_EDITOR if editor_type is None else editor_type,
                    image=image,
                    note_id=note_id,
                    prev_version=None,
                    preview_img=preview_img,
                    renderable_text=data.get("renderable_text"),
                    title=title,
                    bounty_type=data.get("bounty_type"),
                    unified_document=unified_document,
                )
                file_name = f"RH-POST-{document_type}-USER-{created_by.id}.txt"
                full_src_file = ContentFile(data["full_src"].encode())
                self._validate_author_ids(authors)
                rh_post.reset_post_authors(authors)
                self.add_upvote(created_by, rh_post)
                if registered_report_proposal is not None:
                    journey_service.attach_stage(
                        registered_report_proposal.journey,
                        rh_post,
                    )

                fundraise = None
                is_award_proposal = (
                    target_grant is not None
                    and target_grant.funding_mechanism == Grant.AWARD
                )
                if is_award_proposal:
                    fundraise = FundraiseService().ensure_award_fundraise(
                        target_grant,
                        rh_post,
                        goal_currency=data.get("fundraise_goal_currency") or USD,
                        end_date=data.get("fundraise_end_date"),
                    )
                elif goal_amount := data.get("fundraise_goal_amount"):
                    fundraise_data = {
                        "goal_amount": goal_amount,
                        "goal_currency": data.get("fundraise_goal_currency") or USD,
                        "unified_document_id": unified_document.id,
                        "recipient_user_id": created_by.id,
                    }
                    if (
                        fundraise_end_date := data.get("fundraise_end_date")
                    ) is not None:
                        fundraise_data["end_date"] = fundraise_end_date

                    serializer = FundraiseCreateSerializer(data=fundraise_data)
                    serializer.is_valid(raise_exception=True)

                    fundraise_service = FundraiseService()
                    try:
                        fundraise = fundraise_service.create_fundraise_with_escrow(
                            user=created_by,
                            unified_document=unified_document,
                            goal_amount=serializer.validated_data["goal_amount"],
                            goal_currency=serializer.validated_data["goal_currency"],
                            end_date=serializer.validated_data.get("end_date"),
                        )
                    except serializers.ValidationError as e:
                        return Response({"message": str(e)}, status=400)

                grant = None
                if grant_amount := data.get("grant_amount"):
                    grant_data = {
                        "amount": grant_amount,
                        "currency": data.get("grant_currency") or USD,
                        "organization": data.get("grant_organization"),
                        "description": data.get("grant_description"),
                        "unified_document_id": unified_document.id,
                        "end_date": data.get("grant_end_date"),
                    }

                    # Only include contact_ids if it's provided and not None
                    grant_contacts = data.get("grant_contacts")
                    if grant_contacts is not None:
                        grant_data["contact_ids"] = grant_contacts

                    if application_visibility := data.get(
                        "grant_application_visibility"
                    ):
                        grant_data["application_visibility"] = application_visibility

                    draft_settings = (
                        getattr(note, "grant_settings", None)
                        if note is not None
                        else None
                    )
                    if "grant_funding_mechanism" in data:
                        grant_data["funding_mechanism"] = data.get(
                            "grant_funding_mechanism"
                        )
                    elif draft_settings is not None:
                        grant_data["funding_mechanism"] = (
                            draft_settings.funding_mechanism
                        )

                    if data.get("grant_accepts_daf") is not None:
                        grant_data["accepts_daf"] = data.get("grant_accepts_daf")
                    elif draft_settings is not None:
                        grant_data["accepts_daf"] = draft_settings.accepts_daf

                    grant_serializer = GrantCreateSerializer(data=grant_data)
                    grant_serializer.is_valid(raise_exception=True)
                    # Every RFP waits in the moderation queue (Grant.PENDING),
                    # whatever the author's risk score: a moderator approves it.
                    grant = grant_serializer.save(created_by=created_by)

                    GrantCacheMixin.invalidate_grant_feed_cache()

                if not TESTING:
                    rh_post.discussion_src.save(file_name, full_src_file)

                unified_document.update_filters(
                    (
                        FILTER_BOUNTY_OPEN,
                        FILTER_HAS_BOUNTY,
                        SORT_BOUNTY_EXPIRATION_DATE,
                        SORT_BOUNTY_TOTAL_AMOUNT,
                    )
                )

                if target_grant is not None:
                    GrantApplication.objects.create(
                        grant=target_grant,
                        preregistration_post=rh_post,
                        applicant=created_by,
                    )
                    GrantCacheMixin.invalidate_grant_feed_cache()

                journey_service.ensure_approved_preregistration_has_journey(rh_post)

            response_data = ResearchhubPostSerializer(
                rh_post, context={"request": request}
            ).data
            response_data["fundraise"] = (
                DynamicFundraiseSerializer(fundraise).data if fundraise else None
            )
            # Set up context for grant serialization including contacts
            grant_context = {
                "pch_dgs_get_created_by": {
                    "_include_fields": (
                        "id",
                        "author_profile",
                        "first_name",
                        "last_name",
                    )
                },
                "pch_dgs_get_contacts": {
                    "_include_fields": (
                        "id",
                        "author_profile",
                        "first_name",
                        "last_name",
                    )
                },
                "usr_dus_get_author_profile": {
                    "_include_fields": (
                        "id",
                        "first_name",
                        "last_name",
                        "created_date",
                        "updated_date",
                        "profile_image",
                        "is_verified",
                    )
                },
            }
            response_data["grant"] = (
                DynamicGrantSerializer(
                    grant,
                    context=grant_context,
                    _include_fields=[
                        "id",
                        "status",
                        "amount",
                        "currency",
                        "organization",
                        "description",
                        "start_date",
                        "end_date",
                        "is_expired",
                        "is_active",
                        "created_by",
                        "contacts",
                        "application_visibility",
                        "funding_mechanism",
                        "accepts_daf",
                        "funding_pool",
                    ],
                ).data
                if grant
                else None
            )
            return Response(response_data, status=200)

        except serializers.ValidationError as e:
            return Response({"error": e.detail}, status=400)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)
        except (KeyError, TypeError) as e:
            logger.exception("Failed to create researchhub post")
            return Response({"error": str(e)}, status=400)

    def update_existing_researchhub_posts(self, request):
        try:
            data = request.data

            authors = data.get("authors")
            rh_post_id = data.get("post_id", None)
            rh_post = ResearchhubPost.objects.get(id=rh_post_id)
            if rh_post.document_type == REGISTERED_REPORT:
                return Response(
                    {"detail": "Published registered reports cannot be edited."},
                    status=status.HTTP_409_CONFLICT,
                )

            if (
                authors
                and not request.user.is_moderator_or_editor()
                and request.user.author_profile.id not in authors
            ):
                return Response(
                    {"msg": "You must include yourself in the authors list"},
                    status=400,
                )

            is_changelog = rh_post.document_type == CHANGELOG
            if is_changelog and not request.user.moderator:
                raise PermissionDenied("Only moderators can edit changelogs.")
            if not is_changelog and data.get("document_type") == CHANGELOG:
                return Response(
                    {"msg": "An existing post cannot become a changelog"},
                    status=400,
                )
            if is_changelog:
                # A changelog stays a changelog: its unified document, feed
                # suppression and listing all key off the type.
                data = data.copy()
                data.pop("document_type", None)

            renderable_text = data.get("renderable_text", "")
            title = data.get("title", "")

            validation_response = self.validate_post_content(title, renderable_text)
            if validation_response is not None:
                return validation_response

            serializer = ResearchhubPostSerializer(
                rh_post, data=data, partial=True, context={"request": request}
            )
            serializer.is_valid(raise_exception=True)

            # Reject a goal the update cannot apply before any post write.
            goal_amount = data.get("fundraise_goal_amount")
            fundraise = Fundraise.objects.filter(
                unified_document=rh_post.unified_document
            ).first()
            if goal_amount:
                if fundraise is None:
                    raise serializers.ValidationError(
                        "Fundraise does not exist for this post"
                    )
                FundraiseService().validate_goal_amount(
                    fundraise,
                    goal_amount,
                    data.get("fundraise_goal_currency") or USD,
                )

            with transaction.atomic():
                serializer.save()
                post = serializer.instance

                file_name = (
                    f"RH-POST-{request.data.get('document_type')}-"
                    f"USER-{request.user.id}.txt"
                )
                full_src_file = ContentFile(request.data["full_src"].encode())
                post.discussion_src.save(file_name, full_src_file)

                if post.document_type == PREREGISTRATION:
                    preregistration_substantively_updated.send(
                        sender=ResearchhubPost,
                        post_id=post.id,
                    )

                if isinstance(authors, list):
                    self._validate_author_ids(authors)
                    rh_post.reset_post_authors(authors)

                grant = None
                unified_document = post.unified_document
                existing_grant = Grant.objects.filter(
                    unified_document=unified_document
                ).first()

                if (grant_amount := data.get("grant_amount")) and existing_grant:
                    grant_data = {
                        "amount": grant_amount,
                        "currency": data.get("grant_currency") or USD,
                        "organization": data.get("grant_organization"),
                        "description": data.get("grant_description"),
                        "unified_document_id": unified_document.id,
                        "end_date": data.get("grant_end_date"),
                    }

                    grant_contacts = data.get("grant_contacts")
                    if grant_contacts is not None:
                        grant_data["contact_ids"] = grant_contacts

                    if application_visibility := data.get(
                        "grant_application_visibility"
                    ):
                        grant_data["application_visibility"] = application_visibility

                    if data.get("grant_accepts_daf") is not None:
                        grant_data["accepts_daf"] = data.get("grant_accepts_daf")

                    grant_serializer = GrantCreateSerializer(data=grant_data)
                    grant_serializer.is_valid(raise_exception=True)

                    existing_grant.amount = grant_serializer.validated_data["amount"]
                    existing_grant.currency = grant_serializer.validated_data[
                        "currency"
                    ]
                    existing_grant.organization = grant_serializer.validated_data[
                        "organization"
                    ]
                    existing_grant.description = grant_serializer.validated_data[
                        "description"
                    ]
                    existing_grant.end_date = grant_serializer.validated_data.get(
                        "end_date"
                    )
                    if "application_visibility" in grant_serializer.validated_data:
                        existing_grant.application_visibility = (
                            grant_serializer.validated_data["application_visibility"]
                        )

                    contact_ids = grant_serializer.validated_data.get("contact_ids", [])
                    if contact_ids:
                        contacts = User.objects.filter(id__in=contact_ids)
                        existing_grant.contacts.set(contacts)
                    else:
                        existing_grant.contacts.clear()

                    if "accepts_daf" in grant_serializer.validated_data:
                        existing_grant.accepts_daf = grant_serializer.validated_data[
                            "accepts_daf"
                        ]
                    existing_grant.save()
                    grant = existing_grant
                    cache.delete("grant_available_funding")
                    GrantCacheMixin.invalidate_grant_feed_cache()
                else:
                    grant = existing_grant

                if goal_amount:
                    fundraise = FundraiseService().update_goal_amount(
                        fundraise=fundraise,
                        goal_amount=goal_amount,
                        goal_currency=data.get("fundraise_goal_currency") or USD,
                    )

            response_data = serializer.data
            # Set up context for grant serialization including contacts
            grant_context = {
                "pch_dgs_get_created_by": {
                    "_include_fields": (
                        "id",
                        "author_profile",
                        "first_name",
                        "last_name",
                    )
                },
                "pch_dgs_get_contacts": {
                    "_include_fields": (
                        "id",
                        "author_profile",
                        "first_name",
                        "last_name",
                    )
                },
                "usr_dus_get_author_profile": {
                    "_include_fields": (
                        "id",
                        "first_name",
                        "last_name",
                        "created_date",
                        "updated_date",
                        "profile_image",
                        "is_verified",
                    )
                },
            }
            response_data["fundraise"] = (
                DynamicFundraiseSerializer(fundraise).data if fundraise else None
            )
            response_data["grant"] = (
                DynamicGrantSerializer(
                    grant,
                    context=grant_context,
                    _include_fields=[
                        "id",
                        "status",
                        "amount",
                        "currency",
                        "organization",
                        "description",
                        "start_date",
                        "end_date",
                        "is_expired",
                        "is_active",
                        "created_by",
                        "contacts",
                        "application_visibility",
                        "funding_mechanism",
                        "accepts_daf",
                        "funding_pool",
                    ],
                ).data
                if grant
                else None
            )
            return Response(response_data, status=200)

        except (KeyError, TypeError) as exception:
            logger.exception("Failed to update researchhub post")
            return Response({"error": str(exception)}, status=400)

    def create_access_group(self, request):
        return None

    def create_unified_doc(self, request, target_grant: Grant | None = None):
        try:
            request_data = request.data
            document_type = request_data.get("document_type")
            is_public = True
            # PREREGISTRATION and GRANT posts may be created as private.
            if document_type in (PREREGISTRATION, GRANT):
                explicit_is_public = "is_public" in request_data
                if explicit_is_public:
                    is_public = serializers.BooleanField().run_validation(
                        request_data["is_public"]
                    )

                if document_type == PREREGISTRATION and target_grant is not None:
                    required = target_grant.application_visibility
                    # An explicit is_public that conflicts with the grant's
                    # requirement is treated as a client error. When is_public
                    # is omitted we fall back to whatever the grant requires.
                    if required == Grant.APPLICATION_VISIBILITY_PRIVATE:
                        if explicit_is_public and is_public:
                            raise serializers.ValidationError(
                                "This grant requires applications to be private."
                            )
                        is_public = False
                    elif required == Grant.APPLICATION_VISIBILITY_PUBLIC:
                        if explicit_is_public and not is_public:
                            raise serializers.ValidationError(
                                "This grant requires applications to be public."
                            )
                        is_public = True
            return ResearchhubUnifiedDocument.objects.create(
                document_type=document_type,
                is_public=is_public,
            )
        except KeyError, TypeError:
            logger.exception("Error creating unified document")
