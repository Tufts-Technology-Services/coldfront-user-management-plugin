"""Create the project attribute type naming a project's Admin Group (docs/admin-group-plan.md)."""

from django.db import migrations

from user_management.constants import ADMIN_GROUP_ATTRIBUTE_NAME


def create_admin_group_attribute_type(apps, schema_editor):
    AttributeType = apps.get_model("project", "AttributeType")
    ProjectAttributeType = apps.get_model("project", "ProjectAttributeType")
    text = AttributeType.objects.get_or_create(name="Text")[0]
    # get_or_create: a host where someone made the type by hand keeps it as it is
    ProjectAttributeType.objects.get_or_create(
        name=ADMIN_GROUP_ATTRIBUTE_NAME,
        defaults={"attribute_type": text, "is_private": False, "is_changeable": True},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("project", "0006_historicalproject_institution_project_institution"),
    ]

    # not reversed: projects may already use the type, and deleting it would delete their attributes
    operations = [migrations.RunPython(create_admin_group_attribute_type, migrations.RunPython.noop)]
