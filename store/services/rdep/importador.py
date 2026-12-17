"""Importa planillas consolidadas IESS y prepara borradores editables RDEP."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import unicodedata

from openpyxl import load_workbook
import xlrd


CENT = Decimal("0.01")
ARTESANIA = "14-OPERARIOS Y APRENDICES DE ARTESANIA - CT"
MANAGER_PATTERN = re.compile(
    r"\b(GERENTE|GERENCIA|REPRESENTANTE LEGAL|APODERADO GENERAL|MANDATARIO)\b"
)


def money(value):
    if value in (None, ""):
        return Decimal("0.00")
    if isinstance(value, str):
        value = value.strip().replace("$", "").replace(",", ".")
        if not value:
            return Decimal("0.00")
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
        return number.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Valor numérico inválido en planilla: {value!r}.") from exc


def money_text(value):
    return format(money(value), ".2f")


def cedula_ecuatoriana_valida(value):
    """Valida cédulas ecuatorianas para recuperar un cero inicial perdido por Excel."""
    value = str(value or "").strip()
    if len(value) != 10 or not value.isdigit():
        return False
    provincia = int(value[:2])
    tercer_digito = int(value[2])
    if not 1 <= provincia <= 24 or tercer_digito > 5:
        return False
    suma = 0
    for indice, caracter in enumerate(value[:9]):
        producto = int(caracter) * (2 if indice % 2 == 0 else 1)
        suma += producto - 9 if producto >= 10 else producto
    digito_verificador = (10 - (suma % 10)) % 10
    return digito_verificador == int(value[9])


def clean_identifier(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    text = "".join(text.split())
    # Excel interpreta como número algunas cédulas que empiezan por cero.
    # Recupera el cero solo cuando el resultado pasa la validación ecuatoriana.
    if len(text) == 9 and text.isdigit() and cedula_ecuatoriana_valida("0" + text):
        return "0" + text
    return text

def plain_name(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("Ñ", "N").replace("ñ", "n")
    text = re.sub(r"[^A-Za-z ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().upper()


def split_name(value):
    clean = plain_name(value)
    tokens = clean.split()
    if len(tokens) >= 3:
        surnames, names = " ".join(tokens[:2]), " ".join(tokens[2:])
    elif len(tokens) == 2:
        surnames, names = tokens[0], tokens[1]
    elif len(tokens) == 1:
        surnames, names = tokens[0], "NO REGISTRA"
    else:
        surnames, names = "SIN APELLIDO", "SIN NOMBRE"
    return surnames[:100], names[:100]


def cargo_sugiere_gerencia(puestos):
    """Identifica cargos que requieren confirmar si existe mandato general."""
    return any(MANAGER_PATTERN.search(plain_name(puesto)) for puesto in (puestos or []))


def _read_rows(path):
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".xls":
        book = xlrd.open_workbook(str(path), on_demand=True)
        try:
            sheet = book.sheet_by_index(0)
            for row_index in range(2, sheet.nrows):
                row = [sheet.cell_value(row_index, col) if col < sheet.ncols else None for col in range(9)]
                yield row
        finally:
            book.release_resources()
    elif ext == ".xlsx":
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = book.worksheets[0]
            for row in sheet.iter_rows(min_row=3, max_col=9, values_only=True):
                yield list(row)
        finally:
            book.close()
    else:
        raise ValueError("El archivo IESS debe ser .xls o .xlsx.")


def importar_planillas(path, ruc, anio, salario_basico):
    """Consolida el Excel IESS; excluye al titular del RUC y marca gerencias para revisión."""
    grupos = {}
    filas_leidas = 0
    advertencias_generales = []
    ruc_limpio = clean_identifier(ruc)
    # Solo un RUC de persona natural contiene la cédula del titular en sus 10 primeros dígitos.
    es_ruc_persona_natural = (
        len(ruc_limpio) == 13
        and ruc_limpio.isdigit()
        and ruc_limpio[2] in "012345"
    )
    titular_identificacion = ruc_limpio[:10] if es_ruc_persona_natural else ""

    for numero_fila, row in enumerate(_read_rows(path), start=3):
        identificacion = clean_identifier(row[2] if len(row) > 2 else None)
        if not identificacion:
            break
        salario = money(row[5] if len(row) > 5 else 0)
        dias = money(row[6] if len(row) > 6 else 0)
        aporte = money(row[8] if len(row) > 8 else 0)
        nombre = str(row[3] or "").strip() if len(row) > 3 else ""
        puesto = str(row[4] or "").strip().upper() if len(row) > 4 else ""
        if not nombre:
            raise ValueError(f"La fila {numero_fila} tiene identificación {identificacion} pero no contiene nombre.")
        if salario < 0 or dias < 0 or aporte < 0:
            raise ValueError(f"La fila {numero_fila} contiene valores negativos.")
        grupo = grupos.setdefault(identificacion, {
            "identificacion": identificacion,
            "nombre_original": nombre,
            "salario": Decimal("0.00"),
            "dias": Decimal("0.00"),
            "aporte": Decimal("0.00"),
            "filas": 0,
            "puestos": set(),
            "aporte_disponible": False,
            "aporte_faltante_filas": 0,
        })
        grupo["salario"] += salario
        grupo["dias"] += dias
        grupo["aporte"] += aporte
        grupo["filas"] += 1
        if puesto:
            grupo["puestos"].add(puesto)
        if len(row) > 8 and row[8] not in (None, ""):
            grupo["aporte_disponible"] = True
        else:
            grupo["aporte_faltante_filas"] += 1
        filas_leidas += 1

    if not grupos:
        raise ValueError("No se encontraron filas de trabajadores desde la fila 3, columna C.")

    salario_basico = money(salario_basico)
    trabajadores = []
    excluidos = []
    for orden, grupo in enumerate(grupos.values(), start=1):
        ident = grupo["identificacion"]
        puestos = sorted(grupo["puestos"])
        apellidos, nombres = split_name(grupo["nombre_original"])

        # El titular persona natural del RUC no se reporta como trabajador de sí mismo.
        coincide_titular = bool(
            titular_identificacion
            and (
                ident == titular_identificacion
                or (
                    titular_identificacion.startswith("0")
                    and ident == titular_identificacion[1:]
                )
            )
        )
        if coincide_titular:
            excluidos.append({
                "identificacion": titular_identificacion,
                "nombre": grupo["nombre_original"],
                "filas_iess": grupo["filas"],
                "sueldo_consolidado": money_text(grupo["salario"]),
                "puestos": puestos,
                "motivo": "Titular persona natural del RUC del empleador; excluido del RDEP.",
            })
            continue

        if len(ident) == 10 and ident.isdigit():
            tipo_id = "C"
            obs = []
        elif len(ident) == 13 and ident.isdigit():
            tipo_id = "E"
            obs = ["La identificación tiene 13 dígitos. Confirme si corresponde al tipo E antes de emitir."]
        else:
            tipo_id = "P"
            obs = ["Identificación no reconocida como cédula ecuatoriana; confirme tipo C/P/E y formato."]

        obs.append("Verifique la separación de apellidos y nombres contra el documento de identidad; la importación toma los dos primeros términos como apellidos, igual que el formulario VB6.")
        if len(apellidos) < 2 or len(nombres) < 2:
            obs.append("Revise la separación de apellidos y nombres.")
        obs.append("El consolidado IESS no reemplaza nómina ni contiene todos los datos tributarios. Complete ingresos adicionales, utilidades, gastos personales, exoneraciones y valores de impuesto según los soportes del periodo.")
        if grupo["filas"] > 1:
            obs.append(f"Se consolidaron {grupo['filas']} filas de planillas para esta identificación.")

        es_gerencia = cargo_sugiere_gerencia(puestos)
        clasificacion_rdep = "PENDIENTE" if es_gerencia else "DEPENDENCIA"
        if es_gerencia:
            obs.append(
                "Cargo de gerencia/representación detectado. Confirme el poder y las funciones: "
                "si tiene poder general para representar y obligar a la empresa, clasifíquelo como "
                "mandatario y exclúyalo del RDEP; si su poder se limita al régimen interno, "
                "puede ser empleado (art. 308 del Código del Trabajo)."
            )

        if not grupo["aporte_disponible"]:
            obs.append("La columna I no registra aportes; se estimó 9,45% del sueldo. Verifique contra el IESS.")
            aporte_iess = (grupo["salario"] * Decimal("0.0945")).quantize(CENT, rounding=ROUND_HALF_UP)
        elif grupo["aporte_faltante_filas"]:
            obs.append(f"La columna I está vacía en {grupo['aporte_faltante_filas']} fila(s); se sumaron únicamente los valores informados.")
            aporte_iess = grupo["aporte"].quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            aporte_iess = grupo["aporte"].quantize(CENT, rounding=ROUND_HALF_UP)

        artesano = any(ARTESANIA in puesto for puesto in puestos)
        salario = grupo["salario"].quantize(CENT, rounding=ROUND_HALF_UP)
        dias = grupo["dias"].quantize(CENT, rounding=ROUND_HALF_UP)
        if artesano:
            decimo_tercero = decimo_cuarto = fondo_reserva = Decimal("0.00")
            obs.append("Se aplicó la exclusión histórica de décimos y fondo de reserva del formulario VB6 para artesano; confirme su procedencia antes de emitir.")
        else:
            decimo_tercero = (salario / Decimal("12")).quantize(CENT, rounding=ROUND_HALF_UP)
            decimo_cuarto = (
                (salario_basico * dias / Decimal("360")).quantize(CENT, rounding=ROUND_HALF_UP)
                if salario_basico > 0 else Decimal("0.00")
            )
            fondo_reserva = (salario * Decimal("0.0833")).quantize(CENT, rounding=ROUND_HALF_UP)
            obs.append("Décimos y fondo de reserva son valores preliminares derivados del método del VB6; revisar contra nómina y reglas del periodo.")

        data = {
            "benGalpg": "NO", "enfcatastro": "NO", "numCargRebGastPers": "0",
            "tipIdRet": tipo_id, "idRet": ident, "apellidoTrab": apellidos,
            "nombreTrab": nombres, "estab": "001", "residenciaTrab": "01",
            "paisResidencia": "593", "aplicaConvenio": "NA",
            # El catálogo 2020–2022 usa 01 = No aplica; desde 2023 usa 04.
            "tipoTrabajDiscap": "01" if anio <= 2022 else "04",
            "porcentajeDiscap": "0",
            "tipIdDiscap": "N",
            "idDiscap": "999" if anio <= 2022 else "",
            "suelSal": money_text(salario), "sobSuelComRemu": "0.00",
            "partUtil": "0.00", "intGrabGen": "0.00", "impRentEmpl": "0.00",
            "decimTer": money_text(decimo_tercero), "decimCuar": money_text(decimo_cuarto),
            "fondoReserva": money_text(fondo_reserva), "salarioDigno": "0.00",
            "otrosIngRenGrav": "0.00", "ingGravConEsteEmpl": money_text(salario),
            "sisSalNet": "1", "apoPerIess": money_text(aporte_iess),
            "aporPerIessConOtrosEmpls": "0.00", "deducVivienda": "0.00",
            "deducSalud": "0.00", "deducEduca": "0.00",
            "deducEducartcult": "0.00", "deducAliement": "0.00",
            "deducVestim": "0.00", "deducArtycult": "0.00",
            "deduccionTurismo": "0.00", "totalGastosPers": "0.00",
            "exoDiscap": "0.00", "exoTerEd": "0.00",
            "basImp": money_text(max(Decimal("0.00"), salario - aporte_iess)),
            "impRentCaus": "0.00", "rebajaGastosPersonales": "0.00",
            "impuestoRentaRebajaGastosPersonales": "0.00",
            "valRetAsuOtrosEmpls": "0.00", "valImpAsuEsteEmpl": "0.00",
            "valRet": "0.00",
            # Campo interno; nunca se escribe en el XML.
            "rdep_clasificacion": clasificacion_rdep,
        }
        trabajadores.append({
            "orden": len(trabajadores) + 1,
            "identificacion": ident,
            "tipo_identificacion": tipo_id,
            "apellidos": apellidos,
            "nombres": nombres,
            "datos": data,
            "datos_origen": {
                "nombre_original": grupo["nombre_original"],
                "filas_iess": grupo["filas"],
                "dias_acumulados": money_text(dias),
                "aporte_iess_excel": money_text(grupo["aporte"]),
                "aporte_iess_estimado": not grupo["aporte_disponible"],
                "puestos": puestos,
                "propietario": False,
                "artesano": artesano,
                "cargo_gerencia": es_gerencia,
            },
            "observaciones": obs,
        })

    if salario_basico <= 0:
        advertencias_generales.append("No se indicó salario básico unificado: el décimo cuarto quedó en cero y debe revisarse.")
    if excluidos:
        advertencias_generales.append(
            f"Se excluyeron {len(excluidos)} titular(es) del RUC de la lista de trabajadores del RDEP."
        )
    return {
        "trabajadores": trabajadores,
        "excluidos": excluidos,
        "filas_leidas": filas_leidas,
        "grupos_consolidados": len(grupos),
        "advertencias": advertencias_generales,
    }
