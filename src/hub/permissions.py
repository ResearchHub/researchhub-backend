from django.db.models import Q
from rest_framework.permissions import BasePermission

from user.constants.gatekeeper_constants import PERMISSIONS_DASH
from user.related_models.gatekeeper_model import Gatekeeper


class IsModerator(BasePermission):
    """
    Allows access only to authenticated users who are moderators
    """

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.moderator)


def has_permissions_dash_access(user) -> bool:
    """
    Whether the user holds the PERMISSIONS_DASH gatekeeper entry.

    Gatekeeper rows are often created by email before the user exists, so match
    on the linked user or on a non-empty email.
    """
    if not (user and user.is_authenticated):
        return False
    match = Q(user=user)
    if user.email:
        match |= Q(email__iexact=user.email)
    return Gatekeeper.objects.filter(match, type=PERMISSIONS_DASH).exists()


class CanManageEditors(BasePermission):
    """
    Allows granting and revoking hub editor roles.

    Requires both: the user is a moderator, and they hold the PERMISSIONS_DASH
    gatekeeper entry. Matches the web app, where the Editors page needs a
    moderator and its create/delete buttons need PERMISSIONS_DASH.
    """

    message = "You do not have permission to manage editors."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.moderator):
            return False
        return has_permissions_dash_access(user)
