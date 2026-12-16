from decimal import Decimal

from django.db import migrations


NUEVO_TEMA_5 = "IGUALDAD DE OPORTUNIDADES, INCLUSIÓN LABORAL Y CONCILIACIÓN DE LA VIDA LABORAL Y FAMILIAR"


def ampliar_catalogo_sut(apps, schema_editor):
    GestionSUT = apps.get_model("certificados_sut", "GestionSUT")
    TemaSUT = apps.get_model("certificados_sut", "TemaSUT")
    TrabajadorSUT = apps.get_model("certificados_sut", "TrabajadorSUT")
    RegistroCapacitacionSUT = apps.get_model("certificados_sut", "RegistroCapacitacionSUT")
    db_alias = schema_editor.connection.alias

    for gestion in GestionSUT.objects.using(db_alias).all().iterator():
        tema_anterior_5 = TemaSUT.objects.using(db_alias).filter(
            gestion_id=gestion.pk,
            numero=5,
        ).first()

        # El antiguo tema 5 conserva su nombre y sus registros; solamente pasa al número 6.
        if tema_anterior_5:
            TemaSUT.objects.using(db_alias).filter(pk=tema_anterior_5.pk).update(numero=6)

        tema_nuevo_5, _ = TemaSUT.objects.using(db_alias).get_or_create(
            gestion_id=gestion.pk,
            numero=5,
            defaults={"nombre": NUEVO_TEMA_5},
        )

        # Ajustar únicamente los valores que seguían en el valor inicial anterior.
        # Cualquier hora personalizada diferente de 10 se conserva.
        RegistroCapacitacionSUT.objects.using(db_alias).filter(
            trabajador__gestion_id=gestion.pk,
            tema__numero__in=[1, 2, 3, 4],
            horas=Decimal("10"),
        ).update(horas=Decimal("8"))

        # El nuevo tema 5 comienza con 8 horas para los trabajadores ya importados.
        for trabajador in TrabajadorSUT.objects.using(db_alias).filter(
            gestion_id=gestion.pk
        ).iterator():
            RegistroCapacitacionSUT.objects.using(db_alias).get_or_create(
                trabajador_id=trabajador.pk,
                tema_id=tema_nuevo_5.pk,
                defaults={"horas": Decimal("8")},
            )


class Migration(migrations.Migration):
    dependencies = [
        ("certificados_sut", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(ampliar_catalogo_sut, migrations.RunPython.noop),
    ]
