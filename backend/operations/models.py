from django.db import models

from backend.config.models import Identified


class Command(Identified):
    created = models.DateTimeField(auto_now_add=True)
    integration = models.ForeignKey("consumers.Consumer", on_delete=models.CASCADE)
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    action = models.CharField(max_length=80)
    key = models.CharField(max_length=120)
    fingerprint = models.CharField(max_length=64)
    payload = models.TextField()
    result = models.TextField(null=True, editable=False)
    state = models.CharField(max_length=32, default="pending", db_index=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "hub_command"
        constraints = (
            models.UniqueConstraint(
                fields=["integration", "channel", "key"], name="hub_command_key"
            ),
        )


class Audit(models.Model):
    integration = models.ForeignKey("consumers.Consumer", on_delete=models.CASCADE)
    channel = models.ForeignKey("sources.Source", null=True, on_delete=models.SET_NULL)
    operation = models.CharField(max_length=80)
    outcome = models.CharField(max_length=32)
    revision = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hub_audit"
