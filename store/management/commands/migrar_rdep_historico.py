"""Copia carpetas históricas RDEP completas al almacenamiento organizado por RUC.

La simulación es el comportamiento predeterminado. El origen nunca se elimina.
"""
from __future__ import annotations

import csv
import hashlib
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from pypdf import PdfReader

from store.models import Cliente
from store.services.archivos.storage import data_root


YEAR_RE = re.compile(r"^RDEP\s*(20\d{2})$", re.IGNORECASE)
RUC_RE = re.compile(r"\bR\s*\.?\s*U\s*\.?\s*C\s*\.?\s*[:\-]?\s*(\d{13})\b", re.IGNORECASE)
VALID_RUC_RE = re.compile(r"^\d{13}$")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rucs_xml(path: Path) -> set[str]:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, ValueError):
        return set()
    result = set()
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1].casefold() == "numruc":
            value = (node.text or "").strip()
            if VALID_RUC_RE.fullmatch(value):
                result.add(value)
    return result


def rucs_pdf(path: Path) -> set[str]:
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return set()
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return set()
    return set(RUC_RE.findall(text))


def identificar_ruc(folder: Path) -> tuple[str | None, str, str]:
    xmls = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.casefold() == ".xml")
    xml_values = set()
    for path in xmls:
        xml_values.update(rucs_xml(path))
    if len(xml_values) == 1:
        return next(iter(xml_values)), "XML", ""
    if len(xml_values) > 1:
        return None, "XML", f"RUC contradictorios en XML: {', '.join(sorted(xml_values))}"

    pdfs = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.casefold() == ".pdf")
    pdf_values = set()
    for path in pdfs:
        pdf_values.update(rucs_pdf(path))
    if len(pdf_values) == 1:
        return next(iter(pdf_values)), "PDF", ""
    if len(pdf_values) > 1:
        return None, "PDF", f"RUC contradictorios en PDF: {', '.join(sorted(pdf_values))}"
    if xmls:
        return None, "XML/PDF", "No se pudo extraer numRuc de XML ni un RUC legible de PDF."
    return None, "PDF", "No se encontró RUC legible. Los PDF escaneados requieren OCR."


