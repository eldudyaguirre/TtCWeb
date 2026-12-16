from datetime import date
from decimal import Decimal
from io import BytesIO

from django.test import SimpleTestCase
from reportlab.pdfgen import canvas

from store.services.rdep.pdf_importador import parsear_documento_rdep_pdf


class RdepPdfParserTests(SimpleTestCase):
    def crear_pdf(self, formulario, periodo, filas, total):
        buffer = BytesIO()
        pdf = canvas.Canvas(buffer)
        lineas = [
            "Informe Individual sobre pago laboral",
            "NOMBRE O RAZON SOCIAL: EMPRESA DE PRUEBA",
            "R.U.C.: 0103181939001",
            f"FORMULARIO N {formulario}",
            *filas,
            f"Total General {len(filas)} {total}",
            f"Periodo Reportado: {periodo}",
            "Nota: Proceso Registrado",
            "Estado Actual: R",
        ]
        y = 760
        for linea in lineas:
            pdf.drawString(35, y, linea)
            y -= 20
        pdf.save()
        return buffer.getvalue()

    def test_extrae_decimo_tercero(self):
        pdf = self.crear_pdf(
            "DT02088382",
            "01/12/2024-30/1          1/2025",
            ["1 0104567896 ALVARADO ANTHONY 1918200000100 M 360 2815,00 0,00 234,58"],
            "234,58",
        )
        resultado = parsear_documento_rdep_pdf(pdf)

        self.assertEqual(resultado["tipo_documento"], "DECIMO_TERCERO")
        self.assertEqual(resultado["campo_xml"], "decimTer")
        self.assertEqual(resultado["ruc_declarado"], "0103181939001")
        self.assertEqual(resultado["periodo_hasta"], date(2025, 11, 30))
        self.assertEqual(resultado["filas"][0]["importe"], "234.58")
        self.assertEqual(resultado["total_general"], Decimal("234.58"))

    def test_extrae_decimo_cuarto(self):
        pdf = self.crear_pdf(
            "DC001004369",
            "01/08/2019-31/07/2020",
            ["1 0101270601 ALVARADO INAMAGUA ANDRES 1918200000100 M 307 0,00 341,11"],
            "341,11",
        )
        resultado = parsear_documento_rdep_pdf(pdf)

        self.assertEqual(resultado["tipo_documento"], "DECIMO_CUARTO")
        self.assertEqual(resultado["campo_xml"], "decimCuar")
        self.assertEqual(resultado["periodo_hasta"], date(2020, 7, 31))
        self.assertEqual(resultado["filas"][0]["importe"], "341.11")

    def test_extrae_utilidades_usa_columna_final_participacion(self):
        pdf = self.crear_pdf(
            "UT01204983",
            "01/01/2025-31/12/2025",
            [
                "1 0104567896 ALVARADO ANTHONY 1920000000041 M 1 180 105,2500 24,5800 0,0000 0,0000 0,0000 0,0000 129,8300"
            ],
            "129,83",
        )
        resultado = parsear_documento_rdep_pdf(pdf)

        self.assertEqual(resultado["tipo_documento"], "UTILIDADES")
        self.assertEqual(resultado["campo_xml"], "partUtil")
        self.assertEqual(resultado["filas"][0]["importe"], "129.83")
        self.assertEqual(resultado["total_general"], Decimal("129.83"))

    def test_rechaza_total_que_no_coincide_con_las_filas(self):
        pdf = self.crear_pdf(
            "DT02088382",
            "01/12/2024-30/11/2025",
            ["1 0104567896 ALVARADO ANTHONY 1918200000100 M 360 2815,00 0,00 234,58"],
            "999,99",
        )
        with self.assertRaisesMessage(ValueError, "no coincide con el Total General"):
            parsear_documento_rdep_pdf(pdf)

    def test_rechaza_formulario_no_registrado(self):
        pdf = self.crear_pdf(
            "DC001004369",
            "01/08/2019-31/07/2020",
            ["1 0101270601 ALVARADO INAMAGUA ANDRES 1918200000100 M 307 0,00 341,11"],
            "341,11",
        ).replace(b"Estado Actual: R", b"Estado Actual: D")
        with self.assertRaisesMessage(ValueError, "no está en estado Registrado"):
            parsear_documento_rdep_pdf(pdf)
