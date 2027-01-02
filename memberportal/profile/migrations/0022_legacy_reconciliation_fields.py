from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("profile", "0021_profile_extended_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="email_is_synthetic",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="profile",
            name="legacy_member_id",
            field=models.PositiveBigIntegerField(
                blank=True, db_index=True, null=True, unique=True
            ),
        ),
        migrations.AddField(
            model_name="profile",
            name="legacy_notes",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="billinggroup",
            name="legacy_house_id",
            field=models.PositiveBigIntegerField(
                blank=True, db_index=True, null=True, unique=True
            ),
        ),
    ]
