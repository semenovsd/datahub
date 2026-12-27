import uuid
from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def bind_grants(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    grants = apps.get_model("hub", "Grant").objects.using(
        schema_editor.connection.alias
    )
    policies = apps.get_model("hub", "SourcePolicy").objects.using(
        schema_editor.connection.alias
    )
    for consumer_id, source_id in (
        grants.values_list("integration_id", "channel_id").distinct().iterator()
    ):
        policy = policies.create(consumer_id=consumer_id, source_id=source_id)
        grants.filter(integration_id=consumer_id, channel_id=source_id).update(
            policy_id=policy.pk
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("hub", "0002_connector_registry")]
    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="SourcePolicy",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        primary_key=True,
                        default=uuid.uuid4,
                        editable=False,
                        serialize=False,
                    ),
                ),
                (
                    "consumer",
                    models.ForeignKey(
                        to="hub.integration",
                        related_name="source_policies",
                        on_delete=models.CASCADE,
                    ),
                ),
                (
                    "source",
                    models.ForeignKey(
                        to="hub.channel",
                        related_name="consumer_policies",
                        on_delete=models.CASCADE,
                    ),
                ),
                ("exclusions", models.JSONField(default=dict)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["consumer", "source"], name="hub_consumer_source_policy"
                    )
                ]
            },
        ),
        migrations.AddField(
            "grant",
            "policy",
            models.ForeignKey(
                to="hub.sourcepolicy",
                related_name="grants",
                null=True,
                on_delete=models.CASCADE,
            ),
        ),
        migrations.AddField(
            "grant", "any_recipient", models.BooleanField(default=False)
        ),
        migrations.AddField(
            "grant", "any_destination", models.BooleanField(default=False)
        ),
        migrations.AlterField(
            "grant", "location", models.CharField(max_length=512, blank=True)
        ),
        migrations.RunPython(bind_grants),
        # PostgreSQL must finish deferred FK checks before altering the populated table.
        migrations.RunSQL("SET CONSTRAINTS ALL IMMEDIATE"),
        migrations.RemoveField("grant", "channel"),
        migrations.RemoveField("grant", "integration"),
        migrations.AlterField(
            "grant",
            "policy",
            models.ForeignKey(
                to="hub.sourcepolicy", related_name="grants", on_delete=models.CASCADE
            ),
        ),
    ]
