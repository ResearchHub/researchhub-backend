import html

from django.db import migrations


def unescape_lead_text(apps, schema_editor):
    """Leads saved before runs unescaped X's post text show ``&amp;`` for
    ``&``: unescape their text and the text of the post they answer."""
    lead_model = apps.get_model("research_ai", "ProspectLead")
    changed = []
    for lead in lead_model.objects.only("id", "text", "context").iterator():
        text = html.unescape(lead.text)
        context = lead.context
        if context and context.get("text"):
            context = {**context, "text": html.unescape(context["text"])}
        if (text, context) != (lead.text, lead.context):
            lead.text, lead.context = text, context
            changed.append(lead)
    lead_model.objects.bulk_update(changed, ["text", "context"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0055_prospect_account_x_lookup"),
    ]

    operations = [
        migrations.RunPython(unescape_lead_text, migrations.RunPython.noop),
    ]
