from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from .models import Cliente
from .models.iess_decimo_tercero_job import IessDecimoTerceroJob


@require_POST
def iniciar_consulta(request, ruc):
    if not request.session.get("admin_portal"):
        return redirect("admin_login")

    cliente = get_object_or_404(Cliente, pk=ruc)
    modalidad = "DOMESTICA" if request.POST.get("modalidad") == "DOMESTICA" else "GENERAL"
    clave = cliente.iessdomestica if modalidad == "DOMESTICA" else cliente.claveiess
    if not str(cliente.cediess or "").strip() or not str(clave or "").strip():
        messages.error(request, "Falta el usuario cediess o la contraseña IESS correspondiente a esta modalidad.")
        return redirect(f"/totalcounts/clientes/{ruc}/laboral/xiii/?modalidad={modalidad.lower()}")

    try:
        anio = int(request.POST.get("anio", ""))
    except (TypeError, ValueError):
        anio = 0

    from django.utils import timezone
    anio_actual = timezone.localdate().year
    if not anio_actual - 5 <= anio <= anio_actual + 1:
        messages.error(request, "Selecciona un año válido para el Décimo Tercero.")
        return redirect("admin_decimo_tercero", ruc=ruc)

    activo = IessDecimoTerceroJob.objects.filter(
        cliente=cliente,
        anio=anio,
        modalidad=modalidad,
        estado__in=[IessDecimoTerceroJob.Estado.PENDIENTE, IessDecimoTerceroJob.Estado.PROCESANDO],
    ).exists()
    if activo:
        messages.warning(request, f"Ya existe una consulta IESS pendiente o en proceso para {anio}.")
        return redirect(f"/totalcounts/clientes/{ruc}/laboral/xiii/?anio={anio}&modalidad={modalidad.lower()}")

    from .services.archivos.storage import data_root
    csv_anterior = (
        data_root() / str(cliente.ruccedcli).strip()
        / "laboral" / ("XIII_DOMESTICA" if modalidad == "DOMESTICA" else "XIII") / str(anio)
        / f"decimo_tercero_{anio}.csv"
    )
    # Evita ofrecer como vigente un CSV de una consulta anterior mientras
    # se procesa una nueva descarga del IESS para el mismo periodo.
    if csv_anterior.is_file():
        csv_anterior.unlink()

    IessDecimoTerceroJob.objects.create(
        cliente=cliente,
        anio=anio,
        modalidad=modalidad,
        mensaje="Consulta encolada; esperando al IESS Décimo Tercero Worker.",
    )
    messages.success(request, f"Consulta IESS ({modalidad.lower()}) del Décimo Tercero para {anio} agregada a la cola.")
    return redirect(f"/totalcounts/clientes/{ruc}/laboral/xiii/?anio={anio}&modalidad={modalidad.lower()}")
