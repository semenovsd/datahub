from django.contrib import admin

from backend.config.admin import DisplayNameAdmin
from backend.consumers.models import Consumer


@admin.register(Consumer)
class ConsumerAdmin(DisplayNameAdmin):
    list_display = ("name", "owner", "active", "revision")
    readonly_fields = ("owner", "redirect_uri", "active", "revision")
    fields = ("name", *readonly_fields)
