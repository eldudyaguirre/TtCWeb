from decimal import Decimal
from tempfile import TemporaryDirectory
from pathlib import Path

from django.test import SimpleTestCase
from openpyxl import Workbook

from store.services.rdep.importador import importar_planillas
from store.services.rdep.xml import generar_xml_rdep, validar_xml_rdep


class RdepImportTests(SimpleTestCase):
    def test_importa_y_consolida_filas_por_identificacion(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.title = "detallePlanillaConsolidado"
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 800, 20, "", 75.60])
            book.save(path)

            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        self.assertEqual(result["filas_leidas"], 2)
        self.assertEqual(len(result["trabajadores"]), 1)
        employee = result["trabajadores"][0]
        self.assertEqual(employee["identificacion"], "1712345678")
        self.assertEqual(employee["datos"]["suelSal"], "2000.00")
        self.assertEqual(employee["datos"]["apoPerIess"], "189.00")
        self.assertEqual(employee["datos"]["decimTer"], "166.67")
        self.assertEqual(employee["datos"]["decimCuar"], "55.56")
        self.assertEqual(employee["datos_origen"]["filas_iess"], 2)

    def test_xml_usa_esquema_vigente_y_pasa_xsd_local(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        xml_bytes = generar_xml_rdep(
            "0102487170001",
            2020,
            [result["trabajadores"][0]["datos"]],
        )
        self.assertIn(b"<rdep>", xml_bytes)
        self.assertIn(b"<tipoTrabajDiscap>04</tipoTrabajDiscap>", xml_bytes)
        self.assertTrue(validar_xml_rdep(xml_bytes))

    def test_rechaza_tipo_de_identificacion_fuera_del_xsd(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        data = result["trabajadores"][0]["datos"]
        data["tipIdRet"] = "R"
        with self.assertRaises(ValueError):
            generar_xml_rdep("0102487170001", 2020, [data])
