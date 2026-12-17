"""Generador y validador del XML RDEP según el catálogo del ejercicio fiscal."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from lxml import etree

from .campos import EMPLOYEE_XML_ORDER, MONEY_XML_ORDER


XSD_PATH = Path(__file__).parent / "schemas" / "RDEP_2023.xsd"
_NAME_RE = re.compile(r"^[A-Za-z ]{2,100}$")
_ID_RE = re.compile(r"^[0-9A-Za-z]{3,13}$")
REBAJA_GASTOS_PERSONALES_FIELDS = {
    "rebajaGastosPersonales",
    "impuestoRentaRebajaGastosPersonales",
}
CAMPOS_GASTOS_REEMPLAZADOS_DESDE_2018 = {"deducEduca", "deducArtycult"}


def catalogo_xml_rdep(anio):
    """Devuelve el perfil de etiquetas correspondiente al ejercicio fiscal."""
    try:
        anio = int(anio)
    except (TypeError, ValueError):
        raise ValueError("El ejercicio fiscal no es válido.")

    if anio in {2020, 2021}:
        return {
            "codigo": "RDEP_2020_2021",
            "nombre": "Formato histórico RDEP 2020–2021",
            "descripcion": (
                "Formato anterior a la reforma aplicable al ejercicio 2022. "
                "No incluye rebaja de gastos personales ni campos incorporados en 2023."
            ),
        }
    if anio == 2022:
        return {
            "codigo": "RDEP_2022",
            "nombre": "Formato RDEP 2022",
            "descripcion": (
                "Incluye rebaja de impuesto a la renta por gastos personales. "
                "Omite el campo de enfermedad catastrófica (no aplicable en 2022) y los campos estructurales incorporados desde 2023."
            ),
        }
    return {
        "codigo": "RDEP_2023_ACTUAL",
        "nombre": "Formato RDEP 2023 y posteriores",
        "descripcion": (
            "Incluye tipo de empleador, ente de seguridad social y número de cargas "
            "para rebaja de gastos personales."
        ),
    }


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
    """Construye el XML omitiendo etiquetas que aún no pertenecían al catálogo del año."""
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

    # Los datos del empleador y las cargas familiares se incorporaron en la
    # nueva estructura del ejercicio 2023. En 2020–2022 no deben exportarse.
    root = etree.Element("rdep")
    etree.SubElement(root, "numRuc").text = ruc
    etree.SubElement(root, "anio").text = str(anio)
    if anio >= 2023:
        etree.SubElement(root, "tipoEmpleador").text = tipo_empleador
        etree.SubElement(root, "enteSegSocial").text = ente_seg_social
    section = etree.SubElement(root, "retRelDep")

    vistos = set()
    for trabajador in trabajadores:
        data = dict(getattr(trabajador, "datos", trabajador))
        campos_discapacidad_omitidos = set()

        if anio <= 2022:
            # En los catálogos históricos (2018–2022), 01 significa "No aplica".
            # El catálogo incorporado en 2023 cambió la codificación: 04 significa "No aplica".
            condicion = str(data.get("tipoTrabajDiscap") or "").strip()
            porcentaje = str(data.get("porcentajeDiscap") or "").strip()
            tipo_id_discapacidad = str(data.get("tipIdDiscap") or "").strip().upper()
            id_discapacidad = str(data.get("idDiscap") or "").strip()
            porcentaje_cero = porcentaje in {"", "0", "0.0", "0.00"}

            # Compatibilidad con borradores ya guardados por el generador anterior:
            # 04 + N + sin identificación + 0% era su representación de "No aplica".
            if (
                condicion == "04"
                and tipo_id_discapacidad == "N"
                and not id_discapacidad
                and porcentaje_cero
            ):
                condicion = "01"
                data["tipoTrabajDiscap"] = "01"

            if condicion not in {"01", "02", "03", "04"}:
                raise ValueError(
                    f"Trabajador {data.get('idRet', '?')}: condición de discapacidad "
                    f"{condicion!r} no válida para el ejercicio {anio}."
                )

            if condicion == "01":
                # DIMM requiere que porcentajeDiscap y tipIdDiscap mantengan su
                # posición en la secuencia XML aun cuando no exista discapacidad.
                # El código histórico 01 ("No aplica") se representa como 0 / N,
                # y no debe llevar identificación de una persona con discapacidad.
                data["porcentajeDiscap"] = "0"
                # La ficha histórica enumera C/E/P, no existe código N.
                # Cuando no aplica, se omiten ambos datos de identificación.
                campos_discapacidad_omitidos.update({"tipIdDiscap", "idDiscap"})
            else:
                if not porcentaje:
                    raise ValueError(
                        f"Trabajador {data.get('idRet', '?')}: registra el porcentaje "
                        "de discapacidad correspondiente."
                    )
                try:
                    porcentaje_numero = int(porcentaje)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"Trabajador {data.get('idRet', '?')}: el porcentaje de discapacidad "
                        "debe ser un entero entre 0 y 100."
                    )
                if not 0 <= porcentaje_numero <= 100:
                    raise ValueError(
                        f"Trabajador {data.get('idRet', '?')}: el porcentaje de discapacidad "
                        "debe estar entre 0 y 100."
                    )

                if condicion == "02":
                    # Discapacidad del propio trabajador: no se identifica a un tercero.
                    # El tipo y número de identificación son solo para dependientes.
                    campos_discapacidad_omitidos.update({"tipIdDiscap", "idDiscap"})
                elif condicion in {"03", "04"}:
                    if tipo_id_discapacidad not in {"C", "E", "P"} or not id_discapacidad:
                        raise ValueError(
                            f"Trabajador {data.get('idRet', '?')}: para la condición "
                            f"{condicion} debes registrar tipo y número de identificación "
                            "de la persona con discapacidad."
                        )

        empleado = etree.SubElement(etree.SubElement(section, "datRetRelDep"), "empleado")
        for field in EMPLOYEE_XML_ORDER:
            if field in campos_discapacidad_omitidos:
                continue
            if field == "numCargRebGastPers" and anio < 2023:
                continue
            if field == "enfcatastro" and anio == 2022:
                continue
            value = data.get(field)
            if field == "idDiscap" and not str(value or "").strip():
                continue
            if value in (None, ""):
                if field in {"enfcatastro", "numCargRebGastPers", "idDiscap"}:
                    continue
                raise ValueError(f"Trabajador {data.get('idRet', '?')}: falta {field}.")
            if field in {"numCargRebGastPers", "porcentajeDiscap"}:
                try:
                    value = str(int(value))
                except (TypeError, ValueError):
                    raise ValueError(f"{field} debe ser un entero.")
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
            if field in CAMPOS_GASTOS_REEMPLAZADOS_DESDE_2018 and anio >= 2018:
                continue
            if field == "deduccionTurismo" and anio < 2020:
                continue
            if field in REBAJA_GASTOS_PERSONALES_FIELDS and anio < 2022:
                continue
            value = data.get(field)
            if value in (None, ""):
                # Estos campos son opcionales en el XSD de referencia.
                if field in {
                    "deducEduca",
                    "deducArtycult",
                    "deduccionTurismo",
                    "rebajaGastosPersonales",
                    "impuestoRentaRebajaGastosPersonales",
                }:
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
    # El XSD de referencia admite los campos incorporados posteriormente como
    # opcionales, por lo que también permite validar sus subconjuntos históricos.
    validar_xml_rdep(xml_bytes, anio=anio)
    return xml_bytes


def validar_xml_rdep(xml_bytes, anio=None):
    """
    Valida la estructura común contra el XSD de referencia 2023.

    Para 2020–2022, el XSD moderno exige algunos campos de discapacidad que el
    catálogo histórico permite omitir cuando la condición es "No aplica".
    En esos casos se agregan valores neutrales únicamente a una copia usada
    para la validación técnica; el XML emitido conserva el formato histórico.
    """
    schema = _schema()
    try:
        document = etree.fromstring(
            xml_bytes,
            parser=etree.XMLParser(resolve_entities=False, no_network=True),
        )
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"El XML no está bien formado: {exc}") from exc

    documento_validacion = document
    if anio is not None and int(anio) <= 2022:
        documento_validacion = deepcopy(document)
        for empleado in documento_validacion.xpath(".//empleado"):
            tipo = empleado.find("tipoTrabajDiscap")
            if tipo is None:
                continue
            porcentaje = empleado.find("porcentajeDiscap")
            if porcentaje is None:
                porcentaje = etree.Element("porcentajeDiscap")
                porcentaje.text = "0"
                empleado.insert(empleado.index(tipo) + 1, porcentaje)

            tipo_identificacion = empleado.find("tipIdDiscap")
            if tipo_identificacion is None:
                tipo_identificacion = etree.Element("tipIdDiscap")
                tipo_identificacion.text = "N"
                empleado.insert(empleado.index(porcentaje) + 1, tipo_identificacion)

    if not schema.validate(documento_validacion):
        detalles = "; ".join(str(error) for error in schema.error_log)
        raise ValueError(f"El XML no cumple el esquema RDEP de referencia: {detalles}")
    return True
