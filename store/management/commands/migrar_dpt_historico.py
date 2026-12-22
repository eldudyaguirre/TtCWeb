from __future__ import annotations

import csv
import hashlib
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from store.models import Cliente
from store.services.archivos.storage import data_root


class Command(BaseCommand):
    help = "Migra declaraciones patrimoniales históricas XML/ZIP por identificación y año."

    def add_arguments(self, parser):
        parser.add_argument("--origen", required=True)
        parser.add_argument("--ejecutar", action="store_true")
        parser.add_argument("--desde", type=int, default=2000)
        parser.add_argument("--hasta", type=int, default=2100)
        parser.add_argument("--reporte", default="logs/migracion_dpt_historico.csv")

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _leer_xml(path: Path) -> tuple[str, str, int]:
        # ElementTree respeta la codificación declarada por el XML.
        root = ET.parse(path).getroot()
        if root.tag != "decPat":
            raise ValueError("La raíz XML no es decPat.")
        identificacion = (root.findtext("numIdent") or "").strip()
        tipo_ident = (root.findtext("tipoIdent") or "").strip().upper()
        anio_texto = (root.findtext("anio") or "").strip()
        if not identificacion.isdigit() or len(identificacion) not in (10, 13):
            raise ValueError(f"Identificación inválida: {identificacion!r}.")
        if tipo_ident not in {"C", "R"}:
            raise ValueError(f"tipoIdent no reconocido: {tipo_ident!r}.")
        if (tipo_ident == "C" and len(identificacion) != 10) or (
            tipo_ident == "R" and len(identificacion) != 13
        ):
            raise ValueError("La longitud de numIdent no coincide con tipoIdent.")
        anio = int(anio_texto)
        if not 2000 <= anio <= 2100:
            raise ValueError(f"Año inválido: {anio}.")
        return identificacion, tipo_ident, anio

    def handle(self, *args, **options):
        origen = Path(options["origen"]).expanduser()
        if not origen.is_dir():
            raise CommandError(f"No existe la carpeta de origen: {origen}")

        destino_raiz = data_root()
        ejecutar = options["ejecutar"]
        desde, hasta = options["desde"], options["hasta"]
        if desde > hasta:
            raise CommandError("--desde no puede ser mayor que --hasta.")

        reporte = Path(options["reporte"])
        if not reporte.is_absolute():
            reporte = Path.cwd() / reporte
        reporte.parent.mkdir(parents=True, exist_ok=True)

        # Detectar todos los XML, incluso si están dentro de carpetas con nombres
        # de clientes. El año oficial procede del contenido del XML, no de la carpeta.
        xmls = sorted(origen.rglob("*.xml"))
        if not xmls:
            raise CommandError(f"No se encontraron XML en {origen}")

        filas = []
        declaraciones = {}
        omitidas = 0
        copiados = 0
        identicos = 0
        conflictos = 0
        listos = 0
        clientes_a_crear = set()
        clientes_creados = 0

        for xml in xmls:
            try:
                identificacion, tipo_ident, anio = self._leer_xml(xml)
            except Exception as exc:
                omitidas += 1
                filas.append({
                    "identificacion": "", "tipo_ident": "", "anio": "",
                    "archivo_origen": str(xml), "archivo_destino": "",
                    "estado": "XML_INVALIDO", "detalle": str(exc),
                })
                continue

            if not desde <= anio <= hasta:
                omitidas += 1
                filas.append({
                    "identificacion": identificacion, "tipo_ident": tipo_ident,
                    "anio": anio, "archivo_origen": str(xml), "archivo_destino": "",
                    "estado": "FUERA_DE_RANGO",
                    "detalle": f"El año {anio} no está entre {desde} y {hasta}.",
                })
                continue

            cliente_existe = Cliente.objects.filter(ruccedcli=str(identificacion)).exists()
            nombre_declarante = (ET.parse(xml).getroot().findtext("nombre") or "").strip()

            if not cliente_existe:
                clientes_a_crear.add((identificacion, nombre_declarante))

            clave = (identificacion, anio)
            if clave in declaraciones:
                conflictos += 1
                filas.append({
                    "identificacion": identificacion, "tipo_ident": tipo_ident,
                    "anio": anio, "archivo_origen": str(xml), "archivo_destino": "",
                    "estado": "DECLARACION_DUPLICADA",
                    "detalle": f"Ya existe otro XML para esta identificación y año: {declaraciones[clave]}",
                })
                continue
            declaraciones[clave] = str(xml)

            destino = destino_raiz / identificacion / "anexos" / "dpt" / str(anio)
            zip_origen = xml.with_suffix(".zip")
            fuentes = [xml]
            if zip_origen.is_file():
                fuentes.append(zip_origen)

            # Prevalidar la declaración completa antes de copiar cualquiera de sus archivos.
            preconflicto = None
            for fuente in fuentes:
                destino_archivo = destino / fuente.name
                if destino_archivo.exists() and self._sha256(destino_archivo) != self._sha256(fuente):
                    preconflicto = f"El destino ya existe con contenido diferente: {destino_archivo}"
                    break
            if preconflicto:
                conflictos += 1
                filas.append({
                    "identificacion": identificacion, "tipo_ident": tipo_ident,
                    "anio": anio, "archivo_origen": str(xml), "archivo_destino": str(destino),
                    "estado": "CONFLICTO_DESTINO", "detalle": preconflicto,
                })
                continue

            listos += 1
            if not cliente_existe:
                estado_cliente = "CLIENTE_A_CREAR" if not ejecutar else "CLIENTE_CREADO"
                detalle_cliente = (
                    "Se creará el cliente con el nombre del XML; inactivo, sin acceso y saldo cero."
                )
                filas.append({
                    "identificacion": identificacion, "tipo_ident": tipo_ident,
                    "anio": anio, "archivo_origen": str(xml),
                    "archivo_destino": str(destino), "estado": estado_cliente,
                    "detalle": detalle_cliente,
                })
                if ejecutar:
                    with transaction.atomic():
                        _, creado = Cliente.objects.get_or_create(
                            ruccedcli=str(identificacion),
                            defaults={
                                "nomclient": nombre_declarante,
                                "activo": False,
                                "acceso_ttcweb": False,
                                "salcuenta": 0,
                            },
                        )
                    if creado:
                        clientes_creados += 1

            for fuente in fuentes:
                destino_archivo = destino / fuente.name
                if destino_archivo.exists():
                    identicos += 1
                    estado = "EXISTE_IDENTICO"
                elif ejecutar:
                    destino.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fuente, destino_archivo)
                    if self._sha256(fuente) != self._sha256(destino_archivo):
                        destino_archivo.unlink(missing_ok=True)
                        raise CommandError(f"Falló la verificación SHA-256: {destino_archivo}")
                    copiados += 1
                    estado = "COPIADO"
                else:
                    estado = "PLANIFICADO"
                filas.append({
                    "identificacion": identificacion, "tipo_ident": tipo_ident,
                    "anio": anio, "archivo_origen": str(fuente),
                    "archivo_destino": str(destino_archivo), "estado": estado,
                    "detalle": "" if zip_origen.is_file() else "No existe ZIP con el mismo nombre base; se procesa el XML disponible.",
                })

        campos = [
            "identificacion", "tipo_ident", "anio", "archivo_origen",
            "archivo_destino", "estado", "detalle",
        ]
        with reporte.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=campos)
            writer.writeheader()
            writer.writerows(filas)

        self.stdout.write(self.style.SUCCESS(
            f"\n{'MIGRACIÓN' if ejecutar else 'SIMULACIÓN'} DPT finalizada.\n"
            f"XML revisados: {len(xmls)}\n"
            f"Declaraciones listas: {listos}\n"
            f"Clientes nuevos creados: {clientes_creados}\n"
            f"Clientes nuevos previstos: {len(clientes_a_crear) if not ejecutar else 0}\n"
            f"Archivos copiados: {copiados}\n"
            f"Archivos idénticos existentes: {identicos}\n"
            f"Conflictos: {conflictos}\n"
            f"Registros omitidos: {omitidas}\n"
            f"CSV: {reporte}"
        ))
        if not ejecutar:
            self.stdout.write("No se modificó ningún archivo. Agrega --ejecutar para copiar.")
        else:
            self.stdout.write("Los archivos originales permanecen intactos.")
