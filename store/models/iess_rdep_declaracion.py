from django.db import models


class IessRdepDeclaracion(models.Model):
    class Estado(models.TextChoices):
        BORRADOR = "BORRADOR", "En revisión"
        XML_GENERADO = "XML_GENERADO", "XML generado"

    cliente = models.ForeignKey(
        "store.Cliente",
        on_delete=models.PROTECT,
        db_column="cliente_ruc",
        to_field="ruccedcli",
        related_name="rdep_declaraciones",
    )
    anio = models.PositiveSmallIntegerField()
    archivo_origen = models.CharField(max_length=1000)
    tipo_empleador = models.CharField(max_length=20, default="PRIVADO_MIXTO")
    ente_seg_social = models.CharField(max_length=20, default="IESS")
    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.BORRADOR,
        db_index=True,
    )
    total_trabajadores = models.PositiveIntegerField(default=0)
    resumen_importacion = models.JSONField(default=dict, blank=True)
    archivo_xml_relativo = models.CharField(max_length=1000, blank=True)
    archivo_zip_relativo = models.CharField(max_length=1000, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "iess_rdep_declaraciones"
        ordering = ["-anio", "-actualizado_en"]
        constraints = [
            models.UniqueConstraint(
                fields=["cliente", "anio"],
                name="uq_iess_rdep_declaracion_cliente_anio",
            )
        ]

    def __str__(self):
        return f"RDEP {self.cliente_id} - {self.anio}"


class IessRdepEmpleado(models.Model):
    declaracion = models.ForeignKey(
        IessRdepDeclaracion,
        on_delete=models.CASCADE,
        related_name="empleados",
    )
    orden = models.PositiveIntegerField(default=0)
    tipo_identificacion = models.CharField(max_length=1, default="C")
    identificacion = models.CharField(max_length=13)
    apellidos = models.CharField(max_length=100)
    nombres = models.CharField(max_length=100)
    datos = models.JSONField(default=dict, blank=True)
    revisado = models.BooleanField(default=False)
    filas_origen = models.JSONField(default=list, blank=True)
    observaciones = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "iess_rdep_empleados"
        ordering = ["orden", "apellidos", "nombres"]
        constraints = [
            models.UniqueConstraint(
                fields=["declaracion", "identificacion"],
                name="uq_iess_rdep_empleado_declaracion_ident",
            )
        ]

    def __str__(self):
        return f"{self.identificacion} - {self.apellidos} {self.nombres}"
