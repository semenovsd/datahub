from django.db import models

from backend.config.models import Identified


class Subscription(Identified):
    start_after = models.DecimalField(max_digits=24, decimal_places=0)
    integration = models.ForeignKey("consumers.Consumer", on_delete=models.CASCADE)
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    location = models.CharField(max_length=512)
    url = models.URLField(max_length=2048)
    secret = models.TextField()
    created = models.DateTimeField(auto_now_add=True)
    expires = models.DateTimeField()
    active = models.BooleanField(default=False)

    class Meta:
        db_table = "hub_subscription"


class Position(models.Model):
    owner_after = models.DecimalField(max_digits=24, decimal_places=0, null=True)
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    location = models.CharField(max_length=512)
    cursor = models.TextField(blank=True)

    class Meta:
        db_table = "hub_position"
        constraints = (
            models.UniqueConstraint(
                fields=["channel", "location"], name="hub_observer_position"
            ),
        )


class Event(Identified):
    kind = models.CharField(max_length=100, default="message.received")
    payload = models.JSONField(default=dict)
    position = models.DecimalField(max_digits=24, decimal_places=0)
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    native = models.CharField(max_length=750)
    location = models.CharField(max_length=512)
    observed = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hub_event"
        constraints = (
            models.UniqueConstraint(
                fields=["channel", "location", "kind", "native"],
                name="hub_event_identity",
            ),
        )


class Delivery(Identified):
    subscription = models.ForeignKey("events.Subscription", on_delete=models.CASCADE)
    event = models.ForeignKey("events.Event", on_delete=models.CASCADE)
    attempts = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=24, default="pending")
    due = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "hub_delivery"
        constraints = (
            models.UniqueConstraint(
                fields=["subscription", "event"], name="hub_event_delivery"
            ),
        )
