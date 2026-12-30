from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db.models import Model
from rest_framework.request import Request

from discussion.models import Vote
from discussion.serializers import VoteSerializer
from feed.models import FeedEntry
from feed.serializers import serialize_feed_metrics
from feed.views.common import FeedPagination
from hub.models import Hub
from paper.related_models.paper_model import Paper
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost

VIEW_AS_USER_ID_QUERY_PARAM = "view_as_user_id"


def get_moderator_view_as_user_id(request) -> int | None:
    """
    Return the user id from ``view_as_user_id`` when the requester is a moderator.

    Returns None if view-as does not apply (caller should use ``request.user.id``).
    """
    view_as_user_id = request.query_params.get(VIEW_AS_USER_ID_QUERY_PARAM)
    if (
        request.user.is_authenticated
        and getattr(request.user, "moderator", False)
        and view_as_user_id
    ):
        return int(view_as_user_id)
    return None


class FeedViewMixin:
    """
    Mixin for feed-related viewsets.
    """

    DEFAULT_CACHE_TIMEOUT = 60 * 10

    _content_types = {}

    @property
    def _comment_content_type(self):
        return self._get_content_type(RhCommentModel)

    @property
    def _hub_content_type(self):
        return self._get_content_type(Hub)

    @property
    def _paper_content_type(self):
        return self._get_content_type(Paper)

    @property
    def _post_content_type(self):
        return self._get_content_type(ResearchhubPost)

    def _get_content_type(self, model_class):
        model_name = model_class.__name__.lower()
        if model_name not in self._content_types:
            self._content_types[model_name] = ContentType.objects.get_for_model(
                model_class
            )
        return self._content_types[model_name]

    @staticmethod
    def build_unsaved_feed_entry(
        item: Model,
        content_type: ContentType,
        author: Model,
        metrics: dict | None = None,
    ) -> FeedEntry:
        """Build a transient FeedEntry for feeds that render items without a
        persisted FeedEntry (e.g. journal, funding, grant, and pending-moderation
        feeds). The entry is never saved; it only carries the item and its
        metrics through the standard feed serializer. A feed that computes its
        own ``metrics`` (or does not show them) passes them, which skips the
        default per-item metric queries."""
        feed_entry = FeedEntry(
            id=item.id,
            content_type=content_type,
            object_id=item.id,
            action=FeedEntry.PUBLISH,
            action_date=item.created_date,
            user=author,
            unified_document=item.unified_document,
        )
        feed_entry.item = item
        feed_entry.metrics = (
            metrics
            if metrics is not None
            else serialize_feed_metrics(item, content_type)
        )
        return feed_entry

    def add_user_votes_to_response(self, user, response_data):
        """
        Add user votes to feed items in the response data.

        Args:
            user: The authenticated user
            response_data: The response data containing feed items
        """
        # Get uppercase model names from ContentType objects
        paper_type_str = self._paper_content_type.model.upper()
        post_type_str = self._post_content_type.model.upper()
        comment_type_str = self._comment_content_type.model.upper()

        paper_ids = []
        post_ids = []
        comment_ids = []

        # Collect IDs for each content type
        for item in response_data["results"]:
            content_object = item.get("content_object")
            if not content_object:
                continue

            content_type_str = item.get("content_type")
            if content_type_str == paper_type_str:
                paper_ids.append(int(content_object["id"]))
            elif content_type_str == post_type_str:
                post_ids.append(int(content_object["id"]))
            elif content_type_str == comment_type_str:
                comment_ids.append(int(content_object["id"]))

        # Process paper votes
        if paper_ids:
            paper_votes = self._get_user_votes(
                user,
                paper_ids,
                self._paper_content_type,
            )

            paper_votes_map = {}
            for vote in paper_votes:
                paper_votes_map[int(vote.object_id)] = VoteSerializer(vote).data

            for item in response_data["results"]:
                if item.get("content_type") != paper_type_str:
                    continue
                content_object = item.get("content_object")
                if not content_object:
                    continue
                paper_id = int(content_object["id"])
                if paper_id in paper_votes_map:
                    item["user_vote"] = paper_votes_map[paper_id]

        # Process post votes
        if post_ids:
            post_votes = self._get_user_votes(
                user,
                post_ids,
                self._post_content_type,
            )

            post_votes_map = {}
            for vote in post_votes:
                post_votes_map[int(vote.object_id)] = VoteSerializer(vote).data

            for item in response_data["results"]:
                if item.get("content_type") != post_type_str:
                    continue
                content_object = item.get("content_object")
                if not content_object:
                    continue
                post_id = int(content_object["id"])
                if post_id in post_votes_map:
                    item["user_vote"] = post_votes_map[post_id]

        # Process comment votes
        if comment_ids:
            comment_votes = self._get_user_votes(
                user,
                comment_ids,
                self._comment_content_type,
            )

            comment_votes_map = {}
            for vote in comment_votes:
                comment_votes_map[int(vote.object_id)] = VoteSerializer(vote).data

            for item in response_data["results"]:
                if item.get("content_type") != comment_type_str:
                    continue
                content_object = item.get("content_object")
                if not content_object:
                    continue
                comment_id = int(content_object["id"])
                if comment_id in comment_votes_map:
                    item["user_vote"] = comment_votes_map[comment_id]

    def get_common_serializer_context(self):
        """
        Returns common serializer context used across feed-related viewsets.
        """
        context = {}
        context["pch_dfs_get_created_by"] = {
            "_include_fields": (
                "id",
                "author_profile",
                "first_name",
                "last_name",
            )
        }
        context["usr_dus_get_author_profile"] = {
            "_include_fields": (
                "id",
                "first_name",
                "last_name",
                "created_date",
                "updated_date",
                "profile_image",
                "is_verified",
            )
        }
        return context

    def get_cache_key(self, request: Request, feed_type: str = "") -> str:
        feed_view = request.query_params.get("feed_view", "popular")
        hub_slug = request.query_params.get("hub_slug")
        fundraise_status = request.query_params.get("fundraise_status", None)
        ordering = request.query_params.get("ordering", "latest")
        include_ended = request.query_params.get("include_ended", "true")

        # Get the target user_id - either from query param or authenticated user
        # This ensures different user_id requests get different cache entries
        target_user_id = request.query_params.get("user_id")
        if target_user_id:
            target_user_id = int(target_user_id)
        elif request.user.is_authenticated:
            target_user_id = request.user.id
        else:
            target_user_id = None

        view_as_user_id = get_moderator_view_as_user_id(request)
        if view_as_user_id is not None:
            target_user_id = view_as_user_id

        page = request.query_params.get("page", "1")
        page_size = request.query_params.get(
            FeedPagination.page_size_query_param,
            str(FeedPagination.page_size),
        )

        hub_part = hub_slug or "all"
        user_part = (
            "none"
            if feed_view == "popular" or feed_view == "latest"
            else f"{target_user_id or 'anonymous'}"
        )
        pagination_part = f"{page}-{page_size}"
        status_part = f"-{fundraise_status}" if fundraise_status else ""
        feed_type_part = f"{feed_type}_" if feed_type else ""
        sort_part = f"-{ordering}" if ordering != "latest" else ""
        include_ended_part = (
            f"-include_ended-{include_ended}" if include_ended != "true" else ""
        )

        source = request.query_params.get("source")
        source_part = f"{source}" if source else "all"

        return (
            f"{feed_type_part}feed:{feed_view}:{hub_part}:{source_part}:"
            f"{user_part}:{pagination_part}{status_part}{sort_part}"
            f"{include_ended_part}"
        )

    def get_followed_hub_ids(self):
        """
        Get IDs of hubs followed by the current user.
        Returns empty list if user is not authenticated.
        """
        if not self.request.user.is_authenticated:
            return []

        return list(
            self.request.user.following.filter(
                content_type=self._hub_content_type
            ).values_list("object_id", flat=True)
        )

    def _get_user_votes(self, created_by, doc_ids, reaction_content_type):
        return Vote.objects.filter(
            content_type=reaction_content_type,
            object_id__in=doc_ids,
            created_by=created_by,
        )

    @staticmethod
    def invalidate_feed_cache_for_user(user_id):
        """
        Invalidate all feed caches for a specific user.

        This should be called when a user's feed preferences change, such as:
        - Following/unfollowing hubs
        - Following/unfollowing users
        - Any other action that affects what content appears in their feed

        Args:
            user_id: The ID of the user whose caches should be invalidated
        """
        # Cache key pattern:
        # {feed_type}_feed:{feed_view}:{hub_part}:{source_part}:
        # {user_part}:{pagination_part}{status_part}{sort_part}
        # For following feed, user_part is the user_id
        # We need to invalidate all possible combinations for this user

        # Django's cache doesn't support wildcard deletion out of the box
        # For now, we'll delete specific known cache keys for common
        # pagination scenarios. Pages 1-4, page sizes 20 and 40
        feed_views = ["following"]
        hub_parts = ["all"]
        source_parts = ["all", "researchhub"]
        pages = ["1", "2", "3", "4"]
        page_sizes = ["20"]

        for feed_view in feed_views:
            for hub_part in hub_parts:
                for source_part in source_parts:
                    for page in pages:
                        for page_size in page_sizes:
                            cache_key = (
                                f"feed:{feed_view}:{hub_part}:{source_part}:"
                                f"{user_id}:{page}-{page_size}"
                            )
                            cache.delete(cache_key)

                            cache_key_hot = f"{cache_key}-hot_score"
                            cache.delete(cache_key_hot)
