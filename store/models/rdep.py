from django.db import models


class RdepProceso(models.Model):
    class Estado(models.TextChoices):
        BORRADOR = "BORRADOR", "En revisión"
        XML_GENERADO = "XML_GENERADO", "XML generado"

    cliente = models.ForeignKey(
        "store.Cliente",
        on_delete=models.PROTECT,
        db_column="cliente_ruc",
        related_name="rdep_procesos",
    )
    anio = models.PositiveSmallIntegerField()
    fuente_relativa = models.CharField(max_length=500)
    fuente_sha256 = models.CharField(max_length=64)
    salario_basico = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tipo_empleador = models.CharField(max_length=20, default="PRIVADO_MIXTO")
    ente_seg_social = models.CharField(max_length=20, default="IESS")
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.BORRADOR)
    zip_relativo = models.CharField(max_length=600, blank=True)
    xml_nombre = models.CharField(max_length=255, blank=True)
    validaciones = models.JSONField(default=dict, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rdep_procesos"
        ordering = ["-creado_en"]
        indexes = [models.Index(fields=["cliente", "anio"], name="idx_rdep_proc_cli_anio")]

    def __str__(self):
        return f"RDEP {self.cliente_id} - {self.anio} ({self.estado})"


class RdepTrabajador(models.Model):
    proceso = models.ForeignKey(
        RdepProceso,
        on_delete=models.CASCADE,
        related_name="trabajadores",
    )
    orden = models.PositiveIntegerField(default=0)
    identificacion = models.CharField(max_length=13)
    tipo_identificacion = models.CharField(max_length=1, default="C")
    apellidos = models.CharField(max_length=100)
    nombres = models.CharField(max_length=100)
    datos = models.JSONField(default=dict, blank=True)
    datos_origen = models.JSONField(default=dict, blank=True)
    observaciones = models.JSONField(default=list, blank=True)
    revisado = models.BooleanField(default=False)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rdep_trabajadores"
        ordering = ["orden", "apellidos", "nombres"]
        constraints = [
            models.UniqueConstraint(
                fields=["proceso", "identificacion"],
                name="uq_rdep_trabajador_proceso_id",
            )
        ]
        indexes = [models.Index(fields=["proceso", "revisado"], name="idx_rdep_trab_proc_rev")]

    def __str__(self):
        return f"{self.identificacion} - {self.apellidos} {self.nombres}"


class RdepDocumentoPDF(models.Model):
    class Tipo(models.TextChoices):
        DECIMO_TERCERO = "DECIMO_TERCERO", "Décimo tercero"
        DECIMO_CUARTO = "DECIMO_CUARTO", "Décimo cuarto"
        UTILIDADES = "UTILIDADES", "Utilidades"

    class Estado(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendiente de aplicación"
        APLICADO = "APLICADO", "Aplicado"
        REVERSADO = "REVERSADO", "Reversado"
        REV_PARCIAL = "REV_PARCIAL", "Reversión parcial"

    proceso = models.ForeignKey(
        RdepProceso,
        on_delete=models.CASCADE,
        related_name="pdf_documentos",
    )
    archivo = models.ForeignKey(
        "store.Archivo",
        on_delete=models.PROTECT,
        related_name="rdep_documentos_pdf",
    )
    tipo_documento = models.CharField(max_length=24, choices=Tipo.choices)
    numero_formulario = models.CharField(max_length=30)
    ruc_declarado = models.CharField(max_length=13)
    periodo_desde = models.DateField()
    periodo_hasta = models.DateField()
    total_general = models.DecimalField(max_digits=14, decimal_places=2)
    total_extraido = models.DecimalField(max_digits=14, decimal_places=2)
    total_registros = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    filas = models.JSONField(default=list, blank=True)
    resultado = models.JSONField(default=dict, blank=True)
    estado = models.CharField(
        max_length=16,
        choices=Estado.choices,
        default=Estado.PENDIENTE,
    )
    modo_aplicacion = models.CharField(max_length=12, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    aplicado_en = models.DateTimeField(null=True, blank=True)
    revertido_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "rdep_documentos_pdf"
        ordering = ["-creado_en"]
        constraints = [
            models.UniqueConstraint(
                fields=["proceso", "sha256"],
                name="uq_rdep_pdf_proceso_sha",
            ),
            models.UniqueConstraint(
                fields=["proceso", "numero_formulario"],
                name="uq_rdep_pdf_proceso_form",
            )
        ]
        indexes = [
            models.Index(fields=["proceso", "estado"], name="idx_rdep_pdf_proc_estado"),
        ]

    def __str__(self):
        return f"{self.numero_formulario} - {self.get_tipo_documento_display()}"
