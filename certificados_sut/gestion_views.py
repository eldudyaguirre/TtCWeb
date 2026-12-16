import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .excel import leer_nomina
from .models import GestionSUT, RegistroCapacitacionSUT, TemaSUT, TrabajadorSUT
from .views import HORAS_INICIALES, PROFESIONAL_INICIAL, TEMAS_INICIALES, _proteger


def anio_desde_periodo(valor):
    """Extrae un año de periodos IESS como 2026-01, 01/2026 o fechas Excel."""
    if isinstance(valor, (date, datetime)):
        return valor.year
    coincidencia = re.search(r"(?:19|20)[0-9]{2}", str(valor or ""))
    return int(coincidencia.group(0)) if coincidencia else None


def _asegurar_temas(gestion):
    temas = []
    for numero, nombre in enumerate(TEMAS_INICIALES, start=1):
        tema, _ = TemaSUT.objects.get_or_create(
            gestion=gestion, numero=numero, defaults={"nombre": nombre}
        )
        temas.append(tema)
    return temas


def _volver(gestion_id=None):
    destino = reverse("certificados_sut:inicio")
    return redirect(f"{destino}?gestion={gestion_id}" if gestion_id else destino)


def _leer_fecha(valor):
    if not valor:
        return None
    try:
        return date.fromisoformat(valor)
    except (TypeError, ValueError):
        raise ValueError("Las fechas deben tener un formato válido.")


def inicio(request):
    _proteger(request)
    gestiones = GestionSUT.objects.all()
    gestion_id = request.GET.get("gestion")
    if request.GET.get("nuevo") == "1":
        seleccionada = None
    elif gestion_id:
        seleccionada = get_object_or_404(GestionSUT, pk=gestion_id)
    else:
        seleccionada = gestiones.first()

    filas = []
    temas = []
    areas = []
    if seleccionada:
        temas = list(seleccionada.temas.order_by("numero"))
        trabajadores = list(
            seleccionada.trabajadores.filter(asegurado_en_anio=True).order_by("nombre")
        )
        areas = sorted({trabajador.area for trabajador in trabajadores if trabajador.area})
        registros = RegistroCapacitacionSUT.objects.filter(
            trabajador__in=trabajadores
        ).select_related("tema")
        por_trabajador = {}
        for registro in registros:
            por_trabajador.setdefault(registro.trabajador_id, {})[registro.tema_id] = registro.horas

        for trabajador in trabajadores:
            mapa = por_trabajador.get(trabajador.pk, {})
            filas.append({
                "trabajador": trabajador,
                "valores": [
                    {"tema": tema, "horas": mapa.get(tema.pk, Decimal("0.00"))}
                    for tema in temas
                ],
            })

    return render(request, "certificados_sut/gestion.html", {
        "gestiones": gestiones,
        "seleccionada": seleccionada,
        "temas": temas,
        "filas": filas,
        "trabajadores_count": len(filas),
        "areas_text": "\n".join(areas),
        "anio_actual": date.today().year,
    })

