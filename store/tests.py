from io import BytesIO
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from openpyxl import Workbook

from .services.decimo_tercero import procesar_archivos_iess


def excel_upload(rows, name):
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return SimpleUploadedFile(
        name,
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


class DecimoTerceroIessTests(SimpleTestCase):
    def test_excluye_propietario_y_mensualiza_relacion_construccion(self):
        rol = excel_upload([
            ["N°", "Nombre", "Cédula", "Actividad", "Actividad Sectorial", "Relación de Trabajo", "Forma Pago"],
            [1, "DUENO APELLIDO NOMBRE", "0101327591", "EMPLEADO", "123", "06-CODIGO DEL TRABAJO - CT", "P"],
            [2, "OBRERO APELLIDO NOMBRE", "0100000001", "OBRERO", "456", "35-TRABAJADORES DE LA CONSTRUCCION", "P"],
            [3, "EMPLEADO APELLIDO NOMBRE", "0100000002", "EMPLEADO", "789", "06-CODIGO DEL TRABAJO - CT", "P"],
        ], "rol.xlsx")
        consolidado = excel_upload([
            ["", "Consolidado de Planillas"],
            ["", "Periodo", "Cédula", "Nombre", "Rel. Trabajo", "Sueldo", "Días"],
            ["", "2026-11", "0101327591", "DUENO APELLIDO NOMBRE", "06", 1000, 30],
            ["", "2026-11", "0100000001", "OBRERO APELLIDO NOMBRE", "35", 500, 15],
            ["", "2026-10", "0100000001", "OBRERO APELLIDO NOMBRE", "35", 450, 12],
            ["", "2026-11", "0100000002", "EMPLEADO APELLIDO NOMBRE", "06", 700, 30],
        ], "consolidado.xlsx")

        resultado = procesar_archivos_iess(
            rol,
            consolidado,
            2026,
            {
                "0100000001": {"sexo": "M"},
                "0100000002": {"sexo": "F"},
            },
            ruc="0101327591001",
        )

        self.assertEqual(resultado["incluidos"], 2)
        self.assertEqual(
            resultado["excluidos"][0]["motivo"],
            "Propietario del RUC; excluido del décimo tercero",
        )
        por_cedula = {fila[0]: fila for fila in resultado["filas"]}
        self.assertEqual(por_cedula["0100000001"][5], "950")
        self.assertEqual(por_cedula["0100000001"][6], "27")
        self.assertEqual(por_cedula["0100000001"][12], "X")
        self.assertEqual(por_cedula["0100000002"][12], "")
