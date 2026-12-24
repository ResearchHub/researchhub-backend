from .related_models.action_model import Action
from .related_models.auth_token_activity_model import AuthTokenActivity
from .related_models.author_institution import AuthorInstitution
from .related_models.author_model import Author
from .related_models.follow_model import Follow
from .related_models.funding_activity_model import (
    FundingActivity,
    FundingActivityRecipient,
)
from .related_models.gatekeeper_model import Gatekeeper
from .related_models.leaderboard_model import Leaderboard
from .related_models.organization_model import Organization
from .related_models.profile_image_storage import ProfileImageStorage
from .related_models.researcher_profile import ResearcherProfile
from .related_models.risk_score_model import RiskScore, RiskScoreEvent
from .related_models.school_model import Major, University
from .related_models.user_model import User
from .related_models.user_verification_model import UserVerification
from .related_models.verdict_model import Verdict

migratables = (
    Action,
    AuthTokenActivity,
    Author,
    AuthorInstitution,
    Follow,
    FundingActivity,
    FundingActivityRecipient,
    Gatekeeper,
    Leaderboard,
    Major,
    ProfileImageStorage,
    ResearcherProfile,
    RiskScore,
    RiskScoreEvent,
    University,
    User,
    Organization,
    UserVerification,
    Verdict,
)
