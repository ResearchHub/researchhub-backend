import contextlib

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Prefetch, prefetch_related_objects
from rest_framework import serializers

from ai_peer_review.serializers import ProposalKeyInsightSerializer
from feed.services.proposal_ranking_service import ProposalRankingService
from purchase.models import (
    Grant,
    GrantApplication,
    Purchase,
    UsdFundraiseContribution,
)
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.serializers.funding_pool_serializer import (
    FUNDING_POOL_AMOUNT_FIELDS,
    DynamicFundingPoolSerializer,
)
from researchhub.serializers import DynamicModelFieldSerializer
from user.serializers import DynamicAuthorSerializer, DynamicUserSerializer


class GrantSerializer(serializers.ModelSerializer):
    class Meta:
        model = Grant
        fields = "__all__"
        read_only_fields = [
            "created_date",
            "updated_date",
            "start_date",
            "funding_mechanism",
            "accepts_daf",
        ]


class DynamicGrantSerializer(DynamicModelFieldSerializer):
    created_by = serializers.SerializerMethodField()
    contacts = serializers.SerializerMethodField()
    amount = serializers.SerializerMethodField()
    post_id = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    applications = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    funding_pool = serializers.SerializerMethodField()

    class Meta:
        model = Grant
        fields = "__all__"
        read_only_fields = ("funding_mechanism", "accepts_daf")

    def get_created_by(self, grant):
        context = self.context
        _context_fields = context.get("pch_dgs_get_created_by", {})
        serializer = DynamicUserSerializer(
            grant.created_by, context=context, **_context_fields
        )
        return serializer.data

    def get_contacts(self, grant):
        context = self.context
        _context_fields = context.get("pch_dgs_get_contacts", {})
        serializer = DynamicUserSerializer(
            grant.contacts.all(), context=context, many=True, **_context_fields
        )
        return serializer.data

    def get_funding_pool(self, grant):
        """Expose pool holding/distributed/raised on the grant payload."""
        try:
            pool = grant.funding_pool
        except ObjectDoesNotExist:
            return None

        context = self.context
        _context_fields = context.get(
            "pch_dgs_get_funding_pool",
            {"_include_fields": FUNDING_POOL_AMOUNT_FIELDS},
        )
        serializer = DynamicFundingPoolSerializer(
            pool, context=context, **_context_fields
        )
        return serializer.data

    def get_post_id(self, grant):
        posts = grant.unified_document.posts.all()
        return posts[0].id if posts else None

    def get_image_url(self, grant: Grant) -> str | None:
        """Return the grant's image, which lives on its post rather than the grant."""
        posts = grant.unified_document.posts.all()
        return posts[0].get_image_url() if posts else None

    def get_amount(self, grant):
        """
        Return amount in multiple currencies for display flexibility
        """
        usd_amount = float(grant.amount)

        if usd_amount == 0:
            # Zero needs no exchange rate, including when none is available.
            rsc_amount = 0
        else:
            # Handle case where no exchange rate exists (e.g., in tests)
            try:
                rsc_amount = RscExchangeRate.usd_to_rsc(usd_amount)
            except AttributeError:
                # Fallback to None if no exchange rate is available
                rsc_amount = None

        return {
            "usd": usd_amount,
            "rsc": rsc_amount,
            "formatted": f"{grant.amount:,.2f} {grant.currency}",
        }

    def get_is_expired(self, grant):
        """
        Check if the grant application deadline has passed
        """
        return grant.is_expired()

    def get_is_active(self, grant):
        """
        Check if the grant is currently accepting applications
        """
        return grant.is_active()

    def get_applications(self, grant):
        """Return grant applications with applicant and fundraise information"""

        request = self.context.get("request")
        viewer = getattr(request, "user", None) if request else None
        viewer_authed = viewer is not None and getattr(
            viewer, "is_authenticated", False
        )

        # Site moderators and hub editors may view private applications, just
        # like the grant owner — mirroring ResearchhubPost.visible_to, the rule
        # the funding feed and the post/grant detail views already use. Without
        # this, a moderator who is not the grant owner only sees the public
        # proposals on a grant's detail page. is_hub_editor() hits the DB and
        # this serializer is reused for every grant in a feed, so memoize the
        # per-request answer on the (per-request) serializer context.
        privileged = self.context.get("_grant_private_app_viewer")
        if privileged is None:
            privileged = viewer_authed and (
                getattr(viewer, "moderator", False) or viewer.is_hub_editor()
            )
            self.context["_grant_private_app_viewer"] = privileged

        can_view_private = privileged or (
            viewer_authed and grant.created_by_id == viewer.id
        )

        review_by_ud = {r.unified_document_id: r for r in grant.proposal_reviews.all()}
        applications = list(grant.applications.all())
        self._prefetch_applications(applications)
        applications = ProposalRankingService().sort_grant_applications(applications)
        application_data = []
        for application in applications:
            author_profile = getattr(application.applicant, "author_profile", None)
            if not author_profile:
                continue

            if not application.has_approved_proposal():
                continue

            proposal_document = application.preregistration_post.unified_document
            if not proposal_document.is_public and not can_view_private:
                if not viewer_authed:
                    continue
                if application.applicant_id != viewer.id:
                    continue

            application_data.append(
                {
                    "id": application.id,
                    "created_date": application.created_date,
                    "applicant": DynamicAuthorSerializer(author_profile).data,
                    "preregistration_post_id": (
                        application.preregistration_post.id
                        if application.preregistration_post
                        else None
                    ),
                    "preregistration_post_slug": (
                        application.preregistration_post.slug
                        if application.preregistration_post
                        else None
                    ),
                    "preregistration_post_image_url": (
                        application.preregistration_post.get_image_url()
                        if application.preregistration_post
                        else None
                    ),
                    "fundraise": self._serialize_application_fundraise(
                        application, grant
                    ),
                    "key_insight": self._serialize_application_key_insight(
                        application, review_by_ud
                    ),
                }
            )

        return application_data

    @staticmethod
    def _prefetch_applications(applications: list[GrantApplication]) -> None:
        """Load what every application shows in a fixed number of queries.

        Relations a feed already prefetched are kept as they are.
        """
        fundraises = "preregistration_post__unified_document__fundraises"
        contributor = ("user__author_profile",)
        prefetch_related_objects(
            applications,
            "applicant__author_profile",
            "applicant__userverification",
            f"{fundraises}__nonprofit_links__nonprofit",
            # The contributions Fundraise.get_contributors_summary reads.
            Prefetch(
                f"{fundraises}__purchases",
                queryset=Purchase.objects.select_related(*contributor).order_by(
                    "-created_date"
                ),
                to_attr="prefetched_purchases",
            ),
            Prefetch(
                f"{fundraises}__usd_contributions",
                queryset=UsdFundraiseContribution.objects.filter(is_refunded=False)
                .select_related(*contributor)
                .order_by("-created_date"),
                to_attr="prefetched_usd_contributions",
            ),
            "preregistration_post__unified_document__reviews__created_by__author_profile",
        )

    @classmethod
    def _serialize_application_key_insight(cls, application, review_by_ud):
        proposal_review = None
        if application.preregistration_post_id:
            ud = application.preregistration_post.unified_document
            if ud is not None:
                proposal_review = review_by_ud.get(ud.id)
        if proposal_review is None:
            return None
        try:
            ki = proposal_review.key_insight
        except ObjectDoesNotExist:
            return None
        return ProposalKeyInsightSerializer(ki).data

    @classmethod
    def _serialize_application_fundraise(cls, application, grant):
        post = application.preregistration_post
        if (
            not post
            or not hasattr(post, "unified_document")
            or not post.unified_document
        ):
            return None

        ud = post.unified_document
        if not hasattr(ud, "fundraises"):
            return None

        fundraises = ud.fundraises.all()
        if not fundraises:
            return None
        fundraise = fundraises[0]
        goal_amount = cls._application_goal_amount(fundraise, grant)
        aggregated = fundraise.get_contributors_summary()
        amount_raised = fundraise.get_raised_totals()

        contributors = []
        for entry in aggregated.top:
            profile_image = None
            author = getattr(entry.user, "author_profile", None)
            if author and author.profile_image:
                try:
                    profile_image = author.profile_image.url
                except ValueError:
                    profile_image = None

            contributors.append(
                {
                    "id": entry.user.id,
                    "first_name": entry.user.public_first_name,
                    "last_name": entry.user.public_last_name,
                    "profile_image": profile_image,
                    "total_contribution": {
                        "rsc": entry.total_rsc,
                        "rsc_usd_snapshot": entry.total_rsc_usd_snapshot,
                        "usd": entry.total_usd,
                    },
                }
            )

        nonprofit_data = None
        links = fundraise.nonprofit_links.all()
        if links:
            np = links[0].nonprofit
            nonprofit_data = {
                "id": np.id,
                "name": np.name,
                "ein": np.ein,
                "endaoment_org_id": np.endaoment_org_id,
            }

        reviews = [
            {
                "id": r.id,
                "score": r.score,
                "is_assessed": r.is_assessed,
                "counts_in_score": r.counts_in_score,
                "author": cls._serialize_review_author(r),
            }
            for r in ud.reviews.all()
        ]

        # Like get_review_details: every assessed review counts, and the average
        # skips reviews without a score (those answering a bounty's points) and
        # those kept out of it.
        assessed = [r for r in reviews if r["is_assessed"]]
        assessed_scores = [
            r["score"]
            for r in assessed
            if r["counts_in_score"] and r["score"] is not None
        ]
        review_metrics = {
            "avg": (
                sum(assessed_scores) / len(assessed_scores) if assessed_scores else 0
            ),
            "count": len(assessed),
        }

        return {
            "id": fundraise.id,
            "title": post.title,
            "status": fundraise.status,
            **({} if goal_amount is None else {"goal_amount": goal_amount}),
            "amount_raised": amount_raised,
            "contributors": {
                "total": aggregated.total,
                "top": contributors,
            },
            "nonprofit": nonprofit_data,
            "review_metrics": review_metrics,
            "reviews": reviews,
        }

    @staticmethod
    def _application_goal_amount(fundraise, grant):
        """Return the proposal goal, omitted for an award."""
        if grant.funding_mechanism == Grant.AWARD:
            return None
        usd_goal = float(fundraise.goal_amount)
        try:
            rsc_goal = RscExchangeRate.usd_to_rsc(usd_goal)
        except AttributeError:
            rsc_goal = None
        return {"usd": usd_goal, "rsc": rsc_goal}

    @staticmethod
    def _serialize_review_author(review):
        user = review.created_by
        if not user:
            return None
        author = getattr(user, "author_profile", None)
        if not author:
            return None
        profile_image = None
        if author.profile_image:
            with contextlib.suppress(ValueError):
                profile_image = author.profile_image.url
        return {
            "id": author.id,
            "first_name": author.first_name,
            "last_name": author.last_name,
            "profile_image": profile_image,
        }


class DynamicGrantDetailSerializer(DynamicGrantSerializer):
    """A single grant with the title and full text of its RFP.

    Feeds serialize many grants with ``DynamicGrantSerializer``, and reading
    each body is a storage read, so only the detail view adds it.
    """

    title = serializers.SerializerMethodField()
    body = serializers.SerializerMethodField()

    def get_title(self, grant):
        posts = grant.unified_document.posts.all()
        return posts[0].title if posts else None

    def get_body(self, grant):
        return grant.get_body()
