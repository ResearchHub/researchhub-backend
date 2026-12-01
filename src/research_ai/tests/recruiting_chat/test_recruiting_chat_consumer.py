import json

from asgiref.testing import ApplicationCommunicator
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TransactionTestCase

import research_ai.routing
from research_ai.consumers import (
    CLOSE_FORBIDDEN,
    CLOSE_NOT_FOUND,
    CLOSE_UNAUTHENTICATED,
)
from research_ai.services.notebook_chat.events import EVENT_TYPE, conversation_group
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

application = URLRouter(research_ai.routing.websocket_urlpatterns)


class RecruitingChatConsumerTests(TransactionTestCase):
    """Admission mirrors the REST contract; events are forwarded verbatim."""

    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="owner@researchhub_test.com",
            password="password",
            email="owner@researchhub_test.com",
            is_staff=True,
        )
        self.moderator = user_model.objects.create_user(
            username="moderator@researchhub_test.com",
            password="password",
            email="moderator@researchhub_test.com",
            moderator=True,
        )
        self.regular_user = user_model.objects.create_user(
            username="regular@researchhub_test.com",
            password="password",
            email="regular@researchhub_test.com",
        )
        self.blocked_user = user_model.objects.create_user(
            username="blocked@researchhub_test.com",
            password="password",
            email="blocked@researchhub_test.com",
            probable_spammer=True,
        )
        self.new_staff = user_model.objects.create_user(
            username="newstaff@researchhub_test.com",
            password="password",
            email="newstaff@researchhub_test.com",
            is_staff=True,
        )
        onboard_recruiter(self.user)
        onboard_recruiter(self.moderator)
        onboard_recruiter(self.regular_user)
        onboard_recruiter(self.blocked_user)
        service = RecruitingChatService()
        self.conversation = service.create_conversation(self.user)
        self.regular_conversation = service.create_conversation(self.regular_user)
        self.blocked_conversation = service.create_conversation(self.blocked_user)
        self.new_staff_conversation = service.create_conversation(self.new_staff)

    async def _connect(self, user, *, conversation_id=None):
        conversation_id = (
            self.conversation.id if conversation_id is None else conversation_id
        )
        communicator = ApplicationCommunicator(
            application,
            {
                "type": "websocket",
                "path": f"/ws/recruiting/chats/{conversation_id}/",
                "user": user,
            },
        )
        await communicator.send_input({"type": "websocket.connect"})
        return communicator, await communicator.receive_output()

    async def test_anonymous_connection_is_rejected(self):
        # Act
        _communicator, response = await self._connect(AnonymousUser())

        # Assert
        self.assertEqual(response["code"], CLOSE_UNAUTHENTICATED)

    async def test_a_user_who_may_not_onboard_is_forbidden(self):
        # Act: blocked, even onboarded and on a chat of their own.
        _communicator, response = await self._connect(
            self.blocked_user, conversation_id=self.blocked_conversation.id
        )

        # Assert
        self.assertEqual(response["type"], "websocket.close")
        self.assertEqual(response["code"], CLOSE_FORBIDDEN)

    async def test_a_user_who_has_not_onboarded_is_forbidden(self):
        # Act: privileged, on a chat of their own.
        _communicator, response = await self._connect(
            self.new_staff, conversation_id=self.new_staff_conversation.id
        )

        # Assert
        self.assertEqual(response["type"], "websocket.close")
        self.assertEqual(response["code"], CLOSE_FORBIDDEN)

    async def test_an_onboarded_default_user_is_admitted(self):
        # Act
        communicator, response = await self._connect(
            self.regular_user, conversation_id=self.regular_conversation.id
        )

        # Assert
        self.assertEqual(response["type"], "websocket.accept")
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait()

    async def test_someone_elses_chat_reads_as_not_found(self):
        # Act
        _communicator, response = await self._connect(self.moderator)

        # Assert
        self.assertEqual(response["code"], CLOSE_NOT_FOUND)

    async def test_owner_receives_list_events(self):
        # Arrange
        communicator, response = await self._connect(self.user)
        self.assertEqual(response["type"], "websocket.accept")
        event = {
            "conversation_id": self.conversation.id,
            "execution_id": None,
            "kind": "list_updated",
        }

        # Act
        await get_channel_layer().group_send(
            conversation_group(self.conversation.id),
            {"type": EVENT_TYPE, "data": event},
        )

        # Assert
        output = await communicator.receive_output()
        self.assertEqual(json.loads(output["text"]), event)
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait()
