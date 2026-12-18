import os

from celery import Celery
from celery.schedules import crontab

# Set the default Django settings module for the 'celery' program.
# This must come before instantiating Celery apps.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "researchhub.settings")

app = Celery("researchhub")

# Namespace='CELERY' means all celery-related configuration keys
# should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Loads tasks in `tasks.py` from installed apps.
app.autodiscover_tasks()

# Queues
QUEUE_AGENTS = "agents"
QUEUE_BOUNTIES = "bounties"
QUEUE_CACHES = "caches"
QUEUE_CONTRIBUTIONS = "contributions"
QUEUE_ELASTIC_SEARCH = "elastic_search"
QUEUE_EXTERNAL_REPORTING = "external_reporting"
QUEUE_NOTIFICATION = "notifications"
QUEUE_PAPER_METADATA = "paper_metadata"
QUEUE_PAPER_METRICS = "paper_metrics"
QUEUE_PAPER_MISC = "paper_misc"
QUEUE_PULL_PAPERS = "pull_papers"
QUEUE_PURCHASES = "purchases"
QUEUE_REPUTATION = "reputation"


# Scheduled tasks

app.conf.beat_schedule = {
    "purchase-sync-donate-gg-rfps": {
        "task": "purchase.tasks.sync_donate_gg_rfps",
        "schedule": crontab(minute=17),
        "options": {"queue": QUEUE_EXTERNAL_REPORTING, "expires": 50 * 60},
    },
    # Feed
    "feed-refresh-hot-scores": {
        "task": "feed.tasks.refresh_feed_hot_scores",
        "schedule": crontab(hour="*/8", minute=20),
        "options": {
            "priority": 1,
            "queue": QUEUE_CACHES,
        },
    },
    "feed-warm-activity-feed-cache": {
        "task": "feed.tasks.warm_activity_feed_cache",
        "schedule": crontab(minute="*/5"),
        "options": {
            "priority": 2,
            "queue": QUEUE_CACHES,
        },
    },
    "feed-warm-grant-feed-cache": {
        "task": "feed.tasks.warm_grant_feed_cache",
        "schedule": crontab(minute="*/5"),
        "options": {
            "priority": 2,
            "queue": QUEUE_CACHES,
        },
    },
    "feed-warm-funding-feed-cache": {
        "task": "feed.tasks.warm_funding_feed_cache",
        "schedule": crontab(minute="*/5"),
        "options": {
            "priority": 2,
            "queue": QUEUE_CACHES,
        },
    },
    "purchase_complete-eligible-fundraises": {
        "task": "purchase.tasks.complete_eligible_fundraises",
        "schedule": crontab(hour=12, minute=0),  # Run daily at 12:00 PM UTC
        "options": {
            "priority": 3,
            "queue": QUEUE_PURCHASES,
        },
    },
    "purchase_stop-unwanted-renewals": {
        "task": "purchase.tasks.stop_unwanted_renewals",
        "schedule": crontab(minute=10),  # Hourly, to act before a renewal
        "options": {
            "priority": 3,
            "queue": QUEUE_PURCHASES,
        },
    },
    "purchase_send-monthly-preregistration-update-reminders": {
        "task": "purchase.tasks.send_monthly_preregistration_update_reminders",
        "schedule": crontab(day_of_month=1, hour=16, minute=0),
        "options": {
            "priority": 3,
            "queue": QUEUE_NOTIFICATION,
        },
    },
    "purchase_send-funding-credits-reminders": {
        "task": "purchase.tasks.send_funding_credits_reminders",
        # Runs on the 1st and 15th; the task itself dedupes to at most one
        # reminder per user each half-month, and emails it on the 1st.
        "schedule": crontab(day_of_month="1,15", hour=16, minute=0),
        "options": {
            "priority": 3,
            "queue": QUEUE_NOTIFICATION,
        },
    },
    # Reputation
    "reputation_check-pending-withdrawals": {
        "task": "reputation.tasks.check_pending_withdrawals",
        "schedule": crontab(minute="*/5"),
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    "reputation_check-hotwallet-balance": {
        "task": "reputation.tasks.check_hotwallet_balance",
        "schedule": crontab(minute="*/30"),
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    "reputation_check-open-bounties": {
        "task": "reputation.tasks.check_open_bounties",
        "schedule": crontab(hour="0, 6, 12, 18", minute=0),
        "options": {
            "priority": 4,
            "queue": QUEUE_BOUNTIES,
        },
    },
    # User
    "user_execute-editor-daily-payout-task": {
        "task": "user.tasks.tasks.execute_editor_daily_payout_task",
        "schedule": crontab(hour=23, minute=5),
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    "user_execute_rsc_exchange_rate_record_tasks": {
        "task": "user.tasks.tasks.execute_rsc_exchange_rate_record_tasks",
        "schedule": crontab(hour="*", minute=0),  # every hour
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    "leaderboard-refresh": {
        "task": "user.tasks.leaderboard_tasks.refresh_leaderboard_task",
        "schedule": crontab(hour="*/6", minute=0),
        "options": {"priority": 3, "queue": QUEUE_CACHES},
    },
    "user_apply-account-age-bonus": {
        "task": "user.tasks.risk_score_tasks.apply_account_age_bonus_task",
        "schedule": crontab(hour=2, minute=30),  # Run daily at 2:30 AM UTC
        "options": {
            "priority": 4,
            "queue": QUEUE_REPUTATION,
        },
    },
    "user_send-week-old-complete-profile-emails": {
        "task": (
            "user.tasks.complete_profile_email_tasks."
            "send_week_old_complete_profile_emails_task"
        ),
        "schedule": crontab(hour=16, minute=0),  # Run daily at 4:00 PM UTC
        "options": {
            "priority": 3,
            "queue": QUEUE_NOTIFICATION,
        },
    },
    # Daily Staking Snapshot (runs before distribution)
    "reputation_create-daily-staking-snapshots": {
        "task": "reputation.tasks.create_daily_staking_snapshots",
        "schedule": crontab(hour=0, minute=0),
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    # Daily Staking Yield
    "reputation_distribute-staking-yield": {
        "task": "reputation.tasks.distribute_staking_yield",
        "schedule": crontab(hour=1, minute=0),
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    # Weekly RSC Burning
    "reputation_burn-revenue-rsc": {
        "task": "reputation.tasks.burn_revenue_rsc",
        "schedule": crontab(
            minute=0, hour=9, day_of_week="monday"
        ),  # Every Monday at 9 AM UTC
        "options": {
            "priority": 2,
            "queue": QUEUE_PURCHASES,
        },
    },
    # AI peer review
    "ai-peer-review-answer-summary-sweep": {
        "task": "ai_peer_review.tasks.summarize_missing_answer_summaries",
        "schedule": crontab(hour=0, minute=30),
        "options": {
            "priority": 5,
            "expires": 60 * 60,
        },
    },
    "ai-peer-review-retry-skipped-runs": {
        "task": "ai_peer_review.tasks.retry_skipped_ai_runs",
        # Just after the daily caps reset (UTC), and again after midday.
        "schedule": crontab(hour="0,12", minute=10),
        "options": {
            "priority": 5,
            "expires": 60 * 60,
        },
    },
    # OAuth
    "oauth_clear-expired-tokens": {
        "task": "oauth.tasks.clear_expired_tokens",
        "schedule": crontab(hour=3, minute=30),
        "options": {
            "priority": 5,
        },
    },
    # Research AI
    "research-ai-refresh-researcher-profiles": {
        "task": "research_ai.tasks.refresh_due_researcher_profiles",
        "schedule": crontab(minute=35),
        "options": {"queue": QUEUE_AGENTS, "expires": 55 * 60},
    },
    "research-ai-reclaim-lost-agent-runs": {
        "task": "research_ai.tasks.reclaim_lost_agent_runs",
        "schedule": crontab(minute="*"),
        "options": {
            "priority": 1,
            "queue": QUEUE_AGENTS,
            # A sweep that waited a minute behind a backlog is superseded.
            "expires": 55,
        },
    },
    # Prospect signals: X without Grok every 4 hours, and with Grok once a
    # day, at 02:45 UTC, between two runs without (each takes under an hour).
    "research-ai-prospect-signals": {
        "task": "research_ai.tasks.run_prospect_signals_task",
        "schedule": crontab(hour="*/4", minute=15),
        "kwargs": {"include_grok": False},
        "options": {
            "priority": 5,
            "queue": QUEUE_AGENTS,
            "expires": 30 * 60,
        },
    },
    "research-ai-prospect-signals-grok": {
        "task": "research_ai.tasks.run_prospect_signals_task",
        "schedule": crontab(hour=2, minute=45),
        "kwargs": {"include_grok": True},
        "options": {
            "priority": 5,
            "queue": QUEUE_AGENTS,
            "expires": 30 * 60,
        },
    },
    "research-ai-purge-agent-files": {
        "task": "research_ai.tasks.purge_agent_files",
        "schedule": crontab(minute=20),
        "options": {
            "priority": 5,
            "queue": QUEUE_AGENTS,
            "expires": 55 * 60,
        },
    },
}
