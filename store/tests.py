from io import BytesIO
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from openpyxl import Workbook

from .services.decimo_tercero import obtener_cedulas_rol, procesar_archivos_iess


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

    def test_excluye_gerente_administrador_sin_relacion_de_dependencia(self):
        filas_rol = [
            ["N°", "Nombre", "Cédula", "Actividad", "Actividad Sectorial", "Relación de Trabajo", "Forma Pago"],
            [1, "ADMINISTRADOR APELLIDO NOMBRE", "0100000004", "109-GERENTE ADMINISTRADOR SIN RELACIÓN DE DEPENDENCIA", "123", "06-CODIGO DEL TRABAJO - CT", "P"],
            [2, "EMPLEADO APELLIDO NOMBRE", "0100000005", "EMPLEADO", "456", "06-CODIGO DEL TRABAJO - CT", "P"],
        ]

        cedulas = obtener_cedulas_rol(excel_upload(filas_rol, "rol.xlsx"))
        self.assertEqual(cedulas, ["0100000005"])

        rol = excel_upload(filas_rol, "rol.xlsx")
        consolidado = excel_upload([
            ["", "Consolidado de Planillas"],
            ["", "Periodo", "Cédula", "Nombre", "Rel. Trabajo", "Sueldo", "Días"],
            ["", "2026-11", "0100000004", "ADMINISTRADOR APELLIDO NOMBRE", "06", 1200, 30],
            ["", "2026-11", "0100000005", "EMPLEADO APELLIDO NOMBRE", "06", 700, 30],
        ], "consolidado.xlsx")

        resultado = procesar_archivos_iess(
            rol,
            consolidado,
            2026,
            {"0100000005": {"sexo": "M"}},
            ruc="0190000000001",
        )

        self.assertEqual(resultado["incluidos"], 1)
        self.assertEqual(
            resultado["excluidos"][0]["motivo"],
            "Actividad GERENTE; excluido del décimo tercero",
        )
        self.assertEqual(resultado["filas"][0][0], "0100000005")

    def test_normaliza_enie_y_asigna_360_dias_a_parcial_con_12_periodos(self):
        rol = excel_upload([
            ["N°", "Nombre", "Cédula", "Actividad", "Actividad Sectorial", "Relación de Trabajo", "Forma Pago"],
            [1, "PEÑA MUÑOZ JUAN JOSÉ", "0100000003", "EMPLEADO", "123", "16-CTTO TIEMPO Y/O JORNADA PARCIAL", "P"],
        ], "rol.xlsx")
        periodos = [["", "2025-12", "0100000003", "PEÑA MUÑOZ JUAN JOSÉ", "16", 100, 15]]
        for mes in range(1, 12):
            periodos.append([
                "", f"2026-{mes:02d}", "0100000003",
                "PEÑA MUÑOZ JUAN JOSÉ", "16", 100, 15,
            ])
        consolidado = excel_upload([
            ["", "Consolidado de Planillas"],
            ["", "Periodo", "Cédula", "Nombre", "Rel. Trabajo", "Sueldo", "Días"],
            *periodos,
        ], "consolidado.xlsx")

        resultado = procesar_archivos_iess(
            rol,
            consolidado,
            2026,
            {"0100000003": {"sexo": "M"}},
            ruc="0190000000001",
        )

        self.assertEqual(resultado["incluidos"], 1)
        fila = resultado["filas"][0]
        self.assertEqual(fila[1], "JUAN JOSE")
        self.assertEqual(fila[2], "PENA MUNOZ")
        self.assertEqual(fila[6], "360")
        self.assertEqual(fila[8], "X")
        self.assertEqual(fila[9], "20")

