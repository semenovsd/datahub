from argparse import ArgumentParser

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F

from backend.consumers.models import Consumer, Credential
from backend.events.models import Delivery, Subscription
from backend.operations.models import Command as HubCommand


class Command(BaseCommand):
    help = "Close restored integrations and queued external actions before bringing up network-facing containers."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--revoke-restored-grants", action="store_true")

    @transaction.atomic
    def handle(self, *args: str, **options: object) -> None:
        if not options.get("revoke_restored_grants"):
            raise CommandError(
                "Specify --revoke-restored-grants to invalidate the restored authorizations."
            )
        Consumer.objects.update(
            active=False, service_hash=None, revision=F("revision") + 1
        )
        Credential.objects.all().delete()
        Subscription.objects.update(active=False, secret="")
        Delivery.objects.filter(state__in=("pending", "queued", "sending")).update(
            state="cancelled"
        )
        HubCommand.objects.filter(state__in=("pending", "queued")).update(
            state="denied", payload=""
        )
        HubCommand.objects.filter(state="executing").update(
            state="outcome_unknown", payload=""
        )
