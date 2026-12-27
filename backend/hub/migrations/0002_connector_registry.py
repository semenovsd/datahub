from typing import ClassVar

from django.db import migrations, models

from backend.hub.providers import connector_choices


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("hub", "0001_initial")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            "position",
            "owner_after",
            models.DecimalField(max_digits=24, decimal_places=0, null=True),
        ),
        migrations.AddField(
            "event",
            "kind",
            models.CharField(max_length=100, default="message.received"),
        ),
        migrations.AddField("event", "payload", models.JSONField(default=dict)),
        migrations.RemoveConstraint("event", "hub_event_identity"),
        migrations.AddConstraint(
            "event",
            models.UniqueConstraint(
                fields=["channel", "location", "kind", "native"],
                name="hub_event_identity",
            ),
        ),
        migrations.AlterField(
            "channel",
            "provider",
            models.CharField(choices=connector_choices, max_length=16),
        ),
    ]
