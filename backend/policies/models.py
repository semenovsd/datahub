from django.db import models

from backend.config.models import Identified


class SourcePolicy(Identified):
    consumer = models.ForeignKey(
        "consumers.Consumer", on_delete=models.CASCADE, related_name="source_policies"
    )
    source = models.ForeignKey(
        "sources.Source", on_delete=models.CASCADE, related_name="consumer_policies"
    )
    exclusions = models.JSONField(default=dict)

    class Meta:
        db_table = "hub_sourcepolicy"
        constraints = (
            models.UniqueConstraint(
                fields=["consumer", "source"], name="hub_consumer_source_policy"
            ),
        )


class Grant(Identified):
    policy = models.ForeignKey(
        "policies.SourcePolicy", on_delete=models.CASCADE, related_name="grants"
    )
    any_recipient = models.BooleanField(default=False)
    any_destination = models.BooleanField(default=False)
    operations = models.JSONField(default=list)
    location = models.CharField(max_length=512, blank=True)
    sender = models.CharField(max_length=320, blank=True)
    recipients = models.JSONField(default=list)
    reactions = models.JSONField(default=list)
    forward_to = models.CharField(max_length=512, blank=True)

    class Meta:
        db_table = "hub_grant"
