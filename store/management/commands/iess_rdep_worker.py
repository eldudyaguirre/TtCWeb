import hashlib
import logging
import os
import shutil
import socket
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from store.models.iess_rdep_job import IessRdepJob
from store.models.archivo import Archivo
from store.services.archivos.storage import data_root

class _BelowErrorFilter(logging.Filter):
    """Envía niveles inferiores a ERROR únicamente al log estándar."""

    def filter(self, record):
        return record.levelno < logging.ERROR


def _configure_worker_logger():
    """Separa INFO/WARNING de ERROR para los destinos stdout y stderr de NSSM."""
    worker_logger = logging.getLogger("iess.rdep.worker")
    worker_logger.setLevel(logging.INFO)
    worker_logger.propagate = False

    # Evita duplicar handlers si el módulo se importa más de una vez.
    for handler in worker_logger.handlers[:]:
        worker_logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        "%(asctime)s | IESS-RDEP | %(levelname)s | %(message)s"
    )

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(logging.INFO)
    stdout_handler.addFilter(_BelowErrorFilter())
    stdout_handler.setFormatter(formatter)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.ERROR)
    stderr_handler.setFormatter(formatter)

    worker_logger.addHandler(stdout_handler)
    worker_logger.addHandler(stderr_handler)
    return worker_logger


logger = _configure_worker_logger()

LOGIN_URL = "https://www.iess.gob.ec/empleador-web/pages/principal.jsf"
CONSULTA_URL = "https://www.iess.gob.ec/empleador-web/pages/consultas/consultaPlanillas.jsf"
PERFIL_EXPIRACION_MINUTOS = 15


