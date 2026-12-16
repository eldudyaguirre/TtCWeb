"""Vistas para importar, revisar y emitir RDEP desde planillas consolidadas del IESS."""
import hashlib
import mimetypes
import re
from pathlib import Path

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .models import Cliente
from .models.archivo import Archivo
from .models.iess_rdep_declaracion import IessRdepDeclaracion, IessRdepEmpleado
from .models.iess_rdep_job import IessRdepJob
from .services.archivos.storage import data_root
from .services.iess_rdep_processing import (
    CHOICES,
    FIELD_LABELS,
    MONEY_FIELDS,
    TEXT_DEFAULTS,
    _ascii_name,
    empaquetar_xml_rdep,
    generar_xml_rdep,
    importar_planilla_iess,
    money_text,
    total_gastos_personales,
    validar_empleado,
)

ADMIN_SESSION_KEY = "admin_portal"


def _admin_session(request):
    if not request.session.get(ADMIN_SESSION_KEY):
        return redirect("admin_login")
    return None


def _cliente(ruc):
    return get_object_or_404(Cliente, pk=ruc)


def _ruta_segura(relativa):
    root = data_root().resolve()
    ruta = (root / Path(relativa)).resolve()
    try:
        ruta.relative_to(root)
    except ValueError as exc:
        raise Http404("Ruta de archivo inválida.") from exc
    return ruta


def _origen_iess(cliente, anio):
    """Resuelve solamente el archivo exacto producido por el worker IESS."""
    job = (
        IessRdepJob.objects.filter(
            cliente=cliente,
            anio=anio,
            estado=IessRdepJob.Estado.COMPLETADO,
        )
        .exclude(archivo_relativo="")
        .order_by("-terminado_en")
        .first()
    )
    candidatos = []
    if job:
        candidatos.append(job.archivo_relativo)
    ruc = str(cliente.ruccedcli).strip()
    candidatos.extend([
        f"{ruc}/anexos/rdep/{anio}/IESS_RDEP_PLANILLAS__{anio}.xls",
        f"{ruc}/anexos/rdep/{anio}/IESS_RDEP_PLANILLAS__{anio}.xlsx",
    ])
    vistos = set()
    for relativo in candidatos:
        if relativo in vistos:
            continue
        vistos.add(relativo)
        ruta = _ruta_segura(relativo)
        if ruta.is_file() and ruta.suffix.lower() in {".xls", ".xlsx"}:
            return relativo, ruta
    return "", None


def _contexto_empleados(declaracion):
    filas = []
    todos_validos = True
    todos_revisados = True
    for empleado in declaracion.empleados.all():
        errores = validar_empleado(empleado)
        if errores:
            todos_validos = False
        if not empleado.revisado:
            todos_revisados = False
        filas.append({
            "empleado": empleado,
            "errores": errores,
            "total_gastos": total_gastos_personales(empleado.datos or {}),
        })
    return filas, todos_validos, todos_revisados


@require_http_methods(["GET", "POST"])
def procesar_excel(request, ruc, anio):
    acceso = _admin_session(request)
    if acceso:
        return acceso
    cliente = _cliente(ruc)
    actual = timezone.localdate().year
    if not actual - 7 <= int(anio) <= actual:
        raise Http404("Periodo fiscal fuera del rango habilitado.")

    declaracion = IessRdepDeclaracion.objects.filter(cliente=cliente, anio=anio).first()
    relativo, origen = _origen_iess(cliente, anio)

    if request.method == "POST":
        if declaracion:
            messages.warning(request, "Ya existe una declaración RDEP procesada para este cliente y periodo.")
            return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)
        if not origen:
            messages.error(request, "No existe una planilla consolidada IESS completada para este periodo.")
            return redirect("iess_rdep_procesar_excel", ruc=ruc, anio=anio)
        try:
            empleados, resumen = importar_planilla_iess(
                origen, ruc_empleador=ruc, anio=anio
            )
            with transaction.atomic():
                declaracion = IessRdepDeclaracion.objects.create(
                    cliente=cliente,
                    anio=anio,
                    archivo_origen=relativo,
                    estado=IessRdepDeclaracion.Estado.BORRADOR,
                    total_trabajadores=len(empleados),
                    resumen_importacion=resumen,
                )
                IessRdepEmpleado.objects.bulk_create([
                    IessRdepEmpleado(
                        declaracion=declaracion,
                        orden=item["orden"],
                        tipo_identificacion=item["tipo_identificacion"],
                        identificacion=item["identificacion"],
                        apellidos=item["apellidos"],
                        nombres=item["nombres"],
                        datos=item["datos"],
                        revisado=False,
                        filas_origen=item["filas_origen"],
                        observaciones=item["observaciones"],
                    )
                    for item in empleados
                ])
        except IntegrityError:
            messages.error(request, "Ya se creó una declaración para este periodo. Actualiza la pantalla.")
            declaracion = IessRdepDeclaracion.objects.filter(cliente=cliente, anio=anio).first()
            if declaracion:
                return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)
        except Exception as exc:
            messages.error(request, f"No se pudo procesar la planilla: {type(exc).__name__}: {exc}")
            return redirect("iess_rdep_procesar_excel", ruc=ruc, anio=anio)
        messages.success(
            request,
            f"Se importaron {declaracion.total_trabajadores} trabajadores. Revisa los datos antes de generar el XML.",
        )
        return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

    return render(request, "admin/rdep_procesar.html", {
        "cliente": cliente,
        "anio": anio,
        "origen": relativo,
        "archivo_existe": bool(origen),
        "tamano": origen.stat().st_size if origen else 0,
        "declaracion": declaracion,
        "resumen": declaracion.resumen_importacion if declaracion else {},
    })