@require_POST
def guardar_gestion(request):
    _proteger(request)
    try:
        anio = int(request.POST.get("anio", ""))
        if not 2000 <= anio <= 2100:
            raise ValueError("Selecciona un año entre 2000 y 2100.")
        empresa = request.POST.get("empresa", "").strip()
        if not empresa:
            raise ValueError("Ingresa el nombre de la empresa.")
        ruc = re.sub("[^0-9]", "", request.POST.get("ruc", ""))[:13]
        fecha_inicio = _leer_fecha(request.POST.get("fecha_inicio", ""))
        fecha_fin = _leer_fecha(request.POST.get("fecha_fin", ""))
        if fecha_inicio and fecha_fin and fecha_fin < fecha_inicio:
            raise ValueError("La fecha final no puede ser anterior a la inicial.")
        gestion_id = request.POST.get("gestion_id")
        if gestion_id:
            gestion = get_object_or_404(GestionSUT, pk=gestion_id)
        elif ruc:
            gestion = GestionSUT.objects.filter(anio=anio, ruc=ruc).first()
        else:
            gestion = GestionSUT.objects.filter(anio=anio, ruc="", empresa__iexact=empresa).first()
        if gestion is None:
            gestion = GestionSUT()
        gestion.anio = anio
        gestion.empresa = empresa
        gestion.ruc = ruc
        gestion.telefono = request.POST.get("telefono", "").strip()
        gestion.email = request.POST.get("email", "").strip()
        gestion.profesional = request.POST.get("profesional", "").strip() or PROFESIONAL_INICIAL
        gestion.responsable_uath = request.POST.get("responsable_uath", "").strip()
        gestion.fecha_inicio = fecha_inicio
        gestion.fecha_fin = fecha_fin
        if not gestion.creado_por:
            gestion.creado_por = str(request.session.get("admin_username", "SA"))[:80]
        gestion.save()
        _asegurar_temas(gestion)
        messages.success(request, f"Gestión {anio} de {empresa} guardada correctamente.")
        return _volver(gestion.pk)
    except (ValueError, TypeError) as exc:
        messages.error(request, str(exc))
        return _volver(request.POST.get("gestion_id") or None)


