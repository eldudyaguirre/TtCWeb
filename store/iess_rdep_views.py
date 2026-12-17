from decimal import Decimal
from pathlib import Path

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import Cliente
from .models.iess_rdep_job import IessRdepJob
from .services.archivos.storage import data_root
from .services.rdep.importador import importar_planillas


def _volver_a_rdep(ruc, anio=None):
    url = reverse("admin_anexo_archivos", kwargs={"ruc": ruc, "modulo": "rdep"})
    if anio is not None:
        return redirect(f"{url}?periodo_rdep={anio}")
    return redirect(url)


@require_POST
def iniciar_consulta(request, ruc):
    if not request.session.get("admin_portal"):
        return redirect("admin_login")

    # La consulta documental también puede ejecutarse para clientes inactivos.
    # La disponibilidad del acceso se valida por las credenciales IESS configuradas.
    cliente = get_object_or_404(Cliente, pk=ruc)
    if not str(cliente.cediess or "").strip() or not str(cliente.claveiess or "").strip():
        messages.error(request, "El cliente no tiene las credenciales IESS completas en su ficha.")
        return _volver_a_rdep(ruc)

    try:
        anio = int(request.POST.get("anio", ""))
    except (TypeError, ValueError):
        anio = 0

    from django.utils import timezone
    anio_actual = timezone.localdate().year
    if not anio_actual - 7 <= anio <= anio_actual:
        messages.error(request, "Selecciona un periodo fiscal válido.")
        return redirect("admin_anexo_archivos", ruc=ruc, modulo="rdep")

    activo = IessRdepJob.objects.filter(
        cliente=cliente, anio=anio,
        estado__in=[IessRdepJob.Estado.PENDIENTE, IessRdepJob.Estado.PROCESANDO],
    ).exists()
    if activo:
        messages.warning(request, f"Ya existe una consulta IESS pendiente o en proceso para {anio}.")
        return _volver_a_rdep(ruc, anio)

    IessRdepJob.objects.create(
        cliente=cliente,
        anio=anio,
        estado=IessRdepJob.Estado.PENDIENTE,
        mensaje="Consulta encolada; esperando al IESS RDEP Worker.",
        worker_id="",
    )
    messages.success(request, f"Consulta consolidada del IESS para {anio} agregada a la cola.")
    return _volver_a_rdep(ruc, anio)



def _ruta_excel_job(job):
    """Resuelve el Excel de una consulta sin permitir salir del almacenamiento privado."""
    if job.estado != IessRdepJob.Estado.COMPLETADO or not job.archivo_relativo:
        raise Http404("Esta consulta IESS todavía no tiene un archivo completado.")

    relativo = Path(job.archivo_relativo)
    if relativo.is_absolute() or ".." in relativo.parts:
        raise Http404("La ruta del Excel de la consulta no es válida.")

    ruta_esperada = (
        str(job.cliente_id).strip(),
        "anexos",
        "rdep",
        str(job.anio),
    )
    if relativo.parts[:4] != ruta_esperada:
        raise Http404("El Excel no corresponde al cliente y periodo de esta consulta.")

    raiz = data_root().resolve()
    archivo = (raiz / relativo).resolve()
    try:
        archivo.relative_to(raiz)
    except ValueError as exc:
        raise Http404("La ruta del Excel está fuera del almacenamiento del cliente.") from exc

    if archivo.suffix.lower() not in {".xls", ".xlsx"} or not archivo.is_file():
        raise Http404("No se encuentra el Excel descargado por esta consulta IESS.")
    return archivo


def ver_informacion(request, ruc, job_id):
    """Muestra el listado y los datos consolidados del Excel de una consulta IESS concreta."""
    if not request.session.get("admin_portal"):
        return redirect("admin_login")

    cliente = get_object_or_404(Cliente, pk=ruc)
    job = get_object_or_404(IessRdepJob, pk=job_id, cliente=cliente)

    try:
        archivo = _ruta_excel_job(job)
        resultado = importar_planillas(
            archivo,
            str(cliente.ruccedcli).strip(),
            job.anio,
            Decimal("0.00"),
        )
    except Http404:
        raise
    except Exception as exc:
        messages.error(request, f"No se pudo leer el Excel de la consulta IESS: {exc}")
        return _volver_a_rdep(ruc, job.anio)

    busqueda = request.GET.get("q", "").strip()[:100]
    trabajadores_completos = resultado["trabajadores"]
    trabajadores = trabajadores_completos
    if busqueda:
        termino = busqueda.casefold()
        trabajadores = [
            item for item in trabajadores_completos
            if termino in item["identificacion"].casefold()
            or termino in f'{item["apellidos"]} {item["nombres"]}'.casefold()
            or any(termino in puesto.casefold() for puesto in item["datos_origen"].get("puestos", []))
        ]

    total_sueldos = sum(
        (Decimal(item["datos"].get("suelSal", "0") or "0") for item in trabajadores_completos),
        Decimal("0.00"),
    )
    total_aportes = sum(
        (Decimal(item["datos_origen"].get("aporte_iess_excel", "0") or "0") for item in trabajadores_completos),
        Decimal("0.00"),
    )

    return render(request, "admin/iess_rdep_detalle.html", {
        "cliente": cliente,
        "job": job,
        "archivo_nombre": archivo.name,
        "filas_leidas": resultado["filas_leidas"],
        "grupos_consolidados": resultado["grupos_consolidados"],
        "trabajadores_total": len(trabajadores_completos),
        "trabajadores": trabajadores,
        "excluidos": resultado["excluidos"],
        "total_sueldos": total_sueldos,
        "total_aportes": total_aportes,
        "advertencias": resultado["advertencias"],
        "busqueda": busqueda,
    })
