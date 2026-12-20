from decimal import Decimal
from unittest.mock import Mock

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from note.models import PreregistrationSettings
from note.tests.helpers import create_note
from purchase.models import Fundraise, Grant
from research_ai.services.note_tools import NoteToolset
from research_ai.services.notebook_chat.proposal_details_tools import (
    READ_PROPOSAL_DETAILS,
    ProposalDetailsToolset,
)
from researchhub_access_group.constants import ADMIN
from researchhub_access_group.models import Permission
from researchhub_document.helpers import create_post
from researchhub_document.models import ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user


def _name(user, first, last):
    author = user.author_profile
    author.first_name = first
    author.last_name = last
    author.save(update_fields=["first_name", "last_name"])
    return author


class ProposalDetailsToolsetTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("proposal_details_user")
        self.me = _name(self.user, "Ada", "Lovelace")
        self.colleague = create_random_authenticated_user("proposal_details_colleague")
        self.coauthor = _name(self.colleague, "Grace", "Hopper")
        self.funder = create_random_authenticated_user("proposal_details_funder")
        self.note, _ = create_note(self.user, organization=None)
        self.note.document_type = PREREGISTRATION
        self.note.save(update_fields=["document_type"])
        Permission.objects.create(
            access_type=ADMIN,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=self.note.unified_document_id,
            user=self.user,
        )
        # The web app credits the person who starts a proposal.
        self.note.reset_note_authors([self.me.id])

    def _read(self, user=None):
        user = self.user if user is None else user
        notes = NoteToolset(user=user, note_ids={self.note.id})
        toolset = ProposalDetailsToolset(
            user=user, get_note=notes.get_readable_note
        ).as_toolset()
        result, stop = toolset.dispatch(
            READ_PROPOSAL_DETAILS, {"note_id": self.note.id}
        )
        self.assertFalse(stop)
        return result

    def _rfp(self, **fields):
        """An open RFP that another user published."""
        post = create_post(created_by=self.funder, document_type=GRANT, title="Colds")
        return Grant.objects.create(
            created_by=self.funder,
            unified_document=post.unified_document,
            amount=Decimal(50000),
            status=Grant.OPEN,
            **fields,
        )

    def test_reads_a_proposal_nobody_has_filled_in(self):
        # Act
        result = self._read()

        # Assert
        self.assertEqual(
            result,
            {
                "note_id": self.note.id,
                "published": False,
                "applies_to": None,
                "funding_goal": None,
                "visibility": None,
                "authors": [{"author_id": self.me.id, "name": "Ada Lovelace"}],
                "current_user": {"author_id": self.me.id, "name": "Ada Lovelace"},
                "missing": ["funding_goal"],
            },
        )

    def test_reads_what_the_user_filled_in_on_the_page(self):
        # Arrange: what the page saves while the first draft is written.
        PreregistrationSettings.objects.create(
            note=self.note,
            goal_amount=Decimal(25000),
            goal_currency="USD",
            is_public=False,
        )
        self.note.reset_note_authors([self.me.id, self.coauthor.id])

        # Act
        result = self._read()

        # Assert
        self.assertEqual(result["funding_goal"], "25000.00")
        self.assertEqual(result["visibility"], "private")
        self.assertEqual(
            result["authors"],
            [
                {"author_id": self.me.id, "name": "Ada Lovelace"},
                {"author_id": self.coauthor.id, "name": "Grace Hopper"},
            ],
        )
        self.assertEqual(result["missing"], [])

    def test_reads_the_rfp_and_needs_no_goal_for_an_award(self):
        # Arrange
        rfp = self._rfp(
            funding_mechanism=Grant.AWARD,
            application_visibility=Grant.APPLICATION_VISIBILITY_OPTIONAL,
        )
        self.note.selected_grant = rfp
        self.note.save(update_fields=["selected_grant"])

        # Act
        result = self._read()

        # Assert
        self.assertEqual(result["applies_to"]["id"], rfp.id)
        self.assertEqual(result["applies_to"]["funding_mechanism"], Grant.AWARD)
        self.assertEqual(
            result["applies_to"]["application_visibility"],
            Grant.APPLICATION_VISIBILITY_OPTIONAL,
        )
        self.assertIsNone(result["funding_goal"])
        self.assertEqual(result["missing"], [])

    def test_lists_only_the_goal_as_missing(self):
        # Arrange: a short title and no cover or RFP, which the web app handles.
        self.note.title = "Colds"
        self.note.save(update_fields=["title"])

        # Act
        result = self._read()

        # Assert
        self.assertEqual(result["missing"], ["funding_goal"])

    def test_reads_a_published_proposal_from_its_post_and_fundraise(self):
        # Arrange: publishing does not sync the draft form back.
        PreregistrationSettings.objects.create(note=self.note, goal_amount=1000)
        post = create_post(created_by=self.user, document_type=PREREGISTRATION)
        post.note = self.note
        post.save(update_fields=["note"])
        post.reset_post_authors([self.coauthor.id, self.me.id])
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=post.unified_document,
            goal_amount=40000,
        )

        # Act
        result = self._read()

        # Assert
        self.assertTrue(result["published"])
        self.assertEqual(Decimal(result["funding_goal"]), Decimal(40000))
        self.assertEqual(
            [author["author_id"] for author in result["authors"]],
            [self.coauthor.id, self.me.id],
        )
        self.assertEqual(result["missing"], [])

    def test_refuses_an_rfp_note(self):
        # Arrange
        self.note.document_type = GRANT
        self.note.save(update_fields=["document_type"])

        # Act
        result = self._read()

        # Assert
        self.assertEqual(
            result,
            {
                "error": (
                    f"note {self.note.id} is not a research proposal "
                    "(PREREGISTRATION) note; only a proposal has these Details"
                )
            },
        )

    def test_refuses_a_note_the_caller_cannot_reach(self):
        # Arrange
        expected = {"error": f"note {self.note.id} not found or not accessible"}

        for user in (self.colleague, AnonymousUser()):
            with self.subTest(user=user):
                # Act
                result = self._read(user=user)

                # Assert
                self.assertEqual(result, expected)

    def test_reports_an_unexpected_failure_without_raising(self):
        # Arrange
        toolset = ProposalDetailsToolset(
            user=self.user, get_note=Mock(side_effect=RuntimeError("database down"))
        ).as_toolset()

        # Act
        result, _stop = toolset.dispatch(
            READ_PROPOSAL_DETAILS, {"note_id": self.note.id}
        )

        # Assert
        self.assertEqual(
            result, {"error": "proposal details are temporarily unavailable"}
        )
