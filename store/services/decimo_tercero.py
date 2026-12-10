"""Procesamiento del Décimo Tercero a partir de los reportes del IESS."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
import csv
import re
import unicodedata

from openpyxl import load_workbook

CSV_HEADERS = [
    "Cédula (Ejm.:0502366503)",
    "Nombres",
    "Apellidos",
    "Genero (Masculino=M ó Femenino=F)",
    "Ocupación",
    "Total_ganado (Ejm.:1000.56)",
    "Días laborados (360 días equivalen a un año)",
    "Tipo de Deposito(Pago Directo=P,Acreditación en Cuenta=A,Retencion Pago Directo=RP,Retencion Acreditación en Cuenta=RA)",
    "Solo si el trabajador posee JORNADA PARCIAL PERMANENTE ponga una X",
    "DETERMINE EN HORAS LA JORNADA PARCIAL PERMANENTE SEMANAL ESTIPULADO EN EL CONTRATO",
    "Solo si su trabajador posee algun tipo de discapacidad ponga una X",
    "Ingrese el valor retenido",
    "SOLO SI SU TRABAJADOR MENSUALIZA EL PAGO DE LA DECIMOTERCERA REMUNERACIÓN PONGA UNA X",
]
JORNADA_PARCIAL = "16-CTTO TIEMPO Y/O JORNADA PARCIAL"
CONSTRUCCION_MENSUALIZA = "35-TRABAJADORES DE LA CONSTRUCCION"
RELACION_EXCLUIDA_DECIMO = "14-OPERARIOS Y APRENDICES DE ARTESANIA - CT"
ACTIVIDAD_EXCLUIDA_DECIMO = "GERENTE"


def _actividad_excluida_decimo(value):
    """Identifica las formas de gerente que no deben integrar el listado del décimo."""
    actividad = re.sub(r"\s+", " ", _normalizar_nombre(value)).strip().upper()
    return actividad in {
        ACTIVIDAD_EXCLUIDA_DECIMO,
        "GERENTE / AFINES",
        "109-GERENTE ADMINISTRADOR SIN RELACION DE DEPENDENCIA",
    }


def _open_workbook(upload):
    name = (getattr(upload, "name", "") or "").lower()
    content = upload.read()
    upload.seek(0)
    if name.endswith(".xlsx") or content[:2] == b"PK":
        wb = load_workbook(BytesIO(content), data_only=True, read_only=True)
        return wb
    if name.endswith(".xls") or content[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        try:
            import xlrd
        except ImportError as exc:
            raise ValueError("Para leer archivos .xls instala la dependencia xlrd. También puedes guardar el archivo como .xlsx.") from exc
        book = xlrd.open_workbook(file_contents=content)
        return _XlsBookAdapter(book)
    raise ValueError("Formato no válido. Sube un archivo Excel .xls o .xlsx.")


class _XlsSheetAdapter:
    def __init__(self, sheet):
        self.sheet = sheet
        self.title = sheet.name
        self.max_row = sheet.nrows
        self.max_column = sheet.ncols

    def iter_rows(self, min_row=1, values_only=True):
        for row_idx in range(min_row - 1, self.max_row):
            yield tuple(self.sheet.cell_value(row_idx, col) for col in range(self.max_column))


class _XlsBookAdapter:
    def __init__(self, book):
        self.sheets = [_XlsSheetAdapter(book.sheet_by_index(i)) for i in range(book.nsheets)]

    @property
    def active(self):
        return self.sheets[0]

    def close(self):
        pass


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _normalizar_nombre(value):
    """Quita tildes y diacríticos para el formato de carga del Ministerio."""
    texto = _text(value)
    return "".join(
        caracter
        for caracter in unicodedata.normalize("NFKD", texto)
        if not unicodedata.combining(caracter)
    )


def _decimal(value, label):
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"Valor numérico inválido en {label}: {value!r}")


def _header_map(rows, required, file_label):
    for row_index, row in enumerate(rows):
        headers = [_text(value).casefold() for value in row]
        if all(any(req.casefold() == header for header in headers) for req in required):
            return row_index, {header: idx for idx, header in enumerate(headers) if header}
    raise ValueError(f"No se reconocieron las columnas del archivo {file_label}.")


def _get(row, mapping, name):
    idx = mapping.get(name.casefold())
    return row[idx] if idx is not None and idx < len(row) else None


def _cedula(value):
    value = _text(value)
    if value.endswith(".0"):
        value = value[:-2]
    # En algunas descargas IESS Excel guarda la cédula como número y elimina
    # el cero inicial; se recupera el formato ecuatoriano de 10 dígitos.
    if value.isdigit() and len(value) < 10:
        value = value.zfill(10)
    return value


def _period(value):
    text = _text(value)
    match = re.fullmatch(r"(\d{4})-(\d{1,2})", text)
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    return (year, month) if 1 <= month <= 12 else None


def _split_person_name(full_name):
    """Los reportes IESS muestran apellidos antes de nombres; el ejemplo oficial usa dos nombres."""
    parts = _text(full_name).split()
    if len(parts) < 3:
        return (" ".join(parts), "")
    return " ".join(parts[-2:]), " ".join(parts[:-2])


def _truthy(value):
    if isinstance(value, bool):
        return value
    return _text(value).upper() in {"1", "S", "SI", "SÍ", "X", "TRUE", "T", "YES"}


def _sex(value):
    value = _text(value).upper()
    if value in {"M", "MASCULINO", "HOMBRE"}:
        return "M"
    if value in {"F", "FEMENINO", "MUJER"}:
        return "F"
    return ""


def _read_rows(upload, required, file_label):
    wb = _open_workbook(upload)
    try:
        sheet = wb.active
        rows = list(sheet.iter_rows(min_row=1, values_only=True))
    finally:
        wb.close()
    header_index, mapping = _header_map(rows, required, file_label)
    return rows[header_index + 1:], mapping


def obtener_cedulas_rol(rol_upload):
    """Extrae las cédulas del rol para consultar sexo y mensualización en la ficha."""
    rows, mapping = _read_rows(
        rol_upload,
        ["Nombre", "Cédula", "Actividad", "Actividad Sectorial", "Relación de Trabajo", "Forma Pago"],
        "rol actual",
    )
    cedulas = []
    for row in rows:
        cedula = _cedula(_get(row, mapping, "Cédula"))
        relacion = _text(_get(row, mapping, "Relación de Trabajo")).upper()
        actividad = _get(row, mapping, "Actividad")
        if RELACION_EXCLUIDA_DECIMO in relacion or _actividad_excluida_decimo(actividad):
            continue
        if cedula and cedula not in cedulas:
            cedulas.append(cedula)
    rol_upload.seek(0)
    return cedulas


def procesar_archivos_iess(rol_upload, consolidado_upload, anio, datos_trabajadores, ruc=None):
    """Cruza rol actual y consolidado por cédula y prepara filas del CSV oficial."""
    anio = int(anio)
    inicio = (anio - 1, 12)
    fin = (anio, 11)

    rol_rows, rol_map = _read_rows(
        rol_upload,
        ["Nombre", "Cédula", "Actividad", "Actividad Sectorial", "Relación de Trabajo", "Forma Pago"],
        "rol actual",
    )
    # El consolidado puede incluir trabajadores que estuvieron afiliados
    # durante el año pero que ya no constan en el rol vigente. Para el trámite
    # del Décimo Tercero se consideran únicamente quienes aparecen en el rol
    # actual; los registros históricos de terceros se ignoran antes de validar
    # duplicados por periodo.
    cedulas_rol_actual = {
        _cedula(_get(row, rol_map, "Cédula"))
        for row in rol_rows
        if _cedula(_get(row, rol_map, "Cédula"))
        and RELACION_EXCLUIDA_DECIMO not in _text(_get(row, rol_map, "Relación de Trabajo")).upper()
        and not _actividad_excluida_decimo(_get(row, rol_map, "Actividad"))
    }

    cons_rows, cons_map = _read_rows(
        consolidado_upload,
        ["Periodo", "Cédula", "Sueldo", "Días"],
        "consolidado de planillas",
    )

    consolidado = defaultdict(dict)
    for row in cons_rows:
        cedula = _cedula(_get(row, cons_map, "Cédula"))
        # No validar ni sumar filas de personas que no están en el rol actual.
        if not cedula or cedula not in cedulas_rol_actual:
            continue
        periodo = _period(_get(row, cons_map, "Periodo"))
        if periodo is None or not (inicio <= periodo <= fin):
            continue
        sueldo = _decimal(_get(row, cons_map, "Sueldo"), "Sueldo")
        dias = _decimal(_get(row, cons_map, "Días"), "Días")
        if periodo in consolidado[cedula]:
            raise ValueError(f"El consolidado contiene más de un registro para la cédula {cedula} en {periodo[0]}-{periodo[1]:02d}.")
        consolidado[cedula][periodo] = {"sueldo": sueldo, "dias": dias}

    filas = []
    excluidos = []
    ruc_texto = re.sub(r"\D", "", _text(ruc))
    cedula_propietario = ruc_texto[:-3] if len(ruc_texto) == 13 and ruc_texto.endswith("001") else ""
    vistos = set()
    errores = []

    for row in rol_rows:
        cedula = _cedula(_get(row, rol_map, "Cédula"))
        nombre = _text(_get(row, rol_map, "Nombre"))
        if not cedula or not nombre:
            continue
        if cedula in vistos:
            errores.append(f"La cédula {cedula} aparece más de una vez en el rol actual.")
            continue
        vistos.add(cedula)

        relacion = _text(_get(row, rol_map, "Relación de Trabajo")).upper()
        actividad = _get(row, rol_map, "Actividad")
        if RELACION_EXCLUIDA_DECIMO in relacion:
            excluidos.append({
                "cedula": cedula,
                "nombre": nombre,
                "motivo": "Relación de trabajo 14-OPERARIOS Y APRENDICES DE ARTESANIA - CT; excluido del décimo tercero",
            })
            continue
        if _actividad_excluida_decimo(actividad):
            excluidos.append({
                "cedula": cedula,
                "nombre": nombre,
                "motivo": "Actividad GERENTE; excluido del décimo tercero",
            })
            continue

        if cedula_propietario and cedula == cedula_propietario:
            excluidos.append({"cedula": cedula, "nombre": nombre, "motivo": "Propietario del RUC; excluido del décimo tercero"})
            continue

        meses = consolidado.get(cedula, {})
        if not meses:
            excluidos.append({"cedula": cedula, "nombre": nombre, "motivo": "Sin registros en el consolidado de planillas IESS"})
            continue

        info = datos_trabajadores.get(cedula, {})
        # El sexo es editable en la pantalla de revisión. Si no existe en la
        # ficha del trabajador, se conserva vacío y no se descarta el registro.
        sexo = _sex(info.get("sexo"))

        nombres, apellidos = _split_person_name(nombre)
        # El archivo de carga del Ministerio de Trabajo se prepara sin tildes ni Ñ.
        nombres = _normalizar_nombre(nombres)
        apellidos = _normalizar_nombre(apellidos)
        ocupacion = _text(_get(row, rol_map, "Actividad Sectorial"))
        relacion = _text(_get(row, rol_map, "Relación de Trabajo")).upper()
        deposito = _text(_get(row, rol_map, "Forma Pago")).upper()
        # Un valor de depósito no reconocido se deja vacío para corregirlo
        # durante la revisión; no debe impedir que aparezcan los trabajadores.
        if deposito not in {"P", "A", "RP", "RA"}:
            deposito = ""

        total_ganado = sum((item["sueldo"] for item in meses.values()), Decimal("0"))
        dias_periodo = sum((item["dias"] for item in meses.values()), Decimal("0"))
        dias_laborados = dias_periodo
        es_parcial = JORNADA_PARCIAL in relacion
        mensualiza = CONSTRUCCION_MENSUALIZA in relacion
        horas = ""
        marca_parcial = ""
        if es_parcial:
            promedio_dias = dias_periodo / Decimal(len(meses))
            horas = int((promedio_dias * Decimal(40) / Decimal(30)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            marca_parcial = "X"
            # Con los 12 períodos del ciclo anual, el trabajador parcial se
            # reporta con 360 días; la jornada se detalla en la columna de horas.
            if len(meses) == 12:
                dias_laborados = Decimal("360")

        filas.append([
            cedula, nombres, apellidos, sexo, ocupacion,
            f"{total_ganado:.2f}".rstrip("0").rstrip("."),
            str(int(dias_laborados)) if dias_laborados == dias_laborados.to_integral_value() else str(dias_laborados),
            deposito, marca_parcial, str(horas) if horas != "" else "",
            "", "", "X" if mensualiza else "",
        ])

    if errores:
        raise ValueError("No se generó el CSV. Corrige estos datos y vuelve a procesar:\n- " + "\n- ".join(errores))

    return {
        "headers": CSV_HEADERS,
        "filas": filas,
        "excluidos": excluidos,
        "incluidos": len(filas),
        "periodos": f"Diciembre {anio - 1} a noviembre {anio}",
    }


def validar_resultado_para_csv(resultado):
    """Valida los datos obligatorios únicamente al aprobar la generación del CSV."""
    filas = resultado.get("filas") or []
    errores = []
    if not filas:
        errores.append("No hay trabajadores incluidos para generar el CSV.")

    for indice, fila in enumerate(filas, start=1):
        if len(fila) < len(CSV_HEADERS):
            errores.append(f"Fila {indice}: estructura incompleta.")
            continue
        cedula = _text(fila[0]) or f"Fila {indice}"
        if not _text(fila[1]):
            errores.append(f"{cedula}: faltan los nombres.")
        if not _text(fila[2]):
            errores.append(f"{cedula}: faltan los apellidos.")
        if _sex(fila[3]) not in {"M", "F"}:
            errores.append(f"{cedula}: selecciona el sexo (M o F) en la revisión.")
        if _text(fila[4]) == "":
            errores.append(f"{cedula}: falta la ocupación.")
        deposito = _text(fila[7]).upper()
        if deposito not in {"P", "A", "RP", "RA"}:
            errores.append(f"{cedula}: selecciona un tipo de depósito válido.")
        for columna, etiqueta in ((5, "total ganado"), (6, "días laborados")):
            valor = _text(fila[columna])
            if not valor:
                errores.append(f"{cedula}: falta {etiqueta}.")
                continue
            try:
                numero = Decimal(valor.replace(",", "."))
                if not numero.is_finite() or numero < 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                errores.append(f"{cedula}: {etiqueta} debe ser un número válido no negativo.")

    if errores:
        raise ValueError(
            "No se puede generar el CSV. Corrige los siguientes datos en la revisión:\n- "
            + "\n- ".join(errores)
        )


def generar_csv(resultado):
    validar_resultado_para_csv(resultado)
    from io import StringIO
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerow(resultado["headers"])
    writer.writerows(resultado["filas"])
    return buffer.getvalue().encode("utf-8-sig")