@require_http_methods(["GET", "POST"])
def declaracion_detalle(request, ruc, declaracion_id):
    acceso = _admin_session(request)
    if acceso:
        return acceso
    cliente = _cliente(ruc)
    declaracion = get_object_or_404(
        IessRdepDeclaracion, pk=declaracion_id, cliente=cliente
    )

    if request.method == "POST" and request.POST.get("accion") == "guardar_cabecera":
        tipo = request.POST.get("tipo_empleador", "").strip().upper()
        ente = request.POST.get("ente_seg_social", "").strip().upper()
        if tipo not in {"PRIVADO_MIXTO", "PUBLICO"}:
            messages.error(request, "Tipo de empleador no válido.")
        elif ente not in {"IESS", "ISSFA_ISSPOL"}:
            messages.error(request, "Ente de seguridad social no válido.")
        elif tipo == "PRIVADO_MIXTO" and ente != "IESS":
            messages.error(request, "Para empleadores privados o mixtos el ente debe ser IESS.")
        else:
            declaracion.tipo_empleador = tipo
            declaracion.ente_seg_social = ente
            declaracion.estado = IessRdepDeclaracion.Estado.BORRADOR
            declaracion.save(update_fields=[
                "tipo_empleador", "ente_seg_social", "estado", "actualizado_en"
            ])
            messages.success(request, "Cabecera RDEP actualizada.")
        return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

    filas, todos_validos, todos_revisados = _contexto_empleados(declaracion)
    return render(request, "admin/rdep_procesamiento.html", {
        "cliente": cliente,
        "declaracion": declaracion,
        "filas": filas,
        "todos_validos": todos_validos,
        "todos_revisados": todos_revisados,
        "puede_generar": bool(filas) and todos_validos and todos_revisados,
        "tipo_empleador_opciones": [
            ("PRIVADO_MIXTO", "Privado / Mixto"),
            ("PUBLICO", "Público"),
        ],
        "ente_opciones": [("IESS", "IESS"), ("ISSFA_ISSPOL", "ISSFA / ISSPOL")],
    })


