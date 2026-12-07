from django.db import models


class IessDecimoTerceroJob(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendiente"
        PROCESANDO = "PROCESANDO", "Procesando"
        COMPLETADO = "COMPLETADO", "Listo para revisión"
        ERROR = "ERROR", "Error"

    cliente = models.ForeignKey(
        "store.Cliente",
        on_delete=models.PROTECT,
        db_column="cliente_ruc",
        related_name="iess_decimo_tercero_jobs",
    )
    anio = models.PositiveSmallIntegerField()
    modalidad = models.CharField(max_length=12, choices=[("GENERAL", "General"), ("DOMESTICA", "Doméstica")], default="GENERAL", db_index=True)
    estado = models.CharField(max_length=12, choices=Estado.choices, default=Estado.PENDIENTE, db_index=True)
    mensaje = models.CharField(max_length=500, blank=True)
    worker_id = models.CharField(max_length=150, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True, db_index=True)
    iniciado_en = models.DateTimeField(null=True, blank=True)
    heartbeat_en = models.DateTimeField(null=True, blank=True)
    terminado_en = models.DateTimeField(null=True, blank=True)
    error_detalle = models.TextField(blank=True)

    class Meta:
        db_table = "iess_decimo_tercero_jobs"
        ordering = ["-creado_en"]
        constraints = [
            models.UniqueConstraint(
                fields=["cliente", "anio", "modalidad"],
                condition=models.Q(estado__in=["PENDIENTE", "PROCESANDO"]),
                name="uq_iess_xiii_job_activo_cliente_anio_mod",
            )
        ]

    def __str__(self):
        return f"IESS XIII {self.cliente_id} - {self.anio} ({self.estado})"
