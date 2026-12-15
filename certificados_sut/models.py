from django.db import models


class GestionSUT(models.Model):
    anio = models.PositiveSmallIntegerField(db_index=True)
    empresa = models.CharField(max_length=200)
    ruc = models.CharField(max_length=13, blank=True, default="", db_index=True)
    telefono = models.CharField(max_length=40, blank=True)
    email = models.EmailField(blank=True)
    profesional = models.CharField(max_length=180, blank=True, default="")
    responsable_uath = models.CharField(max_length=180, blank=True)
    fecha_inicio = models.DateField(null=True, blank=True)
    fecha_fin = models.DateField(null=True, blank=True)
    archivo_nomina = models.CharField(max_length=255, blank=True)
    importado_en = models.DateTimeField(null=True, blank=True)
    creado_por = models.CharField(max_length=80, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "certificados_sut_gestiones"
        ordering = ["-anio", "empresa"]

    def __str__(self):
        return f"{self.anio} - {self.empresa}"


class TemaSUT(models.Model):
    gestion = models.ForeignKey(GestionSUT, on_delete=models.CASCADE, related_name="temas")
    numero = models.PositiveSmallIntegerField()
    nombre = models.CharField(max_length=255)

    class Meta:
        db_table = "certificados_sut_temas"
        ordering = ["numero"]
        constraints = [
            models.UniqueConstraint(fields=["gestion", "numero"], name="uq_sut_tema_gest_num")
        ]

    def __str__(self):
        return f"{self.numero}. {self.nombre}"


class TrabajadorSUT(models.Model):
    gestion = models.ForeignKey(GestionSUT, on_delete=models.CASCADE, related_name="trabajadores")
    cedula = models.CharField(max_length=20)
    nombre = models.CharField(max_length=220)
    periodos = models.JSONField(default=list, blank=True)
    area = models.CharField(max_length=150, blank=True)
    asegurado_en_anio = models.BooleanField(default=True, db_index=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "certificados_sut_trabajadores"
        ordering = ["nombre"]
        constraints = [
            models.UniqueConstraint(fields=["gestion", "cedula"], name="uq_sut_trab_gest_ced")
        ]

    def __str__(self):
        return f"{self.cedula} - {self.nombre}"


class RegistroCapacitacionSUT(models.Model):
    trabajador = models.ForeignKey(TrabajadorSUT, on_delete=models.CASCADE, related_name="capacitaciones")
    tema = models.ForeignKey(TemaSUT, on_delete=models.CASCADE, related_name="registros")
    horas = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    observaciones = models.TextField(blank=True)
    actualizado_por = models.CharField(max_length=80, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "certificados_sut_registros"
        ordering = ["trabajador__nombre", "tema__numero"]
        constraints = [
            models.UniqueConstraint(fields=["trabajador", "tema"], name="uq_sut_reg_trab_tema")
        ]

    def __str__(self):
        return f"{self.trabajador} - {self.tema}: {self.horas} horas"