@require_http_methods(["GET", "POST"])
def editar_empleado(request, ruc, declaracion_id, empleado_id):
    acceso = _admin_session(request)
    if acceso:
        return acceso
    cliente = _cliente(ruc)
    declaracion = get_object_or_404(
        IessRdepDeclaracion, pk=declaracion_id, cliente=cliente
    )
    empleado = get_object_or_404(
        IessRdepEmpleado, pk=empleado_id, declaracion=declaracion
    )

    if request.method == "POST":
        empleado.tipo_identificacion = request.POST.get("tipo_identificacion", "").strip().upper()
        empleado.identificacion = request.POST.get("identificacion", "").strip().upper()
        empleado.apellidos = _ascii_name(request.POST.get("apellidos", "").strip())
        empleado.nombres = _ascii_name(request.POST.get("nombres", "").strip())

        datos = dict(empleado.datos or {})
        for campo in TEXT_DEFAULTS:
            datos[campo] = request.POST.get(campo, "").strip()
        for campo in MONEY_FIELDS:
            raw = request.POST.get(campo, "0").strip()
            try:
                datos[campo] = money_text(raw)
            except ValueError:
                datos[campo] = raw
        empleado.datos = datos
        empleado.revisado = request.POST.get("revisado") == "on"
        try:
            with transaction.atomic():
                empleado.save()
                if declaracion.estado == IessRdepDeclaracion.Estado.XML_GENERADO:
                    declaracion.estado = IessRdepDeclaracion.Estado.BORRADOR
                    declaracion.save(update_fields=["estado", "actualizado_en"])
        except IntegrityError:
            messages.error(request, "Ya existe otro trabajador con esa identificación en la declaración.")
            return redirect("iess_rdep_empleado_editar", ruc=ruc, declaracion_id=declaracion.pk, empleado_id=empleado.pk)

        errores = validar_empleado(empleado)
        if empleado.revisado and errores:
            empleado.revisado = False
            empleado.save(update_fields=["revisado"])
            messages.error(request, "No se pudo marcar como revisado. Corrige: " + " ".join(errores))
        elif empleado.revisado:
            messages.success(request, "Trabajador guardado y marcado como revisado.")
        else:
            messages.success(request, "Datos del trabajador guardados. Falta marcarlo como revisado.")
        return redirect(
            "iess_rdep_empleado_editar",
            ruc=ruc,
            declaracion_id=declaracion.pk,
            empleado_id=empleado.pk,
        )

    datos = empleado.datos or {}
    def campo_context(nombre):
        opciones = CHOICES.get(nombre, ())
        if nombre == "tipoTrabajDiscap" and declaracion.anio >= 2024:
            opciones = tuple(item for item in opciones if item[0] != "04")
        return {
            "name": nombre,
            "label": FIELD_LABELS.get(nombre, nombre),
            "value": datos.get(nombre, ""),
            "choices": opciones,
            "money": nombre in MONEY_FIELDS,
            "percentage": nombre == "porcentajeDiscap",
        }

    groups = [
        ("Datos personales y residencia", [
            "benGalpg", "enfcatastro", "numCargRebGastPers", "estab",
            "residenciaTrab", "paisResidencia", "aplicaConvenio",
            "tipoTrabajDiscap", "porcentajeDiscap", "tipIdDiscap", "idDiscap",
            "sisSalNet",
        ]),
        ("Ingresos del ejercicio", [
            "suelSal", "sobSuelComRemu", "partUtil", "intGrabGen",
            "impRentEmpl", "decimTer", "decimCuar", "fondoReserva",
            "salarioDigno", "otrosIngRenGrav", "ingGravConEsteEmpl",
        ]),
        ("Aportes y gastos personales", [
            "apoPerIess", "aporPerIessConOtrosEmpls", "deducVivienda",
            "deducSalud", "deducEducartcult", "deducAliement",
            "deducVestim", "deduccionTurismo", "exoDiscap", "exoTerEd",
        ]),
        ("Resumen impositivo", [
            "basImp", "impRentCaus", "rebajaGastosPersonales",
            "impuestoRentaRebajaGastosPersonales", "valRetAsuOtrosEmpls",
            "valImpAsuEsteEmpl", "valRet",
        ]),
    ]
    field_groups = [
        {"title": title, "fields": [campo_context(name) for name in names]}
        for title, names in groups
    ]
    return render(request, "admin/rdep_empleado.html", {
        "cliente": cliente,
        "declaracion": declaracion,
        "empleado": empleado,
        "field_groups": field_groups,
        "tipo_id_opciones": [
            ("C", "Cédula"),
            ("E", "Identificación tributaria del exterior"),
            ("P", "Pasaporte"),
        ],
        "errores": validar_empleado(empleado),
        "total_gastos_personales": total_gastos_personales(datos),
    })


