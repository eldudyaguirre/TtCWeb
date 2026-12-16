"""Campos de captura y orden del XML RDEP según el XSD publicado por el SRI."""

FIELD_GROUPS = [
    {
        "title": "Clasificación laboral RDEP",
        "fields": [
            {
                "key": "rdep_clasificacion",
                "label": "Clasificación del cargo de gerencia",
                "kind": "select",
                "choices": [
                    ("PENDIENTE", "Pendiente de confirmar"),
                    ("DEPENDENCIA", "Trabajador bajo relación de dependencia: incluir"),
                    ("MANDATARIO", "Mandatario con poder general: excluir del RDEP"),
                ],
                "internal": True,
            },
        ],
    },
    {
        "title": "Datos del trabajador",
        "fields": [
            {"key":"benGalpg","label":"Beneficio de Galápagos","kind":"select","choices":[("NO","No"),("SI","Sí")]},
            {"key":"enfcatastro","label":"Enfermedad catastrófica","kind":"select","choices":[("NO","No"),("SI","Sí")]},
            {"key":"numCargRebGastPers","label":"Cargas familiares para rebaja","kind":"number","step":"1"},
            {"key":"tipIdRet","label":"Tipo de identificación","kind":"select","choices":[("C","Cédula"),("P","Pasaporte"),("E","Identificación exterior")]},
            {"key":"idRet","label":"Identificación","kind":"text","max_length":13},
            {"key":"apellidoTrab","label":"Apellidos","kind":"text"},
            {"key":"nombreTrab","label":"Nombres","kind":"text"},
            {"key":"estab","label":"Establecimiento","kind":"text","max_length":3},
            {"key":"residenciaTrab","label":"Residencia","kind":"select","choices":[("00","Código 00"),("01","Código 01"),("02","Código 02")]},
            {"key":"paisResidencia","label":"Código de país","kind":"text","max_length":3},
            {"key":"aplicaConvenio","label":"Convenio de doble imposición","kind":"select","choices":[("SI","Sí"),("NO","No"),("NA","No aplica"),("SD","Sin dato")]},
            {"key":"tipoTrabajDiscap","label":"Condición de discapacidad","kind":"select","choices":[("01","Trabajador con discapacidad"),("02","Sustituto"),("03","Familiar bajo cuidado"),("04","No aplica"),("00","Código anterior / revisar")] },
            {"key":"porcentajeDiscap","label":"Porcentaje de discapacidad","kind":"number","step":"1"},
            {"key":"tipIdDiscap","label":"Tipo de identificación de persona con discapacidad","kind":"select","choices":[("N","No aplica"),("C","Cédula"),("P","Pasaporte"),("E","Identificación exterior")]},
            {"key":"idDiscap","label":"Identificación de persona con discapacidad","kind":"text","max_length":13,"optional":True},
        ],
    },
    {
        "title": "Ingresos",
        "fields": [
            {"key":"suelSal","label":"Sueldos y salarios"},
            {"key":"sobSuelComRemu","label":"Sobresueldos, comisiones y remuneraciones adicionales"},
            {"key":"partUtil","label":"Participación de utilidades"},
            {"key":"intGrabGen","label":"Ingresos gravados con otros empleadores"},
            {"key":"impRentEmpl","label":"Impuesto a la renta asumido por el empleador"},
            {"key":"decimTer","label":"Décimo tercero"},
            {"key":"decimCuar","label":"Décimo cuarto"},
            {"key":"fondoReserva","label":"Fondo de reserva"},
            {"key":"salarioDigno","label":"Salario digno"},
            {"key":"otrosIngRenGrav","label":"Otros ingresos gravados"},
            {"key":"ingGravConEsteEmpl","label":"Ingresos gravados con este empleador"},
        ],
    },
    {
        "title": "Gastos, aportes y deducciones",
        "fields": [
            {"key":"sisSalNet","label":"Sistema de salario neto","kind":"select","choices":[("1","Sin sistema de salario neto"),("2","Con sistema de salario neto")]},
            {"key":"apoPerIess","label":"Aporte personal al IESS"},
            {"key":"aporPerIessConOtrosEmpls","label":"Aporte personal al IESS con otros empleadores"},
            {"key":"deducVivienda","label":"Deducción vivienda"},
            {"key":"deducSalud","label":"Deducción salud"},
            {"key":"deducEduca","label":"Deducción educación (campo opcional)"},
            {"key":"deducEducartcult","label":"Deducción educación, arte y cultura"},
            {"key":"deducAliement","label":"Deducción alimentación"},
            {"key":"deducVestim","label":"Deducción vestimenta"},
            {"key":"deducArtycult","label":"Deducción arte y cultura (campo opcional)"},
            {"key":"deduccionTurismo","label":"Deducción turismo"},
            {"key":"totalGastosPers","label":"Total gastos personales (control interno; no se emite como etiqueta XML)","internal":True},
            {"key":"exoDiscap","label":"Exoneración por discapacidad"},
            {"key":"exoTerEd","label":"Exoneración tercera edad"},
        ],
    },
    {
        "title": "Resumen impositivo",
        "fields": [
            {"key":"basImp","label":"Base imponible"},
            {"key":"impRentCaus","label":"Impuesto a la renta causado"},
            {"key":"rebajaGastosPersonales","label":"Rebaja por gastos personales"},
            {"key":"impuestoRentaRebajaGastosPersonales","label":"Impuesto a la renta después de rebaja"},
            {"key":"valRetAsuOtrosEmpls","label":"Impuesto retenido/asumido por otros empleadores"},
            {"key":"valImpAsuEsteEmpl","label":"Impuesto asumido por este empleador"},
            {"key":"valRet","label":"Valor retenido"},
        ],
    },
]

EMPLOYEE_XML_ORDER = [
    "benGalpg", "enfcatastro", "numCargRebGastPers", "tipIdRet", "idRet",
    "apellidoTrab", "nombreTrab", "estab", "residenciaTrab", "paisResidencia",
    "aplicaConvenio", "tipoTrabajDiscap", "porcentajeDiscap", "tipIdDiscap", "idDiscap",
]
MONEY_XML_ORDER = [
    "suelSal", "sobSuelComRemu", "partUtil", "intGrabGen", "impRentEmpl",
    "decimTer", "decimCuar", "fondoReserva", "salarioDigno", "otrosIngRenGrav",
    "ingGravConEsteEmpl", "sisSalNet", "apoPerIess", "aporPerIessConOtrosEmpls",
    "deducVivienda", "deducSalud", "deducEduca", "deducEducartcult",
    "deducAliement", "deducVestim", "deducArtycult", "deduccionTurismo",
    "exoDiscap", "exoTerEd", "basImp", "impRentCaus",
    "rebajaGastosPersonales", "impuestoRentaRebajaGastosPersonales",
    "valRetAsuOtrosEmpls", "valImpAsuEsteEmpl", "valRet",
]
ALL_XML_FIELDS = EMPLOYEE_XML_ORDER + MONEY_XML_ORDER
INTERNAL_FIELDS = {"totalGastosPers", "rdep_clasificacion"}
