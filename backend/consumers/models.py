from django.conf import settings
from django.db import models

from backend.config.models import Identified


class Consumer(Identified):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=120)
    service_hash = models.CharField(max_length=64, unique=True, null=True)
    redirect_uri = models.URLField(max_length=2048, blank=True)
    active = models.BooleanField(default=True)
    revision = models.PositiveBigIntegerField(default=1)

    class Meta:
        db_table = "hub_integration"


class Credential(Identified):
    integration = models.ForeignKey("consumers.Consumer", on_delete=models.CASCADE)
    kind = models.CharField(max_length=12)
    token_hash = models.CharField(max_length=64, unique=True)
    expires = models.DateTimeField()
    resource = models.URLField()
    challenge = models.CharField(max_length=128, blank=True)
    redirect_uri = models.URLField(max_length=2048, blank=True)

    class Meta:
        db_table = "hub_credential"
