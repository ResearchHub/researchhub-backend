from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notification", "0028_alter_notification_notification_type"),
    ]

    operations = [
        migrations.AlterField(
            model_name="notification",
            name="notification_type",
            field=models.CharField(
                choices=[
                    ("DEPRECATED", "DEPRECATED"),
                    ("RSC_WITHDRAWAL_COMPLETE", "RSC_WITHDRAWAL_COMPLETE"),
                    ("RSC_SUPPORT_ON_DOC", "RSC_SUPPORT_ON_DOC"),
                    ("RSC_SUPPORT_ON_DIS", "RSC_SUPPORT_ON_DIS"),
                    ("FLAGGED_CONTENT_VERDICT", "FLAGGED_CONTENT_VERDICT"),
                    ("BOUNTY_EXPIRING_SOON", "BOUNTY_EXPIRING_SOON"),
                    ("BOUNTY_ENTERED_ASSESSMENT", "BOUNTY_ENTERED_ASSESSMENT"),
                    (
                        "BOUNTY_ASSESSMENT_EXPIRING_SOON",
                        "BOUNTY_ASSESSMENT_EXPIRING_SOON",
                    ),
                    ("BOUNTY_SOLUTION_IN_ASSESSMENT", "BOUNTY_SOLUTION_IN_ASSESSMENT"),
                    ("DIS_ON_BOUNTY", "DIS_ON_BOUNTY"),
                    ("COMMENT", "COMMENT"),
                    ("COMMENT_ON_COMMENT", "COMMENT_ON_COMMENT"),
                    ("COMMENT_USER_MENTION", "COMMENT_USER_MENTION"),
                    ("BOUNTY_PAYOUT", "BOUNTY_PAYOUT"),
                    ("BOUNTY_FOR_YOU", "BOUNTY_FOR_YOU"),
                    ("ACCOUNT_VERIFIED", "ACCOUNT_VERIFIED"),
                    ("PAPER_CLAIMED", "PAPER_CLAIMED"),
                    ("FUNDRAISE_PAYOUT", "FUNDRAISE_PAYOUT"),
                    ("FUNDRAISE_CONTRIBUTION", "FUNDRAISE_CONTRIBUTION"),
                    ("FUNDING_POOL_CONTRIBUTION", "FUNDING_POOL_CONTRIBUTION"),
                    ("PUBLICATIONS_ADDED", "PUBLICATIONS_ADDED"),
                    ("IDENTITY_VERIFICATION_UPDATED", "IDENTITY_VERIFICATION_UPDATED"),
                    ("PAPER_CLAIM_PAYOUT", "PAPER_CLAIM_PAYOUT"),
                    ("PREREGISTRATION_UPDATE", "PREREGISTRATION_UPDATE"),
                    (
                        "PREREGISTRATION_UPDATE_REMINDER",
                        "PREREGISTRATION_UPDATE_REMINDER",
                    ),
                    ("FUNDING_CREDITS_REMINDER", "FUNDING_CREDITS_REMINDER"),
                    ("GRANT_APPROVED", "GRANT_APPROVED"),
                    ("GRANT_DECLINED", "GRANT_DECLINED"),
                    ("GRANT_APPLICATION_SUBMITTED", "GRANT_APPLICATION_SUBMITTED"),
                    ("PROPOSAL_PEER_REVIEW", "PROPOSAL_PEER_REVIEW"),
                    ("PROPOSAL_REVIEW_POSTED", "PROPOSAL_REVIEW_POSTED"),
                    ("CONTENT_APPROVED", "CONTENT_APPROVED"),
                    ("CONTENT_DECLINED", "CONTENT_DECLINED"),
                ],
                max_length=32,
                null=True,
            ),
        ),
    ]
