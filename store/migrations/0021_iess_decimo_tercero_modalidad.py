from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0020_iess_decimo_tercero_job")]

    operations = [
        migrations.RemoveConstraint(model_name="iessdecimotercerojob", name="uq_iess_xiii_job_activo_cliente_anio"),
        migrations.AddField(model_name="iessdecimotercerojob", name="modalidad", field=models.CharField(choices=[("GENERAL", "General"), ("DOMESTICA", "Doméstica")], db_index=True, default="GENERAL", max_length=12)),
        migrations.AddConstraint(model_name="iessdecimotercerojob", constraint=models.UniqueConstraint(condition=models.Q(estado__in=["PENDIENTE", "PROCESANDO"]), fields=("cliente", "anio", "modalidad"), name="uq_iess_xiii_job_activo_cliente_anio_mod")),
    ]
