"""Generador y validador del XML RDEP con el XSD publicado por el SRI."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from lxml import etree

from .campos import EMPLOYEE_XML_ORDER, MONEY_XML_ORDER


XSD_PATH = Path(__file__).parent / "schemas" / "RDEP_2023.xsd"
_NAME_RE = re.compile(r"^[A-Za-z ]{2,100}$")
_ID_RE = re.compile(r"^[0-9A-Za-z]{3,13}$")


def _text(value, field):
    result = str(value if value is not None else "").strip()
    if not result:
        raise ValueError(f"El campo {field} es obligatorio.")
    return result


def _decimal(value, field):
    try:
        number = Decimal(str(value if value not in (None, "") else "0").replace(",", "."))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"El campo {field} no contiene un número válido.")
    if not number.is_finite() or number < 0:
        raise ValueError(f"El campo {field} debe ser un valor positivo o cero.")
    return format(number.quantize(Decimal("0.01")), ".2f")


def _schema():
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    schema_doc = etree.parse(str(XSD_PATH), parser)
    return etree.XMLSchema(schema_doc)


def generar_xml_rdep(ruc, anio, trabajadores, tipo_empleador="PRIVADO_MIXTO", ente_seg_social="IESS"):
    """Construye el documento y lo valida contra el XSD local del SRI."""
    ruc = str(ruc).strip()
    if not re.fullmatch(r"\d{13}", ruc):
        raise ValueError("El RUC del empleador debe contener exactamente 13 dígitos.")
    try:
        anio = int(anio)
    except (ValueError, TypeError):
        raise ValueError("El ejercicio fiscal no es válido.")
    if anio < 2004 or anio > 2100:
        raise ValueError("El ejercicio fiscal debe ser igual o posterior a 2004.")

    if tipo_empleador not in {"PRIVADO_MIXTO", "PUBLICO"}:
        raise ValueError("Tipo de empleador no admitido por el esquema RDEP.")
    if ente_seg_social not in {"IESS", "ISSFA_ISSPOL"}:
        raise ValueError("Ente de seguridad social no admitido por el esquema RDEP.")
    if not trabajadores:
        raise ValueError("No existen trabajadores para generar el RDEP.")

    root = etree.Element("rdep")
    etree.SubElement(root, "numRuc").text = ruc
    etree.SubElement(root, "anio").text = str(anio)
    etree.SubElement(root, "tipoEmpleador").text = tipo_empleador
    etree.SubElement(root, "enteSegSocial").text = ente_seg_social
    section = etree.SubElement(root, "retRelDep")

    vistos = set()
    for trabajador in trabajadores:
        data = dict(getattr(trabajador, "datos", trabajador))
        empleado = etree.SubElement(etree.SubElement(section, "datRetRelDep"), "empleado")
        for field in EMPLOYEE_XML_ORDER:
            value = data.get(field)
            if field == "idDiscap" and not str(value or "").strip():
                continue
            if value in (None, ""):
                if field in {"enfcatastro", "numCargRebGastPers", "idDiscap"}:
                    continue
                raise ValueError(f"Trabajador {data.get('idRet', '?')}: falta {field}.")
            if field == "numCargRebGastPers":
                try:
                    value = str(int(value))
                except (TypeError, ValueError):
                    raise ValueError("numCargRebGastPers debe ser un entero.")
            elif field == "porcentajeDiscap":
                try:
                    value = str(int(value))
                except (TypeError, ValueError):
                    raise ValueError("porcentajeDiscap debe ser un entero.")
            else:
                value = str(value).strip()
            if field in {"apellidoTrab", "nombreTrab"} and not _NAME_RE.fullmatch(value):
                raise ValueError(
                    f"{field}: use únicamente letras latinas sin tildes y espacios (2 a 100 caracteres)."
                )
            if field in {"idRet", "idDiscap"} and not _ID_RE.fullmatch(value):
                raise ValueError(f"{field}: identificación inválida.")
            etree.SubElement(empleado, field).text = value

        ident = str(data.get("idRet", "")).strip()
        tipo = str(data.get("tipIdRet", "")).strip()
        key = (ident, tipo)
        if key in vistos:
            raise ValueError(f"Identificación duplicada en el XML: {ident} ({tipo}).")
        vistos.add(key)

        record = empleado.getparent()
        for field in MONEY_XML_ORDER:
            value = data.get(field)
            if value in (None, ""):
                # Los campos opcionales pueden omitirse en XSD.
                if field in {"deducEduca", "deducArtycult", "deduccionTurismo"}:
                    continue
                raise ValueError(f"Trabajador {ident}: falta el campo monetario {field}.")
            if field == "sisSalNet":
                try:
                    value = str(int(value))
                except (TypeError, ValueError):
                    raise ValueError("sisSalNet debe ser 1 o 2.")
            else:
                value = _decimal(value, field)
            etree.SubElement(record, field).text = value

    xml_bytes = etree.tostring(
        root,
        xml_declaration=True,
        encoding="ISO-8859-1",
        standalone=True,
        pretty_print=True,
    )
    validar_xml_rdep(xml_bytes)
    return xml_bytes


def validar_xml_rdep(xml_bytes):
    """Lanza ValueError con el detalle del XSD si el documento no es válido."""
    schema = _schema()
    try:
        document = etree.fromstring(xml_bytes, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"El XML no está bien formado: {exc}") from exc
    if not schema.validate(document):
        detalles = "; ".join(str(error) for error in schema.error_log)
        raise ValueError(f"El XML no cumple el esquema RDEP del SRI: {detalles}")
    return True
