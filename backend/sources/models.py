from django.conf import settings
from django.db import models

from backend.config.models import Identified


class Source(Identified):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    provider = models.CharField(max_length=16, editable=False)
    name = models.CharField(max_length=120)
    can_trash = models.BooleanField(default=False)
    watch_until = models.DateTimeField(null=True)
    identity = models.CharField(max_length=255)
    credentials = models.TextField()
    status = models.CharField(max_length=64, default="ready")
    active = models.BooleanField(default=True)

    class Meta:
        db_table = "hub_channel"


class LocationRef(Identified):
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    native = models.CharField(max_length=512)
    label = models.CharField(max_length=512)

    class Meta:
        db_table = "hub_locationref"
        constraints = (
            models.UniqueConstraint(
                fields=["channel", "native"], name="hub_location_identity"
            ),
        )


class MessageRef(Identified):
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    native = models.CharField(max_length=750)

    class Meta:
        db_table = "hub_messageref"
        constraints = (
            models.UniqueConstraint(
                fields=["channel", "native"], name="hub_message_identity"
            ),
        )


class TelegramCall(Identified):
    pending_message = models.CharField(max_length=100, blank=True, db_index=True)
    channel = models.ForeignKey("sources.Source", on_delete=models.CASCADE)
    request = models.TextField()
    response = models.TextField(blank=True)
    state = models.CharField(max_length=16, default="pending", db_index=True)
    expires = models.DateTimeField()

    class Meta:
        db_table = "hub_telegramcall"
