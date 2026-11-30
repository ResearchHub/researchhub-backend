from django.db import migrations, models

# Before this migration a person who failed a filter was deleted and ranks had
# no gaps, so going back deletes the hidden people and closes up the ranks.
RESTORE_OLD_LISTS = [
    """
    DELETE FROM research_ai_recruiting_list_entry
    WHERE hidden_sequence IS NOT NULL
    """,
    """
    UPDATE research_ai_recruiting_list_entry AS entry
    SET rank = ranked.position
    FROM (
        SELECT id, ROW_NUMBER() OVER (
            PARTITION BY recruiting_list_id ORDER BY rank, id
        ) AS position
        FROM research_ai_recruiting_list_entry
        WHERE NOT is_removed
    ) AS ranked
    WHERE entry.id = ranked.id AND entry.rank IS DISTINCT FROM ranked.position
    """,
]


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0046_recruiting_list_unread_change"),
    ]

    operations = [
        migrations.AddField(
            model_name="recruitinglist",
            name="filter_line_sequences",
            field=models.JSONField(
                blank=True,
                db_comment="Chat sequences of the lines the recruiter's filter changes wrote; every other message of theirs was typed.",
                db_default=[],
                default=list,
            ),
        ),
        migrations.AddField(
            model_name="recruitinglistentry",
            name="hidden_sequence",
            field=models.PositiveBigIntegerField(
                blank=True,
                db_comment="The chat's next message sequence when a filter change hid them, to tell what was typed since; null while they are shown.",
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="recruitinglistentry",
            name="rank",
            field=models.PositiveIntegerField(
                blank=True,
                db_comment="Place in the saved order, which shown and hidden people share and which may have gaps; null once the user removed them. The rank shown is the position among the shown people.",
                null=True,
            ),
        ),
        # Last, so that going back runs it before the columns are dropped.
        migrations.RunSQL(migrations.RunSQL.noop, RESTORE_OLD_LISTS),
    ]
