from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("store", "0023_alter_iessrdepjob_cliente"),
    ]

    operations = [
        migrations.CreateModel(
            name="IessRdepDeclaracion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("anio", models.PositiveSmallIntegerField()),
                ("archivo_origen", models.CharField(max_length=1000)),
                ("tipo_empleador", models.CharField(default="PRIVADO_MIXTO", max_length=20)),
                ("ente_seg_social", models.CharField(default="IESS", max_length=20)),
                ("estado", models.CharField(choices=[("BORRADOR", "En revisión"), ("XML_GENERADO", "XML generado")], db_index=True, default="BORRADOR", max_length=20)),
                ("total_trabajadores", models.PositiveIntegerField(default=0)),
                ("resumen_importacion", models.JSONField(blank=True, default=dict)),
                ("archivo_xml_relativo", models.CharField(blank=True, max_length=1000)),
                ("archivo_zip_relativo", models.CharField(blank=True, max_length=1000)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
                ("cliente", models.ForeignKey(db_column="cliente_ruc", on_delete=django.db.models.deletion.PROTECT, related_name="rdep_declaraciones", to="store.cliente", to_field="ruccedcli")),
            ],
            options={
                "db_table": "iess_rdep_declaraciones",
                "ordering": ["-anio", "-actualizado_en"],
            },
        ),
        migrations.CreateModel(
            name="IessRdepEmpleado",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("orden", models.PositiveIntegerField(default=0)),
                ("tipo_identificacion", models.CharField(default="C", max_length=1)),
                ("identificacion", models.CharField(max_length=13)),
                ("apellidos", models.CharField(max_length=100)),
                ("nombres", models.CharField(max_length=100)),
                ("datos", models.JSONField(blank=True, default=dict)),
                ("revisado", models.BooleanField(default=False)),
                ("filas_origen", models.JSONField(blank=True, default=list)),
                ("observaciones", models.JSONField(blank=True, default=list)),
                ("declaracion", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="empleados", to="store.iessrdepdeclaracion")),
            ],
            options={
                "db_table": "iess_rdep_empleados",
                "ordering": ["orden", "apellidos", "nombres"],
            },
        ),
        migrations.AddConstraint(
            model_name="iessrdepdeclaracion",
            constraint=models.UniqueConstraint(fields=("cliente", "anio"), name="uq_iess_rdep_declaracion_cliente_anio"),
        ),
        migrations.AddConstraint(
            model_name="iessrdepempleado",
            constraint=models.UniqueConstraint(fields=("declaracion", "identificacion"), name="uq_iess_rdep_empleado_declaracion_ident"),
        ),
    ]
