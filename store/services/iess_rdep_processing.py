"""Importación, revisión y emisión del anexo RDEP.

La importación reproduce la lectura del formulario VB6 FrmRDEP:
columna C = identificación, D = nombre, E = tipo de trabajador,
F = sueldo, G = días y I = aporte. Se consolida por identificación.

Los campos que el Excel IESS no contiene se precargan en cero o con
valores sugeridos y deben ser revisados por el responsable antes de emitir.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from io import BytesIO

CENT = Decimal("0.01")
CERO = Decimal("0.00")

MONEY_FIELDS = (
    "suelSal",
    "sobSuelComRemu",
    "partUtil",
    "intGrabGen",
    "impRentEmpl",
    "decimTer",
    "decimCuar",
    "fondoReserva",
    "salarioDigno",
    "otrosIngRenGrav",
    "ingGravConEsteEmpl",
    "apoPerIess",
    "aporPerIessConOtrosEmpls",
    "deducVivienda",
    "deducSalud",
    "deducEducartcult",
    "deducAliement",
    "deducVestim",
    "deduccionTurismo",
    "exoDiscap",
    "exoTerEd",
    "basImp",
    "impRentCaus",
    "rebajaGastosPersonales",
    "impuestoRentaRebajaGastosPersonales",
    "valRetAsuOtrosEmpls",
    "valImpAsuEsteEmpl",
    "valRet",
)

TEXT_DEFAULTS = {
    "estab": "001",
    "residenciaTrab": "01",
    "paisResidencia": "593",
    "aplicaConvenio": "NA",
    "benGalpg": "NO",
    "enfcatastro": "NO",
    "numCargRebGastPers": "0",
    "tipoTrabajDiscap": "01",
    "porcentajeDiscap": "0",
    "sisSalNet": "1",
    "tipIdDiscap": "C",
    "idDiscap": "",
}

XML_EMPLOYEE_FIELDS = (
    ("benGalpg", "benGalpg"),
    ("enfcatastro", "enfcatastro"),
    ("numCargRebGastPers", "numCargRebGastPers"),
    ("tipo_identificacion", "tipIdRet"),
    ("identificacion", "idRet"),
    ("apellidos", "apellidoTrab"),
    ("nombres", "nombreTrab"),
    ("estab", "estab"),
    ("residenciaTrab", "residenciaTrab"),
    ("paisResidencia", "paisResidencia"),
    ("aplicaConvenio", "aplicaConvenio"),
    ("tipoTrabajDiscap", "tipoTrabajDiscap"),
    ("porcentajeDiscap", "porcentajeDiscap"),
)

XML_MONEY_FIELDS = (
    ("suelSal", "suelSal"),
    ("sobSuelComRemu", "sobSuelComRemu"),
    ("partUtil", "partUtil"),
    ("intGrabGen", "intGrabGen"),
    ("impRentEmpl", "impRentEmpl"),
    ("decimTer", "decimTer"),
    ("decimCuar", "decimCuar"),
    ("fondoReserva", "fondoReserva"),
    ("salarioDigno", "salarioDigno"),
    ("otrosIngRenGrav", "otrosIngRenGrav"),
    ("ingGravConEsteEmpl", "ingGravConEsteEmpl"),
    ("sisSalNet", "sisSalNet"),
    ("apoPerIess", "apoPerIess"),
    ("aporPerIessConOtrosEmpls", "aporPerIessConOtrosEmpls"),
    ("deducVivienda", "deducVivienda"),
    ("deducSalud", "deducSalud"),
    ("deducEducartcult", "deducEducartcult"),
    ("deducAliement", "deducAliement"),
    ("deducVestim", "deducVestim"),
    ("deduccionTurismo", "deduccionTurismo"),
    ("exoDiscap", "exoDiscap"),
    ("exoTerEd", "exoTerEd"),
    ("basImp", "basImp"),
    ("impRentCaus", "impRentCaus"),
    ("rebajaGastosPersonales", "rebajaGastosPersonales"),
    (
        "impuestoRentaRebajaGastosPersonales",
        "impuestoRentaRebajaGastosPersonales",
    ),
    ("valRetAsuOtrosEmpls", "valRetAsuOtrosEmpls"),
    ("valImpAsuEsteEmpl", "valImpAsuEsteEmpl"),
    ("valRet", "valRet"),
)

FIELD_LABELS = {
    "benGalpg": "Beneficio provincia de Galápagos",
    "enfcatastro": "Trabajador o carga con enfermedad catastrófica",
    "numCargRebGastPers": "Número de cargas familiares para gastos personales",
    "estab": "Código de establecimiento",
    "residenciaTrab": "Residencia del trabajador",
    "paisResidencia": "País de residencia",
    "aplicaConvenio": "Convenio de doble imposición",
    "tipoTrabajDiscap": "Condición respecto a discapacidad",
    "porcentajeDiscap": "Porcentaje de discapacidad",
    "tipIdDiscap": "Tipo de identificación de persona con discapacidad",
    "idDiscap": "Identificación de persona con discapacidad",
    "suelSal": "Sueldos y salarios",
    "sobSuelComRemu": "Sobresueldos y comisiones",
    "partUtil": "Participación de utilidades",
    "intGrabGen": "Ingresos gravados con otros empleadores",
    "impRentEmpl": "Impuesto a la renta asumido por este empleador",
    "decimTer": "Décimo tercer sueldo",
    "decimCuar": "Décimo cuarto sueldo",
    "fondoReserva": "Fondo de reserva",
    "salarioDigno": "Compensación salario digno",
    "otrosIngRenGrav": "Otros ingresos en relación de dependencia no gravados",
    "ingGravConEsteEmpl": "Ingresos gravados con este empleador",
    "sisSalNet": "Sistema de salario neto",
    "apoPerIess": "Aporte personal IESS con este empleador",
    "aporPerIessConOtrosEmpls": "Aporte personal IESS con otros empleadores",
    "deducVivienda": "Gastos personales: vivienda",
    "deducSalud": "Gastos personales: salud",
    "deducEducartcult": "Gastos personales: educación, arte y cultura",
    "deducAliement": "Gastos personales: alimentación",
    "deducVestim": "Gastos personales: vestimenta",
    "deduccionTurismo": "Gastos personales: turismo",
    "exoDiscap": "Exoneración por discapacidad",
    "exoTerEd": "Exoneración por tercera edad",
    "basImp": "Base imponible gravada",
    "impRentCaus": "Impuesto a la renta causado",
    "rebajaGastosPersonales": "Rebaja por gastos personales",
    "impuestoRentaRebajaGastosPersonales": "Impuesto a la renta después de rebaja",
    "valRetAsuOtrosEmpls": "Impuesto retenido/asumido por otros empleadores",
    "valImpAsuEsteEmpl": "Impuesto asumido por este empleador",
    "valRet": "Impuesto retenido al trabajador por este empleador",
}

CHOICES = {
    "benGalpg": (("NO", "No"), ("SI", "Sí")),
    "enfcatastro": (("NO", "No"), ("SI", "Sí")),
    "numCargRebGastPers": tuple((str(i), str(i)) for i in range(6)),
    "residenciaTrab": (("01", "Residente local"), ("02", "Residente en el exterior")),
    "aplicaConvenio": (("NA", "No aplica"), ("NO", "Sin convenio"), ("SI", "Con convenio")),
    "tipoTrabajDiscap": (
        ("01", "No aplica"),
        ("02", "Trabajador con discapacidad"),
        ("03", "Sustituto de persona con discapacidad"),
        ("04", "Cónyuge, pareja o hijo con discapacidad bajo su cuidado (hasta 2023)"),
    ),
    "tipIdDiscap": (("C", "Cédula"), ("E", "Identificación exterior"), ("P", "Pasaporte")),
    "sisSalNet": (("1", "Sin sistema de salario neto"), ("2", "Con sistema de salario neto")),
}

def decimal_value(value):
    if value is None or value == "":
        return CERO
    if isinstance(value, Decimal):
        result = value
    else:
        text = str(value).strip().replace("$", "").replace(" ", "")
        if not text:
            return CERO
        if "," in text and "." in text:
            # Admite formato español 1.234,56 y formato anglosajón 1,234.56.
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif "," in text:
            text = text.replace(",", ".")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Valor monetario no válido: {value}") from exc
    if not result.is_finite():
        raise ValueError(f"El valor monetario no es finito: {value}")
    if result < 0:
        raise ValueError(f"El valor monetario no puede ser negativo: {value}")
    if result != result.quantize(CENT):
        raise ValueError(f"El valor monetario admite máximo dos decimales: {value}")
    if result >= Decimal("10000000000"):
        raise ValueError(f"El valor monetario supera el máximo de 10 enteros: {value}")
    return result.quantize(CENT, rounding=ROUND_HALF_UP)


def money_text(value):
    return f"{decimal_value(value):.2f}"


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _identification(value):
    text = _cell_text(value)
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if text.isdigit() and len(text) in (9, 12):
        text = text.zfill(10 if len(text) == 9 else 13)
    return text.upper()


def _ascii_name(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("ñ", "n").replace("Ñ", "N")
    text = re.sub(r"[^A-Za-z ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().upper()


def _split_name(value):
    clean = _ascii_name(value)
    parts = clean.split()
    if len(parts) >= 3:
        return " ".join(parts[:2]), " ".join(parts[2:])
    if len(parts) == 2:
        return parts[0], parts[1]
    return clean, ""


def _read_sheet_rows(path):
    suffix = Path(path).suffix.lower()
    if suffix == ".xls":
        import xlrd

        book = xlrd.open_workbook(str(path), on_demand=True)
        try:
            sheet = book.sheet_by_index(0)
            for index in range(2, sheet.nrows):
                yield index + 1, [sheet.cell_value(index, col) for col in range(sheet.ncols)]
        finally:
            book.release_resources()
    elif suffix == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = book.worksheets[0]
            for index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                if index >= 3:
                    yield index, list(row)
        finally:
            book.close()
    else:
        raise ValueError("El archivo de planillas debe ser XLS o XLSX.")


def importar_planilla_iess(path, ruc_empleador, anio):
    """Lee la estructura de planillas consolidadas que consumía FrmRDEP.frm."""
    agrupados = {}
    filas_leidas = 0
    filas_ignoradas = 0
    for numero_fila, row in _read_sheet_rows(path):
        if len(row) < 9:
            filas_ignoradas += 1
            continue
        identificacion = _identification(row[2])
        if not identificacion:
            continue
        nombre = _cell_text(row[3])
        categoria = _ascii_name(row[4])
        sueldo = decimal_value(row[5])
        dias = decimal_value(row[6])
        aporte = decimal_value(row[8])
        if sueldo < 0 or dias < 0 or aporte < 0:
            raise ValueError(f"La fila {numero_fila} contiene valores negativos.")
        filas_leidas += 1
        actual = agrupados.setdefault(
            identificacion,
            {
                "identificacion": identificacion,
                "nombre_original": nombre,
                "sueldo": CERO,
                "dias": CERO,
                "aporte": CERO,
                "artesania": False,
                "filas": [],
            },
        )
        actual["sueldo"] += sueldo
        actual["dias"] += dias
        actual["aporte"] += aporte
        actual["artesania"] = actual["artesania"] or (
            "OPERARIOS Y APRENDICES DE ARTESANIA" in categoria
        )
        actual["filas"].append(numero_fila)
        if not actual["nombre_original"] and nombre:
            actual["nombre_original"] = nombre

    if not agrupados:
        raise ValueError(
            "No se encontraron trabajadores. El formato esperado inicia en la fila 3 "
            "y utiliza la columna C para la identificación."
        )

    empleados = []
    identificacion_empleador = str(ruc_empleador or "").strip()
    propietario_id = identificacion_empleador[:10]
    for orden, item in enumerate(agrupados.values(), start=1):
        apellidos, nombres = _split_name(item["nombre_original"])
        identificacion = item["identificacion"]
        if len(identificacion) == 10:
            tipo_id = "C"
        elif len(identificacion) == 13:
            # La ficha vigente utiliza E para identificación tributaria exterior.
            # Se deja advertencia para confirmar casos de identificaciones de 13 dígitos.
            tipo_id = "E"
        else:
            tipo_id = "P"

        salario = item["sueldo"].quantize(CENT, rounding=ROUND_HALF_UP)
        aporte = item["aporte"].quantize(CENT, rounding=ROUND_HALF_UP)
        es_propietario = bool(propietario_id and identificacion == propietario_id)
        decimo_tercero = (
            CERO if es_propietario or item["artesania"]
            else (salario / Decimal("12")).quantize(CENT, rounding=ROUND_HALF_UP)
        )
        fondo_reserva = (
            CERO if es_propietario or item["artesania"]
            else (salario * Decimal("0.0833")).quantize(CENT, rounding=ROUND_HALF_UP)
        )
        ingreso_gravado = salario
        base_imponible = max(CERO, ingreso_gravado - aporte).quantize(
            CENT, rounding=ROUND_HALF_UP
        )

        datos = dict(TEXT_DEFAULTS)
        datos.update({field: "0.00" for field in MONEY_FIELDS})
        datos.update({
            "suelSal": money_text(salario),
            "decimTer": money_text(decimo_tercero),
            "fondoReserva": money_text(fondo_reserva),
            "ingGravConEsteEmpl": money_text(ingreso_gravado),
            "apoPerIess": money_text(aporte),
            "basImp": money_text(base_imponible),
            "diasIess": money_text(item["dias"]),
        })
        advertencias = [
            "Revisar apellidos y nombres; la separación automática utiliza los dos primeros términos como apellidos.",
            "Décimo cuarto queda en 0.00 y debe completarse según región, días reconocidos y el dato efectivamente pagado.",
            "Los gastos personales, cargas familiares, discapacidad, residencia, beneficio Galápagos e impuesto a la renta no constan en el Excel IESS y deben revisarse.",
            "La base imponible es una sugerencia inicial (ingreso gravado menos aporte personal); confirmar según el ejercicio declarado.",
            "Verificar el código de establecimiento y la residencia del trabajador antes de marcarlo como revisado.",
        ]
        if len(identificacion) == 13:
            advertencias.append(
                "Identificación de 13 dígitos clasificada provisionalmente como E; confirmar si corresponde a identificación tributaria extranjera."
            )
        if item["artesania"]:
            advertencias.append(
                "Trabajador identificado en categoría artesanal: revisar décimos y fondo de reserva."
            )
        if es_propietario:
            advertencias.append(
                "La identificación coincide con los primeros 10 dígitos del RUC; se dejaron décimos y fondo de reserva en cero como en el proceso anterior."
            )

        empleados.append({
            "orden": orden,
            "tipo_identificacion": tipo_id,
            "identificacion": identificacion,
            "apellidos": apellidos,
            "nombres": nombres,
            "datos": datos,
            "filas_origen": item["filas"],
            "observaciones": advertencias,
        })

    return empleados, {
        "filas_leidas": filas_leidas,
        "filas_ignoradas": filas_ignoradas,
        "trabajadores_unicos": len(empleados),
        "filas_consolidadas": filas_leidas - len(empleados),
        "formato": Path(path).suffix.lower(),
    }


def total_gastos_personales(datos):
    keys = (
        "deducVivienda", "deducSalud", "deducEducartcult",
        "deducAliement", "deducVestim", "deduccionTurismo",
    )
    return sum((decimal_value(datos.get(key)) for key in keys), CERO).quantize(CENT)


def validar_empleado(empleado):
    errores = []
    if empleado.tipo_identificacion not in {"C", "E", "P"}:
        errores.append("Tipo de identificación debe ser C, E o P.")
    identificacion = str(empleado.identificacion or "").strip().upper()
    if not 3 <= len(identificacion) <= 13 or not re.fullmatch(r"[A-Z0-9]+", identificacion):
        errores.append("Identificación debe tener entre 3 y 13 caracteres alfanuméricos.")
    if empleado.tipo_identificacion == "C" and (
        len(identificacion) != 10 or not identificacion.isdigit()
    ):
        errores.append("La cédula debe tener 10 dígitos.")

    for label, value in (("Apellidos", empleado.apellidos), ("Nombres", empleado.nombres)):
        raw_name = str(value or "").strip()
        clean = _ascii_name(raw_name)
        if len(clean) < 2 or len(clean) > 100:
            errores.append(f"{label}: ingresa entre 2 y 100 letras.")
        if not re.fullmatch(r"[A-Za-z ]+", raw_name) or "  " in raw_name or "ñ" in raw_name.lower():
            errores.append(f"{label}: usa solo letras sin tildes, ñ, símbolos ni espacios dobles.")

    datos = empleado.datos or {}
    if not re.fullmatch(r"\d{3}", str(datos.get("estab", ""))):
        errores.append("El código de establecimiento debe tener 3 dígitos.")

    residencia = datos.get("residenciaTrab")
    pais = str(datos.get("paisResidencia", ""))
    convenio = datos.get("aplicaConvenio")
    if residencia not in {"01", "02"}:
        errores.append("Selecciona la residencia del trabajador.")
    if not re.fullmatch(r"\d{3}", pais):
        errores.append("El país de residencia debe tener un código de 3 dígitos.")
    elif residencia == "01" and pais != "593":
        errores.append("Para residencia local, el país debe ser Ecuador (593).")
    elif residencia == "02" and pais == "593":
        errores.append("Para residencia en el exterior, selecciona el código del país extranjero.")
    if convenio not in {"NA", "NO", "SI"}:
        errores.append("Selecciona si aplica convenio de doble imposición.")
    elif residencia == "01" and convenio != "NA":
        errores.append("Para residencia local, el convenio de doble imposición debe ser NA.")
    elif residencia == "02" and convenio == "NA":
        errores.append("Para residencia en el exterior, indica SI o NO en convenio de doble imposición.")

    if datos.get("benGalpg") not in {"NO", "SI"}:
        errores.append("Selecciona el beneficio de Galápagos.")
    if datos.get("enfcatastro") not in {"NO", "SI"}:
        errores.append("Selecciona la condición de enfermedad catastrófica.")
    if datos.get("numCargRebGastPers") not in {"0", "1", "2", "3", "4", "5"}:
        errores.append("El número de cargas familiares debe estar entre 0 y 5.")

    anio = getattr(getattr(empleado, "declaracion", None), "anio", None)
    condiciones_discapacidad = {"01", "02", "03"}
    if anio is not None and int(anio) <= 2023:
        condiciones_discapacidad.add("04")
    condicion = datos.get("tipoTrabajDiscap")
    if condicion not in condiciones_discapacidad:
        errores.append("La condición de discapacidad debe corresponder al catálogo aplicable al ejercicio fiscal.")

    porcentaje = Decimal("0")
    try:
        porcentaje = Decimal(str(datos.get("porcentajeDiscap", "0")))
        if not porcentaje.is_finite():
            errores.append("El porcentaje de discapacidad debe ser un número finito.")
            porcentaje = Decimal("0")
        elif porcentaje < 0 or porcentaje > 100:
            errores.append("El porcentaje de discapacidad debe estar entre 0 y 100.")
    except (InvalidOperation, TypeError, ValueError):
        errores.append("El porcentaje de discapacidad no es válido.")
        porcentaje = Decimal("0")

    if condicion == "01" and porcentaje != 0:
        errores.append("La condición sin discapacidad debe registrar porcentaje 0.")
    if condicion in {"02", "03", "04"}:
        if porcentaje <= 0:
            errores.append("Registra el porcentaje de discapacidad de la persona correspondiente.")
        if datos.get("tipIdDiscap") not in {"C", "E", "P"}:
            errores.append("Selecciona el tipo de identificación de la persona con discapacidad o a quien representa.")
        identificacion_discapacidad = str(datos.get("idDiscap", "")).strip().upper()
        if not 3 <= len(identificacion_discapacidad) <= 13 or not re.fullmatch(
            r"[A-Z0-9]+", identificacion_discapacidad
        ):
            errores.append("La identificación de la persona con discapacidad debe tener entre 3 y 13 caracteres alfanuméricos.")
        elif datos.get("tipIdDiscap") == "C" and (
            len(identificacion_discapacidad) != 10
            or not identificacion_discapacidad.isdigit()
        ):
            errores.append("La cédula de la persona con discapacidad debe tener 10 dígitos.")

    if anio == 2022 and datos.get("enfcatastro") == "SI":
        errores.append("La condición de enfermedad catastrófica no aplica para el ejercicio 2022.")
    if anio is not None and int(anio) < 2020:
        try:
            if decimal_value(datos.get("deduccionTurismo", "0")) != CERO:
                errores.append("La deducción por turismo no aplica para ejercicios anteriores a 2020.")
        except ValueError:
            pass

    if datos.get("sisSalNet") not in {"1", "2"}:
        errores.append("Selecciona el sistema de salario neto.")

    for field in MONEY_FIELDS:
        try:
            value = decimal_value(datos.get(field, "0"))
            if value < 0:
                errores.append(f"{FIELD_LABELS.get(field, field)} no puede ser negativo.")
        except ValueError:
            errores.append(f"{FIELD_LABELS.get(field, field)} no contiene un valor numérico válido.")

    try:
        total = total_gastos_personales(datos)
        if total >= Decimal("10000000000"):
            errores.append("El total de gastos personales supera el máximo permitido.")
    except ValueError:
        errores.append("Los gastos personales contienen valores no válidos.")

    return errores

def _append_text(parent, tag, value):
    ET.SubElement(parent, tag).text = str(value if value is not None else "")


def generar_xml_rdep(declaracion, empleados):
    """Construye el XML con los nombres y jerarquía del esquema RDEP actual."""
    root = ET.Element("rdep")
    _append_text(root, "numRuc", declaracion.cliente_id)
    _append_text(root, "anio", declaracion.anio)
    _append_text(root, "tipoEmpleador", declaracion.tipo_empleador)
    _append_text(root, "enteSegSocial", declaracion.ente_seg_social)
    contenedor = ET.SubElement(root, "retRelDep")

    for empleado in empleados:
        datos = empleado.datos or {}
        registro = ET.SubElement(contenedor, "datRetRelDep")
        empleado_xml = ET.SubElement(registro, "empleado")

        for key, tag in XML_EMPLOYEE_FIELDS:
            value = (
                empleado.tipo_identificacion if key == "tipo_identificacion"
                else empleado.identificacion if key == "identificacion"
                else empleado.apellidos if key == "apellidos"
                else empleado.nombres if key == "nombres"
                else datos.get(key, "")
            )
            _append_text(empleado_xml, tag, value)

        if datos.get("tipoTrabajDiscap") in {"02", "03", "04"}:
            _append_text(empleado_xml, "tipIdDiscap", datos.get("tipIdDiscap", "C"))
            _append_text(empleado_xml, "idDiscap", datos.get("idDiscap", ""))

        for key, tag in XML_MONEY_FIELDS:
            value = datos.get(key, "1" if key == "sisSalNet" else "0.00")
            _append_text(registro, tag, value if key == "sisSalNet" else money_text(value))

    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(
        root,
        encoding="ISO-8859-1",
        xml_declaration=True,
    )
    return xml_bytes


def empaquetar_xml_rdep(xml_bytes, nombre_xml):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as paquete:
        paquete.writestr(nombre_xml, xml_bytes)
    return buffer.getvalue()
