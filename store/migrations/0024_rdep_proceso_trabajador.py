# Generated for the RDEP processing workflow.
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("store", "0023_alter_iessrdepjob_cliente"),
    ]

    operations = [
        migrations.CreateModel(
            name="RdepProceso",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("anio", models.PositiveSmallIntegerField()),
                ("fuente_relativa", models.CharField(max_length=500)),
                ("fuente_sha256", models.CharField(max_length=64)),
                ("salario_basico", models.DecimalField(decimal_places=2, default=0, max_digits=12)),
                ("tipo_empleador", models.CharField(default="PRIVADO_MIXTO", max_length=20)),
                ("ente_seg_social", models.CharField(default="IESS", max_length=20)),
                ("estado", models.CharField(choices=[("BORRADOR", "En revisión"), ("XML_GENERADO", "XML generado")], default="BORRADOR", max_length=20)),
                ("zip_relativo", models.CharField(blank=True, max_length=600)),
                ("xml_nombre", models.CharField(blank=True, max_length=255)),
                ("validaciones", models.JSONField(blank=True, default=dict)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
                ("cliente", models.ForeignKey(db_column="cliente_ruc", on_delete=django.db.models.deletion.PROTECT, related_name="rdep_procesos", to="store.cliente")),
            ],
            options={"db_table": "rdep_procesos", "ordering": ["-creado_en"]},
        ),
        migrations.AddIndex(
            model_name="rdepproceso",
            index=models.Index(fields=["cliente", "anio"], name="idx_rdep_proc_cli_anio"),
        ),
        migrations.CreateModel(
            name="RdepTrabajador",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("orden", models.PositiveIntegerField(default=0)),
                ("identificacion", models.CharField(max_length=13)),
                ("tipo_identificacion", models.CharField(default="C", max_length=1)),
                ("apellidos", models.CharField(max_length=100)),
                ("nombres", models.CharField(max_length=100)),
                ("datos", models.JSONField(blank=True, default=dict)),
                ("datos_origen", models.JSONField(blank=True, default=dict)),
                ("observaciones", models.JSONField(blank=True, default=list)),
                ("revisado", models.BooleanField(default=False)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
                ("proceso", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="trabajadores", to="store.rdepproceso")),
            ],
            options={"db_table": "rdep_trabajadores", "ordering": ["orden", "apellidos", "nombres"]},
        ),
        migrations.AddConstraint(
            model_name="rdeptrabajador",
            constraint=models.UniqueConstraint(fields=("proceso", "identificacion"), name="uq_rdep_trabajador_proceso_id"),
        ),
        migrations.AddIndex(
            model_name="rdeptrabajador",
            index=models.Index(fields=["proceso", "revisado"], name="idx_rdep_trab_proc_rev"),
        ),
    ]