@require_POST
def generar_declaracion_xml(request, ruc, declaracion_id):
    acceso = _admin_session(request)
    if acceso:
        return acceso
    cliente = _cliente(ruc)
    declaracion = get_object_or_404(
        IessRdepDeclaracion, pk=declaracion_id, cliente=cliente
    )
    empleados = list(declaracion.empleados.all())
    if not empleados:
        messages.error(request, "No hay trabajadores para generar el XML.")
        return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

    sin_revisar = [e.identificacion for e in empleados if not e.revisado]
    errores = [
        f"{e.identificacion}: {error}"
        for e in empleados
        for error in validar_empleado(e)
    ]
    ruc_empleador = str(cliente.ruccedcli).strip()
    if not re.fullmatch(r"\d{13}", ruc_empleador) or not ruc_empleador.endswith("001"):
        errores.append("El RUC del empleador debe tener 13 dígitos y terminar en 001.")
    if declaracion.tipo_empleador == "PRIVADO_MIXTO" and declaracion.ente_seg_social != "IESS":
        errores.append("El empleador privado/mixto debe declarar ente de seguridad social IESS.")
    if sin_revisar:
        messages.error(
            request,
            f"No se puede generar: faltan revisar {len(sin_revisar)} trabajador(es).",
        )
    if errores:
        messages.error(request, "Corrige las validaciones: " + " | ".join(errores[:12]))
    if sin_revisar or errores:
        return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

    xml_nombre = f"RDEP_{ruc_empleador}_{declaracion.anio}.xml"
    zip_nombre = f"RDEP_{ruc_empleador}_{declaracion.anio}.zip"
    xml_rel = f"{ruc_empleador}/anexos/rdep/{declaracion.anio}/RDEP_XML__{xml_nombre}"
    zip_rel = f"{ruc_empleador}/anexos/rdep/{declaracion.anio}/RDEP_XML__{zip_nombre}"
    xml_path = _ruta_segura(xml_rel)
    zip_path = _ruta_segura(zip_rel)

    try:
        xml_bytes = generar_xml_rdep(declaracion, empleados)
        # Comprobación básica de XML bien formado antes de crear el ZIP.
        import xml.etree.ElementTree as ET
        ET.fromstring(xml_bytes)
        zip_bytes = empaquetar_xml_rdep(xml_bytes, xml_nombre)
        digest_xml = hashlib.sha256(xml_bytes).hexdigest()
        digest_zip = hashlib.sha256(zip_bytes).hexdigest()

        rutas_previas = {
            declaracion.archivo_xml_relativo,
            declaracion.archivo_zip_relativo,
        }
        for relative, path in ((xml_rel, xml_path), (zip_rel, zip_path)):
            if path.exists() and relative not in rutas_previas:
                messages.error(
                    request,
                    f"Ya existe un documento RDEP con el nombre {path.name}. No se sobrescribió.",
                )
                return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

        xml_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        xml_tmp = xml_path.with_name(xml_path.name + ".tmp")
        zip_tmp = zip_path.with_name(zip_path.name + ".tmp")
        try:
            xml_tmp.write_bytes(xml_bytes)
            zip_tmp.write_bytes(zip_bytes)
            xml_tmp.replace(xml_path)
            zip_tmp.replace(zip_path)
        finally:
            xml_tmp.unlink(missing_ok=True)
            zip_tmp.unlink(missing_ok=True)

        with transaction.atomic():
            Archivo.objects.update_or_create(
                ruta_relativa=xml_rel,
                defaults={
                    "cliente": cliente,
                    "tipo": Archivo.Tipo.XML,
                    "nombre_original": xml_nombre,
                    "nombre_fisico": Path(xml_rel).name,
                    "extension": ".xml",
                    "mime_type": "application/xml",
                    "tamano": len(xml_bytes),
                    "sha256": digest_xml,
                    "creado_por": None,
                    "activo": True,
                },
            )
            Archivo.objects.update_or_create(
                ruta_relativa=zip_rel,
                defaults={
                    "cliente": cliente,
                    "tipo": Archivo.Tipo.DOCUMENTO,
                    "nombre_original": zip_nombre,
                    "nombre_fisico": Path(zip_rel).name,
                    "extension": ".zip",
                    "mime_type": "application/zip",
                    "tamano": len(zip_bytes),
                    "sha256": digest_zip,
                    "creado_por": None,
                    "activo": True,
                },
            )
            declaracion.archivo_xml_relativo = xml_rel
            declaracion.archivo_zip_relativo = zip_rel
            declaracion.estado = IessRdepDeclaracion.Estado.XML_GENERADO
            declaracion.save(update_fields=[
                "archivo_xml_relativo", "archivo_zip_relativo",
                "estado", "actualizado_en",
            ])
    except Exception as exc:
        messages.error(request, f"No se pudo generar el XML RDEP: {type(exc).__name__}: {exc}")
        return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)

    messages.success(
        request,
        "XML generado y empaquetado. Descarga el ZIP y valídalo con el programa oficial RDEP del SRI antes de presentarlo.",
    )
    return redirect("iess_rdep_declaracion", ruc=ruc, declaracion_id=declaracion.pk)


@require_http_methods(["GET"])
def descargar_declaracion(request, ruc, declaracion_id, tipo):
    acceso = _admin_session(request)
    if acceso:
        return acceso
    cliente = _cliente(ruc)
    declaracion = get_object_or_404(
        IessRdepDeclaracion, pk=declaracion_id, cliente=cliente
    )
    if tipo == "xml":
        relativo = declaracion.archivo_xml_relativo
    elif tipo == "zip":
        relativo = declaracion.archivo_zip_relativo
    else:
        raise Http404("Tipo de archivo no válido.")
    if not relativo:
        raise Http404("Archivo todavía no generado.")
    ruta = _ruta_segura(relativo)
    if not ruta.is_file():
        raise Http404("El archivo solicitado no existe.")
    mime = "application/xml" if tipo == "xml" else "application/zip"
    return FileResponse(
        ruta.open("rb"),
        as_attachment=True,
        filename=ruta.name.replace("RDEP_XML__", ""),
        content_type=mime,
    )
