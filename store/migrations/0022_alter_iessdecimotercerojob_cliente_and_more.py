import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("store", "0021_iess_decimo_tercero_modalidad"),
    ]

    operations = [
        migrations.AlterField(
            model_name="iessdecimotercerojob",
            name="cliente",
            field=models.ForeignKey(
                db_column="cliente_ruc",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="iess_decimo_tercero_jobs",
                to="store.cliente",
            ),
        ),
        migrations.AlterField(
            model_name="iessdecimotercerojob",
            name="estado",
            field=models.CharField(
                choices=[
                    ("PENDIENTE", "Pendiente"),
                    ("PROCESANDO", "Procesando"),
                    ("COMPLETADO", "Listo para revisión"),
                    ("ERROR", "Error"),
                ],
                db_index=True,
                default="PENDIENTE",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="iessrdepjob",
            name="cliente",
            field=models.ForeignKey(
                db_column="cliente_ruc",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="iess_rdep_jobs",
                to="store.cliente",
            ),
        ),
    ]
