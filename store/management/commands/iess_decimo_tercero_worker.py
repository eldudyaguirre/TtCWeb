import json
import logging
import os
import shutil
import socket
import time
import uuid
from io import BytesIO
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.utils import timezone

from store.models import Cliente
from store.models.iess_decimo_tercero_job import IessDecimoTerceroJob
from store.services.archivos.storage import data_root

logger = logging.getLogger("iess.decimo_tercero.worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | IESS-XIII | %(levelname)s | %(message)s")

LOGIN_URL = "https://www.iess.gob.ec/empleador-web/pages/principal.jsf"
ROL_URL = "https://www.iess.gob.ec/empleador-web/pages/consultas/consultaRolEmpleados.jsf"
PLANILLAS_URL = "https://www.iess.gob.ec/empleador-web/pages/consultas/consultaPlanillas.jsf"


class NamedBytesIO(BytesIO):
    def __init__(self, content, name):
        super().__init__(content)
        self.name = name


class Command(BaseCommand):
    help = "Worker independiente para reportes IESS del Décimo Tercero."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=int, default=5)
        parser.add_argument("--headful", action="store_true", help="Abre Chromium visible para diagnóstico.")

    def handle(self, *args, **options):
        # Playwright sync API mantiene un loop de eventos en el hilo del worker.
        # Este proceso es independiente y secuencial; permitir ORM síncrono aquí
        # evita que Django bloquee las actualizaciones de estado del job.
        os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        self.interval = max(2, options["interval"])
        self.headful = options["headful"]
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}"
        self.stdout.write(self.style.SUCCESS(f"IESS Décimo Tercero Worker iniciado: {self.worker_id}"))
        while True:
            close_old_connections()
            try:
                job = self.claim_job()
                if job:
                    self.process_job(job.pk)
                elif options["once"]:
                    return
                else:
                    time.sleep(self.interval)
            except Exception:
                logger.exception("Error general del worker IESS XIII.")
                if options["once"]:
                    raise
                time.sleep(self.interval)
            finally:
                close_old_connections()
            if options["once"]:
                return

    def claim_job(self):
        with transaction.atomic():
            job = (
                IessDecimoTerceroJob.objects.select_for_update(skip_locked=True)
                .filter(estado=IessDecimoTerceroJob.Estado.PENDIENTE)
                .order_by("creado_en")
                .first()
            )
            if not job:
                return None
            now = timezone.now()
            job.estado = IessDecimoTerceroJob.Estado.PROCESANDO
            job.worker_id = self.worker_id
            job.iniciado_en = now
            job.heartbeat_en = now
            job.mensaje = "Preparando navegador y autenticación IESS."
            job.save(update_fields=["estado", "worker_id", "iniciado_en", "heartbeat_en", "mensaje"])
            return job

    def process_job(self, job_id):
        job = IessDecimoTerceroJob.objects.select_related("cliente").get(pk=job_id)
        cliente = job.cliente
        usuario = str(cliente.cediess or "").strip()
        modalidad = job.modalidad or "GENERAL"
        clave = str((cliente.iessdomestica if modalidad == "DOMESTICA" else cliente.claveiess) or "")
        if not usuario:
            self.fail(job, "Falta el usuario de acceso al IESS (campo cediess). Ingrese el usuario en la ficha del cliente.")
            return
        if not clave.strip():
            campo_clave = "iessdomestica" if modalidad == "DOMESTICA" else "claveiess"
            etiqueta = "doméstica" if modalidad == "DOMESTICA" else "general"
            self.fail(job, f"No existe una contraseña IESS registrada para la modalidad {etiqueta} (campo {campo_clave}). Ingrese la clave y vuelva a ejecutar la consulta.")
            return

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.fail(job, "Playwright no está instalado en el entorno de TtCWeb.")
            return

        profile_root = data_root() / ("_iess_xiii_domestica_profiles" if modalidad == "DOMESTICA" else "_iess_xiii_profiles")
        profile_root.mkdir(parents=True, exist_ok=True)
        profile_dir = profile_root / f"iess_xiii_{modalidad.lower()}_{job.pk}_{uuid.uuid4().hex}"
        profile_dir.mkdir(parents=False, exist_ok=False)
        context = None
        try:
            self.update_message(job, "Iniciando sesión en el portal del IESS.")
            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=not self.headful,
                    accept_downloads=True,
                    viewport={"width": 1365, "height": 900},
                )
                page = context.new_page()
                page.set_default_timeout(30000)
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
                usuario_input = page.locator("input[name='j_username']")
                clave_input = page.locator("input[name='j_password']")
                if usuario_input.count() != 1 or clave_input.count() != 1:
                    raise RuntimeError("No se reconocieron los campos j_username y j_password del portal IESS.")
                usuario_input.fill(usuario)
                clave_input.fill(clave)
                submit = page.locator("input[type='submit']")
                if not submit.count():
                    raise RuntimeError("No se encontró el botón de ingreso del IESS.")
                submit.first.click()
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(1800)
                if page.locator("input[name='j_password']").count():
                    try:
                        texto_login = page.locator("body").inner_text(timeout=5000).lower()
                    except Exception:
                        texto_login = ""
                    if any(palabra in texto_login for palabra in (
                        "contraseña incorrecta", "clave incorrecta", "usuario o clave incorrectos",
                        "usuario o contraseña incorrectos", "credenciales incorrectas",
                        "datos de acceso incorrectos", "password incorrect", "invalid credentials",
                    )):
                        raise RuntimeError(
                            "El IESS rechazó las credenciales: usuario o contraseña incorrectos. "
                            "Verifique el usuario y la clave registrados para este cliente."
                        )
                    if any(palabra in texto_login for palabra in (
                        "usuario bloqueado", "cuenta bloqueada", "bloqueo de usuario",
                        "acceso bloqueado", "user locked", "account locked",
                    )):
                        raise RuntimeError(
                            "El usuario de acceso al IESS parece estar bloqueado. "
                            "Debe recuperar o desbloquear el acceso antes de volver a consultar."
                        )
                    raise RuntimeError(
                        "El IESS no permitió iniciar sesión y mantuvo visible el formulario de acceso. "
                        "Verifique usuario y contraseña; si son correctos, revise si el portal muestra "
                        "un aviso de bloqueo o mantenimiento."
                    )

                self.update_message(job, "Consultando rol actual de trabajadoras domésticas." if modalidad == "DOMESTICA" else "Consultando rol actual de trabajadores.")
                rol_path = self.download_rol(page, job, cliente)

                self.update_message(job, "Consultando consolidado doméstico diciembre-noviembre." if modalidad == "DOMESTICA" else "Consultando consolidado diciembre-noviembre.")
                consolidado_path = self.download_consolidado(page, job, cliente)

                context.close()
                context = None

            self.procesar_y_finalizar(job, cliente, rol_path, consolidado_path)
        except Exception as exc:
            logger.exception("Falló job IESS XIII %s para cliente %s.", job.pk, cliente.pk)
            self.fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            # Al salir de sync_playwright(), Playwright ya cierra el navegador.
            # No llamar context.close() aquí: si hubo una excepción, su loop ya terminó.
            try:
                resolved_root = profile_root.resolve()
                resolved_profile = profile_dir.resolve()
                if resolved_profile.parent == resolved_root and resolved_profile.name.startswith("iess_xiii_"):
                    shutil.rmtree(resolved_profile, ignore_errors=True)
            except Exception:
                logger.warning("No se pudo limpiar el perfil temporal del job %s.", job.pk, exc_info=True)

    def download_rol(self, page, job, cliente):
        page.goto(ROL_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        if page.locator("input[type='password']").count():
            raise RuntimeError("La sesión IESS expiró al abrir la consulta de roles.")

        buscar = page.locator("[id*='btnbuscar' i], [name*='btnbuscar' i]")
        if not buscar.count():
            buscar = page.get_by_role("button", name="Buscar")
        if not buscar.count():
            raise RuntimeError("No se encontró el botón Buscar en la consulta del rol.")
        buscar.first.click()
        page.wait_for_timeout(1800)

        # El IESS puede responder correctamente la consulta, pero sin datos.
        # En ese caso no existe un Excel que descargar y no debe reportarse
        # como si hubiera desaparecido el control de exportación.
        try:
            mensaje_resultado = page.locator("body").inner_text(timeout=5000).lower()
        except Exception:
            mensaje_resultado = ""

        mensajes_sin_datos = (
            "no se encontró información con los parámetros ingresados",
            "no se encontro informacion con los parametros ingresados",
            "no existen registros",
            "no se encontraron registros",
            "no hay información para mostrar",
            "no hay informacion para mostrar",
        )
        if any(mensaje in mensaje_resultado for mensaje in mensajes_sin_datos):
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "rol_sin_informacion"
            )
            logger.info(
                "IESS XIII job %s: la consulta de roles no devolvió trabajadores; "
                "se continuará con el consolidado para preparar la declaración en cero.",
                job.pk,
            )
            return None

        exportar = page.locator("[id*='btnExportarXls' i], [name*='btnExportarXls' i]")
        if not exportar.count():
            exportar = page.get_by_role("button", name="Exportar Excel")
        if not exportar.count():
            exportar = page.locator("input[type='submit'][value*='Excel' i], input[type='button'][value*='Excel' i]")
        if not exportar.count():
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "rol_sin_exportar")
            raise RuntimeError(
                "No se encontró el control de exportación Excel del rol. "
                f"Se guardó diagnóstico del formulario en: {diagnostico}"
            )
        with page.expect_download(timeout=60000) as download_info:
            exportar.first.click()
        return self.save_download(download_info.value, cliente, job, "rol_iess")

    def capture_page_diagnostics(self, page, cliente, job, label):
        folder = (
            data_root() / str(cliente.ruccedcli).strip()
            / "laboral" / ("XIII_DOMESTICA" if job.modalidad == "DOMESTICA" else "XIII") / str(job.anio) / "diagnostico_iess"
        )
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{label}_job_{job.pk}"
        html_path = folder / f"{stem}.html"
        screenshot_path = folder / f"{stem}.png"
        controls_path = folder / f"{stem}_controles.txt"

        html_path.write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(screenshot_path), full_page=True)
        controls = page.locator("input, button, a, select").evaluate_all(
            """els => els.map((e, i) => ({
                index: i,
                tag: e.tagName,
                id: e.id || "",
                name: e.getAttribute("name") || "",
                type: e.getAttribute("type") || "",
                value: e.getAttribute("value") || "",
                text: (e.innerText || e.textContent || "").trim().replace(/\\s+/g, " ").slice(0, 250),
                title: e.getAttribute("title") || "",
                alt: e.getAttribute("alt") || "",
                href: e.getAttribute("href") || "",
                outerHTML: e.outerHTML.slice(0, 600)
            }))"""
        )
        controls_path.write_text(
            f"URL: {page.url}\\nTITULO: {page.title()}\\n"
            + json.dumps(controls, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.error(
            "Diagnóstico IESS guardado. URL=%s HTML=%s PNG=%s CONTROLES=%s",
            page.url, html_path, screenshot_path, controls_path,
        )
        return str(folder)

    def download_consolidado(self, page, job, cliente):
        page.goto(PLANILLAS_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        if page.locator("input[type='password']").count():
            raise RuntimeError("La sesión IESS no está autenticada para consultar planillas.")

        # RichFaces 3 / JSF actualiza parcialmente este formulario mediante
        # A4J.AJAX.Submit. Esperar cada respuesta evita escribir sobre un DOM
        # que todavía está siendo reemplazado por el servidor.
        def esperar_ajax_formulario(accion):
            try:
                with page.expect_response(
                    lambda response: (
                        response.request.method == "POST"
                        and "consultaPlanillas.jsf" in response.url
                    ),
                    timeout=30000,
                ) as respuesta_info:
                    accion()
                respuesta = respuesta_info.value
                if not respuesta.ok:
                    raise RuntimeError(
                        f"El IESS respondió HTTP {respuesta.status} durante la actualización del formulario."
                    )
                # Esperar a que RichFaces termine de aplicar el XML parcial.
                page.wait_for_function(
                    """() => {
                        const modal = document.getElementById('panelModalPorFavorEspereContainer');
                        return !modal || getComputedStyle(modal).display === 'none';
                    }""",
                    timeout=30000,
                )
                return respuesta
            except Exception as exc:
                raise RuntimeError(
                    "No se pudo confirmar la actualización AJAX del formulario IESS "
                    f"({type(exc).__name__}: {exc})."
                ) from exc

        alcance = page.locator("#consultaPlanillasForm\\:comboAlcance")
        tipo_planilla = page.locator("#consultaPlanillasForm\\:comboTipoPlanilla")
        if alcance.count() != 1 or tipo_planilla.count() != 1:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_selectores")
            raise RuntimeError(
                "No se identificaron los selectores reales de Alcance y Tipo de Planilla. "
                f"Diagnóstico: {diagnostico}"
            )

        # Seleccionar por etiqueta visible, no asumir el value interno del
        # combo JSF: el IESS puede cambiar esos códigos entre formularios.
        # Lo imprescindible es confirmar que el alcance efectivo sea "Consolidado".
        opciones_alcance = alcance.locator("option").all_text_contents()
        opcion_consolidado = next(
            (texto.strip() for texto in opciones_alcance if texto.strip().casefold() == "consolidado"),
            None,
        )
        if not opcion_consolidado:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_opcion_consolidado")
            raise RuntimeError(
                "El selector Alcance de Consulta no ofrece la opción 'Consolidado'. "
                f"Opciones detectadas: {opciones_alcance}. Diagnóstico: {diagnostico}"
            )
        esperar_ajax_formulario(lambda: alcance.select_option(label=opcion_consolidado))

        # Recuperar controles después del AJAX y verificar la etiqueta realmente seleccionada.
        alcance = page.locator("#consultaPlanillasForm\\:comboAlcance")
        tipo_planilla = page.locator("#consultaPlanillasForm\\:comboTipoPlanilla")
        if alcance.count() != 1 or tipo_planilla.count() != 1:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_post_alcance")
            raise RuntimeError(f"El IESS no devolvió los controles después de seleccionar Consolidado. Diagnóstico: {diagnostico}")
        alcance_seleccionado = alcance.locator("option:checked").inner_text().strip()
        if alcance_seleccionado.casefold() != "consolidado":
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_alcance_no_confirmado")
            raise RuntimeError(
                "El IESS no conservó 'Consolidado' como Alcance de Consulta. "
                f"Valor visible: {alcance_seleccionado!r}. Diagnóstico: {diagnostico}"
            )

        # Seleccionar también el tipo de planilla por etiqueta visible y confirmar el estado.
        opciones_tipo = tipo_planilla.locator("option").all_text_contents()
        opcion_todos = next(
            (texto.strip() for texto in opciones_tipo if texto.strip().casefold() == "todos"),
            None,
        )
        if opcion_todos:
            esperar_ajax_formulario(lambda: tipo_planilla.select_option(label=opcion_todos))
            tipo_planilla = page.locator("#consultaPlanillasForm\\:comboTipoPlanilla")
            tipo_seleccionado = tipo_planilla.locator("option:checked").inner_text().strip()
            if tipo_seleccionado.casefold() != "todos":
                diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_tipo_no_confirmado")
                raise RuntimeError(
                    f"El IESS no conservó Tipo de Planilla 'Todos'. Valor visible: {tipo_seleccionado!r}. "
                    f"Diagnóstico: {diagnostico}"
                )
        else:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_opcion_todos")
            raise RuntimeError(
                f"El selector Tipo de Planilla no ofrece 'Todos'. Opciones detectadas: {opciones_tipo}. "
                f"Diagnóstico: {diagnostico}"
            )

        periodo_desde = f"{job.anio - 1}-12"
        periodo_hasta = f"{job.anio}-11"

        # Volver a localizar los campos DESPUÉS de las actualizaciones AJAX:
        # RichFaces puede reemplazar los nodos originales del formulario.
        desde = page.locator("#consultaPlanillasForm\\:calendarioDesde")
        hasta = page.locator("#consultaPlanillasForm\\:calendarioHasta")
        if desde.count() != 1 or hasta.count() != 1:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_periodo")
            raise RuntimeError(
                "No se identificaron los campos Desde/Hasta después de actualizar el formulario. "
                f"Diagnóstico: {diagnostico}"
            )

        # fill() establece el valor del input y genera el evento input sin
        # depender del filtro onkeypress del IESS (aceptarCaracteresTiempo).
        # Luego change + blur notifican al componente JSF antes de consultar.
        for campo, valor in ((desde, periodo_desde), (hasta, periodo_hasta)):
            campo.fill(valor)
            campo.dispatch_event("change")
            campo.evaluate("(element) => element.blur()")

        valores_periodo = (
            desde.input_value().strip(),
            hasta.input_value().strip(),
        )
        if valores_periodo != (periodo_desde, periodo_hasta):
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_periodos_no_guardados")
            raise RuntimeError(
                "El IESS no conservó los periodos escritos después de actualizar el formulario. "
                f"Valores detectados: {valores_periodo}. Diagnóstico: {diagnostico}"
            )

        aceptar = page.locator("#consultaPlanillasForm\\:btnConsultar")
        if aceptar.count() != 1:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_aceptar")
            raise RuntimeError(
                "No se identificó el botón Aceptar de la consulta consolidada. "
                f"Diagnóstico: {diagnostico}"
            )

        # El botón no hace un submit HTML tradicional: su onclick ejecuta
        # A4J.AJAX.Submit y retorna false. Esperar esa respuesta real del IESS.
        esperar_ajax_formulario(lambda: aceptar.click())

        # La consulta del consolidado puede tardar mientras el IESS genera
        # la tabla. Esperar el enlace XLS en lugar de depender de una pausa fija.
        excel = None
        ultimo_estado = ""
        for _ in range(90):
            candidatos = page.get_by_role("link", name="XLS")
            if not candidatos.count():
                candidatos = page.locator("a, button").filter(has_text="XLS")
            if not candidatos.count():
                candidatos = page.locator("a").filter(
                    has=page.locator("img[alt*='XLS'], img[src*='xls'], img[title*='XLS']")
                )
            if candidatos.count():
                excel = candidatos.first
                break

            try:
                ultimo_estado = page.locator("body").inner_text(timeout=3000)[-2500:]
            except Exception:
                pass
            page.wait_for_timeout(1000)

        if excel is None:
            diagnostico = self.capture_page_diagnostics(page, cliente, job, "consolidado_sin_excel")
            raise RuntimeError(
                "El IESS no mostró el control Excel/XLS después de esperar hasta 90 segundos. "
                f"Último contenido visible: {ultimo_estado[-700:]}. "
                f"Diagnóstico: {diagnostico}"
            )

        with page.expect_download(timeout=60000) as download_info:
            excel.click()
        return self.save_download(download_info.value, cliente, job, "consolidado_iess")

    def save_download(self, download, cliente, job, base_name):
        extension = Path(download.suggested_filename or "").suffix.lower()
        if extension not in {".xls", ".xlsx"}:
            raise RuntimeError(f"El IESS no entregó un Excel válido para {base_name}.")
        folder = (
            data_root() / str(cliente.ruccedcli).strip()
            / "laboral" / ("XIII_DOMESTICA" if job.modalidad == "DOMESTICA" else "XIII") / str(job.anio)
        )
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / f"{base_name}{extension}"
        download.save_as(str(destination))
        if not destination.is_file() or destination.stat().st_size < 100:
            raise RuntimeError(f"El Excel {base_name} está vacío o incompleto.")
        signature = destination.read_bytes()[:8]
        if signature[:2] != b"PK" and signature != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            raise RuntimeError(f"El archivo {base_name} no tiene una firma XLS/XLSX reconocible.")
        return destination

    def procesar_y_finalizar(self, job, cliente, rol_path, consolidado_path):
        from store.views import _cliente_db
        from store.services.decimo_tercero import obtener_cedulas_rol, procesar_archivos_iess

        consolidado = NamedBytesIO(consolidado_path.read_bytes(), consolidado_path.name)
        if rol_path is None:
            # El IESS confirmó que la consulta del rol no tiene registros.
            # No se inventan trabajadores ni se genera un CSV vacío: se registra
            # el caso para que el responsable presente la declaración en cero
            # directamente en el Ministerio de Trabajo.
            resultado = {
                "headers": [],
                "filas": [],
                "excluidos": [],
                "incluidos": 0,
                "periodos": f"Diciembre {job.anio - 1} a noviembre {job.anio}",
                "sin_trabajadores": True,
                "declaracion_cero": True,
                "origen": "consulta_automatica_iess",
            }
        else:
            rol = NamedBytesIO(rol_path.read_bytes(), rol_path.name)
            cedulas = obtener_cedulas_rol(rol)
            datos = {}
            if cedulas:
                placeholders = ",".join(["%s"] * len(cedulas))
                with _cliente_db(cliente).cursor() as cursor:
                    cursor.execute(
                        f"SELECT TRIM(cedula::text), sexo FROM trabajadores WHERE TRIM(cedula::text) IN ({placeholders})",
                        cedulas,
                    )
                    datos = {str(row[0]).strip(): {"sexo": row[1]} for row in cursor.fetchall()}

            resultado = procesar_archivos_iess(
                rol, consolidado, job.anio, datos, ruc=cliente.ruccedcli
            )
        resultado_path = consolidado_path.parent / f"resultado_iess_xiii_{job.modalidad.lower()}_{job.pk}.json"
        temporal_path = resultado_path.with_suffix(".json.tmp")
        temporal_path.write_text(json.dumps(resultado, ensure_ascii=False), encoding="utf-8")
        temporal_path.replace(resultado_path)

        job.refresh_from_db()
        job.estado = IessDecimoTerceroJob.Estado.COMPLETADO
        if resultado.get("declaracion_cero"):
            job.mensaje = (
                "El IESS no registra trabajadores en el rol actual. "
                "Caso identificado para presentar la declaración del Décimo Tercero en cero."
            )
        else:
            job.mensaje = (
                f"Datos listos para revisión: {resultado['incluidos']} trabajador(es) incluidos; "
                f"{len(resultado['excluidos'])} excluido(s). El CSV aún no se ha generado."
            )
        job.error_detalle = ""
        job.terminado_en = timezone.now()
        job.heartbeat_en = timezone.now()
        job.save(update_fields=["estado", "mensaje", "error_detalle", "terminado_en", "heartbeat_en"])
        logger.info("Job IESS XIII %s listo para revisión manual. Resultado=%s", job.pk, resultado_path)

    def update_message(self, job, message):
        IessDecimoTerceroJob.objects.filter(pk=job.pk).update(
            mensaje=message, heartbeat_en=timezone.now()
        )

    def fail(self, job, message):
        IessDecimoTerceroJob.objects.filter(pk=job.pk).update(
            estado=IessDecimoTerceroJob.Estado.ERROR,
            mensaje="La consulta IESS del Décimo Tercero terminó con error.",
            error_detalle=str(message)[:4000],
            terminado_en=timezone.now(),
            heartbeat_en=timezone.now(),
        )
        logger.error("Job IESS XIII %s: %s", job.pk, message)
