#!/usr/bin/env python
"""Ejecutor independiente de la auditoría/migración histórica RDEP.

Ejecutar desde la raíz de TtCWeb:
    poetry run python scripts/migrar_rdep_historico.py --origen "\\\\server\\\\TOTAL\\\\Archivos\\\\Anexos Relacion de Dependencia"

La primera ejecución solo audita y genera CSV. Para copiar:
    poetry run python scripts/migrar_rdep_historico.py --origen "\\\\server\\\\TOTAL\\\\Archivos\\\\Anexos Relacion de Dependencia" --ejecutar

Este archivo es un punto de entrada independiente; reutiliza el comando Django
para mantener una sola implementación de las reglas de identificación y copia.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audita o copia todas las carpetas históricas RDEP al almacenamiento de cada cliente."
    )
    parser.add_argument("--origen", required=True, help="Carpeta raíz con subcarpetas RDEP 2019, RDEP 2020, etc.")
    parser.add_argument("--ejecutar", action="store_true", help="Copia los archivos. Sin esta opción solo audita.")
    parser.add_argument("--desde", type=int, default=2019, help="Primer año a revisar (predeterminado: 2019).")
    parser.add_argument("--hasta", type=int, default=2025, help="Último año a revisar (predeterminado: 2025).")
    parser.add_argument("--reporte", default="", help="Ruta CSV del informe de auditoría.")
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "totalweb.settings")
    import django

    django.setup()

    from django.core.management import call_command

    command_args = {
        "origen": args.origen,
        "ejecutar": args.ejecutar,
        "desde": args.desde,
        "hasta": args.hasta,
    }
    if args.reporte:
        command_args["reporte"] = args.reporte

    call_command("migrar_rdep_historico", **command_args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
