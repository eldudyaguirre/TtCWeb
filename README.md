# TotalCounts Web

Portal web de TotalCounts.

## Objetivo

La plataforma tendrá dos áreas principales:

- **Portal de clientes:** acceso autenticado para consultar y descargar reportes de ventas, gastos, retenciones y roles de pago.
- **Administración interna:** gestión de clientes, empresas, usuarios, bases de datos y procesos de alimentación de información.

A futuro se incorporará un proceso automatizado para consultar información del SRI, procesar los comprobantes y alimentar PostgreSQL.

## Desarrollo

Proyecto Django ejecutado con Python 3.12 y Poetry.

## Datos sensibles

Las credenciales y variables de entorno se mantienen fuera del repositorio mediante el archivo `.env`.

## Worker IESS – Décimo Tercero

El proceso de consulta automática del Décimo Tercero funciona en un worker independiente del worker RDEP.

Después de actualizar el código y aplicar migraciones, iniciar el proceso con:

```powershell
poetry run python manage.py migrate
poetry run python manage.py iess_decimo_tercero_worker --interval 5
```

Para diagnóstico con Chromium visible:

```powershell
poetry run python manage.py iess_decimo_tercero_worker --once --headful
```

El worker consulta el rol de empleados y el consolidado IESS (diciembre del año anterior a noviembre del año seleccionado), guarda los Excel y genera el CSV del Décimo Tercero en la carpeta documental del cliente. Debe ejecutarse como servicio independiente en el servidor. No reemplaza ni modifica el worker RDEP.
