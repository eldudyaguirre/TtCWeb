"""Procesamiento, revisión y emisión del anexo RDEP."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile
import hashlib
import logging
import re
import uuid

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Cliente
from .models.archivo import Archivo
from .models.rdep import RdepProceso, RdepTrabajador
from .services.archivos.storage import data_root
from .services.rdep.campos import FIELD_GROUPS
from .services.rdep.importador import cargo_sugiere_gerencia, importar_planillas, money
from .services.rdep.xml import generar_xml_rdep

logger = logging.getLogger(__name__)


def _admin(request):
    if not request.session.get("admin_portal"):
        return False
    return True


def _return_index(ruc, anio=None):
    from django.urls import reverse
    url = reverse("admin_anexo_archivos", kwargs={"ruc": ruc, "modulo": "rdep"})
    return redirect(f"{url}?periodo_rdep={anio}" if anio else url)


def _data_path(relative):
    root = data_root().resolve()
    path = (root / Path(relative)).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise Http404("La ruta del archivo no pertenece al almacenamiento del cliente.")
    return path


def _get_proceso(ruc, proceso_id):
    cliente = get_object_or_404(Cliente, pk=ruc)
    proceso = get_object_or_404(
        RdepProceso.objects.prefetch_related("trabajadores"),
        pk=proceso_id,
        cliente=cliente,
    )
    return cliente, proceso


@require_POST
def procesar(request, ruc):
    if not _admin(request):
        return redirect("admin_login")
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        anio = int(request.POST.get("anio", ""))
        salario_basico = money(request.POST.get("salario_basico", "0"))
        if anio < 2004 or anio > timezone.localdate().year:
            raise ValueError("El periodo fiscal no es válido.")
        if salario_basico < 0:
            raise ValueError("El salario básico no puede ser negativo.")
    except (ValueError, InvalidOperation) as exc:
        messages.error(request, str(exc) or "Revisa el año y el salario básico.")
        return _return_index(ruc)

    job = (
        cliente.iess_rdep_jobs.filter(anio=anio, estado="COMPLETADO")
        .exclude(archivo_relativo="")
        .order_by("-creado_en")
        .first()
    )
    if not job:
        messages.error(request, f"No existe una descarga consolidada del IESS completada para {anio}.")
        return _return_index(ruc, anio)

    try:
        source = _data_path(job.archivo_relativo)
        if not source.is_file():
            raise ValueError("El Excel descargado por el IESS ya no existe en el almacenamiento.")
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        resultado = importar_planillas(source, str(cliente.ruccedcli), anio, salario_basico)
        with transaction.atomic():
            proceso = RdepProceso.objects.create(
                cliente=cliente,
                anio=anio,
                fuente_relativa=job.archivo_relativo,
                fuente_sha256=source_hash,
                salario_basico=salario_basico,
                validaciones={
                    "filas_leidas": resultado["filas_leidas"],
                    "grupos_consolidados": resultado["grupos_consolidados"],
                    "trabajadores": len(resultado["trabajadores"]),
                    "excluidos": resultado["excluidos"],
                    "cantidad_excluidos": len(resultado["excluidos"]),
                    "advertencias": resultado["advertencias"],
                    "metodo": "Importador IESS basado en el layout VB6; datos calculados son preliminares.",
                },
            )
            RdepTrabajador.objects.bulk_create([
                RdepTrabajador(
                    proceso=proceso,
                    orden=item["orden"],
                    identificacion=item["identificacion"],
                    tipo_identificacion=item["tipo_identificacion"],
                    apellidos=item["apellidos"],
                    nombres=item["nombres"],
                    datos=item["datos"],
                    datos_origen=item["datos_origen"],
                    observaciones=item["observaciones"],
                )
                for item in resultado["trabajadores"]
            ])
        messages.success(
            request,
            f"Excel procesado: {resultado['filas_leidas']} filas; "
            f"{len(resultado['trabajadores'])} trabajadores incluidos y "
            f"{len(resultado['excluidos'])} titulares del RUC excluidos. "
            "Confirma la clasificación de los cargos de gerencia antes de emitir.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso.pk)
    except Exception as exc:
        logger.exception("Error al procesar RDEP IESS para cliente %s, año %s", ruc, anio)
        messages.error(request, f"No se pudo procesar el Excel: {exc}")
        return _return_index(ruc, anio)


def proceso(request, ruc, proceso_id):
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    trabajadores = list(proceso_obj.trabajadores.all())
    incluidos = [
        item for item in trabajadores
        if (item.datos or {}).get("rdep_clasificacion", "DEPENDENCIA") != "MANDATARIO"
    ]
    mandatarios = [
        item for item in trabajadores
        if (item.datos or {}).get("rdep_clasificacion", "DEPENDENCIA") == "MANDATARIO"
    ]
    pendientes_clasificacion = [
        item for item in incluidos
        if (item.datos or {}).get("rdep_clasificacion") == "PENDIENTE"
    ]
    pendientes_ids = {
        item.pk for item in incluidos
        if not item.revisado or (item.datos or {}).get("rdep_clasificacion") == "PENDIENTE"
    }
    revisados = sum(
        1 for item in incluidos
        if item.revisado and (item.datos or {}).get("rdep_clasificacion", "DEPENDENCIA") != "PENDIENTE"
    )
    excluded_owner = (proceso_obj.validaciones or {}).get("excluidos", [])
    return render(request, "admin/rdep_proceso.html", {
        "cliente": cliente,
        "proceso": proceso_obj,
        "trabajadores": trabajadores,
        "total_trabajadores": len(trabajadores),
        "grupos_consolidados": (proceso_obj.validaciones or {}).get("grupos_consolidados", len(trabajadores) + len(excluded_owner)),
        "trabajadores_incluidos": len(incluidos),
        "excluidos_total": len(excluded_owner) + len(mandatarios),
        "excluidos_titulares": excluded_owner,
        "mandatarios_excluidos": mandatarios,
        "pendientes_clasificacion": pendientes_clasificacion,
        "revisados": revisados,
        "pendientes": len(pendientes_ids),
        "puede_generar": bool(incluidos) and not pendientes_ids,
    })


def trabajador_editar(request, ruc, proceso_id, trabajador_id):
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    trabajador = get_object_or_404(
        RdepTrabajador,
        pk=trabajador_id,
        proceso=proceso_obj,
    )
    if request.method == "POST":
        data = dict(trabajador.datos or {})
        for group in FIELD_GROUPS:
            for field in group["fields"]:
                key = field["key"]
                if key in request.POST:
                    data[key] = request.POST.get(key, "").strip()
                elif field.get("kind") == "select":
                    data[key] = data.get(key, "")
        identificacion = str(data.get("idRet", "")).strip()
        tipo_identificacion = str(data.get("tipIdRet", "")).strip()
        apellidos = str(data.get("apellidoTrab", "")).strip()
        nombres = str(data.get("nombreTrab", "")).strip()
        if not re.fullmatch(r"[0-9A-Za-z]{3,13}", identificacion):
            messages.error(request, "La identificación debe tener entre 3 y 13 caracteres alfanuméricos.")
        elif tipo_identificacion not in {"C", "P", "E"}:
            messages.error(request, "Selecciona un tipo de identificación admitido por el SRI.")
        elif not re.fullmatch(r"[A-Za-z ]{2,100}", apellidos) or not re.fullmatch(r"[A-Za-z ]{2,100}", nombres):
            messages.error(request, "Apellidos y nombres deben tener entre 2 y 100 caracteres, solo letras sin tildes y espacios.")
        else:
            trabajador.datos = data
            trabajador.identificacion = identificacion
            trabajador.tipo_identificacion = tipo_identificacion
            trabajador.apellidos = apellidos
            trabajador.nombres = nombres
            trabajador.revisado = request.POST.get("revisado") == "on"
            try:
                with transaction.atomic():
                    trabajador.save()
                    if proceso_obj.estado == RdepProceso.Estado.XML_GENERADO:
                        proceso_obj.estado = RdepProceso.Estado.BORRADOR
                        proceso_obj.zip_relativo = ""
                        proceso_obj.xml_nombre = ""
                        proceso_obj.validaciones = {
                            **(proceso_obj.validaciones or {}),
                            "xml_xsd": "PENDIENTE",
                            "zip": "DESACTUALIZADO",
                        }
                        proceso_obj.save()
                messages.success(
                    request,
                    "Datos guardados." if trabajador.revisado else "Datos guardados; la ficha sigue pendiente de revisión.",
                )
                return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
            except IntegrityError:
                messages.error(request, "Ya existe otro trabajador con esa identificación en este proceso.")

    groups = []
    for group in FIELD_GROUPS:
        prepared = []
        for field in group["fields"]:
            if field["key"] == "rdep_clasificacion" and not (
                (trabajador.datos_origen or {}).get("cargo_gerencia")
                or cargo_sugiere_gerencia((trabajador.datos_origen or {}).get("puestos", []))
            ):
                continue
            item = dict(field)
            item["value"] = (trabajador.datos or {}).get(field["key"], "DEPENDENCIA")
            prepared.append(item)
        if prepared:
            groups.append({"title": group["title"], "fields": prepared})

    return render(request, "admin/rdep_trabajador_form.html", {
        "cliente": cliente,
        "proceso": proceso_obj,
        "trabajador": trabajador,
        "groups": groups,
    })


@require_POST
def generar(request, ruc, proceso_id):
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    registros = list(proceso_obj.trabajadores.order_by("orden"))
    pendientes_clasificacion = [
        t for t in registros
        if (t.datos or {}).get("rdep_clasificacion") == "PENDIENTE"
    ]
    if pendientes_clasificacion:
        messages.error(
            request,
            f"No se puede emitir: confirma si {len(pendientes_clasificacion)} cargo(s) de gerencia "
            "corresponden a trabajador o mandatario con poder general.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    trabajadores = [
        t for t in registros
        if (t.datos or {}).get("rdep_clasificacion", "DEPENDENCIA") != "MANDATARIO"
    ]
    if not trabajadores:
        messages.error(request, "No existen trabajadores bajo relación de dependencia para generar el XML.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    pendientes = [t for t in trabajadores if not t.revisado]
    if pendientes:
        messages.error(
            request,
            f"No se puede emitir: todavía hay {len(pendientes)} trabajadores sin revisión.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    try:
        xml_bytes = generar_xml_rdep(
            str(cliente.ruccedcli),
            proceso_obj.anio,
            trabajadores,
            tipo_empleador=proceso_obj.tipo_empleador,
            ente_seg_social=proceso_obj.ente_seg_social,
        )
        ruc_text = str(cliente.ruccedcli).strip()
        xml_name = f"RDEP_{ruc_text}_{proceso_obj.anio}.xml"
        zip_buffer = BytesIO()
        with ZipFile(zip_buffer, "w", ZIP_DEFLATED) as archive:
            archive.writestr(xml_name, xml_bytes)
        zip_bytes = zip_buffer.getvalue()

        folder = data_root() / ruc_text / "anexos" / "rdep" / str(proceso_obj.anio)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = timezone.localtime().strftime("%Y%m%d_%H%M%S_%f")
        zip_name = f"RDEP_XML__{proceso_obj.anio}_P{proceso_obj.pk}_{stamp}.zip"
        destination = folder / zip_name
        temp = folder / f".{zip_name}.{uuid.uuid4().hex}.part"
        temp.write_bytes(zip_bytes)
        temp.replace(destination)
        relative = (
            Path(ruc_text) / "anexos" / "rdep" / str(proceso_obj.anio) / zip_name
        ).as_posix()
        try:
            with transaction.atomic():
                Archivo.objects.create(
                    cliente=cliente,
                    tipo=Archivo.Tipo.DOCUMENTO,
                    nombre_original=zip_name,
                    nombre_fisico=zip_name,
                    ruta_relativa=relative,
                    extension=".zip",
                    mime_type="application/zip",
                    tamano=len(zip_bytes),
                    sha256=hashlib.sha256(zip_bytes).hexdigest(),
                    creado_por=None,
                    activo=True,
                )
                proceso_obj.estado = RdepProceso.Estado.XML_GENERADO
                proceso_obj.zip_relativo = relative
                proceso_obj.xml_nombre = xml_name
                proceso_obj.validaciones = {
                    **(proceso_obj.validaciones or {}),
                    "xml_xsd": "VALIDO",
                    "zip": "GENERADO",
                    "generado_en": timezone.now().isoformat(),
                    "trabajadores_emitidos": len(trabajadores),
                    "mandatarios_excluidos": len(registros) - len(trabajadores),
                }
                proceso_obj.save()
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        messages.success(request, "XML generado y validado contra el XSD incorporado. El ZIP está disponible en Documentación RDEP.")
    except Exception as exc:
        logger.exception("Error al generar XML RDEP proceso %s", proceso_id)
        messages.error(request, f"No se pudo generar el XML: {exc}")
    return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)


def descargar_zip(request, ruc, proceso_id):
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    if not proceso_obj.zip_relativo:
        raise Http404("Este proceso todavía no tiene un ZIP generado.")
    path = _data_path(proceso_obj.zip_relativo)
    if not path.is_file():
        raise Http404("No se encuentra el ZIP generado.")
    return FileResponse(path.open("rb"), as_attachment=True, filename=path.name)
