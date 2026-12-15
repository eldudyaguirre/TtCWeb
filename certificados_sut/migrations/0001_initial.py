from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="GestionSUT",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("anio", models.PositiveSmallIntegerField(db_index=True)),
                ("empresa", models.CharField(max_length=200)),
                ("ruc", models.CharField(blank=True, db_index=True, default="", max_length=13)),
                ("telefono", models.CharField(blank=True, max_length=40)),
                ("email", models.EmailField(blank=True, max_length=254)),
                ("profesional", models.CharField(blank=True, default="", max_length=180)),
                ("responsable_uath", models.CharField(blank=True, max_length=180)),
                ("fecha_inicio", models.DateField(blank=True, null=True)),
                ("fecha_fin", models.DateField(blank=True, null=True)),
                ("archivo_nomina", models.CharField(blank=True, max_length=255)),
                ("importado_en", models.DateTimeField(blank=True, null=True)),
                ("creado_por", models.CharField(blank=True, max_length=80)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
            ],
            options={"db_table": "certificados_sut_gestiones", "ordering": ["-anio", "empresa"]},
        ),
        migrations.CreateModel(
            name="TemaSUT",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("numero", models.PositiveSmallIntegerField()),
                ("nombre", models.CharField(max_length=255)),
                ("gestion", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="temas", to="certificados_sut.gestionsut")),
            ],
            options={"db_table": "certificados_sut_temas", "ordering": ["numero"]},
        ),
        migrations.CreateModel(
            name="TrabajadorSUT",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("cedula", models.CharField(max_length=20)),
                ("nombre", models.CharField(max_length=220)),
                ("periodos", models.JSONField(blank=True, default=list)),
                ("area", models.CharField(blank=True, max_length=150)),
                ("asegurado_en_anio", models.BooleanField(db_index=True, default=True)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
                ("gestion", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="trabajadores", to="certificados_sut.gestionsut")),
            ],
            options={"db_table": "certificados_sut_trabajadores", "ordering": ["nombre"]},
        ),
        migrations.CreateModel(
            name="RegistroCapacitacionSUT",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("horas", models.DecimalField(decimal_places=2, default=0, max_digits=6)),
                ("observaciones", models.TextField(blank=True)),
                ("actualizado_por", models.CharField(blank=True, max_length=80)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("actualizado_en", models.DateTimeField(auto_now=True)),
                ("tema", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="registros", to="certificados_sut.temasut")),
                ("trabajador", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="capacitaciones", to="certificados_sut.trabajadorsut")),
            ],
            options={"db_table": "certificados_sut_registros", "ordering": ["trabajador__nombre", "tema__numero"]},
        ),
        migrations.AddConstraint(
            model_name="temasut",
            constraint=models.UniqueConstraint(fields=("gestion", "numero"), name="uq_sut_tema_gest_num"),
        ),
        migrations.AddConstraint(
            model_name="trabajadorsut",
            constraint=models.UniqueConstraint(fields=("gestion", "cedula"), name="uq_sut_trab_gest_ced"),
        ),
        migrations.AddConstraint(
            model_name="registrocapacitacionsut",
            constraint=models.UniqueConstraint(fields=("trabajador", "tema"), name="uq_sut_reg_trab_tema"),
        ),
    ]
