"""Extracción de valores individuales desde formularios PDF del Ministerio del Trabajo."""

from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
import re

from pypdf import PdfReader


AMOUNT_RE = re.compile(
    r"(?<!\\d)(?:\\d{1,3}(?:\\.\\d{3})+|\\d+),\\d{2,4}(?!\\d)"
)
ROW_RE = re.compile(r"^\\s*\\d{1,3}\\s+(?P<ident>\\d{10})\\b(?P<rest>.*)$")
FORM_RE = re.compile(r"FORMULARIO\\s*N[°ºO]?\\s*([A-Z]{2}\\d+)", re.IGNORECASE)
RUC_RE = re.compile(r"R\\.?\\s*U\\.?\\s*C\\.?\\s*:\\s*(\\d{13})", re.IGNORECASE)
PERIOD_RE = re.compile(
    r"Per[ií]odo\\s+Reportado\\s*:\\s*([0-9/\\s-]{15,50})",
    re.IGNORECASE,
)
TOTAL_RE = re.compile(r"Total\\s+General", re.IGNORECASE)

FORM_TYPES = {
    "DT": {
        "tipo": "DECIMO_TERCERO",
        "campo": "decimTer",
        "label": "Décimo tercero",
    },
    "DC": {
        "tipo": "DECIMO_CUARTO",
        "campo": "decimCuar",
        "label": "Décimo cuarto",
    },
    "UT": {
        "tipo": "UTILIDADES",
        "campo": "partUtil",
        "label": "Utilidades",
    },
}


def _decimal_ecuatoriano(value):
    try:
        number = Decimal(str(value).replace(".", "").replace(",", "."))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Importe no válido en el PDF: {value!r}.") from exc
    if not number.is_finite() or number < 0:
        raise ValueError(f"Importe negativo o no válido en el PDF: {value!r}.")
    return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _periodo(text):
    match = PERIOD_RE.search(text)
    if not match:
        raise ValueError("No se encontró el campo 'Período Reportado' en el PDF.")
    compact = re.sub(r"\\s+", "", match.group(1))
    dates = re.fullmatch(r"(\\d{2}/\\d{2}/\\d{4})-(\\d{2}/\\d{2}/\\d{4})", compact)
    if not dates:
        raise ValueError(f"No se pudo interpretar el período reportado: {match.group(1)!r}.")
    try:
        return (
            datetime.strptime(dates.group(1), "%d/%m/%Y").date(),
            datetime.strptime(dates.group(2), "%d/%m/%Y").date(),
        )
    except ValueError as exc:
        raise ValueError("El PDF contiene fechas de período no válidas.") from exc


def parsear_documento_rdep_pdf(pdf_bytes):
    """Reconoce DT/DC/UT, valida RUC/estado y extrae el valor final declarado por cédula."""
    if not isinstance(pdf_bytes, (bytes, bytearray)) or not bytes(pdf_bytes).startswith(b"%PDF"):
        raise ValueError("El archivo cargado no tiene una cabecera PDF válida.")
    if len(pdf_bytes) > 20 * 1024 * 1024:
        raise ValueError("El PDF supera el límite de 20 MB.")

    try:
        reader = PdfReader(BytesIO(bytes(pdf_bytes)))
        if reader.is_encrypted:
            raise ValueError("El PDF está protegido con contraseña. Cárgalo sin protección.")
        if len(reader.pages) > 40:
            raise ValueError("El PDF supera el límite de 40 páginas.")
        pages = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"No se pudo leer el PDF: {exc}") from exc

    text = "\\n".join(pages).replace("\\u00a0", " ")
    form_match = FORM_RE.search(text)
    ruc_match = RUC_RE.search(text)
    if not form_match:
        raise ValueError("No se encontró el número de formulario DT, DC o UT.")
    if not ruc_match:
        raise ValueError("No se pudo identificar el RUC del empleador en el PDF.")

    formulario = form_match.group(1).upper()
    prefijo = formulario[:2]
    tipo = FORM_TYPES.get(prefijo)
    if not tipo:
        raise ValueError(f"El formulario {formulario} no corresponde a DT, DC o UT.")

    estado_match = re.search(r"Estado\\s+Actual\\s*:\\s*([A-Z])", text, re.IGNORECASE)
    if not estado_match or estado_match.group(1).upper() != "R":
        estado = estado_match.group(1).upper() if estado_match else "NO IDENTIFICADO"
        raise ValueError(
            f"El formulario {formulario} no está en estado Registrado (estado detectado: {estado})."
        )
    if not re.search(r"Proceso\\s+Registrado", text, re.IGNORECASE):
        raise ValueError(f"El formulario {formulario} no contiene la constancia 'Proceso Registrado'.")

    periodo_desde, periodo_hasta = _periodo(text)
    filas = []
    vistos = set()
    for pagina, page_text in enumerate(pages, start=1):
        for line in page_text.splitlines():
            row_match = ROW_RE.match(line)
            if not row_match:
                continue
            identificacion = row_match.group("ident")
            if identificacion in vistos:
                raise ValueError(
                    f"La cédula {identificacion} aparece más de una vez en el formulario. "
                    "Revisa manualmente el PDF antes de importarlo."
                )
            importes = AMOUNT_RE.findall(line)
            if not importes:
                raise ValueError(
                    f"No se pudo extraer el importe de la fila con cédula {identificacion}."
                )
            importe = _decimal_ecuatoriano(importes[-1])
            resto = row_match.group("rest")
            ocupacion = re.search(r"\\b\\d{13}\\b", resto)
            nombre_pdf = (resto[:ocupacion.start()] if ocupacion else resto).strip(" \\t-")
            filas.append({
                "identificacion": identificacion,
                "nombre_pdf": re.sub(r"\\s+", " ", nombre_pdf).strip(),
                "importe": format(importe, ".2f"),
                "pagina": pagina,
            })
            vistos.add(identificacion)

    if not filas:
        raise ValueError(
            "No se encontraron filas de trabajadores. El PDF podría ser escaneado o tener un formato distinto."
        )

    total_general = None
    for line in text.splitlines():
        if TOTAL_RE.search(line):
            importes = AMOUNT_RE.findall(line)
            if importes:
                total_general = _decimal_ecuatoriano(importes[-1])
    if total_general is None:
        raise ValueError("No se encontró el Total General declarado en el PDF.")

    total_extraido = sum(
        (_decimal_ecuatoriano(fila["importe"]) for fila in filas),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if abs(total_extraido - total_general) > Decimal("0.02"):
        raise ValueError(
            f"El total de las filas ({total_extraido:.2f}) no coincide con el Total General "
            f"del formulario ({total_general:.2f}). No se aplicaron valores."
        )

    return {
        "tipo_documento": tipo["tipo"],
        "campo_xml": tipo["campo"],
        "descripcion": tipo["label"],
        "numero_formulario": formulario,
        "ruc_declarado": ruc_match.group(1),
        "periodo_desde": periodo_desde,
        "periodo_hasta": periodo_hasta,
        "total_general": total_general,
        "total_extraido": total_extraido,
        "total_registros": len(filas),
        "filas": filas,
        "estado_formulario": "R",
    }
