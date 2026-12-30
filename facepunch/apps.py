from django.apps import AppConfig


class FacepunchConfig(AppConfig):
    """Keep campaign capture, files, tasks and browsing in one feature app."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "facepunch"
