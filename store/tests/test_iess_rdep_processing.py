from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zipfile import ZipFile
from io import BytesIO
import unittest
import xml.etree.ElementTree as ET

from openpyxl import Workbook

from store.services.iess_rdep_processing import (
    MONEY_FIELDS,
    TEXT_DEFAULTS,
    decimal_value,
    empaquetar_xml_rdep,
    generar_xml_rdep,
    importar_planilla_iess,
    total_gastos_personales,
    validar_empleado,
)


def make_employee(anio=2024, **overrides):
    datos = dict(TEXT_DEFAULTS)
    datos.update({field: "0.00" for field in MONEY_FIELDS})
    datos.update({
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
    })
    datos.update(overrides.pop("datos", {}))
    declaracion = SimpleNamespace(anio=anio)
    return SimpleNamespace(
        declaracion=declaracion,
        tipo_identificacion=overrides.pop("tipo_identificacion", "C"),
        identificacion=overrides.pop("identificacion", "0102030405"),
        apellidos=overrides.pop("apellidos", "AGUIRRE LARRIVA"),
        nombres=overrides.pop("nombres", "DUDY ADRIAN"),
        datos=datos,
        **overrides,
    )


class RdepProcessingTests(unittest.TestCase):
    def test_decimal_value_handles_locales_and_rejects_invalid_amounts(self):
        self.assertEqual(decimal_value("1.234,56"), Decimal("1234.56"))
        self.assertEqual(decimal_value("1,234.56"), Decimal("1234.56"))
        self.assertEqual(decimal_value("0"), Decimal("0.00"))
        with self.assertRaises(ValueError):
            decimal_value("-1.00")
        with self.assertRaises(ValueError):
            decimal_value("12.345")
        with self.assertRaises(ValueError):
            decimal_value("NaN")

    def test_import_consolidates_rows_by_identification(self):
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "planilla.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "detallePlanillaConsolidado"
            sheet.cell(3, 3, "0102030405")
            sheet.cell(3, 4, "AGUIRRE LARRIVA DUDY ADRIAN")
            sheet.cell(3, 5, "TRABAJADOR GENERAL")
            sheet.cell(3, 6, 1000)
            sheet.cell(3, 7, 30)
            sheet.cell(3, 9, 94.50)
            sheet.cell(4, 3, "0102030405")
            sheet.cell(4, 4, "AGUIRRE LARRIVA DUDY ADRIAN")
            sheet.cell(4, 5, "TRABAJADOR GENERAL")
            sheet.cell(4, 6, 500)
            sheet.cell(4, 7, 15)
            sheet.cell(4, 9, 47.25)
            workbook.save(path)
            workbook.close()

            empleados, resumen = importar_planilla_iess(
                path, ruc_empleador="0199999999001", anio=2024
            )

        self.assertEqual(len(empleados), 1)
        empleado = empleados[0]
        self.assertEqual(empleado["identificacion"], "0102030405")
        self.assertEqual(empleado["datos"]["suelSal"], "1500.00")
        self.assertEqual(empleado["datos"]["apoPerIess"], "141.75")
        self.assertEqual(empleado["datos"]["diasIess"], "45.00")
        self.assertEqual(resumen["filas_leidas"], 2)
        self.assertEqual(resumen["trabajadores_unicos"], 1)
        self.assertEqual(resumen["filas_consolidadas"], 1)

    def test_current_and_historical_disability_codes_are_validated_by_year(self):
        current = make_employee(
            2024,
            datos={"tipoTrabajDiscap": "04", "porcentajeDiscap": "50"},
        )
        self.assertTrue(any("catálogo" in error for error in validar_empleado(current)))

        historical = make_employee(
            2023,
            datos={
                "tipoTrabajDiscap": "04",
                "porcentajeDiscap": "50",
                "tipIdDiscap": "C",
                "idDiscap": "0102030405",
            },
        )
        self.assertEqual(validar_empleado(historical), [])

    def test_disability_requires_percentage_and_person_identification(self):
        employee = make_employee(2024, datos={"tipoTrabajDiscap": "02"})
        errors = validar_empleado(employee)
        self.assertTrue(any("porcentaje" in error.lower() for error in errors))
        self.assertTrue(any("identificación" in error.lower() for error in errors))

    def test_total_personal_expenses_is_calculated_without_extra_xml_tag(self):
        employee = make_employee(
            2024,
            datos={
                "deducVivienda": "100.00",
                "deducSalud": "200.00",
                "deducEducartcult": "50.00",
                "deducAliement": "25.00",
                "deducVestim": "10.00",
                "deduccionTurismo": "15.00",
            },
        )
        self.assertEqual(
            total_gastos_personales(employee.datos),
            Decimal("400.00"),
        )

        declaration = SimpleNamespace(
            cliente_id="0199999999001",
            anio=2024,
            tipo_empleador="PRIVADO_MIXTO",
            ente_seg_social="IESS",
        )
        xml = generar_xml_rdep(declaration, [employee])
        root = ET.fromstring(xml)
        tags = [node.tag for node in root.iter()]
        self.assertIn("deduccionTurismo", tags)
        self.assertNotIn("totalGastosPersonales", tags)

    def test_xml_is_well_formed_and_zip_contains_one_xml(self):
        employee = make_employee(
            2024,
            datos={
                "suelSal": "1500.00",
                "apoPerIess": "141.75",
                "ingGravConEsteEmpl": "1500.00",
                "basImp": "1358.25",
            },
        )
        declaration = SimpleNamespace(
            cliente_id="0199999999001",
            anio=2024,
            tipo_empleador="PRIVADO_MIXTO",
            ente_seg_social="IESS",
        )
        xml_bytes = generar_xml_rdep(declaration, [employee])
        root = ET.fromstring(xml_bytes)
        self.assertEqual(root.tag, "rdep")
        self.assertEqual(root.findtext("numRuc"), "0199999999001")
        self.assertEqual(root.findtext("anio"), "2024")
        self.assertEqual(
            root.findtext("retRelDep/datRetRelDep/empleado/idRet"),
            "0102030405",
        )
        zip_bytes = empaquetar_xml_rdep(xml_bytes, "RDEP_0199999999001_2024.xml")
        with ZipFile(BytesIO(zip_bytes)) as archive:
            self.assertEqual(archive.namelist(), ["RDEP_0199999999001_2024.xml"])
            self.assertEqual(
                ET.fromstring(archive.read(archive.namelist()[0])).tag,
                "rdep",
            )


if __name__ == "__main__":
    unittest.main()