class Command(BaseCommand):
    help = "Worker de consultas consolidadas IESS para RDEP."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=int, default=5)
        parser.add_argument(
            "--headful",
            action="store_true",
            help="Abre Chromium visible para diagnóstico.",
        )

    def handle(self, *args, **options):
        # Playwright Sync API mantiene un loop de eventos en el proceso.
        # El worker es un proceso independiente y secuencial.
        os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        self.interval = max(2, options["interval"])
        self.headful = options["headful"]
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}"
        self.stdout.write(
            self.style.SUCCESS(f"IESS RDEP Worker iniciado: {self.worker_id}")
        )

        while True:
            close_old_connections()
            try:
                self.recover_stale_jobs()
                job = self.claim_job()
                if job:
                    self.process_job(job.pk)
                elif options["once"]:
                    return
                else:
                    time.sleep(self.interval)
            except Exception:
                logger.exception("Error general del worker IESS RDEP.")
                if options["once"]:
                    raise
                time.sleep(self.interval)
            finally:
                close_old_connections()

            if options["once"]:
                return

    def recover_stale_jobs(self):
        """Devuelve a la cola trabajos cuyo worker desapareció sin cerrar el estado."""
        limite = timezone.now() - timedelta(minutes=PERFIL_EXPIRACION_MINUTOS)
        trabajos = IessRdepJob.objects.filter(
            estado=IessRdepJob.Estado.PROCESANDO,
        ).filter(
            Q(heartbeat_en__lt=limite) | Q(heartbeat_en__isnull=True)
        )
        ids = list(trabajos.values_list("pk", flat=True))
        if not ids:
            return

        recuperados = IessRdepJob.objects.filter(pk__in=ids).update(
            estado=IessRdepJob.Estado.PENDIENTE,
            worker_id="",
            iniciado_en=None,
            heartbeat_en=None,
            mensaje=(
                "Trabajo recuperado automáticamente: el worker anterior dejó de "
                "actualizar su actividad. Se volverá a intentar."
            ),
        )
        if recuperados:
            logger.warning(
                "Se recuperaron %s trabajos RDEP sin actividad: %s",
                recuperados,
                ids,
            )

    def claim_job(self):
        with transaction.atomic():
            job = (
                IessRdepJob.objects.select_for_update(skip_locked=True)
                .filter(estado=IessRdepJob.Estado.PENDIENTE)
                .order_by("creado_en")
                .first()
            )
            if not job:
                return None

            now = timezone.now()
            job.estado = IessRdepJob.Estado.PROCESANDO
            job.worker_id = self.worker_id
            job.iniciado_en = now
            job.heartbeat_en = now
            job.mensaje = "Preparando navegador y autenticación IESS."
            job.error_detalle = ""
            job.save(
                update_fields=[
                    "estado",
                    "worker_id",
                    "iniciado_en",
                    "heartbeat_en",
                    "mensaje",
                    "error_detalle",
                ]
            )
            logger.info(
                "Trabajo RDEP tomado | job=%s | cliente=%s | año=%s",
                job.pk,
                job.cliente_id,
                job.anio,
            )
            return job

    def update_job(self, job, message):
        IessRdepJob.objects.filter(pk=job.pk).update(
            mensaje=message,
            heartbeat_en=timezone.now(),
        )
        logger.info("Job RDEP %s: %s", job.pk, message)

    def process_job(self, job_id):
        job = IessRdepJob.objects.select_related("cliente").get(pk=job_id)
        cliente = job.cliente
        usuario = str(cliente.cediess or "").strip()
        clave = str(cliente.claveiess or "")

        if not usuario:
            self.fail(job, "Falta el usuario IESS del empleador (campo cediess).")
            return
        if not clave.strip():
            self.fail(job, "Falta la clave IESS general (campo claveiess).")
            return

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.fail(job, "Playwright no está instalado en el entorno de TtCWeb.")
            return

        profile_root = None
        profile_dir = None
        context = None
        resultado_descarga = None

        try:
            profile_root = data_root() / "_iess_rdep_profiles"
            profile_root.mkdir(parents=True, exist_ok=True)
            profile_dir = profile_root / f"iess_rdep_{job.pk}_{uuid.uuid4().hex}"
            profile_dir.mkdir(parents=False, exist_ok=False)

            logger.info(
                "Iniciando navegador IESS aislado | job=%s | worker=%s | perfil=%s",
                job.pk,
                self.worker_id,
                profile_dir,
            )
            self.update_job(job, "Iniciando navegador Chromium para el IESS.")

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
                    diagnostico = self.capture_page_diagnostics(
                        page, cliente, job, "login_controles_no_reconocidos"
                    )
                    raise RuntimeError(
                        "No se reconocieron los campos j_username y j_password "
                        f"del portal IESS. Diagnóstico: {diagnostico}"
                    )

                self.update_job(job, "Ingresando credenciales del empleador en el IESS.")
                usuario_input.fill(usuario)
                clave_input.fill(clave)

                submit = page.locator("input[type='submit']")
                if not submit.count():
                    submit = page.get_by_role("button", name="Ingresar")
                if not submit.count():
                    diagnostico = self.capture_page_diagnostics(
                        page, cliente, job, "login_sin_boton"
                    )
                    raise RuntimeError(
                        "No se encontró el botón para iniciar sesión en el IESS. "
                        f"Diagnóstico: {diagnostico}"
                    )

                submit.first.click()
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(1800)

                if page.locator("input[name='j_password']").count():
                    try:
                        texto_login = page.locator("body").inner_text(timeout=5000).lower()
                    except Exception:
                        texto_login = ""

                    if any(
                        palabra in texto_login
                        for palabra in (
                            "contraseña incorrecta",
                            "clave incorrecta",
                            "usuario o clave incorrectos",
                            "usuario o contraseña incorrectos",
                            "credenciales incorrectas",
                            "datos de acceso incorrectos",
                            "password incorrect",
                            "invalid credentials",
                        )
                    ):
                        detalle = "El IESS rechazó el usuario o la contraseña registrados."
                    elif any(
                        palabra in texto_login
                        for palabra in (
                            "usuario bloqueado",
                            "cuenta bloqueada",
                            "bloqueo de usuario",
                            "acceso bloqueado",
                            "user locked",
                            "account locked",
                        )
                    ):
                        detalle = "El usuario de acceso al IESS parece estar bloqueado."
                    else:
                        detalle = (
                            "El IESS mantuvo el formulario de acceso. Verifique credenciales, "
                            "bloqueos o una verificación adicional."
                        )

                    diagnostico = self.capture_page_diagnostics(
                        page, cliente, job, "login_no_autenticado"
                    )
                    raise RuntimeError(f"{detalle} Diagnóstico: {diagnostico}")

                self.update_job(job, "Sesión IESS iniciada; abriendo consulta de planillas.")
                page.goto(CONSULTA_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                if page.locator("input[name='j_password']").count():
                    diagnostico = self.capture_page_diagnostics(
                        page, cliente, job, "sesion_no_conservada"
                    )
                    raise RuntimeError(
                        "La sesión IESS no quedó autenticada al abrir planillas. "
                        f"Diagnóstico: {diagnostico}"
                    )

                resultado_descarga = self.consultar_y_descargar(page, job, cliente)
                self.update_job(job, "Excel validado; cerrando navegador y registrando archivo.")
                context.close()
                context = None

            # Persistir Archivo y estado solo después de cerrar Playwright.
            self.registrar_descarga_y_completar(job, cliente, resultado_descarga)

        except Exception as exc:
            logger.exception(
                "Falló job IESS RDEP %s (cliente %s, año %s).",
                job.pk,
                cliente.pk,
                job.anio,
            )
            self.fail(job, f"{type(exc).__name__}: {exc}")

        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    logger.warning(
                        "No se pudo cerrar el contexto IESS del job %s.",
                        job.pk,
                        exc_info=True,
                    )

            if profile_root is not None and profile_dir is not None:
                try:
                    resolved_root = profile_root.resolve()
                    resolved_profile = profile_dir.resolve()
                    if (
                        resolved_profile.parent == resolved_root
                        and resolved_profile.name.startswith("iess_rdep_")
                    ):
                        shutil.rmtree(resolved_profile, ignore_errors=True)
                except Exception:
                    logger.warning(
                        "No se pudo limpiar el perfil temporal IESS del job %s.",
                        job.pk,
                        exc_info=True,
                    )

    def esperar_ajax_formulario(self, page, accion):
        """Confirma las respuestas JSF/RichFaces antes de seguir manipulando el DOM."""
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
                    f"El IESS respondió HTTP {respuesta.status} durante la actualización."
                )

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

    def consultar_y_descargar(self, page, job, cliente):
        """Consulta planillas consolidadas del año fiscal enero-diciembre."""
        alcance = page.locator("#consultaPlanillasForm\\:comboAlcance")
        if alcance.count() != 1:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_sin_selector_alcance"
            )
            raise RuntimeError(
                "No se identificó el selector Alcance de Consulta. "
                f"Diagnóstico: {diagnostico}"
            )

        opciones = alcance.locator("option").all_text_contents()
        opcion_consolidado = next(
            (
                texto.strip()
                for texto in opciones
                if texto.strip().casefold() == "consolidado"
            ),
            None,
        )
        if not opcion_consolidado:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_sin_opcion_consolidado"
            )
            raise RuntimeError(
                "El selector Alcance no ofrece la opción Consolidado. "
                f"Opciones detectadas: {opciones}. Diagnóstico: {diagnostico}"
            )

        self.update_job(job, "Configurando alcance Consolidado en el IESS.")
        self.esperar_ajax_formulario(
            page,
            lambda: alcance.select_option(label=opcion_consolidado),
        )

        alcance = page.locator("#consultaPlanillasForm\\:comboAlcance")
        seleccionado = alcance.locator("option:checked").inner_text().strip()
        if seleccionado.casefold() != "consolidado":
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_alcance_no_confirmado"
            )
            raise RuntimeError(
                "El IESS no conservó el alcance Consolidado. "
                f"Valor detectado: {seleccionado!r}. Diagnóstico: {diagnostico}"
            )

        # RDEP usa el ejercicio fiscal calendario, no el ciclo diciembre-noviembre
        # del Décimo Tercero.
        periodo_desde = f"{job.anio}-01"
        periodo_hasta = f"{job.anio}-12"

        desde_selector = "#consultaPlanillasForm\\:calendarioDesde"
        hasta_selector = "#consultaPlanillasForm\\:calendarioHasta"
        desde = page.locator(desde_selector)
        hasta = page.locator(hasta_selector)
        if desde.count() != 1 or hasta.count() != 1:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_sin_periodo"
            )
            raise RuntimeError(
                "No se identificaron los campos Desde/Hasta del periodo. "
                f"Diagnóstico: {diagnostico}"
            )

        self.update_job(
            job,
            f"Configurando periodo fiscal {job.anio}: enero a diciembre.",
        )
        for selector, valor in (
            (desde_selector, periodo_desde),
            (hasta_selector, periodo_hasta),
        ):
            campo = page.locator(selector)
            campo.wait_for(state="visible", timeout=10000)
            campo.click()
            campo.press("Control+A")
            campo.press_sequentially(valor, delay=90)
            campo.press("Tab")
            page.wait_for_timeout(250)

        desde = page.locator(desde_selector)
        hasta = page.locator(hasta_selector)
        valores_periodo = (desde.input_value().strip(), hasta.input_value().strip())
        if valores_periodo != (periodo_desde, periodo_hasta):
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_periodos_no_guardados"
            )
            raise RuntimeError(
                "El IESS no conservó el periodo escrito mediante teclado. "
                f"Valores detectados: {valores_periodo}. Diagnóstico: {diagnostico}"
            )

        datos_formulario = page.locator("#consultaPlanillasForm").evaluate(
            """form => {
                const data = new FormData(form);
                return Array.from(data.entries()).map(([name, value]) => ({
                    name, value: String(value)
                }));
            }"""
        )
        nombres_desde = [
            item["name"] for item in datos_formulario
            if item["value"] == periodo_desde
        ]
        nombres_hasta = [
            item["name"] for item in datos_formulario
            if item["value"] == periodo_hasta
        ]
        if not nombres_desde or not nombres_hasta:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_fechas_fuera_formdata"
            )
            raise RuntimeError(
                "Las fechas aparecen en pantalla, pero no pertenecen al formulario enviado. "
                f"Desde={nombres_desde}, Hasta={nombres_hasta}. Diagnóstico: {diagnostico}"
            )

        aceptar = page.locator("#consultaPlanillasForm\\:btnConsultar")
        if aceptar.count() != 1:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_sin_aceptar"
            )
            raise RuntimeError(
                "No se identificó el botón de consulta consolidada. "
                f"Diagnóstico: {diagnostico}"
            )

        self.update_job(job, f"Enviando consulta de planillas consolidadas {job.anio} al IESS.")
        self.esperar_ajax_formulario(page, lambda: aceptar.click())

        excel = None
        ultimo_estado = ""
        self.update_job(job, "El IESS está generando el Excel de planillas.")
        for intento in range(90):
            candidatos = page.get_by_role("link", name="XLS")
            if not candidatos.count():
                candidatos = page.locator("a, button").filter(has_text="XLS")
            if not candidatos.count():
                candidatos = page.locator("a").filter(
                    has=page.locator(
                        "img[alt*='XLS'], img[src*='xls'], img[title*='XLS']"
                    )
                )
            if candidatos.count():
                excel = candidatos.first
                break

            try:
                ultimo_estado = page.locator("body").inner_text(timeout=3000)[-2500:]
            except Exception:
                pass

            if intento and intento % 10 == 0:
                self.update_job(
                    job,
                    f"Esperando el Excel del IESS ({intento}/90 segundos).",
                )
            page.wait_for_timeout(1000)

        if excel is None:
            diagnostico = self.capture_page_diagnostics(
                page, cliente, job, "consolidado_sin_excel"
            )
            raise RuntimeError(
                "El IESS no mostró el control Excel/XLS tras esperar 90 segundos. "
                f"Último contenido visible: {ultimo_estado[-700:]}. "
                f"Diagnóstico: {diagnostico}"
            )

        with page.expect_download(timeout=60000) as descarga:
            excel.click()

        archivo = descarga.value
        return self.guardar_descarga(archivo, job, cliente)

    def guardar_descarga(self, descarga, job, cliente):
        extension = Path(descarga.suggested_filename or "").suffix.lower()
        if extension not in {".xls", ".xlsx"}:
            raise RuntimeError(
                "El IESS no entregó un Excel .xls o .xlsx; "
                f"nombre recibido: {descarga.suggested_filename!r}."
            )

        folder = (
            data_root()
            / str(cliente.ruccedcli).strip()
            / "anexos"
            / "rdep"
            / str(job.anio)
        )
        folder.mkdir(parents=True, exist_ok=True)

        nombre = f"IESS_RDEP_PLANILLAS__{job.anio}{extension}"
        destination = folder / nombre
        temporal = folder / f".{nombre}.{uuid.uuid4().hex}.part"

        try:
            descarga.save_as(str(temporal))
            if not temporal.is_file() or temporal.stat().st_size < 100:
                raise RuntimeError("El Excel descargado está vacío o incompleto.")

            firma = temporal.read_bytes()[:8]
            firma_xls = b"\\xd0\\xcf\\x11\\xe0\\xa1\\xb1\\x1a\\xe1"
            if extension == ".xlsx" and firma[:2] != b"PK":
                raise RuntimeError("El archivo .xlsx no tiene una firma ZIP válida.")
            if extension == ".xls" and firma != firma_xls:
                raise RuntimeError("El archivo .xls no tiene una firma OLE válida.")

            # Comprobar que el archivo no solo tenga una firma binaria válida,
            # sino que también pueda abrirse y contenga al menos una hoja legible.
            resumen_hojas = []
            if extension == ".xls":
                import xlrd

                libro = xlrd.open_workbook(filename=str(temporal), on_demand=True)
                try:
                    for nombre_hoja in libro.sheet_names():
                        hoja = libro.sheet_by_name(nombre_hoja)
                        resumen_hojas.append(
                            (nombre_hoja, hoja.nrows, hoja.ncols)
                        )
                finally:
                    libro.release_resources()
            else:
                from openpyxl import load_workbook

                libro = load_workbook(
                    filename=str(temporal),
                    read_only=True,
                    data_only=True,
                )
                try:
                    for hoja in libro.worksheets:
                        resumen_hojas.append(
                            (hoja.title, hoja.max_row or 0, hoja.max_column or 0)
                        )
                finally:
                    libro.close()

            if not resumen_hojas:
                raise RuntimeError("El Excel descargado no contiene hojas.")
            if not any(filas > 0 and columnas > 0 for _, filas, columnas in resumen_hojas):
                raise RuntimeError(
                    "El Excel descargado no contiene ninguna hoja con celdas."
                )

            temporal.replace(destination)
        finally:
            temporal.unlink(missing_ok=True)

        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        relative = (
            Path(str(cliente.ruccedcli).strip())
            / "anexos"
            / "rdep"
            / str(job.anio)
            / nombre
        ).as_posix()

        logger.info(
            "Excel RDEP guardado y abierto correctamente | job=%s | archivo=%s "
            "| bytes=%s | hojas=%s | sha256=%s",
            job.pk,
            destination,
            destination.stat().st_size,
            resumen_hojas,
            digest,
        )
        return {
            "relative": relative,
            "nombre": nombre,
            "extension": extension,
            "tamano": destination.stat().st_size,
            "sha256": digest,
        }

    def capture_page_diagnostics(self, page, cliente, job, label):
        folder = (
            data_root()
            / str(cliente.ruccedcli).strip()
            / "anexos"
            / "rdep"
            / str(job.anio)
            / "diagnostico_iess"
        )
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{label}_job_{job.pk}"
        html_path = folder / f"{stem}.html"
        screenshot_path = folder / f"{stem}.png"
        controls_path = folder / f"{stem}_controles.txt"

        html_path.write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(screenshot_path), full_page=True)
        controles = page.locator("input, button, a, select").evaluate_all(
            """els => els.map((e, i) => ({
                index: i,
                tag: e.tagName,
                id: e.id || "",
                name: e.getAttribute("name") || "",
                type: e.getAttribute("type") || "",
                value: e.getAttribute("value") || "",
                text: (e.innerText || e.textContent || "").trim()
                    .replace(/\s+/g, " ").slice(0, 250),
                title: e.getAttribute("title") || "",
                alt: e.getAttribute("alt") || "",
                href: e.getAttribute("href") || "",
                outerHTML: e.outerHTML.slice(0, 600)
            }))"""
        )
        controls_path.write_text(
            f"URL: {page.url}\nTITULO: {page.title()}\n"
            + __import__("json").dumps(controles, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.error(
            "Diagnóstico IESS RDEP guardado | URL=%s | HTML=%s | PNG=%s | CONTROLES=%s",
            page.url,
            html_path,
            screenshot_path,
            controls_path,
        )
        return str(folder)

    def registrar_descarga_y_completar(self, job, cliente, resultado):
        if not resultado:
            raise RuntimeError("La descarga IESS no devolvió datos del archivo.")

        relative = resultado["relative"]
        Archivo.objects.update_or_create(
            ruta_relativa=relative,
            defaults={
                "cliente": cliente,
                "tipo": Archivo.Tipo.DOCUMENTO,
                "nombre_original": resultado["nombre"],
                "nombre_fisico": resultado["nombre"],
                "extension": resultado["extension"],
                "mime_type": (
                    "application/vnd.ms-excel"
                    if resultado["extension"] == ".xls"
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ),
                "tamano": resultado["tamano"],
                "sha256": resultado["sha256"],
                "creado_por": None,
                "activo": True,
            },
        )

        IessRdepJob.objects.filter(pk=job.pk).update(
            estado=IessRdepJob.Estado.COMPLETADO,
            archivo_relativo=relative,
            mensaje="Excel de planillas descargado, validado y guardado correctamente.",
            terminado_en=timezone.now(),
            heartbeat_en=timezone.now(),
            error_detalle="",
        )
        logger.info(
            "Job RDEP completado | job=%s | cliente=%s | año=%s | archivo=%s",
            job.pk,
            cliente.pk,
            job.anio,
            relative,
        )

    def fail(self, job, message):
        IessRdepJob.objects.filter(pk=job.pk).update(
            estado=IessRdepJob.Estado.ERROR,
            mensaje="La consulta IESS RDEP terminó con error.",
            error_detalle=str(message)[:4000],
            terminado_en=timezone.now(),
            heartbeat_en=timezone.now(),
        )
        logger.error("Job IESS RDEP %s: %s", job.pk, message)
