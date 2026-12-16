from io import BytesIO
from types import SimpleNamespace

from django.http import Http404
from django.test import SimpleTestCase
from openpyxl import Workbook

from .excel import leer_nomina
from .views import HORAS_INICIALES, TEMAS, TEMAS_INICIALES, _es_sa, _proteger


class CertificadosSutTemasTests(SimpleTestCase):
    def test_catalogo_y_horas_iniciales_tienen_seis_temas(self):
        self.assertEqual(TEMAS, 6)
        self.assertEqual(len(TEMAS_INICIALES), 6)
        self.assertEqual(
            TEMAS_INICIALES[4],
            "IGUALDAD DE OPORTUNIDADES, INCLUSIÓN LABORAL Y CONCILIACIÓN DE LA VIDA LABORAL Y FAMILIAR",
        )
        self.assertEqual(TEMAS_INICIALES[5], "EL VALOR DE LOS TRABAJOS DESDE UNA PERSPECTIVA DE IGUALDAD DE GÉNERO Y SIN DISCRIMINACIÓN")
        self.assertEqual(HORAS_INICIALES, ["8", "8", "8", "8", "8", "2"])


class CertificadosSutAccessTests(SimpleTestCase):
    def test_solo_la_sesion_administrativa_sa_tiene_acceso(self):
        request = SimpleNamespace(session={
            "admin_portal": True,
            "admin_username": "SA",
        })
        self.assertTrue(_es_sa(request))
        _proteger(request)

    def test_rechaza_otros_usuarios_o_sesiones_no_administrativas(self):
        casos = [
            {"admin_portal": True, "admin_username": "OTRO"},
            {"admin_portal": False, "admin_username": "SA"},
            {"admin_username": "SA"},
        ]
        for session in casos:
            with self.subTest(session=session):
                request = SimpleNamespace(session=session)
                self.assertFalse(_es_sa(request))
                with self.assertRaises(Http404):
                    _proteger(request)


class CertificadosSutExcelTests(SimpleTestCase):
    def test_importa_trabajadores_asegurados_y_periodos_desde_excel(self):
        libro = Workbook()
        hoja = libro.active
        hoja.append(["Cédula", "Nombre del Trabajador", "Periodo"])
        hoja.append(["0100000001", "TRABAJADOR UNO", "2026-01"])
        hoja.append(["0100000002", "TRABAJADOR DOS", "2026-02"])
        hoja.append(["0100000001", "TRABAJADOR UNO", "2026-02"])
        buffer = BytesIO()
        libro.save(buffer)

        trabajadores, periodos = leer_nomina(
            "nomina_iess_2026.xlsx",
            buffer.getvalue(),
        )

        self.assertEqual(len(trabajadores), 2)
        self.assertEqual(
            {item["cedula"] for item in trabajadores},
            {"0100000001", "0100000002"},
        )
        self.assertEqual(periodos, ["2026-01", "2026-02"])
        por_cedula = {item["cedula"]: item for item in trabajadores}
        self.assertEqual(por_cedula["0100000001"]["periodos"], ["2026-01", "2026-02"])
        self.assertEqual(por_cedula["0100000002"]["periodos"], ["2026-02"])
        self.assertEqual(por_cedula["0100000001"]["horas"], ["8", "8", "8", "8", "8", "2"])



class PeriodoSutTests(SimpleTestCase):
    def test_extrae_anio_de_periodos_iess(self):
        from .gestion_views import anio_desde_periodo

        self.assertEqual(anio_desde_periodo("2026-01"), 2026)
        self.assertEqual(anio_desde_periodo("01/2026"), 2026)
        self.assertEqual(anio_desde_periodo("Periodo enero 2025"), 2025)
        self.assertIsNone(anio_desde_periodo("periodo sin año"))
