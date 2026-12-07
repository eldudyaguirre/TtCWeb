from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("store", "0020_iess_decimo_tercero_job"),
    ]

    operations = [
        migrations.AddField(
            model_name="iessdecimotercerojob",
            name="resultado",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
