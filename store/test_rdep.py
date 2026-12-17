from decimal import Decimal
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase
from openpyxl import Workbook

from store.services.rdep.importador import clean_identifier, importar_planillas
from store.iess_rdep_views import _ruta_excel_job
from store.models.iess_rdep_job import IessRdepJob
from store.services.rdep.xml import catalogo_xml_rdep, generar_xml_rdep, validar_xml_rdep


class RdepImportTests(SimpleTestCase):
    def test_recupera_cero_inicial_perdido_en_cedula_ecuatoriana_de_excel(self):
        self.assertEqual(clean_identifier(104567896), "0104567896")
        self.assertEqual(clean_identifier("0104567896"), "0104567896")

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
        self.assertEqual(
            employee["datos_origen"]["nombre_original"],
            "PEREZ GOMEZ JUAN CARLOS",
        )

    def test_excluye_completamente_al_titular_del_ruc_persona_natural(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            # Excel puede convertir la cédula 0102487170 en el número 102487170.
            sheet.append(["", "", 102487170, "TITULAR RUC NOMBRE", "PROPIETARIO", 1500, 30, "", 141.75])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)

            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        self.assertEqual(result["grupos_consolidados"], 2)
        self.assertEqual(len(result["excluidos"]), 1)
        self.assertEqual(result["excluidos"][0]["identificacion"], "0102487170")
        self.assertEqual(result["excluidos"][0]["filas_iess"], 1)
        self.assertEqual(len(result["trabajadores"]), 1)
        self.assertEqual(result["trabajadores"][0]["identificacion"], "1712345678")

    def test_cargo_de_gerencia_exige_clasificacion_antes_de_emitir(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "GERENTE GENERAL", 1200, 30, "", 113.40])
            book.save(path)

            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        self.assertEqual(len(result["excluidos"]), 0)
        self.assertEqual(len(result["trabajadores"]), 1)
        self.assertTrue(result["trabajadores"][0]["datos_origen"]["cargo_gerencia"])
        self.assertEqual(result["trabajadores"][0]["datos"]["rdep_clasificacion"], "PENDIENTE")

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
        self.assertIn(b"<tipoTrabajDiscap>01</tipoTrabajDiscap>", xml_bytes)
        self.assertIn(b"<porcentajeDiscap>0</porcentajeDiscap>", xml_bytes)
        self.assertIn(b"<tipIdDiscap>N</tipIdDiscap>", xml_bytes)
        self.assertIn(b"<idDiscap>999</idDiscap>", xml_bytes)
        self.assertNotIn(b"rdep_clasificacion", xml_bytes)
        self.assertTrue(validar_xml_rdep(xml_bytes, anio=2020))

    def test_xml_usa_perfil_de_catalogo_segun_ejercicio(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            resultado_2022 = importar_planillas(path, "0102487170001", 2022, Decimal("425.00"))
            resultado_2023 = importar_planillas(path, "0102487170001", 2023, Decimal("425.00"))

        data = resultado_2022["trabajadores"][0]["datos"]
        data_2023 = resultado_2023["trabajadores"][0]["datos"]
        self.assertEqual(data["tipoTrabajDiscap"], "01")
        self.assertEqual(data["tipIdDiscap"], "N")
        self.assertEqual(data["idDiscap"], "999")
        self.assertEqual(data_2023["tipoTrabajDiscap"], "04")
        self.assertEqual(data_2023["tipIdDiscap"], "N")

        self.assertEqual(catalogo_xml_rdep(2020)["codigo"], "RDEP_2020_2021")
        self.assertEqual(catalogo_xml_rdep(2021)["codigo"], "RDEP_2020_2021")
        self.assertEqual(catalogo_xml_rdep(2022)["codigo"], "RDEP_2022")

        for anio in (2020, 2021):
            xml_bytes = generar_xml_rdep("0102487170001", anio, [data])
            self.assertNotIn(b"<tipoEmpleador>", xml_bytes)
            self.assertNotIn(b"<enteSegSocial>", xml_bytes)
            self.assertNotIn(b"<numCargRebGastPers>", xml_bytes)
            self.assertIn(b"<enfcatastro>", xml_bytes)
            self.assertNotIn(b"<rebajaGastosPersonales>", xml_bytes)
            self.assertNotIn(b"<impuestoRentaRebajaGastosPersonales>", xml_bytes)
            self.assertNotIn(b"<deducEduca>", xml_bytes)
            self.assertNotIn(b"<deducArtycult>", xml_bytes)
            self.assertIn(b"<deducEducartcult>", xml_bytes)
            self.assertIn(b"<deduccionTurismo>", xml_bytes)

        xml_2022 = generar_xml_rdep("0102487170001", 2022, [data])
        self.assertNotIn(b"<tipoEmpleador>", xml_2022)
        self.assertNotIn(b"<enteSegSocial>", xml_2022)
        self.assertNotIn(b"<numCargRebGastPers>", xml_2022)
        self.assertNotIn(b"<enfcatastro>", xml_2022)
        self.assertIn(b"<rebajaGastosPersonales>", xml_2022)
        self.assertIn(b"<impuestoRentaRebajaGastosPersonales>", xml_2022)
        self.assertNotIn(b"<deducEduca>", xml_2022)
        self.assertNotIn(b"<deducArtycult>", xml_2022)
        self.assertIn(b"<deducEducartcult>", xml_2022)
        self.assertIn(b"<deduccionTurismo>", xml_2022)
        self.assertTrue(validar_xml_rdep(xml_2022, anio=2022))

        xml_2023 = generar_xml_rdep("0102487170001", 2023, [data_2023])
        self.assertIn(b"<tipoEmpleador>", xml_2023)
        self.assertIn(b"<enteSegSocial>", xml_2023)
        self.assertIn(b"<numCargRebGastPers>", xml_2023)
        self.assertIn(b"<enfcatastro>", xml_2023)
        self.assertIn(b"<rebajaGastosPersonales>", xml_2023)
        self.assertTrue(validar_xml_rdep(xml_2023, anio=2023))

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



class IessRdepReviewPathTests(SimpleTestCase):
    def test_resuelve_excel_completado_dentro_del_directorio_del_cliente(self):
        with TemporaryDirectory() as temp:
            relative = Path("0102487170001/anexos/rdep/2020/planillas.xlsx")
            target = Path(temp) / relative
            target.parent.mkdir(parents=True)
            target.write_bytes(b"excel")

            job = SimpleNamespace(
                estado=IessRdepJob.Estado.COMPLETADO,
                archivo_relativo=relative.as_posix(),
                cliente_id="0102487170001",
                anio=2020,
            )

            with patch("store.iess_rdep_views.data_root", return_value=Path(temp)):
                self.assertEqual(_ruta_excel_job(job), target.resolve())

    def test_rechaza_archivos_de_otra_carpeta_o_periodo(self):
        job = SimpleNamespace(
            estado=IessRdepJob.Estado.COMPLETADO,
            archivo_relativo="0102487170001/anexos/rdep/2021/planillas.xlsx",
            cliente_id="0102487170001",
            anio=2020,
        )
        with self.assertRaises(Http404):
            _ruta_excel_job(job)

    def test_rechaza_consultas_sin_estado_completado(self):
        job = SimpleNamespace(
            estado=IessRdepJob.Estado.PROCESANDO,
            archivo_relativo="0102487170001/anexos/rdep/2020/planillas.xlsx",
            cliente_id="0102487170001",
            anio=2020,
        )
        with self.assertRaises(Http404):
            _ruta_excel_job(job)


class RdepLegacyDisabilityCatalogTests(SimpleTestCase):
    def test_normaliza_datos_heredados_2020_con_codigo_moderno_no_aplica(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1400370365", "GUACHICHULCA PENAFIEL MERCY ALEXANDRA", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        data = dict(result["trabajadores"][0]["datos"])
        # Simula un borrador anterior a la corrección: código moderno de no-aplica.
        data["tipoTrabajDiscap"] = "04"
        data["porcentajeDiscap"] = "0"
        data["tipIdDiscap"] = "N"
        data["idDiscap"] = ""

        xml_bytes = generar_xml_rdep("0102487170001", 2020, [data])
        self.assertIn(b"<idRet>1400370365</idRet>", xml_bytes)
        self.assertIn(b"<tipoTrabajDiscap>01</tipoTrabajDiscap>", xml_bytes)
        self.assertIn(b"<porcentajeDiscap>0</porcentajeDiscap>", xml_bytes)
        self.assertIn(b"<tipIdDiscap>N</tipIdDiscap>", xml_bytes)
        self.assertIn(b"<idDiscap>999</idDiscap>", xml_bytes)
        self.assertTrue(validar_xml_rdep(xml_bytes, anio=2020))

    def test_discapacidad_del_propio_trabajador_usa_tipo_n_y_id_999(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        data = dict(result["trabajadores"][0]["datos"])
        data["tipoTrabajDiscap"] = "02"
        data["porcentajeDiscap"] = "45"
        data["tipIdDiscap"] = ""
        data["idDiscap"] = ""

        xml_bytes = generar_xml_rdep("0102487170001", 2020, [data])
        self.assertIn(b"<tipoTrabajDiscap>02</tipoTrabajDiscap>", xml_bytes)
        self.assertIn(b"<porcentajeDiscap>45</porcentajeDiscap>", xml_bytes)
        self.assertIn(b"<tipIdDiscap>N</tipIdDiscap>", xml_bytes)
        self.assertIn(b"<idDiscap>999</idDiscap>", xml_bytes)

    def test_conserva_codigo_historico_04_si_es_familiar_con_discapacidad(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "iess.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["", "", "Identificación", "Nombre", "Puesto", "Sueldo", "Días", "", "Aporte"])
            sheet.append(["", "", "", "", "", "", "", "", ""])
            sheet.append(["", "", "1712345678", "PEREZ GOMEZ JUAN CARLOS", "EMPLEADO", 1200, 30, "", 113.40])
            book.save(path)
            result = importar_planillas(path, "0102487170001", 2020, Decimal("400.00"))

        data = dict(result["trabajadores"][0]["datos"])
        data["tipoTrabajDiscap"] = "04"
        data["porcentajeDiscap"] = "45"
        data["tipIdDiscap"] = "C"
        data["idDiscap"] = "1712345678"

        xml_bytes = generar_xml_rdep("0102487170001", 2020, [data])
        self.assertIn(b"<tipoTrabajDiscap>04</tipoTrabajDiscap>", xml_bytes)
        self.assertIn(b"<porcentajeDiscap>45</porcentajeDiscap>", xml_bytes)
        self.assertIn(b"<tipIdDiscap>C</tipIdDiscap>", xml_bytes)
        self.assertIn(b"<idDiscap>1712345678</idDiscap>", xml_bytes)
