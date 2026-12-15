from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("profile", "0022_legacy_reconciliation_fields"),
    ]

    operations = [
        migrations.CreateModel(
            name="LegacyEmailDecision",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("email", models.EmailField(max_length=255, unique=True)),
                ("owner_member_id", models.PositiveBigIntegerField()),
                ("member_ids", models.JSONField()),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
