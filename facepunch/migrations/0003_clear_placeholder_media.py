"""Mark known generic placeholder media for recovery from their original URLs."""

from typing import TYPE_CHECKING

from django.db import migrations

if TYPE_CHECKING:
    from django.apps.registry import Apps
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def clear_placeholders(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Clear only the two known placeholder file references."""
    asset = apps.get_model("facepunch", "FacepunchAsset")
    asset.objects.using(schema_editor.connection.alias).filter(
        file__in=[
            "facepunch/media/ac4f6afec890106808ce1c24c5b7db67553d2a9316f7fb438f9e35b02f705560.mp4",
            "facepunch/media/88a82a1fec4c8833ded9ac00147b2656cbf53b08edb2b22627c13dccc5ff3176.jpg",
        ],
    ).update(
        file="",
        content_type="",
        download_source="",
        error="Known placeholder media; retry the original file.",
    )


class Migration(migrations.Migration):
    """Invalidate saved references to the known placeholders."""

    dependencies = [("facepunch", "0002_facepunchasset_download_source")]

    operations = [migrations.RunPython(clear_placeholders, migrations.RunPython.noop)]