@require_POST
def importar_nomina(request):
    _proteger(request)
    gestion = get_object_or_404(GestionSUT, pk=request.POST.get("gestion_id"))
    archivo = request.FILES.get("archivo_iess")
    if not archivo:
        messages.error(request, "Selecciona el Excel de trabajadores asegurados.")
        return _volver(gestion.pk)
    if archivo.size <= 0 or archivo.size > 25 * 1024 * 1024:
        messages.error(request, "El Excel debe tener contenido y pesar como máximo 25 MB.")
        return _volver(gestion.pk)
    try:
        trabajadores, periodos = leer_nomina(archivo.name, archivo.read())
        anios_en_excel = {
            anio_desde_periodo(periodo)
            for periodo in periodos
            if anio_desde_periodo(periodo) is not None
        }
        if anios_en_excel and gestion.anio not in anios_en_excel:
            raise ValueError(
                f"El Excel contiene periodos de {', '.join(map(str, sorted(anios_en_excel)))} "
                f"y no registra periodos de {gestion.anio}."
            )
        if anios_en_excel:
            trabajadores = [
                trabajador for trabajador in trabajadores
                if any(anio_desde_periodo(periodo) == gestion.anio
                       for periodo in trabajador.get("periodos", []))
            ]
        if not trabajadores:
            raise ValueError(f"No se encontraron trabajadores asegurados en la gestión {gestion.anio}.")
        with transaction.atomic():
            _asegurar_temas(gestion)
            gestion.trabajadores.update(asegurado_en_anio=False)
            temas = list(gestion.temas.order_by("numero"))
            for datos in trabajadores:
                periodos_trabajador = datos.get("periodos", [])
                if anios_en_excel:
                    periodos_trabajador = [
                        periodo for periodo in periodos_trabajador
                        if anio_desde_periodo(periodo) == gestion.anio
                    ]
                trabajador, _ = TrabajadorSUT.objects.update_or_create(
                    gestion=gestion,
                    cedula=datos["cedula"],
                    defaults={
                        "nombre": datos["nombre"],
                        "periodos": periodos_trabajador,
                        "asegurado_en_anio": True,
                    },
                )
                for tema in temas:
                    RegistroCapacitacionSUT.objects.get_or_create(
                        trabajador=trabajador,
                        tema=tema,
                        defaults={
                            "horas": Decimal(HORAS_INICIALES[tema.numero - 1])
                        },
                    )
            gestion.archivo_nomina = archivo.name[:255]
            gestion.importado_en = timezone.now()
            gestion.save(update_fields=["archivo_nomina", "importado_en", "actualizado_en"])
        messages.success(
            request,
            f"Se importaron {len(trabajadores)} trabajadores para {gestion.anio}. "
            "Los registros de capacitación existentes se conservaron.",
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    except Exception as exc:
        messages.error(request, f"No se pudo importar el Excel: {type(exc).__name__}: {exc}")
    return _volver(gestion.pk)


@require_POST
def guardar_registros(request):
    _proteger(request)
    gestion = get_object_or_404(GestionSUT, pk=request.POST.get("gestion_id"))
    ids = request.POST.getlist("trabajador_ids")
    trabajadores = list(
        gestion.trabajadores.filter(pk__in=ids, asegurado_en_anio=True)
    )
    temas = list(gestion.temas.order_by("numero"))
    usuario = str(request.session.get("admin_username", "SA"))[:80]
    areas_validas = {
        area.strip()
        for area in re.split(r"[\n,;]+", request.POST.get("areas_text", ""))
        if area.strip()
    }

    try:
        anio = int(request.POST.get("anio", ""))
        if not 2000 <= anio <= 2100:
            raise ValueError("Selecciona un año entre 2000 y 2100.")
        if anio != gestion.anio:
            raise ValueError(
                "No se puede cambiar el año de una gestión existente. "
                "Crea una nueva gestión para el otro año."
            )
        empresa = request.POST.get("empresa", "").strip()
        if not empresa:
            raise ValueError("Ingresa el nombre de la empresa.")
        fecha_inicio = _leer_fecha(request.POST.get("fecha_inicio", ""))
        fecha_fin = _leer_fecha(request.POST.get("fecha_fin", ""))
        if fecha_inicio and fecha_fin and fecha_fin < fecha_inicio:
            raise ValueError("La fecha final no puede ser anterior a la inicial.")

        with transaction.atomic():
            gestion.anio = anio
            gestion.empresa = empresa
            gestion.ruc = re.sub("[^0-9]", "", request.POST.get("ruc", ""))[:13]
            gestion.telefono = request.POST.get("telefono", "").strip()
            gestion.email = request.POST.get("email", "").strip()
            gestion.profesional = (
                request.POST.get("profesional", "").strip() or PROFESIONAL_INICIAL
            )
            gestion.responsable_uath = request.POST.get("responsable_uath", "").strip()
            gestion.fecha_inicio = fecha_inicio
            gestion.fecha_fin = fecha_fin
            gestion.save()

            for tema in temas:
                nombre = request.POST.get(f"tema_{tema.numero}", tema.nombre).strip()
                if not nombre:
                    raise ValueError(f"El tema {tema.numero} no puede quedar vacío.")
                tema.nombre = nombre[:255]
                tema.save(update_fields=["nombre"])

            for trabajador in trabajadores:
                area = request.POST.get(
                    f"area_{trabajador.pk}", trabajador.area
                ).strip()[:150]
                if area and areas_validas and area not in areas_validas:
                    raise ValueError(
                        f"El área de {trabajador.nombre} no está en la lista de áreas."
                    )
                trabajador.area = area
                trabajador.save(update_fields=["area", "actualizado_en"])

                for tema in temas:
                    valor = request.POST.get(
                        f"horas_{trabajador.pk}_{tema.pk}", "0"
                    ).strip().replace(",", ".")
                    try:
                        horas = Decimal(valor or "0")
                        if not horas.is_finite() or horas < 0 or horas > 999:
                            raise InvalidOperation
                    except (InvalidOperation, ValueError):
                        raise ValueError(
                            f"Las horas de {trabajador.nombre} para el tema {tema.numero} "
                            "deben estar entre 0 y 999."
                        )
                    RegistroCapacitacionSUT.objects.update_or_create(
                        trabajador=trabajador,
                        tema=tema,
                        defaults={"horas": horas, "actualizado_por": usuario},
                    )

        messages.success(
            request,
            f"Se guardaron los datos de la gestión y las capacitaciones de "
            f"{len(trabajadores)} trabajadores."
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    return _volver(gestion.pk)