class Command(BaseCommand):
    help = "Copia carpetas históricas RDEP completas a RUC/anexos/rdep/año."

    def add_arguments(self, parser):
        parser.add_argument("--origen", required=True, help="Carpeta que contiene RDEP 2019, RDEP 2020, etc.")
        parser.add_argument("--ejecutar", action="store_true", help="Ejecuta la copia; sin esto solo simula.")
        parser.add_argument("--desde", type=int, default=2019)
        parser.add_argument("--hasta", type=int, default=2025)
        parser.add_argument("--reporte", default="", help="Ruta del CSV de resultados.")

    def handle(self, *args, **opts):
        source_root = Path(opts["origen"]).expanduser()
        if not source_root.is_dir():
            raise CommandError(f"No existe la carpeta de origen: {source_root}")
        if opts["desde"] > opts["hasta"]:
            raise CommandError("--desde no puede ser mayor que --hasta.")

        root = data_root().resolve()
        source_resolved = source_root.resolve()
        if source_resolved == root or root in source_resolved.parents:
            raise CommandError("El origen no puede estar dentro de TOTALCOUNTS_DATA_ROOT.")

        report = Path(opts["reporte"]) if opts["reporte"] else Path("logs/migracion_rdep_historico.csv")
        report.parent.mkdir(parents=True, exist_ok=True)
        years = []
        for path in sorted(source_root.iterdir()):
            match = YEAR_RE.fullmatch(path.name.strip()) if path.is_dir() else None
            if match and opts["desde"] <= int(match.group(1)) <= opts["hasta"]:
                years.append((int(match.group(1)), path))
        if not years:
            raise CommandError("No se encontraron carpetas RDEP dentro del rango indicado.")

        rows = []
        folders_seen = folders_ready = folders_skipped = copied = identical = conflicts = 0
        for year, year_folder in years:
            for client_folder in sorted(p for p in year_folder.iterdir() if p.is_dir() and not p.is_symlink()):
                folders_seen += 1
                ruc, method, error = identificar_ruc(client_folder)
                if not ruc:
                    folders_skipped += 1
                    rows.append(self.row(year, client_folder, "", method, "", "", "SIN_IDENTIFICAR", error))
                    continue
                if not Cliente.objects.filter(ruccedcli=ruc).exists():
                    folders_skipped += 1
                    rows.append(self.row(year, client_folder, ruc, method, "", "", "CLIENTE_NO_EXISTE",
                                         "El RUC no existe en la tabla Cliente."))
                    continue

                files = sorted(p for p in client_folder.rglob("*") if p.is_file() and not p.is_symlink())
                destination = root / ruc / "anexos" / "rdep" / str(year)
                plan, collision = [], []
                for source in files:
                    relative = source.relative_to(client_folder)
                    # Algunas carpetas antiguas contienen una subcarpeta cuyo nombre
                    # es el RUC detectado. Esa carpeta es solo un contenedor: se
                    # integran sus archivos en la carpeta anual del cliente para que
                    # el módulo RDEP actual pueda listarlos directamente.
                    if relative.parts and relative.parts[0] == ruc:
                        relative = Path(*relative.parts[1:])
                    if not relative.parts:
                        continue
                    target = destination / relative
                    if target.exists():
                        try:
                            same = target.is_file() and source.stat().st_size == target.stat().st_size and sha256(source) == sha256(target)
                        except OSError:
                            same = False
                        if same:
                            plan.append((source, target, "EXISTE_IDENTICO"))
                        else:
                            collision.append((source, target))
                    else:
                        plan.append((source, target, "PLANIFICADO"))

                if collision:
                    folders_skipped += 1
                    conflicts += len(collision)
                    for source, target in collision:
                        rows.append(self.row(year, client_folder, ruc, method,
                                             str(source.relative_to(client_folder)), str(target), "CONFLICTO",
                                             "Existe un archivo diferente con el mismo nombre; se omitió la carpeta completa."))
                    continue

                folders_ready += 1
                for source, target, status in plan:
                    detail = ""
                    if status == "EXISTE_IDENTICO":
                        identical += 1
                    elif opts["ejecutar"]:
                        try:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(source, target)
                            if source.stat().st_size != target.stat().st_size or sha256(source) != sha256(target):
                                target.unlink(missing_ok=True)
                                raise OSError("La verificación SHA-256 posterior a la copia falló.")
                            status = "COPIADO"
                            copied += 1
                        except OSError as exc:
                            status, detail = "ERROR_COPIA", str(exc)
                    rows.append(self.row(year, client_folder, ruc, method,
                                         str(source.relative_to(client_folder)), str(target), status, detail))

                if not files:
                    rows.append(self.row(year, client_folder, ruc, method, "", str(destination),
                                         "CARPETA_VACIA", "No contiene archivos."))

        fields = ["anio", "carpeta_origen", "ruc", "metodo_identificacion", "archivo", "destino", "estado", "detalle"]
        with report.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)

        label = "MIGRACIÓN" if opts["ejecutar"] else "SIMULACIÓN"
        self.stdout.write(self.style.SUCCESS(f"{label} RDEP finalizada."))
        self.stdout.write(f"Carpetas revisadas: {folders_seen}")
        self.stdout.write(f"Carpetas listas/sin conflictos: {folders_ready}")
        self.stdout.write(f"Carpetas omitidas: {folders_skipped}")
        self.stdout.write(f"Archivos copiados: {copied}")
        self.stdout.write(f"Archivos idénticos existentes: {identical}")
        self.stdout.write(f"Conflictos: {conflicts}")
        self.stdout.write(f"CSV: {report.resolve()}")
        if not opts["ejecutar"]:
            self.stdout.write(self.style.WARNING("No se modificó ningún archivo. Agrega --ejecutar para copiar."))
        else:
            self.stdout.write("Los archivos originales permanecen intactos.")

    @staticmethod
    def row(year, folder, ruc, method, filename, destination, status, detail):
        return {
            "anio": year, "carpeta_origen": str(folder), "ruc": ruc,
            "metodo_identificacion": method, "archivo": filename,
            "destino": destination, "estado": status, "detalle": detail,
        }
