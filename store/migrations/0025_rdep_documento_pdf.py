# Generated for PDF-based RDEP values import.
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("store", "0024_rdep_proceso_trabajador"),
    ]

    operations = [
        migrations.CreateModel(
            name="RdepDocumentoPDF",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("tipo_documento", models.CharField(choices=[("DECIMO_TERCERO", "Décimo tercero"), ("DECIMO_CUARTO", "Décimo cuarto"), ("UTILIDADES", "Utilidades")], max_length=24)),
                ("numero_formulario", models.CharField(max_length=30)),
                ("ruc_declarado", models.CharField(max_length=13)),
                ("periodo_desde", models.DateField()),
                ("periodo_hasta", models.DateField()),
                ("total_general", models.DecimalField(decimal_places=2, max_digits=14)),
                ("total_extraido", models.DecimalField(decimal_places=2, max_digits=14)),
                ("total_registros", models.PositiveIntegerField(default=0)),
                ("sha256", models.CharField(max_length=64)),
                ("filas", models.JSONField(blank=True, default=list)),
                ("resultado", models.JSONField(blank=True, default=dict)),
                ("estado", models.CharField(choices=[("PENDIENTE", "Pendiente de aplicación"), ("APLICADO", "Aplicado"), ("REVERSADO", "Reversado"), ("REV_PARCIAL", "Reversión parcial")], default="PENDIENTE", max_length=16)),
                ("modo_aplicacion", models.CharField(blank=True, max_length=12)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("aplicado_en", models.DateTimeField(blank=True, null=True)),
                ("revertido_en", models.DateTimeField(blank=True, null=True)),
                ("archivo", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="rdep_documentos_pdf", to="store.archivo")),
                ("proceso", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="pdf_documentos", to="store.rdepproceso")),
            ],
            options={
                "db_table": "rdep_documentos_pdf",
                "ordering": ["-creado_en"],
            },
        ),
        migrations.AddConstraint(
            model_name="rdepdocumentopdf",
            constraint=models.UniqueConstraint(fields=("proceso", "sha256"), name="uq_rdep_pdf_proceso_sha"),
        ),
        migrations.AddConstraint(
            model_name="rdepdocumentopdf",
            constraint=models.UniqueConstraint(fields=("proceso", "numero_formulario"), name="uq_rdep_pdf_proceso_form"),
        ),
        migrations.AddIndex(
            model_name="rdepdocumentopdf",
            index=models.Index(fields=["proceso", "estado"], name="idx_rdep_pdf_proc_estado"),
        ),
    ]
