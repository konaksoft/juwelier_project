from django.db import migrations


def enable_ziynet(apps, schema_editor):
    Categories = apps.get_model("categories", "Categories")
    Categories.objects.filter(name="Ziynet").update(is_active=True)


def disable_ziynet(apps, schema_editor):
    Categories = apps.get_model("categories", "Categories")
    Categories.objects.filter(name="Ziynet").update(is_active=False)


class Migration(migrations.Migration):

    dependencies = [
        ("categories", "0003_disable_ziynet"),
    ]

    operations = [
        migrations.RunPython(enable_ziynet, reverse_code=disable_ziynet),
    ]
