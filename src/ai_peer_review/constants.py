# Bedrock Converse `maxTokens` for structured proposal review JSON.
PROPOSAL_REVIEW_MAX_OUTPUT_TOKENS = 16384

AI_REVIEW_SAVE_DELAY_SECONDS_DEFAULT = 15 * 60
AI_KEY_INSIGHTS_DELAY_SECONDS_DEFAULT = 2 * 60
AI_REVIEW_DAILY_CAP_PER_PROPOSAL_DEFAULT = 3
AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL_DEFAULT = 5
AI_WEAKNESS_RECHECK_DAILY_CAP_PER_PROPOSAL_DEFAULT = 3
AI_RUN_LOCK_SECONDS = 30 * 60
# A run still "processing" with no progress for this long is dead (a worker
# was stopped mid-run); a new run may start.
AI_RUN_STALE_SECONDS = 30 * 60
AI_RECHECK_PENDING_STALE_SECONDS = 2 * 60 * 60


CATEGORY_KEYS = [
    "overall_impact",
    "importance_significance_innovation",
    "rigor_and_feasibility",
    "additional_review_criteria",
]

CATEGORY_ITEMS = {
    "overall_impact": [
        "novelty",
        "rigor",
        "reproducibility",
        "field_impact",
    ],
    "importance_significance_innovation": [
        "hypothesis_strength",
        "work_novelty",
        "question_importance",
        "advances_knowledge",
    ],
    "rigor_and_feasibility": [
        "study_design",
        "methodology",
        "timeline_feasibility",
        "team_qualifications",
        "research_environment",
        "budget_appropriateness_justification",
    ],
    "additional_review_criteria": [
        "human_or_animal_protections",
        "resubmission_critiques_addressed",
        "open_science_adherence",
        "ai_use_disclosed",
        "conflicts_of_interest_disclosed",
    ],
}


CRITICAL_FAIL_ITEMS = frozenset(
    {
        ("rigor_and_feasibility", "study_design"),
        ("rigor_and_feasibility", "methodology"),
        ("rigor_and_feasibility", "timeline_feasibility"),
    }
)
