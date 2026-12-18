import django.contrib.postgres.fields
from django.db import migrations, models


def to_lists(apps, schema_editor):
    db = schema_editor.connection.alias
    profiles = apps.get_model("user", "ResearcherProfile").objects.using(db)
    for row in profiles.iterator():
        row.openalex_author_ids = [row.openalex_author_id]
        row.authors = [row.author]
        row.save(update_fields=["openalex_author_ids", "authors"])


def to_primary(apps, schema_editor):
    db = schema_editor.connection.alias
    profiles = apps.get_model("user", "ResearcherProfile").objects.using(db)
    for row in profiles.iterator():
        row.openalex_author_id = row.openalex_author_ids[0]
        row.author = row.authors[0]
        row.save(update_fields=["openalex_author_id", "author"])


class UpgradeAuthorLists(migrations.SeparateDatabaseAndState):
    """The short-lived consolidated 0155 already has both list columns.

    Always advance Django's model state. Run the original reversible database
    operations only on checkouts with the single-record schema.
    """

    def __init__(self, operations):
        super().__init__(database_operations=operations, state_operations=operations)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        table = from_state.apps.get_model(app_label, "ResearcherProfile")._meta.db_table
        connection = schema_editor.connection
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, table)
        if {"openalex_author_ids", "authors"} <= {column.name for column in columns}:
            return
        super().database_forwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    """One account can select several OpenAlex records for one person."""

    dependencies = [
        ("user", "0155_researcher_profile"),
        # Moves rows into the single-ID columns this migration replaces.
        ("research_ai", "0059_researcher_profile"),
    ]

    operations = [
        UpgradeAuthorLists(
            [
                migrations.AddField(
                    model_name="researcherprofile",
                    name="openalex_author_ids",
                    field=django.contrib.postgres.fields.ArrayField(
                        base_field=models.CharField(max_length=32),
                        default=list,
                        size=None,
                    ),
                    preserve_default=False,
                ),
                migrations.AddField(
                    model_name="researcherprofile",
                    name="authors",
                    field=models.JSONField(default=list),
                    preserve_default=False,
                ),
                migrations.RunPython(to_lists, to_primary),
                # Defaults let a reversal re-add the columns to existing rows.
                migrations.AlterField(
                    model_name="researcherprofile",
                    name="author",
                    field=models.JSONField(default=dict),
                ),
                migrations.AlterField(
                    model_name="researcherprofile",
                    name="openalex_author_id",
                    field=models.CharField(default="", max_length=32),
                ),
                migrations.RemoveField(model_name="researcherprofile", name="author"),
                migrations.RemoveField(
                    model_name="researcherprofile", name="openalex_author_id"
                ),
            ]
        )
    ]
