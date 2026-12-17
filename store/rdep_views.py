"""Procesamiento, revisión y emisión del anexo RDEP."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from io import BytesIO
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile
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
from .models.rdep import RdepDocumentoPDF, RdepProceso, RdepTrabajador
from .services.archivos.storage import data_root
from .services.rdep.campos import FIELD_GROUPS
from .services.rdep.importador import cargo_sugiere_gerencia, importar_planillas, money
from .services.rdep.xml import catalogo_xml_rdep, generar_xml_rdep
from .services.rdep.pdf_importador import parsear_documento_rdep_pdf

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
    trabajadores_por_id = {item.identificacion: item for item in trabajadores}
    titulares_excluidos_por_id = {
        str(item.get("identificacion")): item
        for item in excluded_owner
        if item.get("identificacion")
    }
    documentos_pdf = list(proceso_obj.pdf_documentos.select_related("archivo").all())
    for documento in documentos_pdf:
        preview = []
        for fila in documento.filas or []:
            trabajador_pdf = trabajadores_por_id.get(fila.get("identificacion"))
            clasificacion = (
                (trabajador_pdf.datos or {}).get("rdep_clasificacion", "DEPENDENCIA")
                if trabajador_pdf else "NO_ENCONTRADO"
            )
            titular_excluido = fila.get("identificacion") in titulares_excluidos_por_id
            preview.append({
                **fila,
                "coincide": trabajador_pdf is not None,
                "en_rdep": trabajador_pdf is not None and clasificacion == "DEPENDENCIA",
                "requiere_clasificacion": clasificacion == "PENDIENTE",
                "titular_excluido": titular_excluido,
                "nombre_rdep": (
                    f"{trabajador_pdf.apellidos} {trabajador_pdf.nombres}"
                    if trabajador_pdf else (
                        titulares_excluidos_por_id.get(fila.get("identificacion"), {}).get("nombre", "")
                    )
                ),
            })
        documento.preview_filas = preview
        documento.filas_coincidentes = sum(1 for fila in preview if fila["coincide"])
        documento.filas_aplicables = sum(1 for fila in preview if fila["en_rdep"])
        documento.filas_pendientes_clasificacion = sum(
            1 for fila in preview if fila["requiere_clasificacion"]
        )
        documento.filas_mandatarios_excluidos = sum(
            1 for fila in preview
            if fila["coincide"] and not fila["en_rdep"] and not fila["requiere_clasificacion"]
        )
        documento.filas_titulares_excluidos = sum(
            1 for fila in preview if fila["titular_excluido"]
        )
        documento.filas_sin_coincidencia = sum(
            1 for fila in preview
            if not fila["coincide"] and not fila["titular_excluido"]
        )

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
        "documentos_pdf": documentos_pdf,
        "catalogo_xml": catalogo_xml_rdep(proceso_obj.anio),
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

    fuentes_pdf = []
    for fuente in (trabajador.datos_origen or {}).get("fuentes_valores_pdf", []):
        documento_pdf = (
            RdepDocumentoPDF.objects.select_related("archivo")
            .filter(pk=fuente.get("documento_id"), proceso=proceso_obj)
            .first()
        )
        if documento_pdf:
            fuentes_pdf.append({
                **fuente,
                "tipo_label": documento_pdf.get_tipo_documento_display(),
                "nombre_archivo": documento_pdf.archivo.nombre_original,
            })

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
            valor = (trabajador.datos or {}).get(field["key"], "DEPENDENCIA")

            if proceso_obj.anio <= 2022:
                # Tabla histórica RDEP: 01 No aplica, 02 trabajador,
                # 03 sustituto y 04 familiar bajo cuidado.
                if field["key"] == "tipoTrabajDiscap":
                    tipo_id = str((trabajador.datos or {}).get("tipIdDiscap") or "").upper()
                    id_discapacidad = str((trabajador.datos or {}).get("idDiscap") or "").strip()
                    porcentaje = str((trabajador.datos or {}).get("porcentajeDiscap") or "").strip()
                    if valor == "04" and tipo_id == "N" and not id_discapacidad and porcentaje in {"", "0", "0.0", "0.00"}:
                        valor = "01"
                    item["choices"] = [
                        ("01", "No aplica"),
                        ("02", "Trabajador con discapacidad"),
                        ("03", "Sustituto de una persona con discapacidad"),
                        ("04", "Familiar con discapacidad bajo su cuidado"),
                    ]
                elif field["key"] == "tipIdDiscap":
                    condicion = str((trabajador.datos or {}).get("tipoTrabajDiscap") or "").strip()
                    if condicion in {"01", "02"} or (
                        condicion == "04"
                        and str((trabajador.datos or {}).get("tipIdDiscap") or "").upper() == "N"
                        and not str((trabajador.datos or {}).get("idDiscap") or "").strip()
                        and str((trabajador.datos or {}).get("porcentajeDiscap") or "").strip() in {"", "0", "0.0", "0.00"}
                    ):
                        valor = "N"
                    item["choices"] = [
                        ("N", "No aplica / identificación no requerida (999)"),
                        ("C", "Cédula"),
                        ("E", "Identificación tributaria del exterior"),
                        ("P", "Pasaporte"),
                    ]
                    item["optional"] = True
                elif field["key"] == "idDiscap":
                    condicion = str((trabajador.datos or {}).get("tipoTrabajDiscap") or "").strip()
                    if condicion in {"01", "02"}:
                        valor = "999"
                    item["optional"] = True
                elif field["key"] == "porcentajeDiscap":
                    item["optional"] = True

            item["value"] = valor
            prepared.append(item)
        if prepared:
            groups.append({"title": group["title"], "fields": prepared})

    return render(request, "admin/rdep_trabajador_form.html", {
        "cliente": cliente,
        "proceso": proceso_obj,
        "trabajador": trabajador,
        "groups": groups,
        "fuentes_pdf": fuentes_pdf,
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
        catalogo = catalogo_xml_rdep(proceso_obj.anio)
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
                    "catalogo_xml": catalogo["codigo"],
                    "catalogo_xml_nombre": catalogo["nombre"],
                    "catalogo_xml_descripcion": catalogo["descripcion"],
                    "xsd_referencia": "RDEP_2023.xsd; valida los campos comunes y permite los subconjuntos históricos.",
                    "zip": "GENERADO",
                    "generado_en": timezone.now().isoformat(),
                    "trabajadores_emitidos": len(trabajadores),
                    "mandatarios_excluidos": len(registros) - len(trabajadores),
                }
                proceso_obj.save()
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        catalogo_nombre = catalogo["nombre"]
        messages.success(request, f"XML del ejercicio {proceso_obj.anio} generado con {catalogo_nombre}. Puedes descargar el XML individual o el ZIP de respaldo. La validación final de presentación debe realizarse con el programa DIMM/RDEP del SRI para el ejercicio correspondiente.")
    except Exception as exc:
        logger.exception("Error al generar XML RDEP proceso %s", proceso_id)
        messages.error(request, f"No se pudo generar el XML: {exc}")
    return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)


@require_POST
def subir_pdf(request, ruc, proceso_id):
    """Carga y valida un PDF DT/DC/UT; todavía no modifica los importes del RDEP."""
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    uploaded = request.FILES.get("archivo_pdf")
    if not uploaded:
        messages.error(request, "Selecciona un archivo PDF.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    if not uploaded.name.lower().endswith(".pdf"):
        messages.error(request, "Solo se admiten archivos con extensión .pdf.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    if uploaded.size > 20 * 1024 * 1024:
        messages.error(request, "El PDF supera el límite permitido de 20 MB.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    pdf_bytes = uploaded.read()
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    try:
        if RdepDocumentoPDF.objects.filter(proceso=proceso_obj, sha256=sha).exists():
            raise ValueError("Este mismo PDF ya fue cargado en este proceso RDEP.")
        datos = parsear_documento_rdep_pdf(pdf_bytes)
        if RdepDocumentoPDF.objects.filter(
            proceso=proceso_obj,
            numero_formulario=datos["numero_formulario"],
        ).exists():
            raise ValueError(
                f"El formulario {datos['numero_formulario']} ya fue importado en este proceso."
            )
        ruc_cliente = "".join(str(cliente.ruccedcli).split())
        if datos["ruc_declarado"] != ruc_cliente:
            raise ValueError(
                f"El PDF pertenece al RUC {datos['ruc_declarado']}, pero el proceso es del RUC {ruc_cliente}."
            )

        carpeta = (
            data_root()
            / ruc_cliente
            / "anexos"
            / "rdep"
            / str(proceso_obj.anio)
            / "pdf_origen"
            / f"proceso_{proceso_obj.pk}"
        )
        carpeta.mkdir(parents=True, exist_ok=True)
        nombre_base = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(uploaded.name).stem)[:90] or "declaracion"
        nombre_fisico = f"{nombre_base}_{sha[:12]}.pdf"
        destino = carpeta / nombre_fisico
        ruta_relativa = (
            Path(ruc_cliente)
            / "anexos"
            / "rdep"
            / str(proceso_obj.anio)
            / "pdf_origen"
            / f"proceso_{proceso_obj.pk}"
            / nombre_fisico
        ).as_posix()
        destino.write_bytes(pdf_bytes)
        try:
            with transaction.atomic():
                archivo = Archivo.objects.create(
                    cliente=cliente,
                    tipo=Archivo.Tipo.DOCUMENTO,
                    nombre_original=Path(uploaded.name).name[:255],
                    nombre_fisico=nombre_fisico,
                    ruta_relativa=ruta_relativa,
                    extension=".pdf",
                    mime_type="application/pdf",
                    tamano=len(pdf_bytes),
                    sha256=sha,
                    creado_por=None,
                    activo=True,
                )
                documento = RdepDocumentoPDF.objects.create(
                    proceso=proceso_obj,
                    archivo=archivo,
                    tipo_documento=datos["tipo_documento"],
                    numero_formulario=datos["numero_formulario"],
                    ruc_declarado=datos["ruc_declarado"],
                    periodo_desde=datos["periodo_desde"],
                    periodo_hasta=datos["periodo_hasta"],
                    total_general=datos["total_general"],
                    total_extraido=datos["total_extraido"],
                    total_registros=datos["total_registros"],
                    sha256=sha,
                    filas=datos["filas"],
                    resultado={
                        "descripcion": datos["descripcion"],
                        "estado_formulario": datos["estado_formulario"],
                        "campo_xml": datos["campo_xml"],
                    },
                )
        except Exception:
            destino.unlink(missing_ok=True)
            raise

        messages.success(
            request,
            f"PDF analizado: {datos['descripcion']}, formulario {datos['numero_formulario']}. "
            f"{datos['total_registros']} filas y total USD {datos['total_extraido']:.2f}. "
            "Revisa las coincidencias antes de aplicar.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_obj.pk)
    except Exception as exc:
        logger.exception("Error al importar PDF RDEP proceso %s", proceso_id)
        messages.error(request, f"No se pudo analizar el PDF: {exc}")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_obj.pk)


@require_POST
def aplicar_pdf(request, ruc, proceso_id, documento_id):
    """Aplica los importes confirmados al trabajador RDEP por identificación."""
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    documento = get_object_or_404(
        RdepDocumentoPDF,
        pk=documento_id,
        proceso=proceso_obj,
    )
    if documento.estado != RdepDocumentoPDF.Estado.PENDIENTE:
        messages.error(request, "Este formulario ya fue aplicado o reversado. No se puede aplicar nuevamente.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    if request.POST.get("confirmar_ejercicio") != "on":
        messages.error(
            request,
            f"Confirma que los valores de este formulario fueron pagados durante el ejercicio RDEP {proceso_obj.anio}.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    modo = request.POST.get("modo_aplicacion", "REEMPLAZAR").upper()
    if modo not in {"REEMPLAZAR", "SUMAR"}:
        messages.error(request, "El modo de aplicación no es válido.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    candidatos_pdf = {
        item.identificacion: item
        for item in RdepTrabajador.objects.filter(
            proceso=proceso_obj,
            identificacion__in=[fila.get("identificacion") for fila in documento.filas or []],
        )
    }
    pendientes_gerencia = [
        identificacion
        for identificacion, trabajador_pdf in candidatos_pdf.items()
        if (trabajador_pdf.datos or {}).get("rdep_clasificacion") == "PENDIENTE"
    ]
    if pendientes_gerencia:
        messages.error(
            request,
            "Antes de aplicar este PDF, clasifica los cargos de gerencia en estas fichas: "
            + ", ".join(pendientes_gerencia),
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)
    elegibles_pdf = [
        trabajador_pdf for trabajador_pdf in candidatos_pdf.values()
        if (trabajador_pdf.datos or {}).get("rdep_clasificacion", "DEPENDENCIA") != "MANDATARIO"
    ]
    if not elegibles_pdf:
        messages.error(
            request,
            "El PDF no tiene trabajadores coincidentes bajo relación de dependencia en este proceso.",
        )
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    campo = {
        RdepDocumentoPDF.Tipo.DECIMO_TERCERO: "decimTer",
        RdepDocumentoPDF.Tipo.DECIMO_CUARTO: "decimCuar",
        RdepDocumentoPDF.Tipo.UTILIDADES: "partUtil",
    }[documento.tipo_documento]
    titular_ids = {
        str(item.get("identificacion"))
        for item in (proceso_obj.validaciones or {}).get("excluidos", [])
        if item.get("identificacion")
    }
    aplicados = []
    no_encontrados = []
    titulares_excluidos = []
    mandatarios_excluidos = []
    with transaction.atomic():
        trabajadores = {
            item.identificacion: item
            for item in RdepTrabajador.objects.select_for_update().filter(proceso=proceso_obj)
        }
        for fila in documento.filas or []:
            trabajador = trabajadores.get(fila["identificacion"])
            if not trabajador:
                if fila["identificacion"] in titular_ids:
                    titulares_excluidos.append(fila["identificacion"])
                else:
                    no_encontrados.append(fila["identificacion"])
                continue
            if (trabajador.datos or {}).get("rdep_clasificacion") == "MANDATARIO":
                mandatarios_excluidos.append(fila["identificacion"])
                continue

            datos_trabajador = dict(trabajador.datos or {})
            valor_pdf = money(fila["importe"])
            valor_anterior = money(datos_trabajador.get(campo, "0.00"))
            valor_final = (
                (valor_anterior + valor_pdf).quantize(Decimal("0.01"))
                if modo == "SUMAR" else valor_pdf
            )
            datos_trabajador[campo] = format(valor_final, ".2f")

            datos_origen = dict(trabajador.datos_origen or {})
            fuentes = list(datos_origen.get("fuentes_valores_pdf", []))
            fuentes.append({
                "documento_id": documento.pk,
                "tipo_documento": documento.tipo_documento,
                "numero_formulario": documento.numero_formulario,
                "archivo": documento.archivo.nombre_original,
                "sha256": documento.sha256,
                "pagina": fila.get("pagina"),
                "campo_xml": campo,
                "valor_documento": format(valor_pdf, ".2f"),
                "valor_anterior": format(valor_anterior, ".2f"),
                "valor_aplicado": format(valor_final, ".2f"),
                "modo": modo,
                "ejercicio_pago_confirmado": proceso_obj.anio,
                "periodo_desde": documento.periodo_desde.isoformat(),
                "periodo_hasta": documento.periodo_hasta.isoformat(),
            })
            datos_origen["fuentes_valores_pdf"] = fuentes
            trabajador.datos = datos_trabajador
            trabajador.datos_origen = datos_origen
            trabajador.revisado = False
            trabajador.save(update_fields=["datos", "datos_origen", "revisado", "actualizado_en"])
            aplicados.append({
                "identificacion": trabajador.identificacion,
                "valor_documento": format(valor_pdf, ".2f"),
                "valor_anterior": format(valor_anterior, ".2f"),
                "valor_final": format(valor_final, ".2f"),
            })

        documento.estado = RdepDocumentoPDF.Estado.APLICADO
        documento.modo_aplicacion = modo
        documento.aplicado_en = timezone.now()
        documento.resultado = {
            **(documento.resultado or {}),
            "campo_xml": campo,
            "modo_aplicacion": modo,
            "ejercicio_pago_confirmado": proceso_obj.anio,
            "aplicados": aplicados,
            "no_encontrados": no_encontrados,
            "titulares_excluidos": titulares_excluidos,
            "mandatarios_excluidos": mandatarios_excluidos,
        }
        documento.save(update_fields=["estado", "modo_aplicacion", "aplicado_en", "resultado"])

        if aplicados and proceso_obj.estado == RdepProceso.Estado.XML_GENERADO:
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
        f"Formulario {documento.numero_formulario} aplicado: {len(aplicados)} trabajadores actualizados, "
        f"{len(no_encontrados)} sin coincidencia, {len(titulares_excluidos)} titulares excluidos y "
        f"{len(mandatarios_excluidos)} mandatarios excluidos. "
        "Las fichas actualizadas quedaron pendientes de revisión.",
    )
    return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_obj.pk)


@require_POST
def revertir_pdf(request, ruc, proceso_id, documento_id):
    """Revierte únicamente los importes que todavía conservan el valor aplicado por este PDF."""
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    documento = get_object_or_404(
        RdepDocumentoPDF,
        pk=documento_id,
        proceso=proceso_obj,
    )
    if documento.estado not in {
        RdepDocumentoPDF.Estado.APLICADO,
        RdepDocumentoPDF.Estado.REV_PARCIAL,
    }:
        messages.error(request, "Este formulario no tiene una aplicación pendiente de reversión.")
        return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_id)

    resultado_previo = documento.resultado or {}
    ya_reversados = {
        item.get("identificacion")
        for item in resultado_previo.get("revertidos", [])
    }
    reversados = list(resultado_previo.get("revertidos", []))
    conflictos = []
    with transaction.atomic():
        trabajadores = {
            item.identificacion: item
            for item in RdepTrabajador.objects.select_for_update().filter(
                proceso=proceso_obj,
                identificacion__in=[
                    item.get("identificacion")
                    for item in (documento.resultado or {}).get("aplicados", [])
                ],
            )
        }

        for registro in (documento.resultado or {}).get("aplicados", []):
            identificacion = registro.get("identificacion")
            if identificacion in ya_reversados:
                continue
            trabajador = trabajadores.get(identificacion)
            if not trabajador:
                conflictos.append({
                    "identificacion": identificacion,
                    "motivo": "La ficha del trabajador ya no existe en este proceso.",
                })
                continue

            datos = dict(trabajador.datos or {})
            datos_origen = dict(trabajador.datos_origen or {})
            fuentes = list(datos_origen.get("fuentes_valores_pdf", []))
            indice = next(
                (
                    i for i, fuente in enumerate(fuentes)
                    if fuente.get("documento_id") == documento.pk
                ),
                None,
            )
            if indice is None:
                conflictos.append({
                    "identificacion": identificacion,
                    "motivo": "No se encontró la trazabilidad de este PDF en la ficha.",
                })
                continue

            fuente = fuentes[indice]
            campo = fuente.get("campo_xml")
            hay_fuente_posterior = any(
                posterior.get("campo_xml") == campo
                for posterior in fuentes[indice + 1:]
            )
            valor_actual = money(datos.get(campo, "0.00"))
            valor_aplicado = money(fuente.get("valor_aplicado", "0.00"))
            if hay_fuente_posterior:
                conflictos.append({
                    "identificacion": identificacion,
                    "motivo": "Existe una importación posterior para el mismo concepto.",
                })
                continue
            if valor_actual != valor_aplicado:
                conflictos.append({
                    "identificacion": identificacion,
                    "motivo": "El valor actual fue modificado después de aplicar el PDF.",
                })
                continue

            valor_anterior = money(fuente.get("valor_anterior", "0.00"))
            datos[campo] = format(valor_anterior, ".2f")
            fuentes.pop(indice)
            datos_origen["fuentes_valores_pdf"] = fuentes
            trabajador.datos = datos
            trabajador.datos_origen = datos_origen
            trabajador.revisado = False
            trabajador.save(update_fields=["datos", "datos_origen", "revisado", "actualizado_en"])
            reversados.append({
                "identificacion": identificacion,
                "campo_xml": campo,
                "valor_restaurado": format(valor_anterior, ".2f"),
            })

        estado = (
            RdepDocumentoPDF.Estado.REV_PARCIAL
            if conflictos else RdepDocumentoPDF.Estado.REVERSADO
        )
        documento.estado = estado
        documento.revertido_en = timezone.now()
        documento.resultado = {
            **(documento.resultado or {}),
            "revertidos": reversados,
            "conflictos_reversion": conflictos,
        }
        documento.save(update_fields=["estado", "revertido_en", "resultado"])

        if reversados and proceso_obj.estado == RdepProceso.Estado.XML_GENERADO:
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
        f"Reversión del formulario {documento.numero_formulario}: "
        f"{len(reversados)} valores restaurados y {len(conflictos)} conflicto(s) que requieren revisión manual.",
    )
    return redirect("rdep_proceso", ruc=ruc, proceso_id=proceso_obj.pk)


def descargar_pdf(request, ruc, proceso_id, documento_id):
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    documento = get_object_or_404(RdepDocumentoPDF, pk=documento_id, proceso=proceso_obj)
    path = _data_path(documento.archivo.ruta_relativa)
    if not path.is_file():
        raise Http404("No se encuentra el PDF original.")
    return FileResponse(
        path.open("rb"),
        as_attachment=False,
        filename=documento.archivo.nombre_original,
        content_type="application/pdf",
    )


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


def descargar_xml(request, ruc, proceso_id):
    """Entrega el XML individual contenido en el ZIP generado para el proceso."""
    if not _admin(request):
        return redirect("admin_login")
    cliente, proceso_obj = _get_proceso(ruc, proceso_id)
    if not proceso_obj.zip_relativo or not proceso_obj.xml_nombre:
        raise Http404("Este proceso todavía no tiene un XML generado.")
    path = _data_path(proceso_obj.zip_relativo)
    if not path.is_file():
        raise Http404("No se encuentra el ZIP generado.")
    try:
        with ZipFile(path, "r") as archive:
            xml_bytes = archive.read(proceso_obj.xml_nombre)
    except (KeyError, BadZipFile, OSError) as exc:
        raise Http404("No se encuentra el XML dentro del ZIP generado.") from exc
    return FileResponse(
        BytesIO(xml_bytes),
        as_attachment=True,
        filename=proceso_obj.xml_nombre,
        content_type="application/xml",
    )
