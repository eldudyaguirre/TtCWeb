from io import BytesIO
from decimal import Decimal, InvalidOperation
import hashlib
from functools import wraps
import mimetypes
from pathlib import Path

from django.contrib import messages
from django.db import connection, connections
from django.db.models import Count
from django.db.models.functions import TruncDate
from django.utils import timezone
from datetime import datetime, timedelta
from urllib.parse import urlencode
from django.shortcuts import get_object_or_404, redirect, render
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.utils.html import escape
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.hashers import check_password, make_password

from .models import AdminPerfil, Cliente, UsuarioCliente, VisitaWeb, Suscriptor, RebeficsSocio, RequerimientoContacto, HistorialRequerimientoContacto

from .services.rebefics_import import MAX_APS_XML_BYTES, parse_aps_xml


ADMIN_SESSION_KEY = 'admin_portal'
ADMIN_USERNAME_KEY = 'admin_username'
ADMIN_NAME_KEY = 'admin_name'
ADMIN_WORKER_KEY = 'admin_worker'


def admin_required(view_func):
    """Protege las vistas del portal administrativo con la sesión propia de TotalCounts."""
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.session.get(ADMIN_SESSION_KEY):
            return redirect('admin_login')
        return view_func(request, *args, **kwargs)
    return wrapped


@csrf_exempt
def conta_certificado_ruc(request):
    """Recibe desde Conta el Certificado de RUC descargado del SRI."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)

    token = request.headers.get('X-TotalCounts-Internal', '').strip()
    if not token or token != settings.CONTA_INTERNAL_TOKEN:
        return JsonResponse({'error': 'No autorizado.'}, status=401)

    ruc = request.POST.get('ruc', '').strip()
    if len(ruc) != 13 or not ruc.isdigit():
        return JsonResponse({'error': 'RUC inválido.'}, status=400)

    cliente = Cliente.objects.filter(
        ruccedcli=ruc,
        activo=True,
    ).first()
    if cliente is None:
        return JsonResponse(
            {'error': 'El RUC no existe o el cliente no está activo.'},
            status=404,
        )

    uploaded = request.FILES.get('certificado_ruc')
    if uploaded is None:
        return JsonResponse(
            {'error': 'No se recibió el archivo certificado_ruc.'},
            status=400,
        )

    contenido = uploaded.read()
    if not contenido.startswith(b'%PDF'):
        return JsonResponse(
            {'error': 'El archivo recibido no es un PDF válido.'},
            status=400,
        )

    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    relative_path = f'{ruc}/documentos/ruc/certificado_ruc.pdf'
    target_path = data_root() / ruc / 'documentos' / 'ruc' / 'certificado_ruc.pdf'
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(contenido)

    sha256 = hashlib.sha256(contenido).hexdigest()
    archivo, creado = Archivo.objects.update_or_create(
        ruta_relativa=relative_path,
        defaults={
            'cliente': cliente,
            'tipo': Archivo.Tipo.PDF,
            'nombre_original': 'certificado_ruc.pdf',
            'nombre_fisico': 'certificado_ruc.pdf',
            'extension': '.pdf',
            'mime_type': 'application/pdf',
            'tamano': len(contenido),
            'sha256': sha256,
            'creado_por': None,
            'activo': True,
        },
    )

    return JsonResponse({
        'ok': True,
        'ruc': ruc,
        'ruta_relativa': archivo.ruta_relativa,
        'tamano': archivo.tamano,
        'sha256': sha256,
        'creado': creado,
    })



def _admin_required(request):
    return request.session.get(ADMIN_SESSION_KEY, False)


def admin_login(request):
    if request.session.get(ADMIN_SESSION_KEY):
        return redirect('admin_dashboard')

    error = ''
    username = ''

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')

        if not username or not password:
            error = 'Ingresa el usuario y la contraseña.'
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    '''
                    SELECT usrname, nomusuari, conusuari
                    FROM seguridad
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    LIMIT 1
                    ''',
                    [username],
                )
                usuario = cursor.fetchone()

            if usuario:
                usuario_db, nombre_db, clave_db = usuario
                clave_db = '' if clave_db is None else str(clave_db)
                valido = False

                # Soporta tanto las claves heredadas almacenadas como texto
                # como hashes Django, si en el futuro se migran.
                if clave_db.startswith(('pbkdf2_', 'argon2$', 'bcrypt$', 'scrypt$')):
                    try:
                        valido = check_password(password, clave_db)
                    except Exception:
                        valido = False
                else:
                    valido = password == clave_db

                if valido:
                    request.session[ADMIN_SESSION_KEY] = True
                    request.session[ADMIN_USERNAME_KEY] = str(usuario_db).strip()
                    request.session[ADMIN_NAME_KEY] = str(nombre_db or usuario_db).strip()
                    request.session[ADMIN_WORKER_KEY] = False
                    request.session.set_expiry(1800)
                    return redirect('admin_dashboard')

            error = 'Usuario o contraseña inválidos.'

    return render(
        request,
        'admin/login.html',
        {
            'error': error,
            'username': username,
        },
    )



@csrf_exempt
def conta_worker_error(request):
    """Recibe errores internos de Conta y los reporta por el SMTP de TtCWeb."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)

    token = request.headers.get('X-TotalCounts-Internal', '').strip()
    if not token or token != settings.CONTA_INTERNAL_TOKEN:
        return JsonResponse({'error': 'No autorizado.'}, status=401)

    try:
        import json
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'JSON inválido.'}, status=400)

    worker = str(payload.get('worker') or '-').strip()
    usuario = str(payload.get('usuario') or '-').strip()
    equipo = str(payload.get('equipo') or '-').strip()
    job_id = str(payload.get('job_id') or '-').strip()
    ruc = str(payload.get('ruc') or '-').strip()
    anio = str(payload.get('anio') or '-').strip()
    mes = str(payload.get('mes') or '-').strip()
    tipo = str(payload.get('tipo_comprobante') or '-').strip()
    operacion = str(payload.get('operacion') or '-').strip()
    error_tipo = str(payload.get('error_tipo') or 'Exception').strip()
    error_mensaje = str(payload.get('error_mensaje') or '-').strip()
    traceback_texto = str(payload.get('traceback') or '-')

    asunto = f'[Conta] Error SRI Worker | {worker} | job {job_id}'
    cuerpo = f"""Conta - ERROR AUTOMÁTICO DEL SRI WORKER

Worker: {worker}
Usuario: {usuario}
Equipo: {equipo}
Job ID: {job_id}
RUC: {ruc}
Año: {anio}
Mes: {mes}
Tipo comprobante: {tipo}
Operación: {operacion}

Error: {error_tipo}: {error_mensaje}

Traceback completo:
{traceback_texto}
"""

    try:
        from django.core.mail import send_mail
        send_mail(
            asunto,
            cuerpo,
            settings.DEFAULT_FROM_EMAIL,
            [getattr(settings, 'BUG_REPORT_RECIPIENT', 'eldudyaguirre@gmail.com')],
            fail_silently=False,
        )
        return JsonResponse({'ok': True})
    except Exception as exc:
        return JsonResponse({'error': f'No se pudo enviar el correo: {exc}'}, status=500)


def admin_logout(request):
    request.session.pop(ADMIN_SESSION_KEY, None)
    request.session.pop(ADMIN_USERNAME_KEY, None)
    request.session.pop(ADMIN_NAME_KEY, None)
    request.session.pop(ADMIN_WORKER_KEY, None)
    return redirect('admin_login')


def _admin_conciliacion_cliente(cliente, anio=None):
    """Obtiene la conciliación mensual de ventas y compras."""
    db_name = str(cliente.ruccedcli).strip()
    alias = f'cliente_{db_name}'
    if alias not in connections.databases:
        base = settings.DATABASES['default'].copy()
        base['NAME'] = db_name
        connections.databases[alias] = base

    db = connections[alias]

    with db.cursor() as cursor:
        cursor.execute("""
            SELECT DISTINCT anio
            FROM (
                SELECT EXTRACT(YEAR FROM CASE WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$' THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY') ELSE NULLIF(TRIM(fecfactur::text), '')::date END)::integer AS anio
                FROM ventas
                WHERE fecfactur IS NOT NULL
                UNION
                SELECT TRIM("año"::text)::integer AS anio
                FROM comprasnue
                WHERE TRIM("año"::text) ~ '^\d{4}$'
            ) periodos
            WHERE anio IS NOT NULL
            ORDER BY anio DESC
        """)
        anios = [int(row[0]) for row in cursor.fetchall()]

    if not anios:
        return {
            'anio': anio or 0, 'anios': [], 'meses': [],
            'mes_final_nombre': '',
            'totales': {
                'ventas': 0, 'compras': 0, 'retrenta': 0,
                'retiva': 0, 'resultado': 0, 'retenciones': 0,
            },
        }

    try:
        anio = int(anio)
    except (TypeError, ValueError):
        anio = anios[0]

    if anio not in anios:
        anio = anios[0]

    with db.cursor() as cursor:
        cursor.execute("""
            WITH meses AS (
                SELECT generate_series(1, 12) AS mes
            ),
            ventas_mes AS (
                SELECT
                    EXTRACT(
                        MONTH FROM CASE
                            WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                                THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                            ELSE NULLIF(TRIM(fecfactur::text), '')::date
                        END
                    )::integer AS mes,
                    COALESCE(SUM(
                        COALESCE(NULLIF(NULLIF(TRIM(basenoobj::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva0::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva5::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva8::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva12::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva14::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva15::text), ''), '.'), '0')::numeric
                    ), 0) AS ventas,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retrenta::text), ''), '.'), '0')::numeric), 0) AS retrenta,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retiva::text), ''), '.'), '0')::numeric), 0) AS retiva
                FROM ventas
                WHERE fecfactur IS NOT NULL
                AND EXTRACT(
                    YEAR FROM CASE
                        WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                            THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                        ELSE NULLIF(TRIM(fecfactur::text), '')::date
                    END
                )::integer = %s
                
                GROUP BY EXTRACT(
                    MONTH FROM CASE
                        WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                            THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                        ELSE NULLIF(TRIM(fecfactur::text), '')::date
                    END
                )::integer
            ),
            compras_mes AS (
                SELECT
                    TRIM(mes::text)::integer AS mes,
                    COALESCE(SUM(
                        CASE
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '11') THEN
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') = '04' THEN -(
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            )
                            ELSE 0
                        END
                    ), 0) AS compras
                FROM comprasnue
                WHERE TRIM("año"::text) = %s
                  AND TRIM(mes::text) ~ '^\\d{1,2}$'
                  AND TRIM(mes::text)::integer BETWEEN 1 AND 12
                  AND LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '04', '11')
                GROUP BY TRIM(mes::text)::integer
            )
            SELECT
                m.mes,
                COALESCE(v.ventas, 0),
                COALESCE(c.compras, 0),
                COALESCE(v.retrenta, 0),
                COALESCE(v.retiva, 0)
            FROM meses m
            LEFT JOIN ventas_mes v ON v.mes = m.mes
            LEFT JOIN compras_mes c ON c.mes = m.mes
            ORDER BY m.mes
        """, [str(anio), str(anio)])
        rows = cursor.fetchall()

    nombres = [
        'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
        'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE'
    ]

    meses = []
    for mes, ventas, compras, retrenta, retiva in rows:
        meses.append({
            'nombre': nombres[int(mes) - 1],
            'ventas': ventas or 0,
            'compras': compras or 0,
            'retrenta': retrenta or 0,
            'retiva': retiva or 0,
        })

    totales = {
        campo: sum((m[campo] for m in meses), 0)
        for campo in ('ventas', 'compras', 'retrenta', 'retiva')
    }
    totales['resultado'] = totales['ventas'] - totales['compras']
    totales['retenciones'] = totales['retrenta'] + totales['retiva']

    return {
        'anio': anio,
        'anios': anios,
        'meses': meses,
        'mes_final_nombre': 'DICIEMBRE',
        'totales': totales,
    }


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_eliminar(request, ruc):
    """Elimina un comprobante de compras seleccionado desde el reporte administrativo."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip()

    if not numcompra and not (proveedor_ruc and documento):
        return JsonResponse({'ok': False, 'error': 'No se recibió un identificador suficiente para eliminar la compra.'}, status=400)

    alias = f'cliente_{cliente.ruccedcli}'
    db = None
    try:
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
        with db.cursor() as cursor:
            cursor.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema='public' AND table_name='comprasnue'
            """)
            cols = {row[0] for row in cursor.fetchall()}
            if not cols:
                return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)

            conditions = []
            params = []
            if numcompra and 'numcompra' in cols:
                conditions.append('"numcompra"::text=%s')
                params.append(numcompra)

            if proveedor_ruc and 'ruccedprovee' in cols:
                conditions.append('"ruccedprovee"::text=%s')
                params.append(proveedor_ruc)

            if documento:
                partes = documento.split('-')
                if len(partes) != 3:
                    return JsonResponse({'ok': False, 'error': 'El número de factura no tiene el formato esperado.'}, status=400)
                for column, value in zip(('numest', 'numptoemi', 'numsec'), partes):
                    if column not in cols:
                        return JsonResponse({'ok': False, 'error': f'No existe el campo {column} en comprasnue.'}, status=500)
                    conditions.append(f'"{column}"::text=%s')
                    params.append(value.strip())

            if autorizacion and 'numaut' in cols:
                conditions.append('"numaut"::text=%s')
                params.append(autorizacion)

            if not conditions:
                return JsonResponse({'ok': False, 'error': 'No se pudo construir un identificador seguro para la compra.'}, status=400)

            where = ' AND '.join(conditions)
            cursor.execute(f'DELETE FROM comprasnue WHERE {where} RETURNING numcompra', params)
            deleted = cursor.fetchall()

            if not deleted:
                db.rollback()
                return JsonResponse({'ok': False, 'error': 'No se encontró el comprobante; no se eliminó ningún registro.'}, status=404)
            if len(deleted) != 1:
                db.rollback()
                return JsonResponse({'ok': False, 'error': f'El identificador coincide con {len(deleted)} registros. No se eliminó ninguno para evitar borrar compras adicionales.'}, status=409)

        db.commit()
        return JsonResponse({'ok': True, 'message': 'Comprobante eliminado correctamente.'})
    except Exception as exc:
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        return JsonResponse({'ok': False, 'error': f'No se pudo eliminar el comprobante: {type(exc).__name__}: {exc}'}, status=500)


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
@admin_required
def admin_cliente_nuevo(request):
    """Formulario para registrar clientes nuevos desde TtCWeb."""
    if request.method == 'POST':
        datos = {
            'nomclient': request.POST.get('nomclient', '').strip(),
            'ruccedcli': request.POST.get('ruccedcli', '').strip(),
            'dirclient': request.POST.get('dirclient', '').strip(),
            'teldomcli': request.POST.get('teldomcli', '').strip(),
            'teloficli': request.POST.get('teloficli', '').strip(),
            'telcelcli': request.POST.get('telcelcli', '').strip(),
            'telfaxcli': request.POST.get('telfaxcli', '').strip(),
            'corelectr': request.POST.get('corelectr', '').strip(),
            'tipo_contribuyente': request.POST.get('tipo_contribuyente', '').strip().upper(),
            'rep_legal': request.POST.get('rep_legal', '').strip(),
            'ocuclient': request.POST.get('ocuclient', '').strip(),
            'antperson': request.POST.get('antperson', '').strip(),
            'semensual': request.POST.get('semensual', 'Mensual').strip(),
            'diadeclaracion': request.POST.get('diadeclaracion', '').strip(),
        }
        errores = []
        identificacion = datos['ruccedcli']
        ruc = identificacion  # Se conserva el nombre local por compatibilidad con el INSERT histórico.
        if not identificacion.isdigit() or len(identificacion) not in (10, 13):
            errores.append('Ingresa una cédula de 10 dígitos o un RUC de 13 dígitos.')
        elif len(identificacion) == 13 and not identificacion.endswith('001'):
            errores.append('El RUC debe tener 13 dígitos y terminar en 001.')
        else:
            # El noveno dígito de la cédula o del RUC determina el día de presentación de la DPT.
            dias_por_digito = {'1': '10', '2': '12', '3': '14', '4': '16', '5': '18', '6': '20', '7': '22', '8': '24', '9': '26', '0': '28'}
            datos['diadeclaracion'] = dias_por_digito[identificacion[8]]
            # Una cédula identifica a una persona natural; no se registra como persona jurídica.
            if len(identificacion) == 10:
                datos['tipo_contribuyente'] = 'PERSONA NATURAL'
                datos['rep_legal'] = ''
        if not datos['nomclient']:
            errores.append('La razón social o nombre es obligatorio.')
        if not datos['dirclient']:
            errores.append('La dirección es obligatoria.')
        if datos['tipo_contribuyente'] not in ('PERSONA NATURAL', 'PERSONA JURIDICA'):
            errores.append('Selecciona si el contribuyente es PERSONA NATURAL o PERSONA JURIDICA.')
        elif datos['tipo_contribuyente'] == 'PERSONA JURIDICA' and not datos['rep_legal']:
            errores.append('Ingresa el Representante Legal para las personas jurídicas.')
        elif datos['tipo_contribuyente'] == 'PERSONA NATURAL':
            datos['rep_legal'] = ''
        if datos['semensual'] not in ('Mensual', 'Semestral', 'Anual'):
            errores.append('Selecciona una periodicidad válida.')
        if datos['diadeclaracion'] and datos['diadeclaracion'] not in {
            '10', '12', '14', '16', '18', '20', '22', '24', '26', '28'
        }:
            errores.append('Selecciona un día de declaración válido.')
        try:
            limite_credito = float(request.POST.get('limcredit') or 0)
            dias_credito = int(request.POST.get('numdiacre') or 0)
            tarifa = round(float(request.POST.get('tarifa') or 0), 2)
            porcentajes = [
                float(request.POST.get('porretfuebie') or 0),
                float(request.POST.get('porretivabie') or 0),
                float(request.POST.get('porretfueser') or 0),
                float(request.POST.get('porretivaser') or 0),
            ]
            if limite_credito < 0 or dias_credito < 0 or tarifa < 0 or any(p < 0 for p in porcentajes):
                errores.append('Los valores numéricos no pueden ser negativos.')
        except (TypeError, ValueError):
            limite_credito, dias_credito, tarifa = 0, 0, 0
            porcentajes = [0, 0, 0, 0]
            errores.append('Revisa los valores numéricos ingresados.')
        if Cliente.objects.filter(ruccedcli=ruc).exists():
            errores.append('Ya existe un cliente registrado con esa cédula o RUC.')

        if errores:
            for error in errores:
                messages.error(request, error)
            return render(request, 'admin/cliente_nuevo.html', {'datos': request.POST, 'dias': (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)})

        try:
            # Preparar primero la base individual. Si falla, no se registra
            # un cliente huérfano en la base maestra.
            from .services.client_database import ensure_client_database
            ensure_client_database(ruc)

            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.clientes (
                        ruccedcli, nomclient, dirclient, teldomcli, teloficli,
                        telcelcli, telfaxcli, ocuclient, antperson, limcredit,
                        salcuenta, salantici, salnotcre, numdiacre, codcuecon,
                        porretfuebie, porretivabie, porretfueser, porretivaser,
                        salvencid1, salvencid2, salvencid3, salvencid4, tarifa,
                        corelectr, codcueant, codcuencr, diadeclaracion, semensual,
                        automatizado, activo, acceso_ttcweb,
                        tipo_contribuyente, rep_legal
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        0, 0, 0, %s, %s, %s, %s, %s, %s,
                        0, 0, 0, 0, %s, %s, %s, %s, %s, %s,
                        %s, %s, FALSE, %s, %s
                    )
                    """,
                    [
                        ruc, datos['nomclient'], datos['dirclient'],
                        datos['teldomcli'] or ' ', datos['teloficli'] or ' ',
                        datos['telcelcli'] or ' ', datos['telfaxcli'] or ' ',
                        datos['ocuclient'] or ' ', datos['antperson'] or ' ',
                        limite_credito, dias_credito,
                        request.POST.get('codcuecon', '').strip() or ' ',
                        porcentajes[0], porcentajes[1], porcentajes[2], porcentajes[3],
                        tarifa, datos['corelectr'] or ' ',
                        request.POST.get('codcueant', '').strip() or ' ',
                        request.POST.get('codcuencr', '').strip() or ' ',
                        datos['diadeclaracion'] or ' ',
                        datos['semensual'],
                        request.POST.get('automatizado') == 'on',
                        request.POST.get('activo') == 'on',
                        datos['tipo_contribuyente'],
                        datos['rep_legal'],
                    ],
                )
            messages.success(request, 'Cliente registrado y base de datos preparada correctamente.')
            return redirect('admin_cliente', ruc=ruc)
        except Exception as exc:
            messages.error(request, f'No se pudo registrar el cliente: {exc}')
            return render(request, 'admin/cliente_nuevo.html', {'datos': request.POST, 'dias': (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)})

    return render(request, 'admin/cliente_nuevo.html', {'datos': {}, 'dias': (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)})


def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        # Leer el valor enviado y confirmar que el navegador incluyó el campo.
        valores_rep_legal = request.POST.getlist('rep_legal')
        if not valores_rep_legal:
            campos_recibidos = ', '.join(sorted(request.POST.keys()))
            messages.error(
                request,
                'Django no recibió el campo Representante Legal. '
                f'Campos recibidos: {campos_recibidos or "(ninguno)"}.',
            )
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        representante_legal = valores_rep_legal[-1].strip()
        cliente.rep_legal = representante_legal

        # Actualizar los datos generales.
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE public.clientes
                SET dirclient = %s,
                    teldomcli = %s,
                    teloficli = %s,
                    telcelcli = %s,
                    corelectr = %s,
                    ocuclient = %s
                WHERE ruccedcli = %s
                """,
                [
                    cliente.dirclient,
                    cliente.teldomcli,
                    cliente.teloficli,
                    cliente.telcelcli,
                    cliente.corelectr,
                    cliente.ocuclient,
                    cliente.ruccedcli,
                ],
            )
            filas_actualizadas = cursor.rowcount

        # Actualizar exclusivamente el representante legal.
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE public.clientes
                SET rep_legal = %s
                WHERE ruccedcli = %s
                RETURNING ruccedcli
                """,
                [representante_legal, cliente.ruccedcli],
            )
            fila_rep_legal = cursor.fetchone()

        # Volver a consultar la fila después de cerrar el cursor/operación.
        # Esta es la comprobación del valor que realmente quedó almacenado.
        cliente.refresh_from_db()
        representante_en_bd = cliente.rep_legal or ''

        if not filas_actualizadas:
            messages.error(
                request,
                'No se actualizaron los datos generales: no se encontró el cliente en public.clientes.',
            )
        elif fila_rep_legal is None:
            messages.error(
                request,
                'No se encontró la fila del cliente al guardar Representante Legal. '
                f'RUC utilizado: {cliente.ruccedcli!r}.',
            )
        elif representante_en_bd != representante_legal:
            messages.error(
                request,
                'PostgreSQL no conservó el valor de Representante Legal después de guardar. '
                f'Valor recibido por Django: {representante_legal!r}. '
                f'Valor leído nuevamente desde public.clientes: {representante_en_bd!r}.',
            )
        else:
            messages.success(
                request,
                'Datos del cliente y Representante Legal guardados y verificados en PostgreSQL.',
            )
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    servicios_por_facturar_total = Decimal('0.00')
    if db_status == 'Conectada':
        try:
            with client_connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(SUM(COALESCE(canfactur, 0) * COALESCE(preitefac, 0)), 0)
                    FROM public.prefactura
                    WHERE LPAD(TRIM(COALESCE(ruc::text, '')), 13, '0') = LPAD(%s, 13, '0')
                    """,
                    [ruc_cliente],
                )
                servicios_por_facturar_total = Decimal(str(cursor.fetchone()[0] or 0))
        except Exception as exc:
            client_connection.rollback()
            db_error = f'No se pudo consultar servicios por facturar: {exc}'

    # Los documentos del popup deben calcularse en la definición efectiva de
    # admin_cliente (esta es la última definición del archivo y por tanto la
    # que Python utiliza).
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruc_documentos_dir = data_root() / ruc_cliente / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }

    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = (
            data_root()
            / ruc_cliente
            / 'documentos'
            / 'legales'
            / nombre_archivo
        )
        documentos_legales[clave] = ruta_legal.is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'servicios_por_facturar_total': servicios_por_facturar_total,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_reparar_ventas(request):
    """Endpoint JSON dedicado para iniciar la reparación tributaria de ventas."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    ruc = request.POST.get('ruc', '').strip()
    try:
        anio = int(request.POST.get('anio', ''))
        mes = int(request.POST.get('mes', ''))
        if not 2000 <= anio <= 2100 or not 1 <= mes <= 12:
            raise ValueError('El año o mes seleccionado no es válido.')

        cliente = Cliente.objects.filter(activo=True, ruccedcli=ruc).first()
        if cliente is None:
            return JsonResponse({'ok': False, 'error': 'Seleccione un cliente activo válido.'}, status=400)

        ultimo_dia = __import__('calendar').monthrange(anio, mes)[1]
        fechas = [f'{anio:04d}-{mes:02d}-{dia:02d}' for dia in range(1, ultimo_dia + 1)]
        resultado = _conta_reparar_ventas_diferencias(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            ruc=str(cliente.ruccedcli).strip(),
            anio=anio,
            mes=mes,
            dias_objetivo=fechas,
        )
        if not resultado.get('job_id'):
            return JsonResponse({
                'ok': False,
                'error': resultado.get('aviso') or resultado.get('mensaje') or 'Conta no devolvió un identificador de trabajo.',
            }, status=502)
        return JsonResponse({
            'ok': True,
            'job_id': resultado['job_id'],
            'estado': resultado.get('estado', 'pendiente'),
            'mensaje': resultado.get('mensaje', 'Revisión tributaria enviada a Conta.'),
            'dias_objetivo': len(fechas),
        })
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except RuntimeError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()
    accion = request.POST.get('accion', '').strip() if request.method == 'POST' else request.GET.get('accion', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') == 'reparar_ventas_diferencias':
        # Esta acción llega por AJAX desde el panel SRI. La reparación debe
        # revisar todas las fechas del período, no solo los días con conteos distintos.
        import json
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            return JsonResponse({'ok': False, 'error': 'Seleccione un cliente activo válido.'}, status=400)
        try:
            anio_num = int(anio)
            mes_num = int(mes)
            if not 2000 <= anio_num <= 2100 or not 1 <= mes_num <= 12:
                raise ValueError('El año o mes seleccionado no es válido.')
            ultimo_dia = __import__('calendar').monthrange(anio_num, mes_num)[1]
            fechas = [f'{anio_num:04d}-{mes_num:02d}-{dia:02d}' for dia in range(1, ultimo_dia + 1)]
            usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
            resultado = _conta_reparar_ventas_diferencias(
                usuario=usuario,
                ruc=str(cliente.ruccedcli).strip(),
                anio=anio_num,
                mes=mes_num,
                dias_objetivo=fechas,
            )
            return JsonResponse({
                'ok': True,
                'job_id': resultado.get('job_id'),
                'estado': resultado.get('estado', 'pendiente'),
                'mensaje': resultado.get('mensaje', 'Reparación de valores tributarios enviada a Conta.'),
                'dias_objetivo': len(fechas),
            })
        except (ValueError, RuntimeError) as exc:
            return JsonResponse({'ok': False, 'error': str(exc)}, status=502)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'validar_ventas', 'validar_notas_credito_emitidas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_notas_credito_emitidas':
                    resultado = _conta_validar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de notas de crédito emitidas contra el SRI fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'accion': accion,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Total de servicios pendientes de facturación en la BD del cliente.
    # Prefactura se filtra por el RUC del cliente en el campo ruc.
    servicios_por_facturar_total = Decimal('0.00')
    ruc_cliente = str(cliente.ruccedcli).strip()
    if db_status == 'Conectada':
        try:
            with client_connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(SUM(COALESCE(preitefac, 0)), 0)
                    FROM public.prefactura
                    WHERE TRIM(COALESCE(ruc::text, '')) = %s
                    """,
                    [ruc_cliente],
                )
                servicios_por_facturar_total = Decimal(str(cursor.fetchone()[0] or 0))
        except Exception as exc:
            client_connection.rollback()
            import logging
            logging.getLogger(__name__).exception(
                'Error consultando servicios por facturar | RUC=%s', ruc_cliente
            )
            db_error = f'No se pudo consultar servicios por facturar: {exc}'

    # Estado de los documentos legales del cliente.
    # Esta es la definición efectiva de admin_cliente (el archivo conserva
    # definiciones históricas), por lo que el contexto debe construirse aquí.
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    documentos_root = data_root() / ruc_cliente / 'documentos'
    ruc_root = documentos_root / 'ruc'
    certificado_ruc_path = ruc_root / 'certificado_ruc.pdf'

    # Compatibilidad con archivos creados con nombres físicos anteriores.
    if not certificado_ruc_path.is_file() and ruc_root.is_dir():
        candidatos = sorted(
            ruc_root.glob('*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos[0] if candidatos else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    for clave, nombre_archivo in {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }.items():
        documentos_legales[clave] = (
            documentos_root / 'legales' / nombre_archivo
        ).is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'servicios_por_facturar_total': servicios_por_facturar_total,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_rebefics(request, ruc):
    """Gestiona los archivos APS/REBEFICS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    total_socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).count()
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'rebefics'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
        except (TypeError, ValueError):
            anio = 0

        subido = request.FILES.get('archivo_rebefics')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not subido:
            error = 'Selecciona el archivo APS/REBEFICS.'
        elif not subido.name.lower().endswith(('.zip', '.xml')):
            error = 'Solo se permiten archivos .ZIP o .XML.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            extension = Path(subido.name).suffix.lower()
            # Conservar el nombre original del archivo enviado por el usuario/SRI.
            nombre = Path(subido.name).name.strip()
            if not nombre or nombre in {'.', '..'}:
                error = 'El nombre del archivo no es válido.'
            else:
                carpeta = raiz / str(anio)
                destino = carpeta / nombre
                relativo = (Path(ruc_cliente) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
                existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
                if existente or destino.exists():
                    error = f'Ya existe un archivo con el nombre {nombre} para el año {anio}. Puedes cargar otro anexo usando su nombre original.'
                else:
                    contenido = subido.read()
                    valido = True
                    if extension == '.xml':
                        try:
                            ET.fromstring(contenido)
                        except ET.ParseError:
                            valido = False
                    else:
                        import io
                        import zipfile
                        try:
                            with zipfile.ZipFile(io.BytesIO(contenido)) as paquete:
                                valido = paquete.testzip() is None
                        except zipfile.BadZipFile:
                            valido = False
                    if not valido:
                        error = 'El archivo seleccionado no es un XML válido o un ZIP íntegro.'
                    else:
                        carpeta.mkdir(parents=True, exist_ok=True)
                        destino.write_bytes(contenido)
                        try:
                            Archivo.objects.create(
                                cliente=cliente,
                                tipo=Archivo.Tipo.XML if extension == '.xml' else Archivo.Tipo.DOCUMENTO,
                                nombre_original=nombre,
                                nombre_fisico=nombre,
                                ruta_relativa=relativo,
                                extension=extension,
                                mime_type='application/xml' if extension == '.xml' else 'application/zip',
                                tamano=len(contenido),
                                sha256=hashlib.sha256(contenido).hexdigest(),
                                creado_por=None,
                                activo=True,
                            )
                        except Exception:
                            destino.unlink(missing_ok=True)
                            raise
                        exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for ruta in raiz.glob('*/*') if raiz.is_dir() else []:
        if not ruta.is_file() or not ruta.name.upper().startswith('APS'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        stat = ruta.stat()
        registros.append({
            'nombre': ruta.name, 'anio': anio_archivo, 'tamano': stat.st_size,
            'fecha': datetime.fromtimestamp(stat.st_mtime),
        })

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    # Permite cargar ATS de los últimos ocho ejercicios fiscales, además de conservar años históricos disponibles.
    anios_formulario = sorted(
        anios_disponibles | set(range(anio_actual - 7, anio_actual + 1)),
        reverse=True,
    )
    return render(request, 'admin/rebefics.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_rebefics': error, 'exito_rebefics': exito,
        'total_registros': len(registros),
        'trabajos_iess': trabajos_iess, 'total_socios': total_socios,
    })


@admin_required
def admin_rebefics_descargar(request, ruc, anio, nombre):
    """Descarga un archivo APS/REBEFICS usando el año de su carpeta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if not str(anio).isdigit() or not 2000 <= int(anio) <= 2100:
        raise Http404('Año no válido.')
    if Path(nombre).name != nombre or Path(nombre).suffix.lower() not in ('.xml', '.zip'):
        raise Http404('Archivo APS/REBEFICS no válido.')
    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/zip' if ruta.suffix.lower() == '.zip' else 'application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_ats(request, ruc):
    """Carga, lista y descarga los archivos ATS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'ats'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
            mes = int(request.POST.get('mes', ''))
        except (TypeError, ValueError):
            anio, mes = 0, 0

        subido = request.FILES.get('archivo_ats')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not 1 <= mes <= 12:
            error = 'Selecciona un mes válido.'
        elif not subido:
            error = 'Selecciona el archivo XML del ATS.'
        elif not subido.name.lower().endswith('.xml'):
            error = 'Solo se permiten archivos con extensión .xml.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            nombre = f'AT-{mes:02d}{anio}.xml'
            carpeta = raiz / str(anio)
            destino = carpeta / nombre
            relativo = (Path(ruc_cliente) / 'anexos' / 'ats' / str(anio) / nombre).as_posix()
            existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
            if existente or destino.exists():
                error = f'Ya existe un ATS registrado para {mes:02d}/{anio}. Descarga el archivo existente antes de cargar otro.'
            else:
                contenido = subido.read()
                try:
                    ET.fromstring(contenido)
                except ET.ParseError:
                    error = 'El archivo seleccionado no contiene un XML válido o está incompleto.'
                else:
                    carpeta.mkdir(parents=True, exist_ok=True)
                    destino.write_bytes(contenido)
                    try:
                        Archivo.objects.create(
                            cliente=cliente, tipo=Archivo.Tipo.XML,
                            nombre_original=nombre, nombre_fisico=nombre,
                            ruta_relativa=relativo, extension='.xml',
                            mime_type='application/xml', tamano=len(contenido),
                            sha256=hashlib.sha256(contenido).hexdigest(),
                            creado_por=None, activo=True,
                        )
                    except Exception:
                        destino.unlink(missing_ok=True)
                        raise
                    exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for archivo in Archivo.objects.filter(
        cliente=cliente, tipo=Archivo.Tipo.XML, activo=True,
        ruta_relativa__contains='/anexos/ats/'
    ).order_by('-creado_en'):
        ruta = data_root() / Path(archivo.ruta_relativa)
        if not ruta.is_file() or not ruta.name.upper().startswith('AT-'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                          'tamano': archivo.tamano, 'fecha': archivo.creado_en})

    # Incluye XML históricos presentes en disco aunque aún no estén registrados en la tabla.
    if raiz.is_dir():
        for ruta in raiz.glob('*/*.xml'):
            if not ruta.name.upper().startswith('AT-'):
                continue
            try:
                anio_archivo = int(ruta.parent.name)
            except ValueError:
                continue
            if not any(item['nombre'] == ruta.name and item['anio'] == anio_archivo for item in registros):
                stat = ruta.stat()
                registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                                  'tamano': stat.st_size, 'fecha': datetime.fromtimestamp(stat.st_mtime)})
            anios_disponibles.add(anio_archivo)

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/ats.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_ats': error, 'exito_ats': exito,
        'total_registros': len(registros),
    })


@admin_required
def admin_ats_descargar(request, ruc, nombre):
    """Entrega el XML ATS desde la carpeta privada del cliente."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_ats_ver(request, ruc, nombre):
    """Abre un XML ATS en el navegador después de validar su ruta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = (data_root() / relativo).resolve()
    raiz = (data_root() / str(cliente.ruccedcli).strip() / 'anexos' / 'ats').resolve()
    if not ruta.is_relative_to(raiz) or not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/xml')
    response['Content-Disposition'] = f'inline; filename="{nombre}"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_required
def admin_ats_eliminar(request, ruc, nombre):
    """Elimina un XML ATS tras validar cliente, nombre y método POST."""
    from pathlib import Path
    from .services.archivos.storage import data_root
    from .models.archivo import Archivo

    if request.method != 'POST':
        return HttpResponse('Método no permitido.', status=405)
    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = (data_root() / relativo).resolve()
    raiz = (data_root() / str(cliente.ruccedcli).strip() / 'anexos' / 'ats').resolve()
    if not ruta.is_relative_to(raiz) or not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')

    registro = Archivo.objects.filter(cliente=cliente, ruta_relativa=relativo, activo=True).first()
    ruta.unlink()
    if registro:
        registro.activo = False
        registro.save(update_fields=['activo'])
    messages.success(request, f'El archivo {nombre} fue eliminado correctamente.')
    return redirect('admin_ats', ruc=ruc)


@admin_required
def admin_rebefics_socios(request, ruc):
    """Administra la base de datos reutilizable de socios y beneficiarios finales."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).select_related('relacionado_con')
    editar_id = request.GET.get('editar')
    socio_edicion = get_object_or_404(socios, pk=editar_id) if editar_id else None

    preview_key = f'rebefics_import_preview_{ruc}'
    preview = request.session.get(preview_key)

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')

        if accion == 'importar_previsualizar':
            archivo = request.FILES.get('archivo_aps_importar')
            if not archivo:
                messages.error(request, 'Selecciona un archivo XML APS.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            if archivo.size > MAX_APS_XML_BYTES:
                messages.error(request, 'El XML supera el límite de 20 MB.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            try:
                resultado = parse_aps_xml(archivo.read(), str(cliente.ruccedcli).strip())
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('admin_rebefics_socios', ruc=ruc)
            filas = resultado['rows']
            identificaciones = [fila['identificacion'] for fila in filas]
            existentes = {
                obj.identificacion: obj
                for obj in RebeficsSocio.objects.filter(
                    cliente=cliente, identificacion__in=identificaciones
                ).order_by('id')
            }
            for fila in filas:
                fila['ya_existe'] = fila['identificacion'] in existentes
            request.session[preview_key] = filas
            request.session[f'{preview_key}_meta'] = {
                'anio': resultado['anio'],
                'advertencias': resultado['advertencias'],
                'total': len(filas),
            }
            messages.success(request, f"XML validado. Se encontraron {len(filas)} personas únicas para revisar.")
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_cancelar':
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, 'Se canceló la importación; no se guardaron cambios.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_confirmar':
            filas = request.session.get(preview_key) or []
            if not filas:
                messages.error(request, 'La vista previa expiró. Vuelve a cargar el XML.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            from django.db import transaction
            creados = actualizados = 0
            try:
                with transaction.atomic():
                    for fila in filas:
                        defaults = {
                            campo: fila.get(campo, '')
                            for campo in (
                                'tipo_sujeto', 'tipo_identificacion', 'primer_nombre',
                                'segundo_nombre', 'primer_apellido', 'segundo_apellido',
                                'razon_social', 'nacionalidad', 'pais_residencia_fiscal',
                                'tipo_regimen_fiscal', 'sujeto_extranjero_tipo',
                                'figura_juridica', 'otra_figura_juridica',
                                'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion',
                                'numero_domicilio', 'codigo_postal', 'referencia_direccion',
                                'tipo_relacion_sujeto', 'porcentaje_participacion',
                                'porcentaje_participacion_efectiva', 'observaciones',
                            )
                        }
                        defaults.update({
                            'fecha_nacimiento': fila.get('fecha_nacimiento') or None,
                            'es_sujeto_extranjero': fila.get('es_sujeto_extranjero', False),
                            'ultimo_nivel_cadena': fila.get('ultimo_nivel_cadena', False),
                            'es_beneficiario_final': fila.get('es_beneficiario_final', False),
                            'beneficiario_por_propiedad': fila.get('beneficiario_por_propiedad', False),
                            'beneficiario_por_control': fila.get('beneficiario_por_control', False),
                            'beneficiario_por_administracion': fila.get('beneficiario_por_administracion', False),
                            'activo': True,
                        })
                        socio_existente = RebeficsSocio.objects.filter(
                            cliente=cliente, identificacion=fila['identificacion']
                        ).order_by('id').first()
                        if socio_existente:
                            # Conserva la categoría interna de relación que ya tenga el registro;
                            # el detalle exacto de relaciones APS queda en observaciones.
                            defaults.pop('tipo_relacion_sujeto', None)
                            for campo, valor in defaults.items():
                                setattr(socio_existente, campo, valor)
                            socio_existente.save()
                            actualizados += 1
                        else:
                            RebeficsSocio.objects.create(
                                cliente=cliente,
                                identificacion=fila['identificacion'],
                                **defaults,
                            )
                            creados += 1
            except Exception:
                messages.error(request, 'No se completó la importación porque ocurrió un error al guardar. No se aplicaron cambios.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, f'Importación completada: {creados} nuevos y {actualizados} actualizados.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        socio_id = request.POST.get('socio_id', '').strip()
        socio = get_object_or_404(RebeficsSocio, pk=socio_id, cliente=cliente) if socio_id else RebeficsSocio(cliente=cliente)

        if accion == 'eliminar':
            socio.activo = False
            socio.save(update_fields=['activo', 'actualizado_en'])
            messages.success(request, 'El registro fue archivado; se conserva para el historial.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        identificacion = request.POST.get('identificacion', '').strip()
        tipo_sujeto = request.POST.get('tipo_sujeto', 'PN')
        tipo_identificacion = request.POST.get('tipo_identificacion', 'CEDULA')
        tipo_relacion = request.POST.get('tipo_relacion_sujeto', 'SOCIO')
        nombre = request.POST.get('primer_nombre', '').strip()
        apellido = request.POST.get('primer_apellido', '').strip()
        razon_social = request.POST.get('razon_social', '').strip()
        if not identificacion or (tipo_sujeto == 'PN' and not (nombre or apellido)) or (tipo_sujeto != 'PN' and not razon_social):
            messages.error(request, 'Completa la identificación y el nombre o razón social según el tipo de sujeto.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        try:
            porcentaje = Decimal(request.POST.get('porcentaje_participacion', '0') or '0')
            porcentaje_efectivo_texto = request.POST.get('porcentaje_participacion_efectiva', '').strip()
            porcentaje_efectivo = Decimal(porcentaje_efectivo_texto) if porcentaje_efectivo_texto else None
            if porcentaje < 0 or porcentaje > 100 or (porcentaje_efectivo is not None and (porcentaje_efectivo < 0 or porcentaje_efectivo > 100)):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, 'Los porcentajes deben ser números entre 0 y 100.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        fecha_nacimiento = None
        fecha_texto = request.POST.get('fecha_nacimiento', '').strip()
        if fecha_texto:
            try:
                fecha_nacimiento = datetime.strptime(fecha_texto, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'La fecha de nacimiento no es válida.')
                return redirect('admin_rebefics_socios', ruc=ruc)

        socio.tipo_sujeto = tipo_sujeto
        socio.tipo_identificacion = tipo_identificacion
        socio.identificacion = identificacion
        for campo in (
            'primer_nombre', 'segundo_nombre', 'primer_apellido', 'segundo_apellido',
            'razon_social', 'nacionalidad', 'pais_residencia_fiscal', 'tipo_regimen_fiscal',
            'sujeto_extranjero_tipo', 'figura_juridica', 'otra_figura_juridica',
            'pais_relacionado_paraiso', 'pais_regimen_fiscal_preferente', 'regimen_fiscal_preferente',
            'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion', 'numero_domicilio',
            'codigo_postal', 'referencia_direccion', 'observaciones',
        ):
            setattr(socio, campo, request.POST.get(campo, '').strip())
        socio.fecha_nacimiento = fecha_nacimiento
        socio.es_sujeto_extranjero = request.POST.get('es_sujeto_extranjero') == 'on'
        socio.ultimo_nivel_cadena = request.POST.get('ultimo_nivel_cadena') == 'on'
        socio.es_parte_relacionada = request.POST.get('es_parte_relacionada') == 'on'
        socio.regimen_paraiso_fiscal = request.POST.get('regimen_paraiso_fiscal') == 'on'
        socio.tipo_relacion_sujeto = tipo_relacion
        socio.porcentaje_participacion = porcentaje
        socio.porcentaje_participacion_efectiva = porcentaje_efectivo
        socio.es_beneficiario_final = request.POST.get('es_beneficiario_final') == 'on'
        socio.beneficiario_por_propiedad = request.POST.get('beneficiario_por_propiedad') == 'on'
        socio.beneficiario_por_control = request.POST.get('beneficiario_por_control') == 'on'
        socio.beneficiario_por_administracion = request.POST.get('beneficiario_por_administracion') == 'on'
        relacionado_id = request.POST.get('relacionado_con', '').strip()
        socio.relacionado_con = socios.filter(pk=relacionado_id).first() if relacionado_id else None
        try:
            socio.save()
        except Exception as exc:
            # Mantener la página funcional y mostrar un error de validación al usuario.
            messages.error(request, 'No se pudo guardar el registro. Verifica que no exista otro registro con la misma identificación y relación.')
            return redirect('admin_rebefics_socios', ruc=ruc)
        messages.success(request, 'Los datos del socio/beneficiario fueron guardados.')
        return redirect('admin_rebefics_socios', ruc=ruc)

    context = {
        'cliente': cliente,
        'socios': socios,
        'socio_edicion': socio_edicion,
        'total_socios': socios.count(),
        'tipos_sujeto': RebeficsSocio.TipoSujeto.choices,
        'tipos_identificacion': RebeficsSocio.TipoIdentificacion.choices,
        'tipos_relacion': RebeficsSocio.TipoRelacion.choices,
        'import_preview': preview,
        'import_preview_meta': request.session.get(f'{preview_key}_meta'),
    }
    return render(request, 'admin/rebefics_socios.html', context)


@admin_required
def admin_requerimientos_contacto(request):
    from django.db.models import Q

    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    tema = request.GET.get('tema', '').strip()
    requerimientos = RequerimientoContacto.objects.all()

    if query:
        requerimientos = requerimientos.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query) |
            Q(celular__icontains=query) |
            Q(mensaje__icontains=query)
        )
    if estado:
        requerimientos = requerimientos.filter(estado=estado)
    if tema:
        requerimientos = requerimientos.filter(tema=tema)

    return render(request, 'admin/requerimientos_contacto.html', {
        'requerimientos': requerimientos[:500],
        'query': query,
        'estado': estado,
        'tema': tema,
        'estados': RequerimientoContacto.ESTADOS,
        'temas': RequerimientoContacto.TIPOS,
        'total': RequerimientoContacto.objects.count(),
        'pendientes': RequerimientoContacto.objects.filter(estado='PENDIENTE').count(),
        'seguimiento': RequerimientoContacto.objects.filter(estado='EN_SEGUIMIENTO').count(),
        'resueltos': RequerimientoContacto.objects.filter(estado='RESUELTO').count(),
    })


@admin_required
def admin_requerimiento_contacto_detalle(request, requerimiento_id):
    item = get_object_or_404(RequerimientoContacto, pk=requerimiento_id)

    if request.method == 'POST':
        estado_nuevo = request.POST.get('estado', '').strip()
        nota = request.POST.get('nota', '').strip()
        notas_internas = request.POST.get('notas_internas', '').strip()

        estados_validos = dict(RequerimientoContacto.ESTADOS)
        if estado_nuevo not in estados_validos:
            messages.error(request, 'Selecciona un estado válido.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)
        if len(nota) > 3000 or len(notas_internas) > 5000:
            messages.error(request, 'Las notas superan la longitud permitida.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

        estado_anterior = item.estado
        item.estado = estado_nuevo
        item.notas_internas = notas_internas
        item.gestionado_por = request.session.get(ADMIN_NAME_KEY, request.session.get(ADMIN_USERNAME_KEY, 'Administración'))
        item.save(update_fields=['estado', 'notas_internas', 'gestionado_por', 'actualizado_en'])

        if estado_anterior != estado_nuevo or nota:
            HistorialRequerimientoContacto.objects.create(
                requerimiento=item,
                estado_anterior=estado_anterior,
                estado_nuevo=estado_nuevo,
                nota=nota,
                usuario=item.gestionado_por,
            )
        messages.success(request, 'La gestión del requerimiento fue guardada.')
        return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

    return render(request, 'admin/requerimiento_contacto_detalle.html', {
        'item': item,
        'estados': RequerimientoContacto.ESTADOS,
        'historial': item.historial.all(),
    })


# Módulos de anexos tributarios con almacenamiento privado por cliente.
ANEXOS_CLIENTE = {
    'aice': {
        'titulo': 'AICE',
        'nombre': 'Anexo ICE',
        'descripcion': 'Carga, consulta y descarga archivos del anexo relacionado con ICE.',
        'carpeta': 'aice',
    },
    'adi': {
        'titulo': 'ADI',
        'nombre': 'Anexo de Dividendos',
        'descripcion': 'Carga, consulta y descarga archivos del Anexo de Dividendos.',
        'carpeta': 'adi',
    },
    'rdep': {
        'titulo': 'RDEP',
        'nombre': 'Anexo de Relación de Dependencia',
        'descripcion': 'Carga, consulta y descarga el XML RDEP, la Grilla PDF, el Talón de resumen y los Formularios 107 de cada trabajador, organizados por periodo fiscal.',
        'carpeta': 'rdep',
    },
    'dpt': {
        'titulo': 'DPT',
        'nombre': 'Declaración Patrimonial',
        'descripcion': 'Carga, consulta y descarga documentos de declaración patrimonial.',
        'carpeta': 'dpt',
    },
    'herencias': {
        'titulo': 'HERENCIAS',
        'nombre': 'Herencias, legados y donaciones',
        'descripcion': 'Carga, consulta y descarga declaraciones, comprobantes y respaldos del Formulario 108.',
        'carpeta': 'herencias',
    },
}


@admin_required
def admin_anexo_archivos(request, ruc, modulo):
    """Gestiona anexos tributarios por cliente y periodo fiscal."""
    import hashlib
    import mimetypes
    import re
    from uuid import uuid4
    import xml.etree.ElementTree as ET
    import zipfile
    from datetime import datetime
    from io import BytesIO
    from pathlib import Path

    from django.db import transaction

    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    config = ANEXOS_CLIENTE.get(str(modulo).lower())
    if config is None:
        raise Http404('Módulo de anexos no válido.')

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / config['carpeta']
    es_rdep = str(modulo).lower() == 'rdep'
    es_aice = str(modulo).lower() == 'aice'
    anio_actual = timezone.localdate().year
    anio_minimo_rdep = anio_actual - 7
    try:
        anio_rdep_seleccionado = int(request.GET.get('periodo_rdep', anio_actual))
    except (TypeError, ValueError):
        anio_rdep_seleccionado = anio_actual
    if not anio_minimo_rdep <= anio_rdep_seleccionado <= anio_actual:
        anio_rdep_seleccionado = anio_actual
    error = ''
    exito = ''
    limite_bytes = 20 * 1024 * 1024
    extensiones_generales = {'.xml', '.zip', '.pdf', '.xlsx', '.xls'}

    categorias_rdep = [
        {
            'codigo': 'XML',
            'titulo': 'XML del RDEP',
            'descripcion': 'Archivo XML del anexo presentado al SRI.',
            'prefijo': 'RDEP_XML__',
            'extensiones': {'.xml', '.zip'},
            'multiple': False,
        },
        {
            'codigo': 'GRILLA',
            'titulo': 'Grilla PDF',
            'descripcion': 'Resumen o condensado de los trabajadores del periodo fiscal. Un archivo por año.',
            'prefijo': 'RDEP_GRILLA__',
            'extensiones': {'.pdf'},
            'multiple': False,
        },
        {
            'codigo': 'TALON',
            'titulo': 'Talón de resumen',
            'descripcion': 'PDF con el resumen consolidado de la información del periodo fiscal. Un archivo por año.',
            'prefijo': 'RDEP_TALON__',
            'extensiones': {'.pdf'},
            'multiple': False,
        },
        {
            'codigo': 'FORMULARIOS107',
            'titulo': 'Formularios 107',
            'descripcion': 'PDF individual emitido por el SRI para cada trabajador. Puedes cargar varios archivos.',
            'prefijo': 'RDEP_107__',
            'extensiones': {'.pdf'},
            'multiple': True,
        },
    ]
    categorias_por_codigo = {item['codigo']: item for item in categorias_rdep}

    def clasificar_archivo(nombre, extension):
        if not es_rdep:
            return config['titulo'], nombre
        for categoria in categorias_rdep:
            prefijo = categoria['prefijo']
            if nombre.startswith(prefijo):
                return categoria['titulo'], nombre[len(prefijo):]
        if extension.lower() in {'.xml', '.zip'}:
            return 'XML del RDEP', nombre
        if extension.lower() == '.pdf':
            return 'PDF anterior sin clasificar', nombre
        return 'Otros archivos', nombre

    def validar_contenido(extension, contenido):
        if extension == '.xml':
            try:
                ET.fromstring(contenido)
                return True
            except ET.ParseError:
                return False
        if extension == '.pdf':
            return contenido.startswith(b'%PDF')
        if extension in {'.zip', '.xlsx'}:
            try:
                with zipfile.ZipFile(BytesIO(contenido)) as paquete:
                    return paquete.testzip() is None
            except (zipfile.BadZipFile, OSError):
                return False
        return extension == '.xls'

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
        except (TypeError, ValueError):
            anio = 0

        categoria = request.POST.get('categoria_rdep', '').strip().upper() if es_rdep else ''
        try:
            mes = int(request.POST.get('mes', '')) if es_aice else 0
        except (TypeError, ValueError):
            mes = 0
        archivos_subidos = request.FILES.getlist('archivo_anexo')

        if es_rdep and not anio_minimo_rdep <= anio <= anio_actual:
            error = f'El periodo fiscal RDEP debe estar entre {anio_minimo_rdep} y {anio_actual}.'
        elif not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif es_aice and not 1 <= mes <= 12:
            error = 'Selecciona un mes válido para el Anexo ICE.'
        elif es_rdep and categoria not in categorias_por_codigo:
            error = 'Selecciona el tipo de documento RDEP que vas a cargar.'
        elif es_aice and len(archivos_subidos) != 1:
            error = 'Para el Anexo ICE debes cargar un solo archivo por mes.'
        elif not archivos_subidos:
            error = 'Selecciona al menos un archivo para cargar.'
        elif es_rdep and not categorias_por_codigo[categoria]['multiple'] and len(archivos_subidos) != 1:
            error = 'Para este tipo de documento solo se permite cargar un archivo por periodo fiscal.'
        else:
            categoria_config = categorias_por_codigo.get(categoria)
            extensiones_permitidas = (
                categoria_config['extensiones'] if es_rdep
                else extensiones_generales
            )
            prefijo = categoria_config['prefijo'] if es_rdep else ''
            carpeta = raiz / str(anio) / (f'{mes:02d}' if es_aice else '')
            archivos_preparados = []
            nombres_destino = set()

            for subido in archivos_subidos:
                nombre_original = Path(str(subido.name or '').replace('\\', '/')).name.strip()[:255]
                extension = Path(nombre_original).suffix.lower()
                nombre_base = Path(nombre_original).stem
                extension_segura = extension if extension else ''
                sufijo_unico = f'_{uuid4().hex[:10]}' if es_rdep and categoria == 'FORMULARIOS107' else ''
                longitud_stem = max(1, 255 - len(prefijo) - len(extension_segura) - len(sufijo_unico))
                nombre_seguro = re.sub(
                    r'[^A-Za-z0-9._ -]+', '_', nombre_base
                ).strip(' ._')[:longitud_stem]

                if not nombre_original or nombre_original in {'.', '..'} or not nombre_seguro:
                    error = 'Uno de los nombres de archivo no es válido.'
                    break
                if extension not in extensiones_permitidas:
                    if es_rdep:
                        formatos = 'XML o ZIP' if categoria == 'XML' else 'PDF'
                        error = f'{categoria_config["titulo"]} solo admite archivos {formatos}.'
                    else:
                        error = 'Formato no permitido. Usa XML, ZIP, PDF, XLSX o XLS.'
                    break
                if subido.size <= 0:
                    error = f'El archivo {nombre_original} está vacío.'
                    break
                if subido.size > limite_bytes:
                    error = f'El archivo {nombre_original} supera el máximo de 20 MB.'
                    break

                nombre_fisico = f'{prefijo}{nombre_seguro}{sufijo_unico}{extension_segura}'
                relativo = (
                    Path(ruc_cliente) / 'anexos' / config['carpeta']
                    / str(anio) / (f'{mes:02d}' if es_aice else '') / nombre_fisico
                ).as_posix()
                destino = carpeta / nombre_fisico

                if nombre_fisico in nombres_destino:
                    error = f'El archivo {nombre_original} está repetido en esta carga.'
                    break
                nombres_destino.add(nombre_fisico)

                if destino.exists() or Archivo.objects.filter(
                    ruta_relativa=relativo, activo=True
                ).exists():
                    error = f'Ya existe un archivo llamado {nombre_original} para {anio}/{mes:02d}.' if es_aice else f'Ya existe un archivo llamado {nombre_original} para {anio}.'
                    break

                contenido = subido.read()
                if not validar_contenido(extension, contenido):
                    error = f'El archivo {nombre_original} está dañado o no corresponde al formato indicado.'
                    break

                archivos_preparados.append({
                    'nombre_original': nombre_original,
                    'nombre_fisico': nombre_fisico,
                    'relativo': relativo,
                    'destino': destino,
                    'extension': extension,
                    'contenido': contenido,
                    'tamano': len(contenido),
                    'mime_type': mimetypes.guess_type(nombre_original)[0] or 'application/octet-stream',
                })

            if not error and es_rdep and not categoria_config['multiple']:
                prefijo_categoria = categoria_config['prefijo']
                if categoria == 'XML' and carpeta.is_dir():
                    # Los XML históricos se guardaban sin prefijo de categoría.
                    existentes_categoria = [
                        path for path in carpeta.iterdir()
                        if path.is_file()
                        and (
                            path.name.startswith(prefijo_categoria)
                            or (
                                not path.name.startswith('RDEP_')
                                and path.suffix.lower() in {'.xml', '.zip'}
                            )
                        )
                    ]
                else:
                    existentes_categoria = [
                        path for path in carpeta.glob(f'{prefijo_categoria}*')
                        if path.is_file()
                    ]
                if existentes_categoria:
                    error = (
                        f'Ya existe un documento de tipo {categoria_config["titulo"]} '
                        f'para el periodo {anio}. No se permite duplicarlo.'
                    )

            if not error and es_aice:
                prefijo_periodo = (Path(ruc_cliente) / 'anexos' / config['carpeta'] / str(anio) / f'{mes:02d}').as_posix() + '/'
                if (carpeta.is_dir() and any(carpeta.iterdir())) or Archivo.objects.filter(
                    cliente=cliente, ruta_relativa__startswith=prefijo_periodo, activo=True
                ).exists():
                    error = f'Ya existe un archivo del Anexo ICE para el periodo {mes:02d}/{anio}. Solo se permite uno por mes.'

            if not error and archivos_preparados:
                carpeta.mkdir(parents=True, exist_ok=True)
                destinos_creados = []
                try:
                    with transaction.atomic():
                        for item in archivos_preparados:
                            with item['destino'].open('xb') as destino:
                                destino.write(item['contenido'])
                            destinos_creados.append(item['destino'])
                            tipo = (
                                Archivo.Tipo.XML if item['extension'] == '.xml'
                                else Archivo.Tipo.PDF if item['extension'] == '.pdf'
                                else Archivo.Tipo.DOCUMENTO
                            )
                            Archivo.objects.create(
                                cliente=cliente,
                                tipo=tipo,
                                nombre_original=item['nombre_original'],
                                nombre_fisico=item['nombre_fisico'],
                                ruta_relativa=item['relativo'],
                                extension=item['extension'],
                                mime_type=item['mime_type'],
                                tamano=item['tamano'],
                                sha256=hashlib.sha256(item['contenido']).hexdigest(),
                                creado_por=None,
                                activo=True,
                            )
                except Exception:
                    for destino in destinos_creados:
                        destino.unlink(missing_ok=True)
                    raise

                if es_rdep:
                    exito = (
                        f'Se cargó correctamente {len(archivos_preparados)} archivo(s) '
                        f'en {categoria_config["titulo"]} para el periodo {anio}.'
                    )
                elif es_aice:
                    exito = f'Se cargó correctamente el archivo para {mes:02d}/{anio}.'
                else:
                    exito = f'El archivo {archivos_preparados[0]["nombre_original"]} se cargó correctamente.'
            elif not error:
                error = 'No se encontró ningún archivo válido para cargar.'

    registros = []
    vistos = set()
    anios_disponibles = set()

    for archivo in Archivo.objects.filter(
        cliente=cliente,
        activo=True,
        ruta_relativa__contains=f'/anexos/{config["carpeta"]}/',
    ).order_by('-creado_en'):
        ruta = data_root() / Path(archivo.ruta_relativa)
        if not ruta.is_file():
            continue
        try:
            if es_aice and ruta.parent.name.isdigit() and 1 <= int(ruta.parent.name) <= 12 and ruta.parent.parent.name.isdigit():
                anio_archivo = int(ruta.parent.parent.name)
                mes_archivo = int(ruta.parent.name)
            else:
                anio_archivo = int(ruta.parent.name)
                mes_archivo = 0
        except ValueError:
            continue
        categoria_archivo, nombre_visible = clasificar_archivo(
            ruta.name, archivo.extension or ruta.suffix
        )
        registros.append({
            'nombre': nombre_visible,
            'nombre_fisico': ruta.name,
            'categoria': categoria_archivo,
            'anio': anio_archivo,
            'mes': mes_archivo,
            'tamano': archivo.tamano,
            'fecha': archivo.creado_en,
        })
        vistos.add((anio_archivo, mes_archivo, ruta.name))
        anios_disponibles.add(anio_archivo)

    # Mantiene visibles los documentos históricos que ya están en almacenamiento,
    # aunque no tengan todavía un registro asociado en la tabla archivos.
    if raiz.is_dir():
        for ruta in raiz.rglob('*'):
            if not ruta.is_file():
                continue
            try:
                if es_aice and ruta.parent.name.isdigit() and 1 <= int(ruta.parent.name) <= 12 and ruta.parent.parent.name.isdigit():
                    anio_archivo = int(ruta.parent.parent.name)
                    mes_archivo = int(ruta.parent.name)
                else:
                    anio_archivo = int(ruta.parent.name)
                    mes_archivo = 0
            except ValueError:
                continue
            if (anio_archivo, mes_archivo, ruta.name) not in vistos:
                stat = ruta.stat()
                categoria_archivo, nombre_visible = clasificar_archivo(
                    ruta.name, ruta.suffix
                )
                registros.append({
                    'nombre': nombre_visible,
                    'nombre_fisico': ruta.name,
                    'categoria': categoria_archivo,
                    'anio': anio_archivo,
                    'mes': mes_archivo,
                    'tamano': stat.st_size,
                    'fecha': datetime.fromtimestamp(stat.st_mtime),
                })
                vistos.add((anio_archivo, mes_archivo, ruta.name))
            anios_disponibles.add(anio_archivo)

    registros.sort(key=lambda item: (item['anio'], item.get('mes', 0), item['categoria'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    # Ofrecer los últimos ocho años para cargar documentación histórica.
    # En RDEP se mantiene su límite fiscal específico de siete años anteriores.
    anios_carga = (
        set(range(anio_minimo_rdep, anio_actual + 1))
        if es_rdep
        else set(range(anio_actual - 7, anio_actual + 1))
    )
    anios_formulario = sorted(anios_disponibles | anios_carga, reverse=True)

    grupos_archivos = []
    if es_rdep:
        orden_grupos = [
            'XML del RDEP',
            'Grilla PDF',
            'Talón de resumen',
            'Formularios 107',
            'PDF anterior sin clasificar',
            'Otros archivos',
        ]
        for titulo in orden_grupos:
            grupos_archivos.append({
                'titulo': titulo,
                'registros': [item for item in registros if item['categoria'] == titulo],
            })

    from .models.iess_rdep_job import IessRdepJob
    from .models.rdep import RdepProceso
    def excel_iess_disponible(trabajo):
        if (
            trabajo.estado != IessRdepJob.Estado.COMPLETADO
            or not trabajo.archivo_relativo
        ):
            return False
        try:
            relativo = Path(trabajo.archivo_relativo)
            if relativo.is_absolute() or '..' in relativo.parts:
                return False
            ruta_esperada = (
                str(trabajo.cliente_id).strip(),
                'anexos',
                'rdep',
                str(trabajo.anio),
            )
            if relativo.parts[:4] != ruta_esperada:
                return False

            raiz_datos = data_root().resolve()
            ruta_excel = (raiz_datos / relativo).resolve()
            ruta_excel.relative_to(raiz_datos)
            return (
                ruta_excel.suffix.lower() in {'.xls', '.xlsx'}
                and ruta_excel.is_file()
            )
        except (OSError, ValueError):
            return False

    trabajos_iess = list(
        IessRdepJob.objects.filter(cliente=cliente)
        .order_by('-creado_en')[:8]
    ) if es_rdep else []
    for trabajo in trabajos_iess:
        trabajo.puede_ver_informacion = excel_iess_disponible(trabajo)

    trabajo_iess_completado = None
    if es_rdep:
        trabajos_periodo = IessRdepJob.objects.filter(
            cliente=cliente,
            anio=anio_rdep_seleccionado,
            estado=IessRdepJob.Estado.COMPLETADO,
        ).exclude(archivo_relativo='').order_by('-creado_en')
        trabajo_iess_completado = next(
            (trabajo for trabajo in trabajos_periodo if excel_iess_disponible(trabajo)),
            None,
        )
    proceso_rdep = (
        RdepProceso.objects.filter(
            cliente=cliente,
            anio=anio_rdep_seleccionado,
        ).order_by('-creado_en').first()
    ) if es_rdep else None

    return render(request, 'admin/anexo_archivos.html', {
        'cliente': cliente,
        'config': config,
        'modulo': modulo,
        'es_rdep': es_rdep,
        'es_aice': es_aice,
        'registros': registros,
        'grupos_archivos': grupos_archivos,
        'categorias_rdep': categorias_rdep if es_rdep else [],
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario,
        'anio_filtro': anio_filtro,
        'anio_actual': anio_actual,
        'anio_rdep_seleccionado': anio_rdep_seleccionado,
        'trabajos_iess': trabajos_iess,
        'trabajo_iess_completado': trabajo_iess_completado,
        'proceso_rdep': proceso_rdep,
        'error_anexo': error,
        'exito_anexo': exito,
        'total_registros': len(registros),
    })


@admin_required
def admin_anexo_descargar(request, ruc, modulo, anio, nombre, inline=False, mes=None):
    """Descarga un archivo del módulo tributario indicado, validando su ruta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    config = ANEXOS_CLIENTE.get(str(modulo).lower())
    if config is None:
        raise Http404('Módulo de anexos no válido.')
    cliente = get_object_or_404(Cliente, pk=ruc)
    if not 2000 <= int(anio) <= 2100 or Path(nombre).name != nombre:
        raise Http404('Archivo o año no válido.')
    if Path(nombre).suffix.lower() not in {'.xml', '.zip', '.pdf', '.xlsx', '.xls'}:
        raise Http404('Tipo de archivo no válido.')
    partes = [Path(str(cliente.ruccedcli).strip()), 'anexos', config['carpeta'], str(anio)]
    if str(modulo).lower() == 'aice' and mes is not None:
        if not 1 <= int(mes) <= 12:
            raise Http404('Mes no válido.')
        partes.append(f'{int(mes):02d}')
    relativo = (Path(*partes) / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')
    from .models.archivo import Archivo

    registro = Archivo.objects.filter(
        cliente=cliente,
        ruta_relativa=relativo,
        activo=True,
    ).first()
    nombre_descarga = registro.nombre_original if registro else nombre
    es_pdf = Path(nombre_descarga).suffix.lower() == '.pdf'
    abrir_en_navegador = (
        es_pdf
        and str(modulo).lower() == 'rdep'
        and (inline or request.GET.get('inline') == '1')
    )
    return FileResponse(
        ruta.open('rb'),
        as_attachment=not abrir_en_navegador,
        filename=nombre_descarga,
        content_type='application/pdf' if es_pdf else (
            mimetypes.guess_type(nombre_descarga)[0] or 'application/octet-stream'
        ),
    )


@admin_required
def admin_anexo_ver(request, ruc, modulo, anio, nombre, mes=None):
    """Muestra un archivo de anexos en el navegador cuando el formato lo permite."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    config = ANEXOS_CLIENTE.get(str(modulo).lower())
    if config is None:
        raise Http404('Módulo de anexos no válido.')
    cliente = get_object_or_404(Cliente, pk=ruc)
    if not 2000 <= int(anio) <= 2100 or Path(nombre).name != nombre:
        raise Http404('Archivo o año no válido.')
    if Path(nombre).suffix.lower() not in {'.xml', '.zip', '.pdf', '.xlsx', '.xls'}:
        raise Http404('Tipo de archivo no válido.')

    partes = [Path(str(cliente.ruccedcli).strip()), 'anexos', config['carpeta'], str(anio)]
    if str(modulo).lower() == 'aice' and mes is not None:
        if not 1 <= int(mes) <= 12:
            raise Http404('Mes no válido.')
        partes.append(f'{int(mes):02d}')
    relativo = (Path(*partes) / nombre).as_posix()
    ruta = (data_root() / relativo).resolve()
    raiz = (data_root() / str(cliente.ruccedcli).strip() / 'anexos' / config['carpeta']).resolve()
    if not ruta.is_relative_to(raiz) or not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')

    from .models.archivo import Archivo
    registro = Archivo.objects.filter(cliente=cliente, ruta_relativa=relativo, activo=True).first()
    nombre_visible = registro.nombre_original if registro else nombre
    mime_type = registro.mime_type if registro and registro.mime_type else (mimetypes.guess_type(nombre_visible)[0] or 'application/octet-stream')
    response = FileResponse(ruta.open('rb'), as_attachment=False, filename=nombre_visible, content_type=mime_type)
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_required
def admin_anexo_eliminar(request, ruc, modulo, anio, nombre, mes=None):
    """Elimina un archivo del módulo tributario después de validar cliente y ruta."""
    from pathlib import Path
    from django.views.decorators.http import require_POST
    from .services.archivos.storage import data_root
    from .models.archivo import Archivo

    if request.method != 'POST':
        return HttpResponse('Método no permitido.', status=405)
    config = ANEXOS_CLIENTE.get(str(modulo).lower())
    if config is None:
        raise Http404('Módulo de anexos no válido.')
    cliente = get_object_or_404(Cliente, pk=ruc)
    if not 2000 <= int(anio) <= 2100 or Path(nombre).name != nombre:
        raise Http404('Archivo o año no válido.')

    partes = [Path(str(cliente.ruccedcli).strip()), 'anexos', config['carpeta'], str(anio)]
    if str(modulo).lower() == 'aice' and mes is not None:
        if not 1 <= int(mes) <= 12:
            raise Http404('Mes no válido.')
        partes.append(f'{int(mes):02d}')
    relativo = (Path(*partes) / nombre).as_posix()
    ruta = (data_root() / relativo).resolve()
    raiz = (data_root() / str(cliente.ruccedcli).strip() / 'anexos' / config['carpeta']).resolve()
    if not ruta.is_relative_to(raiz) or not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')

    registro = Archivo.objects.filter(cliente=cliente, ruta_relativa=relativo, activo=True).first()
    ruta.unlink()
    if registro:
        registro.activo = False
        registro.save(update_fields=['activo'])
    messages.success(request, f'El archivo {nombre} fue eliminado correctamente.')
    return redirect('admin_anexo_archivos', ruc=ruc, modulo=modulo)



@admin_required
def admin_workers(request):
    """Administra qué usuarios administrativos tienen habilitado el worker SRI."""
    if request.method == 'POST':
        usuario = request.POST.get('usuario', '').strip()
        accion = request.POST.get('accion', '').strip()

        if usuario and accion in ('activar', 'desactivar'):
            valor = accion == 'activar'
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE seguridad
                    SET worker = %s
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    """,
                    [valor, usuario],
                )
            messages.success(
                request,
                f'Worker {"activado" if valor else "desactivado"} para {usuario}.'
            )

        return redirect('admin_workers')

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                TRIM(usrname::text) AS usuario,
                COALESCE(TRIM(nomusuari::text), '') AS nombre,
                COALESCE(worker, FALSE) AS worker
            FROM seguridad
            ORDER BY worker DESC, nomusuari, usrname
            """
        )
        trabajadores = [
            {
                'usuario': row[0],
                'nombre': row[1],
                'worker': bool(row[2]),
            }
            for row in cursor.fetchall()
        ]

    return render(
        request,
        'admin/workers.html',
        {
            'trabajadores': trabajadores,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_datos_usuario(request):
    """Muestra y permite editar los datos del usuario administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    nombre_sesion = request.session.get(ADMIN_NAME_KEY, '').strip()

    perfil, _ = AdminPerfil.objects.get_or_create(
        usuario=usuario,
        defaults={'nombres': nombre_sesion},
    )

    if request.method == 'POST':
        perfil.nombres = request.POST.get('nombres', '').strip()
        perfil.direccion = request.POST.get('direccion', '').strip()
        perfil.telefono = request.POST.get('telefono', '').strip()
        perfil.email = request.POST.get('email', '').strip()

        fecha_nacimiento = request.POST.get('fecha_nacimiento', '').strip()
        perfil.fecha_nacimiento = fecha_nacimiento or None

        nueva_foto = request.FILES.get('foto')
        if nueva_foto:
            perfil.foto = nueva_foto

        perfil.save()

        # Mantiene el nombre mostrado en la barra superior sincronizado
        # con el nombre guardado en el perfil.
        request.session[ADMIN_NAME_KEY] = perfil.nombres or usuario

        messages.success(request, 'Datos de usuario actualizados correctamente.')
        return redirect('admin_datos_usuario')

    return render(
        request,
        'admin/datos_usuario.html',
        {
            'admin_usuario': usuario,
            'admin_nombre': perfil.nombres or nombre_sesion,
            'perfil': perfil,
        },
    )


@admin_required
def admin_cambiar_contrasena(request):
    """Permite cambiar la contraseña del usuario administrativo en la tabla legacy seguridad."""
    usuario_sesion = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    error = ''

    if request.method == 'POST':
        actual = request.POST.get('old_password', '')
        nueva = request.POST.get('new_password1', '')
        confirmacion = request.POST.get('new_password2', '')

        if not actual or not nueva or not confirmacion:
            error = 'Completa todos los campos.'
        elif len(nueva) < 8:
            error = 'La nueva contraseña debe tener al menos 8 caracteres.'
        elif nueva != confirmacion:
            error = 'La confirmación de la nueva contraseña no coincide.'
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    '''
                    SELECT conusuari
                    FROM seguridad
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    LIMIT 1
                    ''',
                    [usuario_sesion],
                )
                fila = cursor.fetchone()

            if not fila:
                error = 'No se encontró el usuario administrativo.'
            else:
                clave_actual = '' if fila[0] is None else str(fila[0])
                es_hash = clave_actual.startswith(
                    ('pbkdf2_', 'argon2', 'bcrypt', 'scrypt')
                )

                if es_hash:
                    try:
                        valido = check_password(actual, clave_actual)
                    except Exception:
                        valido = False
                else:
                    valido = actual == clave_actual

                if not valido:
                    error = 'La contraseña actual no es correcta.'
                elif nueva == actual:
                    error = 'La nueva contraseña debe ser diferente a la actual.'
                else:
                    nueva_guardada = make_password(nueva) if es_hash else nueva

                    with connection.cursor() as cursor:
                        cursor.execute(
                            '''
                            UPDATE seguridad
                            SET conusuari = %s
                            WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                            ''',
                            [nueva_guardada, usuario_sesion],
                        )

                    messages.success(
                        request,
                        'Tu contraseña fue actualizada correctamente.',
                    )
                    return redirect('admin_cambiar_contrasena')


    return render(
        request,
        'admin/cambiar_contrasena.html',
        {
            'admin_usuario': usuario_sesion,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'password_error': error,
        },
    )


@admin_required
def admin_foto_usuario(request):
    """Entrega la foto del perfil administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    perfil = AdminPerfil.objects.filter(usuario=usuario).first()

    if not perfil or not perfil.foto:
        raise Http404

    try:
        return FileResponse(
            perfil.foto.open('rb'),
            content_type=mimetypes.guess_type(perfil.foto.name)[0] or 'application/octet-stream',
        )
    except FileNotFoundError:
        raise Http404


def _admin_dashboard_saldos():
    """Obtiene los saldos globales que se muestran en el panel administrativo."""
    cuentas_por_cobrar = (
        Cliente.objects.aggregate(
            total=__import__('django.db.models', fromlist=['Sum']).Sum('salcuenta')
        )['total'] or 0
    )

    # Los valores pendientes de facturar se encuentran en la tabla
    # prefactura de la base maestra y se calculan sumando preitefac.
    saldo_por_facturar = 0
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COALESCE(SUM(preitefac), 0) FROM prefactura"
            )
            saldo_por_facturar = cursor.fetchone()[0] or 0
    except Exception:
        saldo_por_facturar = 0

    return {
        'cuentas_por_cobrar': cuentas_por_cobrar,
        'saldo_por_facturar': saldo_por_facturar,
    }

def admin_dashboard(request):
    clientes_qs = Cliente.objects.all()
    clientes = clientes_qs.order_by('nomclient')[:12]

    hoy = timezone.localdate()
    inicio_mes = hoy.replace(day=1)
    inicio_mes_anterior = (inicio_mes - timedelta(days=1)).replace(day=1)

    visitas_hoy_qs = VisitaWeb.objects.filter(fecha_hora__date=hoy)
    visitas_mes_qs = VisitaWeb.objects.filter(fecha_hora__date__gte=inicio_mes)
    visitas_mes_anterior_qs = VisitaWeb.objects.filter(
        fecha_hora__date__gte=inicio_mes_anterior,
        fecha_hora__date__lt=inicio_mes,
    )

    inicio_grafica = hoy - timedelta(days=6)
    visitas_grafica = (
        VisitaWeb.objects
        .filter(fecha_hora__date__gte=inicio_grafica, fecha_hora__date__lte=hoy)
        .annotate(dia=TruncDate('fecha_hora'))
        .values('dia')
        .annotate(total=Count('id'))
        .order_by('dia')
    )
    visitas_por_dia = {item['dia']: item['total'] for item in visitas_grafica}

    grafica_visitas = [
        {
            'fecha': inicio_grafica + timedelta(days=i),
            'total': visitas_por_dia.get(inicio_grafica + timedelta(days=i), 0),
        }
        for i in range(7)
    ]

    # Solo mostramos páginas públicas reales del sitio. Las rutas técnicas,
    # administrativas, del portal y solicitudes de scanners quedan fuera.
    paginas_publicas = (
        '/',
        '/about/',
        '/contactanos/',
        '/avisos-legales/',
        '/servicios/',
        '/blog/',
    )
    paginas_mas_visitadas = (
        visitas_mes_qs
        .filter(pagina__in=paginas_publicas)
        .values('pagina')
        .annotate(total=Count('id'))
        .order_by('-total')[:8]
    )

    saldos = _admin_dashboard_saldos()

    context = {
        'clientes_total': clientes_qs.count(),
        'clientes_activos': clientes_qs.filter(activo=True).count(),
        'clientes_inactivos': clientes_qs.filter(activo=False).count(),
        'usuarios_clientes': UsuarioCliente.objects.filter(activo=True).count(),
        'cuentas_por_cobrar': saldos['cuentas_por_cobrar'],
        'saldo_por_facturar': saldos['saldo_por_facturar'],
        'clientes': clientes,
        'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
        'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        'visitas_hoy': visitas_hoy_qs.count(),
        'visitantes_hoy': visitas_hoy_qs.values('visitor_id').distinct().count(),
        'visitas_mes': visitas_mes_qs.count(),
        'visitas_mes_anterior': visitas_mes_anterior_qs.count(),
        'grafica_visitas': grafica_visitas,
        'paginas_mas_visitadas': paginas_mas_visitadas,
    }
    return render(request, 'admin/dashboard.html', context)


@admin_required
def admin_contrasenas_editar(request, ruc):
    """Edita únicamente las credenciales del cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    campos = (
        'clavesri',
        'cediess',
        'claveiess',
        'mrlcon',
        'mrlsal',
        'clavesuper',
        'iessdomestica',
    )

    for campo in campos:
        setattr(cliente, campo, request.POST.get(campo, '').strip())

    tipdec = request.POST.get('tipdec', '').strip().upper()
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        # El campo existente en el modelo es semensual (TipDec).
        cliente.semensual = tipdec

    campos_guardar = list(campos)
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        campos_guardar.append('semensual')

    cliente.save(update_fields=campos_guardar)

    messages.success(
        request,
        f'Las contraseñas de {cliente.nomclient} fueron actualizadas correctamente.',
    )

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += '?' + urlencode({'q': query})
    return url


@admin_required
def admin_contrasenas_toggle_activo(request, ruc):
    """Activa o desactiva un cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    cliente.activo = not bool(cliente.activo)
    cliente.save(update_fields=['activo'])

    estado = 'activado' if cliente.activo else 'desactivado'
    messages.success(request, f'El cliente {cliente.nomclient} fue {estado} correctamente.')

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += f'?q={query}'
    return url


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_trabajadores(request, ruc):
    """Listado de trabajadores del cliente para el portal administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        from .views import _cliente_db
        db = _cliente_db(cliente)
        sql = """
            SELECT
                ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
                TRIM(cedula::text) AS cedula,
                TRIM(nombres::text) AS trabajador,
                TRIM(COALESCE(cargo::text, '')) AS cargo,
                TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
                fecentrada,
                sueldo
            FROM trabajadores
            WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
              AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
            ORDER BY nombres, cedula
        """
        with db.cursor() as cursor:
            cursor.execute(sql)
            filas = cursor.fetchall()
    except Exception as exc:
        return HttpResponse(
            f'Error consultando trabajadores: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/trabajadores_admin.html', {
        'cliente': cliente,
        'filas': filas,
        'total_registros': len(filas),
    })


@admin_required
def admin_trabajador_detalle(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    try:
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(sql, [cedula.strip()])
            row = cursor.fetchone()
    except Exception as exc:
        return JsonResponse({'error': f'Error consultando trabajador: {type(exc).__name__}: {exc}'}, status=500)

    if row is None:
        return JsonResponse({'error': 'Trabajador no encontrado.'}, status=404)

    campos = [
        'cedula', 'nombres', 'sexo', 'fecnac', 'cargas', 'direccion',
        'telefono', 'activo', 'fecentrada', 'comisionsec', 'cargo',
        'tipojornada', 'sueldo', 'codcomision', 'fecsalida', 'motivos',
        'fr', 'xiv', 'xiii', 'notastra', 'jn', 'horaslab',
    ]

    def serializar(valor):
        return valor.isoformat() if hasattr(valor, 'isoformat') else valor

    return JsonResponse({
        campo: serializar(valor)
        for campo, valor in zip(campos, row)
    })


@admin_required
def admin_trabajador_pdf(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql, [cedula.strip()])
        row = cursor.fetchone()

    if row is None:
        return HttpResponse('Trabajador no encontrado.', status=404, content_type='text/plain; charset=utf-8')

    (
        cedula_db, nombres, sexo, fecnac, cargas, direccion, telefono,
        activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
        codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
        jn, horaslab
    ) = row

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    def valor(v):
        return '' if v is None else str(v)
    def fecha(v):
        return v.strftime('%d/%m/%Y') if v else ''
    def si_no(v):
        return 'Sí' if v else 'No'

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=35, bottomMargin=35)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminTrabajadorPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold', fontSize=16, leading=19, alignment=TA_CENTER, spaceAfter=4)
    subtitulo = ParagraphStyle('AdminTrabajadorPDFSubtitulo', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, leading=12, alignment=TA_CENTER, spaceAfter=10)
    etiqueta = ParagraphStyle('AdminTrabajadorPDFEtiqueta', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10)
    dato = ParagraphStyle('AdminTrabajadorPDFDato', parent=styles['Normal'], fontName='Helvetica', fontSize=9, leading=11)

    elements = [
        Paragraph('FICHA DEL TRABAJADOR', titulo),
        Paragraph(f'{valor(nombres)} | CÉDULA {valor(cedula_db)}', subtitulo),
    ]
    datos = [
        ('Cédula', cedula_db), ('Nombres', nombres), ('Sexo', sexo),
        ('Fecha de nacimiento', fecha(fecnac)), ('Cargas familiares', cargas),
        ('Dirección de contacto', direccion), ('Teléfono de contacto', telefono),
        ('Estado', si_no(activo)), ('Fecha de ingreso', fecha(fecentrada)),
        ('Comisión sectorial', comisionsec), ('Cargo', cargo),
        ('Jornada laboral', tipojornada), ('Horas de jornada', horaslab),
        ('Sueldo', f'{float(sueldo or 0):,.2f}'), ('Código sectorial', codcomision),
        ('Fecha de salida', fecha(fecsalida)), ('Motivos', motivos),
        ('Acumulación F.P.', si_no(fr)), ('XIV mensualizado', si_no(xiv)),
        ('XIII mensualizado', si_no(xiii)), ('Jornada nocturna', si_no(jn)),
        ('Notas', notastra),
    ]
    data = [[Paragraph(etiqueta_texto, etiqueta), Paragraph(valor(dato_valor), dato)] for etiqueta_texto, dato_valor in datos]
    table = Table(data, colWidths=[145, 365])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#eef5f5')),
        ('GRID', (0, 0), (-1, -1), .3, colors.HexColor('#d8e0e3')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.extend([table, Spacer(1, 12), Paragraph(f'{cliente.nomclient} | RUC. {cliente.ruccedcli}', subtitulo)])
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="trabajador_{cedula_db}.pdf"'
    return response


@admin_required
def admin_trabajadores_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db

    sql = """
        SELECT
            ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
            TRIM(cedula::text) AS cedula,
            TRIM(nombres::text) AS trabajador,
            TRIM(COALESCE(cargo::text, '')) AS cargo,
            TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
            fecentrada,
            sueldo
        FROM trabajadores
        WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        ORDER BY nombres, cedula
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql)
        filas = cursor.fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = 'Trabajadores'
    ws.append(['N°', 'CÉDULA', 'TRABAJADOR', 'CARGO', 'TIPO JORNADA', 'FECHA ENTRADA', 'SUELDO'])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append([row[0], row[1], row[2], row[3], row[4], row[5], float(row[6] or 0)])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for col, width in {'A':8,'B':16,'C':40,'D':25,'E':20,'F':18,'G':15}.items():
        ws.column_dimensions[col].width = width
    for cell in ws['F'][1:]:
        if cell.value:
            cell.number_format = 'DD/MM/YYYY'
    for cell in ws['G'][1:]:
        if cell.value is not None:
            cell.number_format = '#,##0.00'
    ws.append([])
    ws.append(['', '', '', '', '', 'TOTAL TRABAJADORES', len(filas)])

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="listado_trabajadores_{cliente.ruccedcli}.xlsx"'
    return response


@admin_required
def admin_laboral(request, ruc):
    """Muestra las categorías de gestión laboral disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/adminlaboral.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


def _admin_ventas_query(where, params, cliente, limit=None, offset=None):
    """
    Usa exactamente la misma consulta de ventas que el portal.

    La tabla ventas de este sistema almacena la base gravada en baseiva12
    y el IVA total en iva. No debemos reconstruirlos sumando columnas iva5,
    iva8, iva12, etc., porque esas columnas no son la fuente usada por este
    reporte y pueden venir vacías.
    """
    from .views import _ventas_query
    return _ventas_query(where, params, cliente, limit, offset)


def _admin_ventas_resumen(where, params, cliente):
    """
    Usa exactamente el mismo resumen tributario que el reporte de ventas
    del portal.
    """
    from .views import _ventas_resumen
    return _ventas_resumen(where, params, cliente)

def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_admin_ventas_query(where,params.copy(),cliente); resumen=_admin_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape,A4
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=20,rightMargin=20,topMargin=20,bottomMargin=20)
    styles=getSampleStyleSheet(); title=ParagraphStyle('avt',parent=styles['Title'],fontName='Helvetica-Bold',fontSize=14,alignment=TA_CENTER)
    head=ParagraphStyle('avh',parent=styles['Normal'],fontName='Helvetica-Bold',fontSize=8,alignment=TA_CENTER)
    cell=ParagraphStyle('avc',parent=styles['Normal'],fontName='Helvetica',fontSize=5.4,leading=6,alignment=TA_CENTER,wordWrap='CJK')
    # Un solo estilo para TODAS las celdas: texto y valores numéricos.
    def celda(valor='', estilo=cell):
        return Paragraph(str(valor if valor is not None else ''), estilo)

    data=[[celda(x[1], head) for x in VENTAS_COLUMNS]]
    for row in filas:
        values=[]
        for i,v in enumerate(row):
            if i in (0,1,2,3,4,5,12,13):
                texto = str(v or '')
            else:
                try:
                    texto = f'{float(v or 0):.2f}'
                except (TypeError,ValueError):
                    texto = str(v or '')
            values.append(celda(texto))
        data.append(values)
    data.append([
        celda(''), celda(''), celda(''), celda(''), celda(''), celda(''),
        celda(f"{resumen['base0']:.2f}"),
        celda(f"{resumen['baseiva']:.2f}"),
        celda(f"{resumen['iva']:.2f}"),
        celda(f"{resumen['total']:.2f}"),
        celda(f"{resumen['retiva']:.2f}"),
        celda(f"{resumen['retrenta']:.2f}"),
        celda(''), celda('')
    ])
    table=Table(data,repeatRows=1,colWidths=[22,105,68,48,72,76,52,52,42,52,45,50,52,60])
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#21333e')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e0e3')),('ALIGN',(0,0),(-1,-1),'CENTER'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#eef5f5'))]))
    doc.build([Paragraph('REPORTE DE VENTAS',title),Paragraph(f"VENTAS DESDE {filtros['fecha_desde']} A {filtros['fecha_hasta']}",head),Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}",head),Spacer(1,10),table])
    response=HttpResponse(buf.getvalue(),content_type='application/pdf'); response['Content-Disposition']='attachment; filename="ventas_administrativo_v2.pdf"'; response['Cache-Control']='no-store, no-cache, must-revalidate, max-age=0'; response['Pragma']='no-cache'; response['Expires']='0'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)



def _admin_notas_credito_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }



@admin_required
def admin_notas_credito_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _notas_credito_query, _notas_credito_resumen
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    filas = _notas_credito_query(where, params.copy(), cliente)
    resumen = _notas_credito_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Recibidas'
    headers = ['N°','PROVEEDOR','RUC','TIPO','FECHA','N° NOTA','AUTORIZACIÓN',
               'BASES SIN IVA','BASES CON IVA','IVA','TOTAL','COD MOD',
               'DOC. MODIFICADO','AUT. MODIFICACIÓN']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))
    ws.append([])
    ws.append(['','','','','','','RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])
    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_recibidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)

    try:
        filas = _notas_credito_query(where, params.copy(), cliente)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )

    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    headers = [
        'N°', 'PROVEEDOR', 'RUC', 'TIPO', 'FECHA', 'N° NOTA',
        'AUTORIZACIÓN', 'BASES SIN IVA', 'BASES CON IVA', 'IVA',
        'TOTAL', 'COD MOD', 'DOC. MODIFICADO', 'AUT. MODIFICACIÓN',
    ]

    data = [[Paragraph(label, enc) for label in headers]]

    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 11, 12, 13):
                values.append(
                    Paragraph(str(value or ''), izq if i == 1 else tabla)
                )
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', 'RESUMEN',
        _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']),
        _num(resumen['iva']),
        _num(resumen['total']),
        '', '', '',
    ])

    table = Table(
        data,
        repeatRows=1,
        colWidths=[22, 105, 65, 38, 48, 70, 70, 55, 55, 45, 55, 45, 75, 75],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (10, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (10, -1), 'Helvetica-Bold'),
    ]))

    elements = [
        Paragraph('REPORTE DE NOTAS DE CRÉDITO RECIBIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ]

    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = (
        'attachment; filename="notas_credito_recibidas_administrativo.pdf"'
    )
    return response

@admin_required
def admin_notas_credito_recibidas(request, ruc):
    from .views import _cliente_db, _notas_credito_base_sql, _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_notas_credito_base_sql()}) notas_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _notas_credito_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_recibidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


def _admin_notas_credito_emitidas_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')

    where = []
    params = []

    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecnc::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecnc::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    }



def _admin_nc_recibida_db(cliente):
    alias = f'cliente_{cliente.ruccedcli}'
    if alias not in connections.databases:
        base = settings.DATABASES['default'].copy()
        base['NAME'] = cliente.ruccedcli
        connections.databases[alias] = base
    return connections[alias]


def _admin_nc_recibida_identidad(request):
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()
    autorizacion = request.POST.get('autorizacion_original', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    partes = documento.split('-')
    if not proveedor_ruc or len(partes) != 3 or not all(p.strip() for p in partes):
        return None, 'Identificador incompleto de la nota de crédito.'
    return {
        'ruccedprovee': proveedor_ruc,
        'numest': partes[0].strip(),
        'numptoemi': partes[1].strip(),
        'numsec': partes[2].strip(),
        'numaut': autorizacion,
    }, None


def _admin_nc_recibida_where(cols, identidad):
    requeridas = ('ruccedprovee', 'numest', 'numptoemi', 'numsec', 'numaut', 'tipcom')
    faltantes = [campo for campo in requeridas if campo not in cols]
    if faltantes:
        raise ValueError('La tabla comprasnue no contiene los campos de identificación necesarios: ' + ', '.join(faltantes))
    where = (
        "COALESCE(ruccedprovee::text,'')=%s AND COALESCE(numest::text,'')=%s "
        "AND COALESCE(numptoemi::text,'')=%s AND COALESCE(numsec::text,'')=%s "
        "AND COALESCE(numaut::text,'')=%s AND TRIM(tipcom::text)='04'"
    )
    params = [
        identidad['ruccedprovee'], identidad['numest'], identidad['numptoemi'],
        identidad['numsec'], identidad['numaut'],
    ]
    return where, params


def _admin_nc_recibida_identidad_eliminar(request):
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip()
    autorizacion = request.POST.get('autorizacion_original', '').strip()
    if not proveedor_ruc or not autorizacion:
        return None, 'Se requiere el RUC del proveedor y el número de autorización.'
    return {'ruccedprovee': proveedor_ruc, 'numaut': autorizacion}, None


def _admin_nc_recibida_where_eliminar(cols, identidad):
    requeridas = ('ruccedprovee', 'numaut', 'tipcom')
    faltantes = [campo for campo in requeridas if campo not in cols]
    if faltantes:
        raise ValueError('La tabla comprasnue no contiene los campos de identificación necesarios: ' + ', '.join(faltantes))
    return (
        "COALESCE(ruccedprovee::text,'')=%s AND COALESCE(numaut::text,'')=%s AND TRIM(tipcom::text)='04'",
        [identidad['ruccedprovee'], identidad['numaut']],
    )


@admin_required
def admin_notas_credito_recibidas_editar(request, ruc):
    """Consulta y actualiza una nota de crédito recibida sin alterar su identidad documental."""
    if request.method not in ('GET', 'POST'):
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)
    cliente = get_object_or_404(Cliente, pk=ruc)
    identidad, error = _admin_nc_recibida_identidad(request)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)

    db = _admin_nc_recibida_db(cliente)
    campos_editables = (
        'fecemi', 'numaut', 'baseimpnoobj', 'baseimpiva0', 'baseexenta',
        'baseimpiva5', 'baseimpiva8', 'baseimpiva12', 'baseimpiva14', 'baseimpiva15',
        'montoiva5', 'montoiva8', 'montoiva12', 'montoiva14', 'montoiva15',
        'codtipodoc', 'numestmod', 'numptoemimod', 'numsecmod', 'numautmod',
    )
    try:
        with db.cursor() as cursor:
            cursor.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema='public' AND table_name='comprasnue'
            """)
            cols = {row[0] for row in cursor.fetchall()}
            if not cols:
                return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
            where, params = _admin_nc_recibida_where(cols, identidad)
            disponibles = [campo for campo in campos_editables if campo in cols]
            if request.method == 'GET':
                if not disponibles:
                    return JsonResponse({'ok': False, 'error': 'No se encontraron campos editables para esta nota.'}, status=500)
                cursor.execute(
                    f"SELECT {', '.join(chr(34) + campo + chr(34) for campo in disponibles)} FROM comprasnue WHERE {where}",
                    params,
                )
                filas = cursor.fetchall()
                if len(filas) != 1:
                    return JsonResponse({
                        'ok': False,
                        'error': 'No se encontró una nota única con esos datos.' if not filas else
                                 'La identificación coincide con varias notas. No se puede editar de forma segura.',
                    }, status=404 if not filas else 409)
                nota = dict(zip(disponibles, filas[0]))
                for campo, valor in list(nota.items()):
                    if hasattr(valor, 'isoformat'):
                        nota[campo] = valor.isoformat()
                    elif valor is None:
                        nota[campo] = ''
                    else:
                        nota[campo] = str(valor)
                return JsonResponse({'ok': True, 'nota': nota})

            valores = {}
            for campo in disponibles:
                if campo in request.POST:
                    valor = request.POST.get(campo, '').strip()
                    valores[campo] = valor or None
            if not valores:
                return JsonResponse({'ok': False, 'error': 'No se recibieron cambios para guardar.'}, status=400)
            if 'fecemi' in valores and valores['fecemi']:
                try:
                    datetime.strptime(valores['fecemi'], '%Y-%m-%d')
                except ValueError:
                    return JsonResponse({'ok': False, 'error': 'La fecha de emisión no es válida.'}, status=400)
            sets = ', '.join('"' + campo + '"=%s' for campo in valores)
            cursor.execute(
                f"UPDATE comprasnue SET {sets} WHERE {where} RETURNING numest",
                [*valores.values(), *params],
            )
            actualizados = cursor.fetchall()
            if len(actualizados) != 1:
                db.rollback()
                return JsonResponse({
                    'ok': False,
                    'error': 'No se encontró la nota o la identificación coincide con varios registros. No se guardaron cambios.',
                }, status=404 if not actualizados else 409)
        db.commit()
        return JsonResponse({'ok': True, 'message': 'Nota de crédito actualizada correctamente.'})
    except Exception as exc:
        db.rollback()
        return JsonResponse({
            'ok': False,
            'error': f'No se pudo actualizar la nota de crédito: {type(exc).__name__}: {exc}',
        }, status=500)


@admin_required
def admin_notas_credito_recibidas_eliminar(request, ruc):
    """Elimina una nota de crédito recibida solo cuando su identificación es única."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)
    cliente = get_object_or_404(Cliente, pk=ruc)
    identidad, error = _admin_nc_recibida_identidad_eliminar(request)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    db = _admin_nc_recibida_db(cliente)
    try:
        with db.cursor() as cursor:
            cursor.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema='public' AND table_name='comprasnue'
            """)
            cols = {row[0] for row in cursor.fetchall()}
            if not cols:
                return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
            where, params = _admin_nc_recibida_where_eliminar(cols, identidad)
            cursor.execute(f"DELETE FROM comprasnue WHERE {where} RETURNING numest", params)
            eliminadas = cursor.fetchall()
            if len(eliminadas) != 1:
                db.rollback()
                return JsonResponse({
                    'ok': False,
                    'error': 'No se encontró la nota o la identificación coincide con varios registros. No se eliminó ningún registro.',
                }, status=404 if not eliminadas else 409)
        db.commit()
        return JsonResponse({'ok': True, 'message': 'Nota de crédito eliminada correctamente.'})
    except Exception as exc:
        db.rollback()
        return JsonResponse({
            'ok': False,
            'error': f'No se pudo eliminar la nota de crédito: {type(exc).__name__}: {exc}',
        }, status=500)


@admin_required
def admin_notas_credito_emitidas(request, ruc):
    from .views import _cliente_db
    from .ingresos_views import _ingresos_nc_base_sql, _ingresos_nc_query, _ingresos_nc_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_ingresos_nc_base_sql()}) nc_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_emitidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_notas_credito_emitidas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    filas = _ingresos_nc_query(where, params.copy(), cliente)
    resumen = _ingresos_nc_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Emitidas'
    ws.append([label for _, label in INGRESOS_NC_COLUMNS])

    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')

    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])

    for column, width in enumerate([7, 35, 17, 13, 22, 28, 16, 16, 13, 16, 22, 18], 1):
        ws.column_dimensions[chr(64 + column)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_emitidas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCEEmitTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCEEmitCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCEEmitTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5.2, leading=6, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCEEmitIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEEmitEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    data = [[Paragraph(label, enc) for _, label in INGRESOS_NC_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 10, 11):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']), _num(resumen['iva']),
        _num(resumen['total']), '', '',
    ])

    table = Table(
        data, repeatRows=1,
        colWidths=[22, 100, 68, 48, 70, 78, 58, 58, 45, 55, 65, 60],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (6, 1), (9, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (9, -1), 'Helvetica-Bold'),
    ]))

    doc.build([
        Paragraph('REPORTE DE NOTAS DE CRÉDITO EMITIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ])

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.pdf"'
    return response


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])

        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root
    ruc_documentos_dir = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    # Compatibilidad con certificados cargados con el nombre físico generado
    # automáticamente por la versión anterior del almacenamiento.
    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }
    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'legales' / nombre_archivo
        documentos_legales[clave] = (
            ruta_legal.is_file()
            and Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=f'{str(cliente.ruccedcli).strip()}/documentos/legales/{nombre_archivo}',
                activo=True,
            ).exists()
        )

    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


@admin_required
def admin_cliente_certificado_ruc(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)
    if request.method == 'POST':
        certificado_ruc = request.FILES.get('certificado_ruc')
        if not certificado_ruc:
            messages.error(request, 'Selecciona un archivo PDF de Certificado de RUC.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if certificado_ruc.size > 10 * 1024 * 1024:
                raise ValueError('El Certificado de RUC no puede superar los 10 MB.')

            extension = Path(certificado_ruc.name).suffix.lower()
            content_type = (certificado_ruc.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError('El Certificado de RUC debe ser un archivo PDF.')

            if certificado_ruc.size <= 0:
                raise ValueError('El archivo PDF está vacío.')

            from .models.archivo import Archivo
            from .services.archivos.storage import guardar_archivo, eliminar_archivo

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa__startswith=f'{cliente.ruccedcli}/documentos/ruc/'
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=certificado_ruc,
                tipo=Archivo.Tipo.PDF,
                subcarpeta='documentos/ruc',
                nombre_fisico='certificado_ruc.pdf',
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, 'Certificado de RUC cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar el Certificado de RUC: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    directorio = Path(settings.TOTALCOUNTS_DATA_ROOT) / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    archivo = directorio / 'certificado_ruc.pdf'

    # Soporta también archivos cargados con el nombre generado por versiones anteriores.
    if not archivo.is_file() and directorio.is_dir():
        candidatos_ruc = sorted(
            directorio.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        archivo = candidatos_ruc[0] if candidatos_ruc else archivo

    if not archivo.is_file():
        raise Http404('No existe un Certificado de RUC cargado para este cliente.')
    response = FileResponse(archivo.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="certificado_ruc.pdf"'
    return response


@admin_required
def admin_cliente_documento_legal(request, ruc, tipo):
    cliente = get_object_or_404(Cliente, pk=ruc)

    documentos = {
        'contrato_constitutivo': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'contrato_constitutivo.pdf',
            'titulo': 'Contrato Constitutivo',
        },
        'nombramiento_rep_legal': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nombramiento_rep_legal.pdf',
            'titulo': 'Nombramiento Rep. Legal',
        },
        'nomina_socios': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nomina_socios.pdf',
            'titulo': 'Nómina de Socios',
        },
    }
    documento = documentos.get(tipo)
    if not documento:
        raise Http404('Documento legal no válido.')

    from .models.archivo import Archivo
    from .services.archivos.storage import guardar_archivo, eliminar_archivo

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruta_relativa = f'{ruc_cliente}/{documento["subcarpeta"]}/{documento["nombre"]}'

    if request.method == 'POST':
        archivo_subido = request.FILES.get('documento_legal')
        if not archivo_subido:
            messages.error(request, f'Selecciona el archivo de {documento["titulo"]}.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if archivo_subido.size <= 0:
                raise ValueError('El archivo está vacío.')
            if archivo_subido.size > 10 * 1024 * 1024:
                raise ValueError('El archivo no puede superar los 10 MB.')

            extension = Path(archivo_subido.name).suffix.lower()
            content_type = (archivo_subido.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError(f'{documento["titulo"]} debe ser un archivo PDF.')

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=ruta_relativa,
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=archivo_subido,
                tipo=Archivo.Tipo.PDF,
                subcarpeta=documento['subcarpeta'],
                nombre_fisico=documento['nombre'],
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, f'{documento["titulo"]} cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar {documento["titulo"]}: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    ruta = Path(settings.TOTALCOUNTS_DATA_ROOT) / ruc_cliente / documento['subcarpeta'] / documento['nombre']
    if not ruta.is_file():
        raise Http404(f'No existe {documento["titulo"]}.')

    response = FileResponse(ruta.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{documento["nombre"]}"'
    return response



def _conta_descargar_certificados_ruc(usuario):
    """Solicita a Conta descargar los Certificados de RUC de todos los clientes activos."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/certificados-ruc/descargar-todos',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_reparar_ventas_diferencias(usuario, ruc, anio, mes, dias_objetivo):
    """Inicia en Conta la reparación selectiva de días con diferencias."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'dias_objetivo': dias_objetivo,
    }).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/reparar-diferencias',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_validar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la validación día por día de ventas contra el SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/validar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_validar_notas_credito_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la validación diaria de notas de crédito emitidas contra ncventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc,
        'anio': int(anio),
        'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/notas-credito/validar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito emitidas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc,
        'anio': int(anio),
        'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_retenciones_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones emitidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones-emitidas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito recibidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sincronizar_retenciones_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones recibidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


def _conta_certificado_ruc_request(ruc, usuario, estado=False):
    """Consulta Conta desde el servidor; el token interno nunca llega al navegador."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    url = f'{base_url}/api/v1/admin/sri/certificados-ruc/{ruc}/estado'
    method, payload = 'GET', None
    if not estado:
        url = f'{base_url}/api/v1/admin/sri/certificados-ruc/{ruc}/descargar'
        method, payload = 'POST', b'{}'

    req = request.Request(url, data=payload, headers={
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'X-TotalCounts-Internal': token,
        'X-TotalCounts-User': usuario,
    }, method=method)
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_cliente_obtener_ruc_sri(request, ruc):
    """Solicita a Conta la obtención del Certificado de RUC del cliente."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'mensaje': 'Método no permitido.'}, status=405)

    ruc = ''.join(char for char in str(ruc) if char.isdigit())
    cliente = Cliente.objects.filter(ruccedcli=ruc, activo=True).first()
    if cliente is None:
        return JsonResponse({'ok': False, 'mensaje': 'Cliente no encontrado o inactivo.'}, status=404)
    if not str(cliente.clavesri or '').strip():
        return JsonResponse({'ok': False, 'mensaje': 'El cliente no tiene clave SRI registrada.'}, status=400)

    try:
        resultado = _conta_certificado_ruc_request(ruc, request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'))
        return JsonResponse({
            'ok': True,
            'estado': resultado.get('estado', 'iniciando'),
            'mensaje': resultado.get('mensaje', 'Conta recibió la solicitud.'),
        })
    except RuntimeError as exc:
        import logging
        logging.getLogger(__name__).exception('Error solicitando Certificado de RUC a Conta | RUC=%s', ruc)
        return JsonResponse({'ok': False, 'mensaje': str(exc)}, status=502)


@admin_required
def admin_cliente_estado_ruc_sri(request, ruc):
    """Devuelve al navegador el estado real del trabajo que ejecuta Conta."""
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'mensaje': 'Método no permitido.'}, status=405)

    ruc = ''.join(char for char in str(ruc) if char.isdigit())
    if not Cliente.objects.filter(ruccedcli=ruc, activo=True).exists():
        return JsonResponse({'ok': False, 'mensaje': 'Cliente no encontrado o inactivo.'}, status=404)

    try:
        resultado = _conta_certificado_ruc_request(
            ruc, request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'), estado=True
        )
        return JsonResponse({'ok': True, **resultado})
    except RuntimeError as exc:
        import logging
        logging.getLogger(__name__).exception('Error consultando estado Certificado RUC en Conta | RUC=%s', ruc)
        return JsonResponse({'ok': False, 'mensaje': str(exc)}, status=502)


@admin_required
def admin_conta_certificados_ruc(request):
    """Inicia la descarga masiva de Certificados de RUC y responde siempre en JSON."""
    from django.http import JsonResponse

    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'mensaje': 'Método no permitido.'},
            status=405,
        )

    usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

    try:
        import threading

        def _iniciar():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud',
                )

        threading.Thread(
            target=_iniciar,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        return JsonResponse({
            'ok': True,
            'estado': 'enviado',
            'mensaje': (
                'La solicitud de descarga de Certificados de RUC fue enviada '
                'a Conta. El proceso continúa en segundo plano.'
            ),
        })
    except Exception as exc:
        return JsonResponse(
            {'ok': False, 'mensaje': str(exc)},
            status=500,
        )


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') == 'descargar_certificados_ruc':
        import threading

        usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

        def _iniciar_certificados_ruc():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud'
                )

        threading.Thread(
            target=_iniciar_certificados_ruc,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        mensaje_certificados = (
            'La solicitud de descarga de Certificados de RUC fue enviada a Conta. '
            'El proceso continúa en segundo plano.'
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            from django.http import JsonResponse
            return JsonResponse({
                'ok': True,
                'estado': 'enviado',
                'mensaje': mensaje_certificados,
            })

        messages.success(request, mensaje_certificados)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas', 'reparar_ventas_diferencias'):
        accion = request.POST.get('accion', '').strip()
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'reparar_ventas_diferencias':
                    import json
                    try:
                        dias_objetivo = json.loads(request.POST.get('dias_objetivo', '[]'))
                    except (TypeError, ValueError):
                        dias_objetivo = []
                    if not isinstance(dias_objetivo, list) or not dias_objetivo:
                        raise ValueError('No se recibieron días con diferencias para reparar.')
                    resultado = _conta_reparar_ventas_diferencias(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        dias_objetivo=dias_objetivo,
                    )
                    messages.success(request, 'La reparación selectiva de ventas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=1,
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
                if accion == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({
                        'ok': True,
                        'job_id': sri_job,
                        'estado': resultado.get('estado', 'pendiente'),
                        'mensaje': 'La reparación selectiva fue enviada a Conta.',
                    })
            except (ValueError, RuntimeError) as exc:
                error = str(exc)
                if request.POST.get('accion') == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=400)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Error inesperado en acción de Conta")
                error = 'Error inesperado al iniciar la operación. Revise el registro de TtCWeb.'
                if request.POST.get('accion') == 'reparar_ventas_diferencias' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=500)

    # Las solicitudes AJAX de reparación siempre deben recibir JSON,
    # incluso si alguna rama de procesamiento no devolvió una respuesta antes.
    if (
        request.method == 'POST'
        and request.POST.get('accion') == 'reparar_ventas_diferencias'
    ):
        from django.http import JsonResponse
        if sri_job:
            return JsonResponse({
                'ok': True,
                'job_id': sri_job,
                'estado': (resultado or {}).get('estado', 'pendiente'),
                'mensaje': 'La reparación selectiva fue enviada a Conta.',
            })
        return JsonResponse({
            'ok': False,
            'error': error or 'La solicitud llegó a TtCWeb, pero no se obtuvo un identificador de trabajo de Conta. Revise los registros del servicio.',
        }, status=400)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'accion': request.POST.get('accion', 'sincronizar_compras') if request.method == 'POST' else 'sincronizar_compras',
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )

def _admin_conciliacion_cliente(cliente, anio=None):
    """Obtiene la conciliación mensual de ventas y compras."""
    db_name = str(cliente.ruccedcli).strip()
    alias = f'cliente_{db_name}'
    if alias not in connections.databases:
        base = settings.DATABASES['default'].copy()
        base['NAME'] = db_name
        connections.databases[alias] = base

    db = connections[alias]

    with db.cursor() as cursor:
        cursor.execute("""
            SELECT DISTINCT anio
            FROM (
                SELECT EXTRACT(YEAR FROM fecfactur::date)::integer AS anio
                FROM ventas
                WHERE fecfactur IS NOT NULL
                UNION
                SELECT TRIM("año"::text)::integer AS anio
                FROM comprasnue
                WHERE TRIM("año"::text) ~ '^\\d{4}$'
            ) periodos
            WHERE anio IS NOT NULL
            ORDER BY anio DESC
        """)
        anios = [int(row[0]) for row in cursor.fetchall()]

    if not anios:
        return {
            'anio': anio or 0, 'anios': [], 'meses': [],
            'mes_final_nombre': '',
            'totales': {
                'ventas': 0, 'compras': 0, 'retrenta': 0,
                'retiva': 0, 'resultado': 0, 'retenciones': 0,
            },
        }

    try:
        anio = int(anio)
    except (TypeError, ValueError):
        anio = anios[0]

    if anio not in anios:
        anio = anios[0]

    with db.cursor() as cursor:
        cursor.execute("""
            WITH meses AS (
                SELECT generate_series(1, 12) AS mes
            ),
            ventas_mes AS (
                SELECT
                    EXTRACT(
                        MONTH FROM CASE
                            WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                                THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                            ELSE NULLIF(TRIM(fecfactur::text), '')::date
                        END
                    )::integer AS mes,                    
                    COALESCE(SUM(
                        COALESCE(NULLIF(NULLIF(TRIM(basenoobj::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva0::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva5::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva8::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva12::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva14::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva15::text), ''), '.'), '0')::numeric
                    ), 0) AS ventas,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retrenta::text), ''), '.'), '0')::numeric), 0) AS retrenta,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retiva::text), ''), '.'), '0')::numeric), 0) AS retiva
                FROM ventas
                WHERE fecfactur IS NOT NULL
                    AND EXTRACT(
                        YEAR FROM CASE
                            WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                                THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                            ELSE NULLIF(TRIM(fecfactur::text), '')::date
                        END
                    )::integer = %s
                    
                    GROUP BY EXTRACT(
                        MONTH FROM CASE
                            WHEN TRIM(fecfactur::text) ~ '^\\d{1,2}/\\d{1,2}/\\d{4}$'
                                THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY')
                            ELSE NULLIF(TRIM(fecfactur::text), '')::date
                        END
                    )::integer
            ),
            compras_mes AS (
                SELECT
                    TRIM(mes::text)::integer AS mes,
                    COALESCE(SUM(
                        CASE
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '11') THEN
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') = '04' THEN -(
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            )
                            ELSE 0
                        END
                    ), 0) AS compras
                FROM comprasnue
                WHERE TRIM("año"::text) = %s
                  AND TRIM(mes::text) ~ '^\\d{1,2}$'
                  AND TRIM(mes::text)::integer BETWEEN 1 AND 12
                  AND LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '04', '11')
                GROUP BY TRIM(mes::text)::integer
            )
            SELECT
                m.mes,
                COALESCE(v.ventas, 0),
                COALESCE(c.compras, 0),
                COALESCE(v.retrenta, 0),
                COALESCE(v.retiva, 0)
            FROM meses m
            LEFT JOIN ventas_mes v ON v.mes = m.mes
            LEFT JOIN compras_mes c ON c.mes = m.mes
            ORDER BY m.mes
        """, [str(anio), str(anio)])
        rows = cursor.fetchall()

    nombres = [
        'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
        'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE'
    ]

    meses = []
    for mes, ventas, compras, retrenta, retiva in rows:
        meses.append({
            'nombre': nombres[int(mes) - 1],
            'ventas': ventas or 0,
            'compras': compras or 0,
            'retrenta': retrenta or 0,
            'retiva': retiva or 0,
        })

    totales = {
        campo: sum((m[campo] for m in meses), 0)
        for campo in ('ventas', 'compras', 'retrenta', 'retiva')
    }
    totales['resultado'] = totales['ventas'] - totales['compras']
    totales['retenciones'] = totales['retrenta'] + totales['retiva']

    return {
        'anio': anio,
        'anios': anios,
        'meses': meses,
        'mes_final_nombre': 'DICIEMBRE',
        'totales': totales,
    }


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Los documentos del popup deben calcularse en la definición efectiva de
    # admin_cliente (esta es la última definición del archivo y por tanto la
    # que Python utiliza).
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruc_documentos_dir = data_root() / ruc_cliente / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }

    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = (
            data_root()
            / ruc_cliente
            / 'documentos'
            / 'legales'
            / nombre_archivo
        )
        documentos_legales[clave] = ruta_legal.is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Estado de los documentos legales del cliente.
    # Esta es la definición efectiva de admin_cliente (el archivo conserva
    # definiciones históricas), por lo que el contexto debe construirse aquí.
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    documentos_root = data_root() / ruc_cliente / 'documentos'
    ruc_root = documentos_root / 'ruc'
    certificado_ruc_path = ruc_root / 'certificado_ruc.pdf'

    # Compatibilidad con archivos creados con nombres físicos anteriores.
    if not certificado_ruc_path.is_file() and ruc_root.is_dir():
        candidatos = sorted(
            ruc_root.glob('*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos[0] if candidatos else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    for clave, nombre_archivo in {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }.items():
        documentos_legales[clave] = (
            documentos_root / 'legales' / nombre_archivo
        ).is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_rebefics(request, ruc):
    """Gestiona los archivos APS/REBEFICS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    total_socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).count()
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'rebefics'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
        except (TypeError, ValueError):
            anio = 0

        subido = request.FILES.get('archivo_rebefics')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not subido:
            error = 'Selecciona el archivo APS/REBEFICS.'
        elif not subido.name.lower().endswith(('.zip', '.xml')):
            error = 'Solo se permiten archivos .ZIP o .XML.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            extension = Path(subido.name).suffix.lower()
            # Conservar el nombre original del archivo enviado por el usuario/SRI.
            nombre = Path(subido.name).name.strip()
            if not nombre or nombre in {'.', '..'}:
                error = 'El nombre del archivo no es válido.'
            else:
                carpeta = raiz / str(anio)
                destino = carpeta / nombre
                relativo = (Path(ruc_cliente) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
                existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
                if existente or destino.exists():
                    error = f'Ya existe un archivo con el nombre {nombre} para el año {anio}. Puedes cargar otro anexo usando su nombre original.'
                else:
                    contenido = subido.read()
                    valido = True
                    if extension == '.xml':
                        try:
                            ET.fromstring(contenido)
                        except ET.ParseError:
                            valido = False
                    else:
                        import io
                        import zipfile
                        try:
                            with zipfile.ZipFile(io.BytesIO(contenido)) as paquete:
                                valido = paquete.testzip() is None
                        except zipfile.BadZipFile:
                            valido = False
                    if not valido:
                        error = 'El archivo seleccionado no es un XML válido o un ZIP íntegro.'
                    else:
                        carpeta.mkdir(parents=True, exist_ok=True)
                        destino.write_bytes(contenido)
                        try:
                            Archivo.objects.create(
                                cliente=cliente,
                                tipo=Archivo.Tipo.XML if extension == '.xml' else Archivo.Tipo.DOCUMENTO,
                                nombre_original=nombre,
                                nombre_fisico=nombre,
                                ruta_relativa=relativo,
                                extension=extension,
                                mime_type='application/xml' if extension == '.xml' else 'application/zip',
                                tamano=len(contenido),
                                sha256=hashlib.sha256(contenido).hexdigest(),
                                creado_por=None,
                                activo=True,
                            )
                        except Exception:
                            destino.unlink(missing_ok=True)
                            raise
                        exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for ruta in raiz.glob('*/*') if raiz.is_dir() else []:
        if not ruta.is_file() or not ruta.name.upper().startswith('APS'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        stat = ruta.stat()
        registros.append({
            'nombre': ruta.name, 'anio': anio_archivo, 'tamano': stat.st_size,
            'fecha': datetime.fromtimestamp(stat.st_mtime),
        })

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/rebefics.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_rebefics': error, 'exito_rebefics': exito,
        'total_registros': len(registros), 'total_socios': total_socios,
    })


@admin_required
def admin_rebefics_descargar(request, ruc, anio, nombre):
    """Descarga un archivo APS/REBEFICS usando el año de su carpeta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if not str(anio).isdigit() or not 2000 <= int(anio) <= 2100:
        raise Http404('Año no válido.')
    if Path(nombre).name != nombre or Path(nombre).suffix.lower() not in ('.xml', '.zip'):
        raise Http404('Archivo APS/REBEFICS no válido.')
    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/zip' if ruta.suffix.lower() == '.zip' else 'application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_ats(request, ruc):
    """Carga, lista y descarga los archivos ATS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'ats'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
            mes = int(request.POST.get('mes', ''))
        except (TypeError, ValueError):
            anio, mes = 0, 0

        subido = request.FILES.get('archivo_ats')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not 1 <= mes <= 12:
            error = 'Selecciona un mes válido.'
        elif not subido:
            error = 'Selecciona el archivo XML del ATS.'
        elif not subido.name.lower().endswith('.xml'):
            error = 'Solo se permiten archivos con extensión .xml.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            nombre = f'AT-{mes:02d}{anio}.xml'
            carpeta = raiz / str(anio)
            destino = carpeta / nombre
            relativo = (Path(ruc_cliente) / 'anexos' / 'ats' / str(anio) / nombre).as_posix()
            existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
            if existente or destino.exists():
                error = f'Ya existe un ATS registrado para {mes:02d}/{anio}. Descarga el archivo existente antes de cargar otro.'
            else:
                contenido = subido.read()
                try:
                    ET.fromstring(contenido)
                except ET.ParseError:
                    error = 'El archivo seleccionado no contiene un XML válido o está incompleto.'
                else:
                    carpeta.mkdir(parents=True, exist_ok=True)
                    destino.write_bytes(contenido)
                    try:
                        Archivo.objects.create(
                            cliente=cliente, tipo=Archivo.Tipo.XML,
                            nombre_original=nombre, nombre_fisico=nombre,
                            ruta_relativa=relativo, extension='.xml',
                            mime_type='application/xml', tamano=len(contenido),
                            sha256=hashlib.sha256(contenido).hexdigest(),
                            creado_por=None, activo=True,
                        )
                    except Exception:
                        destino.unlink(missing_ok=True)
                        raise
                    exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for archivo in Archivo.objects.filter(
        cliente=cliente, tipo=Archivo.Tipo.XML, activo=True,
        ruta_relativa__contains='/anexos/ats/'
    ).order_by('-creado_en'):
        ruta = data_root() / Path(archivo.ruta_relativa)
        if not ruta.is_file() or not ruta.name.upper().startswith('AT-'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                          'tamano': archivo.tamano, 'fecha': archivo.creado_en})

    # Incluye XML históricos presentes en disco aunque aún no estén registrados en la tabla.
    if raiz.is_dir():
        for ruta in raiz.glob('*/*.xml'):
            if not ruta.name.upper().startswith('AT-'):
                continue
            try:
                anio_archivo = int(ruta.parent.name)
            except ValueError:
                continue
            if not any(item['nombre'] == ruta.name and item['anio'] == anio_archivo for item in registros):
                stat = ruta.stat()
                registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                                  'tamano': stat.st_size, 'fecha': datetime.fromtimestamp(stat.st_mtime)})
            anios_disponibles.add(anio_archivo)

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/ats.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_ats': error, 'exito_ats': exito,
        'total_registros': len(registros),
    })


@admin_required
def admin_ats_descargar(request, ruc, nombre):
    """Entrega el XML ATS desde la carpeta privada del cliente."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_rebefics_socios(request, ruc):
    """Administra la base de datos reutilizable de socios y beneficiarios finales."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).select_related('relacionado_con')
    editar_id = request.GET.get('editar')
    socio_edicion = get_object_or_404(socios, pk=editar_id) if editar_id else None

    preview_key = f'rebefics_import_preview_{ruc}'
    preview = request.session.get(preview_key)

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')

        if accion == 'importar_previsualizar':
            archivo = request.FILES.get('archivo_aps_importar')
            if not archivo:
                messages.error(request, 'Selecciona un archivo XML APS.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            if archivo.size > MAX_APS_XML_BYTES:
                messages.error(request, 'El XML supera el límite de 20 MB.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            try:
                resultado = parse_aps_xml(archivo.read(), str(cliente.ruccedcli).strip())
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('admin_rebefics_socios', ruc=ruc)
            filas = resultado['rows']
            identificaciones = [fila['identificacion'] for fila in filas]
            existentes = {
                obj.identificacion: obj
                for obj in RebeficsSocio.objects.filter(
                    cliente=cliente, identificacion__in=identificaciones
                ).order_by('id')
            }
            for fila in filas:
                fila['ya_existe'] = fila['identificacion'] in existentes
            request.session[preview_key] = filas
            request.session[f'{preview_key}_meta'] = {
                'anio': resultado['anio'],
                'advertencias': resultado['advertencias'],
                'total': len(filas),
            }
            messages.success(request, f"XML validado. Se encontraron {len(filas)} personas únicas para revisar.")
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_cancelar':
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, 'Se canceló la importación; no se guardaron cambios.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_confirmar':
            filas = request.session.get(preview_key) or []
            if not filas:
                messages.error(request, 'La vista previa expiró. Vuelve a cargar el XML.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            from django.db import transaction
            creados = actualizados = 0
            try:
                with transaction.atomic():
                    for fila in filas:
                        defaults = {
                            campo: fila.get(campo, '')
                            for campo in (
                                'tipo_sujeto', 'tipo_identificacion', 'primer_nombre',
                                'segundo_nombre', 'primer_apellido', 'segundo_apellido',
                                'razon_social', 'nacionalidad', 'pais_residencia_fiscal',
                                'tipo_regimen_fiscal', 'sujeto_extranjero_tipo',
                                'figura_juridica', 'otra_figura_juridica',
                                'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion',
                                'numero_domicilio', 'codigo_postal', 'referencia_direccion',
                                'tipo_relacion_sujeto', 'porcentaje_participacion',
                                'porcentaje_participacion_efectiva', 'observaciones',
                            )
                        }
                        defaults.update({
                            'fecha_nacimiento': fila.get('fecha_nacimiento') or None,
                            'es_sujeto_extranjero': fila.get('es_sujeto_extranjero', False),
                            'ultimo_nivel_cadena': fila.get('ultimo_nivel_cadena', False),
                            'es_beneficiario_final': fila.get('es_beneficiario_final', False),
                            'beneficiario_por_propiedad': fila.get('beneficiario_por_propiedad', False),
                            'beneficiario_por_control': fila.get('beneficiario_por_control', False),
                            'beneficiario_por_administracion': fila.get('beneficiario_por_administracion', False),
                            'activo': True,
                        })
                        socio_existente = RebeficsSocio.objects.filter(
                            cliente=cliente, identificacion=fila['identificacion']
                        ).order_by('id').first()
                        if socio_existente:
                            # Conserva la categoría interna de relación que ya tenga el registro;
                            # el detalle exacto de relaciones APS queda en observaciones.
                            defaults.pop('tipo_relacion_sujeto', None)
                            for campo, valor in defaults.items():
                                setattr(socio_existente, campo, valor)
                            socio_existente.save()
                            actualizados += 1
                        else:
                            RebeficsSocio.objects.create(
                                cliente=cliente,
                                identificacion=fila['identificacion'],
                                **defaults,
                            )
                            creados += 1
            except Exception:
                messages.error(request, 'No se completó la importación porque ocurrió un error al guardar. No se aplicaron cambios.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, f'Importación completada: {creados} nuevos y {actualizados} actualizados.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        socio_id = request.POST.get('socio_id', '').strip()
        socio = get_object_or_404(RebeficsSocio, pk=socio_id, cliente=cliente) if socio_id else RebeficsSocio(cliente=cliente)

        if accion == 'eliminar':
            socio.activo = False
            socio.save(update_fields=['activo', 'actualizado_en'])
            messages.success(request, 'El registro fue archivado; se conserva para el historial.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        identificacion = request.POST.get('identificacion', '').strip()
        tipo_sujeto = request.POST.get('tipo_sujeto', 'PN')
        tipo_identificacion = request.POST.get('tipo_identificacion', 'CEDULA')
        tipo_relacion = request.POST.get('tipo_relacion_sujeto', 'SOCIO')
        nombre = request.POST.get('primer_nombre', '').strip()
        apellido = request.POST.get('primer_apellido', '').strip()
        razon_social = request.POST.get('razon_social', '').strip()
        if not identificacion or (tipo_sujeto == 'PN' and not (nombre or apellido)) or (tipo_sujeto != 'PN' and not razon_social):
            messages.error(request, 'Completa la identificación y el nombre o razón social según el tipo de sujeto.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        try:
            porcentaje = Decimal(request.POST.get('porcentaje_participacion', '0') or '0')
            porcentaje_efectivo_texto = request.POST.get('porcentaje_participacion_efectiva', '').strip()
            porcentaje_efectivo = Decimal(porcentaje_efectivo_texto) if porcentaje_efectivo_texto else None
            if porcentaje < 0 or porcentaje > 100 or (porcentaje_efectivo is not None and (porcentaje_efectivo < 0 or porcentaje_efectivo > 100)):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, 'Los porcentajes deben ser números entre 0 y 100.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        fecha_nacimiento = None
        fecha_texto = request.POST.get('fecha_nacimiento', '').strip()
        if fecha_texto:
            try:
                fecha_nacimiento = datetime.strptime(fecha_texto, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'La fecha de nacimiento no es válida.')
                return redirect('admin_rebefics_socios', ruc=ruc)

        socio.tipo_sujeto = tipo_sujeto
        socio.tipo_identificacion = tipo_identificacion
        socio.identificacion = identificacion
        for campo in (
            'primer_nombre', 'segundo_nombre', 'primer_apellido', 'segundo_apellido',
            'razon_social', 'nacionalidad', 'pais_residencia_fiscal', 'tipo_regimen_fiscal',
            'sujeto_extranjero_tipo', 'figura_juridica', 'otra_figura_juridica',
            'pais_relacionado_paraiso', 'pais_regimen_fiscal_preferente', 'regimen_fiscal_preferente',
            'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion', 'numero_domicilio',
            'codigo_postal', 'referencia_direccion', 'observaciones',
        ):
            setattr(socio, campo, request.POST.get(campo, '').strip())
        socio.fecha_nacimiento = fecha_nacimiento
        socio.es_sujeto_extranjero = request.POST.get('es_sujeto_extranjero') == 'on'
        socio.ultimo_nivel_cadena = request.POST.get('ultimo_nivel_cadena') == 'on'
        socio.es_parte_relacionada = request.POST.get('es_parte_relacionada') == 'on'
        socio.regimen_paraiso_fiscal = request.POST.get('regimen_paraiso_fiscal') == 'on'
        socio.tipo_relacion_sujeto = tipo_relacion
        socio.porcentaje_participacion = porcentaje
        socio.porcentaje_participacion_efectiva = porcentaje_efectivo
        socio.es_beneficiario_final = request.POST.get('es_beneficiario_final') == 'on'
        socio.beneficiario_por_propiedad = request.POST.get('beneficiario_por_propiedad') == 'on'
        socio.beneficiario_por_control = request.POST.get('beneficiario_por_control') == 'on'
        socio.beneficiario_por_administracion = request.POST.get('beneficiario_por_administracion') == 'on'
        relacionado_id = request.POST.get('relacionado_con', '').strip()
        socio.relacionado_con = socios.filter(pk=relacionado_id).first() if relacionado_id else None
        try:
            socio.save()
        except Exception as exc:
            # Mantener la página funcional y mostrar un error de validación al usuario.
            messages.error(request, 'No se pudo guardar el registro. Verifica que no exista otro registro con la misma identificación y relación.')
            return redirect('admin_rebefics_socios', ruc=ruc)
        messages.success(request, 'Los datos del socio/beneficiario fueron guardados.')
        return redirect('admin_rebefics_socios', ruc=ruc)

    context = {
        'cliente': cliente,
        'socios': socios,
        'socio_edicion': socio_edicion,
        'total_socios': socios.count(),
        'tipos_sujeto': RebeficsSocio.TipoSujeto.choices,
        'tipos_identificacion': RebeficsSocio.TipoIdentificacion.choices,
        'tipos_relacion': RebeficsSocio.TipoRelacion.choices,
        'import_preview': preview,
        'import_preview_meta': request.session.get(f'{preview_key}_meta'),
    }
    return render(request, 'admin/rebefics_socios.html', context)


@admin_required
def admin_requerimientos_contacto(request):
    from django.db.models import Q

    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    tema = request.GET.get('tema', '').strip()
    requerimientos = RequerimientoContacto.objects.all()

    if query:
        requerimientos = requerimientos.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query) |
            Q(celular__icontains=query) |
            Q(mensaje__icontains=query)
        )
    if estado:
        requerimientos = requerimientos.filter(estado=estado)
    if tema:
        requerimientos = requerimientos.filter(tema=tema)

    return render(request, 'admin/requerimientos_contacto.html', {
        'requerimientos': requerimientos[:500],
        'query': query,
        'estado': estado,
        'tema': tema,
        'estados': RequerimientoContacto.ESTADOS,
        'temas': RequerimientoContacto.TIPOS,
        'total': RequerimientoContacto.objects.count(),
        'pendientes': RequerimientoContacto.objects.filter(estado='PENDIENTE').count(),
        'seguimiento': RequerimientoContacto.objects.filter(estado='EN_SEGUIMIENTO').count(),
        'resueltos': RequerimientoContacto.objects.filter(estado='RESUELTO').count(),
    })


@admin_required
def admin_requerimiento_contacto_detalle(request, requerimiento_id):
    item = get_object_or_404(RequerimientoContacto, pk=requerimiento_id)

    if request.method == 'POST':
        estado_nuevo = request.POST.get('estado', '').strip()
        nota = request.POST.get('nota', '').strip()
        notas_internas = request.POST.get('notas_internas', '').strip()

        estados_validos = dict(RequerimientoContacto.ESTADOS)
        if estado_nuevo not in estados_validos:
            messages.error(request, 'Selecciona un estado válido.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)
        if len(nota) > 3000 or len(notas_internas) > 5000:
            messages.error(request, 'Las notas superan la longitud permitida.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

        estado_anterior = item.estado
        item.estado = estado_nuevo
        item.notas_internas = notas_internas
        item.gestionado_por = request.session.get(ADMIN_NAME_KEY, request.session.get(ADMIN_USERNAME_KEY, 'Administración'))
        item.save(update_fields=['estado', 'notas_internas', 'gestionado_por', 'actualizado_en'])

        if estado_anterior != estado_nuevo or nota:
            HistorialRequerimientoContacto.objects.create(
                requerimiento=item,
                estado_anterior=estado_anterior,
                estado_nuevo=estado_nuevo,
                nota=nota,
                usuario=item.gestionado_por,
            )
        messages.success(request, 'La gestión del requerimiento fue guardada.')
        return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

    return render(request, 'admin/requerimiento_contacto_detalle.html', {
        'item': item,
        'estados': RequerimientoContacto.ESTADOS,
        'historial': item.historial.all(),
    })






@admin_required
def admin_workers(request):
    """Administra qué usuarios administrativos tienen habilitado el worker SRI."""
    if request.method == 'POST':
        usuario = request.POST.get('usuario', '').strip()
        accion = request.POST.get('accion', '').strip()

        if usuario and accion in ('activar', 'desactivar'):
            valor = accion == 'activar'
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE seguridad
                    SET worker = %s
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    """,
                    [valor, usuario],
                )
            messages.success(
                request,
                f'Worker {"activado" if valor else "desactivado"} para {usuario}.'
            )

        return redirect('admin_workers')

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                TRIM(usrname::text) AS usuario,
                COALESCE(TRIM(nomusuari::text), '') AS nombre,
                COALESCE(worker, FALSE) AS worker
            FROM seguridad
            ORDER BY worker DESC, nomusuari, usrname
            """
        )
        trabajadores = [
            {
                'usuario': row[0],
                'nombre': row[1],
                'worker': bool(row[2]),
            }
            for row in cursor.fetchall()
        ]

    return render(
        request,
        'admin/workers.html',
        {
            'trabajadores': trabajadores,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_datos_usuario(request):
    """Muestra y permite editar los datos del usuario administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    nombre_sesion = request.session.get(ADMIN_NAME_KEY, '').strip()

    perfil, _ = AdminPerfil.objects.get_or_create(
        usuario=usuario,
        defaults={'nombres': nombre_sesion},
    )

    if request.method == 'POST':
        perfil.nombres = request.POST.get('nombres', '').strip()
        perfil.direccion = request.POST.get('direccion', '').strip()
        perfil.telefono = request.POST.get('telefono', '').strip()
        perfil.email = request.POST.get('email', '').strip()

        fecha_nacimiento = request.POST.get('fecha_nacimiento', '').strip()
        perfil.fecha_nacimiento = fecha_nacimiento or None

        nueva_foto = request.FILES.get('foto')
        if nueva_foto:
            perfil.foto = nueva_foto

        perfil.save()

        # Mantiene el nombre mostrado en la barra superior sincronizado
        # con el nombre guardado en el perfil.
        request.session[ADMIN_NAME_KEY] = perfil.nombres or usuario

        messages.success(request, 'Datos de usuario actualizados correctamente.')
        return redirect('admin_datos_usuario')

    return render(
        request,
        'admin/datos_usuario.html',
        {
            'admin_usuario': usuario,
            'admin_nombre': perfil.nombres or nombre_sesion,
            'perfil': perfil,
        },
    )


@admin_required
def admin_cambiar_contrasena(request):
    """Permite cambiar la contraseña del usuario administrativo en la tabla legacy seguridad."""
    usuario_sesion = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    error = ''

    if request.method == 'POST':
        actual = request.POST.get('old_password', '')
        nueva = request.POST.get('new_password1', '')
        confirmacion = request.POST.get('new_password2', '')

        if not actual or not nueva or not confirmacion:
            error = 'Completa todos los campos.'
        elif len(nueva) < 8:
            error = 'La nueva contraseña debe tener al menos 8 caracteres.'
        elif nueva != confirmacion:
            error = 'La confirmación de la nueva contraseña no coincide.'
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    '''
                    SELECT conusuari
                    FROM seguridad
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    LIMIT 1
                    ''',
                    [usuario_sesion],
                )
                fila = cursor.fetchone()

            if not fila:
                error = 'No se encontró el usuario administrativo.'
            else:
                clave_actual = '' if fila[0] is None else str(fila[0])
                es_hash = clave_actual.startswith(
                    ('pbkdf2_', 'argon2', 'bcrypt', 'scrypt')
                )

                if es_hash:
                    try:
                        valido = check_password(actual, clave_actual)
                    except Exception:
                        valido = False
                else:
                    valido = actual == clave_actual

                if not valido:
                    error = 'La contraseña actual no es correcta.'
                elif nueva == actual:
                    error = 'La nueva contraseña debe ser diferente a la actual.'
                else:
                    nueva_guardada = make_password(nueva) if es_hash else nueva

                    with connection.cursor() as cursor:
                        cursor.execute(
                            '''
                            UPDATE seguridad
                            SET conusuari = %s
                            WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                            ''',
                            [nueva_guardada, usuario_sesion],
                        )

                    messages.success(
                        request,
                        'Tu contraseña fue actualizada correctamente.',
                    )
                    return redirect('admin_cambiar_contrasena')


    return render(
        request,
        'admin/cambiar_contrasena.html',
        {
            'admin_usuario': usuario_sesion,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'password_error': error,
        },
    )


@admin_required
def admin_foto_usuario(request):
    """Entrega la foto del perfil administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    perfil = AdminPerfil.objects.filter(usuario=usuario).first()

    if not perfil or not perfil.foto:
        raise Http404

    try:
        return FileResponse(
            perfil.foto.open('rb'),
            content_type=mimetypes.guess_type(perfil.foto.name)[0] or 'application/octet-stream',
        )
    except FileNotFoundError:
        raise Http404


def _admin_dashboard_saldos():
    """Obtiene los saldos globales que se muestran en el panel administrativo."""
    cuentas_por_cobrar = (
        Cliente.objects.aggregate(
            total=__import__('django.db.models', fromlist=['Sum']).Sum('salcuenta')
        )['total'] or 0
    )

    # Los valores pendientes de facturar se encuentran en la tabla
    # prefactura de la base maestra y se calculan sumando preitefac.
    saldo_por_facturar = 0
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COALESCE(SUM(preitefac), 0) FROM prefactura"
            )
            saldo_por_facturar = cursor.fetchone()[0] or 0
    except Exception:
        saldo_por_facturar = 0

    return {
        'cuentas_por_cobrar': cuentas_por_cobrar,
        'saldo_por_facturar': saldo_por_facturar,
    }

def admin_dashboard(request):
    clientes_qs = Cliente.objects.all()
    clientes = clientes_qs.order_by('nomclient')[:12]

    hoy = timezone.localdate()
    inicio_mes = hoy.replace(day=1)
    inicio_mes_anterior = (inicio_mes - timedelta(days=1)).replace(day=1)

    visitas_hoy_qs = VisitaWeb.objects.filter(fecha_hora__date=hoy)
    visitas_mes_qs = VisitaWeb.objects.filter(fecha_hora__date__gte=inicio_mes)
    visitas_mes_anterior_qs = VisitaWeb.objects.filter(
        fecha_hora__date__gte=inicio_mes_anterior,
        fecha_hora__date__lt=inicio_mes,
    )

    inicio_grafica = hoy - timedelta(days=6)
    visitas_grafica = (
        VisitaWeb.objects
        .filter(fecha_hora__date__gte=inicio_grafica, fecha_hora__date__lte=hoy)
        .annotate(dia=TruncDate('fecha_hora'))
        .values('dia')
        .annotate(total=Count('id'))
        .order_by('dia')
    )
    visitas_por_dia = {item['dia']: item['total'] for item in visitas_grafica}

    grafica_visitas = [
        {
            'fecha': inicio_grafica + timedelta(days=i),
            'total': visitas_por_dia.get(inicio_grafica + timedelta(days=i), 0),
        }
        for i in range(7)
    ]

    # Solo mostramos páginas públicas reales del sitio. Las rutas técnicas,
    # administrativas, del portal y solicitudes de scanners quedan fuera.
    paginas_publicas = (
        '/',
        '/about/',
        '/contactanos/',
        '/avisos-legales/',
        '/servicios/',
        '/blog/',
    )
    paginas_mas_visitadas = (
        visitas_mes_qs
        .filter(pagina__in=paginas_publicas)
        .values('pagina')
        .annotate(total=Count('id'))
        .order_by('-total')[:8]
    )

    saldos = _admin_dashboard_saldos()

    context = {
        'clientes_total': clientes_qs.count(),
        'clientes_activos': clientes_qs.filter(activo=True).count(),
        'clientes_inactivos': clientes_qs.filter(activo=False).count(),
        'usuarios_clientes': UsuarioCliente.objects.filter(activo=True).count(),
        'cuentas_por_cobrar': saldos['cuentas_por_cobrar'],
        'saldo_por_facturar': saldos['saldo_por_facturar'],
        'clientes': clientes,
        'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
        'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        'visitas_hoy': visitas_hoy_qs.count(),
        'visitantes_hoy': visitas_hoy_qs.values('visitor_id').distinct().count(),
        'visitas_mes': visitas_mes_qs.count(),
        'visitas_mes_anterior': visitas_mes_anterior_qs.count(),
        'grafica_visitas': grafica_visitas,
        'paginas_mas_visitadas': paginas_mas_visitadas,
    }
    return render(request, 'admin/dashboard.html', context)


@admin_required
def admin_contrasenas_editar(request, ruc):
    """Edita únicamente las credenciales del cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    campos = (
        'clavesri',
        'cediess',
        'claveiess',
        'mrlcon',
        'mrlsal',
        'clavesuper',
        'iessdomestica',
    )

    for campo in campos:
        setattr(cliente, campo, request.POST.get(campo, '').strip())

    tipdec = request.POST.get('tipdec', '').strip().upper()
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        # El campo existente en el modelo es semensual (TipDec).
        cliente.semensual = tipdec

    campos_guardar = list(campos)
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        campos_guardar.append('semensual')

    cliente.save(update_fields=campos_guardar)

    messages.success(
        request,
        f'Las contraseñas de {cliente.nomclient} fueron actualizadas correctamente.',
    )

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += '?' + urlencode({'q': query})
    return url


@admin_required
def admin_contrasenas_toggle_activo(request, ruc):
    """Activa o desactiva un cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    cliente.activo = not bool(cliente.activo)
    cliente.save(update_fields=['activo'])

    estado = 'activado' if cliente.activo else 'desactivado'
    messages.success(request, f'El cliente {cliente.nomclient} fue {estado} correctamente.')

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += f'?q={query}'
    return url


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_trabajadores(request, ruc):
    """Listado de trabajadores del cliente para el portal administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        from .views import _cliente_db
        db = _cliente_db(cliente)
        sql = """
            SELECT
                ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
                TRIM(cedula::text) AS cedula,
                TRIM(nombres::text) AS trabajador,
                TRIM(COALESCE(cargo::text, '')) AS cargo,
                TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
                fecentrada,
                sueldo
            FROM trabajadores
            WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
              AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
            ORDER BY nombres, cedula
        """
        with db.cursor() as cursor:
            cursor.execute(sql)
            filas = cursor.fetchall()
    except Exception as exc:
        return HttpResponse(
            f'Error consultando trabajadores: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/trabajadores_admin.html', {
        'cliente': cliente,
        'filas': filas,
        'total_registros': len(filas),
    })


@admin_required
def admin_trabajador_detalle(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    try:
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(sql, [cedula.strip()])
            row = cursor.fetchone()
    except Exception as exc:
        return JsonResponse({'error': f'Error consultando trabajador: {type(exc).__name__}: {exc}'}, status=500)

    if row is None:
        return JsonResponse({'error': 'Trabajador no encontrado.'}, status=404)

    campos = [
        'cedula', 'nombres', 'sexo', 'fecnac', 'cargas', 'direccion',
        'telefono', 'activo', 'fecentrada', 'comisionsec', 'cargo',
        'tipojornada', 'sueldo', 'codcomision', 'fecsalida', 'motivos',
        'fr', 'xiv', 'xiii', 'notastra', 'jn', 'horaslab',
    ]

    def serializar(valor):
        return valor.isoformat() if hasattr(valor, 'isoformat') else valor

    return JsonResponse({
        campo: serializar(valor)
        for campo, valor in zip(campos, row)
    })


@admin_required
def admin_trabajador_pdf(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql, [cedula.strip()])
        row = cursor.fetchone()

    if row is None:
        return HttpResponse('Trabajador no encontrado.', status=404, content_type='text/plain; charset=utf-8')

    (
        cedula_db, nombres, sexo, fecnac, cargas, direccion, telefono,
        activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
        codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
        jn, horaslab
    ) = row

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    def valor(v):
        return '' if v is None else str(v)
    def fecha(v):
        return v.strftime('%d/%m/%Y') if v else ''
    def si_no(v):
        return 'Sí' if v else 'No'

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=35, bottomMargin=35)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminTrabajadorPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold', fontSize=16, leading=19, alignment=TA_CENTER, spaceAfter=4)
    subtitulo = ParagraphStyle('AdminTrabajadorPDFSubtitulo', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, leading=12, alignment=TA_CENTER, spaceAfter=10)
    etiqueta = ParagraphStyle('AdminTrabajadorPDFEtiqueta', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10)
    dato = ParagraphStyle('AdminTrabajadorPDFDato', parent=styles['Normal'], fontName='Helvetica', fontSize=9, leading=11)

    elements = [
        Paragraph('FICHA DEL TRABAJADOR', titulo),
        Paragraph(f'{valor(nombres)} | CÉDULA {valor(cedula_db)}', subtitulo),
    ]
    datos = [
        ('Cédula', cedula_db), ('Nombres', nombres), ('Sexo', sexo),
        ('Fecha de nacimiento', fecha(fecnac)), ('Cargas familiares', cargas),
        ('Dirección de contacto', direccion), ('Teléfono de contacto', telefono),
        ('Estado', si_no(activo)), ('Fecha de ingreso', fecha(fecentrada)),
        ('Comisión sectorial', comisionsec), ('Cargo', cargo),
        ('Jornada laboral', tipojornada), ('Horas de jornada', horaslab),
        ('Sueldo', f'{float(sueldo or 0):,.2f}'), ('Código sectorial', codcomision),
        ('Fecha de salida', fecha(fecsalida)), ('Motivos', motivos),
        ('Acumulación F.P.', si_no(fr)), ('XIV mensualizado', si_no(xiv)),
        ('XIII mensualizado', si_no(xiii)), ('Jornada nocturna', si_no(jn)),
        ('Notas', notastra),
    ]
    data = [[Paragraph(etiqueta_texto, etiqueta), Paragraph(valor(dato_valor), dato)] for etiqueta_texto, dato_valor in datos]
    table = Table(data, colWidths=[145, 365])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#eef5f5')),
        ('GRID', (0, 0), (-1, -1), .3, colors.HexColor('#d8e0e3')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.extend([table, Spacer(1, 12), Paragraph(f'{cliente.nomclient} | RUC. {cliente.ruccedcli}', subtitulo)])
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="trabajador_{cedula_db}.pdf"'
    return response


@admin_required
def admin_trabajadores_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db

    sql = """
        SELECT
            ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
            TRIM(cedula::text) AS cedula,
            TRIM(nombres::text) AS trabajador,
            TRIM(COALESCE(cargo::text, '')) AS cargo,
            TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
            fecentrada,
            sueldo
        FROM trabajadores
        WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        ORDER BY nombres, cedula
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql)
        filas = cursor.fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = 'Trabajadores'
    ws.append(['N°', 'CÉDULA', 'TRABAJADOR', 'CARGO', 'TIPO JORNADA', 'FECHA ENTRADA', 'SUELDO'])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append([row[0], row[1], row[2], row[3], row[4], row[5], float(row[6] or 0)])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for col, width in {'A':8,'B':16,'C':40,'D':25,'E':20,'F':18,'G':15}.items():
        ws.column_dimensions[col].width = width
    for cell in ws['F'][1:]:
        if cell.value:
            cell.number_format = 'DD/MM/YYYY'
    for cell in ws['G'][1:]:
        if cell.value is not None:
            cell.number_format = '#,##0.00'
    ws.append([])
    ws.append(['', '', '', '', '', 'TOTAL TRABAJADORES', len(filas)])

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="listado_trabajadores_{cliente.ruccedcli}.xlsx"'
    return response


@admin_required
def admin_laboral(request, ruc):
    """Muestra las categorías de gestión laboral disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/adminlaboral.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


def _admin_ventas_query(where, params, cliente, limit=None, offset=None):
    """
    Usa exactamente la misma consulta de ventas que el portal.

    La tabla ventas de este sistema almacena la base gravada en baseiva12
    y el IVA total en iva. No debemos reconstruirlos sumando columnas iva5,
    iva8, iva12, etc., porque esas columnas no son la fuente usada por este
    reporte y pueden venir vacías.
    """
    from .views import _ventas_query
    return _ventas_query(where, params, cliente, limit, offset)


def _admin_ventas_resumen(where, params, cliente):
    """
    Usa exactamente el mismo resumen tributario que el reporte de ventas
    del portal.
    """
    from .views import _ventas_resumen
    return _ventas_resumen(where, params, cliente)

def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_admin_ventas_query(where,params.copy(),cliente); resumen=_admin_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape,A4
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=20,rightMargin=20,topMargin=20,bottomMargin=20)
    styles=getSampleStyleSheet(); title=ParagraphStyle('avt',parent=styles['Title'],fontName='Helvetica-Bold',fontSize=14,alignment=TA_CENTER)
    head=ParagraphStyle('avh',parent=styles['Normal'],fontName='Helvetica-Bold',fontSize=8,alignment=TA_CENTER)
    cell=ParagraphStyle('avc',parent=styles['Normal'],fontName='Helvetica',fontSize=5.4,leading=6,alignment=TA_CENTER,wordWrap='CJK')
    # Un solo estilo para TODAS las celdas: texto y valores numéricos.
    def celda(valor='', estilo=cell):
        return Paragraph(str(valor if valor is not None else ''), estilo)

    data=[[celda(x[1], head) for x in VENTAS_COLUMNS]]
    for row in filas:
        values=[]
        for i,v in enumerate(row):
            if i in (0,1,2,3,4,5,12,13):
                texto = str(v or '')
            else:
                try:
                    texto = f'{float(v or 0):.2f}'
                except (TypeError,ValueError):
                    texto = str(v or '')
            values.append(celda(texto))
        data.append(values)
    data.append([
        celda(''), celda(''), celda(''), celda(''), celda(''), celda(''),
        celda(f"{resumen['base0']:.2f}"),
        celda(f"{resumen['baseiva']:.2f}"),
        celda(f"{resumen['iva']:.2f}"),
        celda(f"{resumen['total']:.2f}"),
        celda(f"{resumen['retiva']:.2f}"),
        celda(f"{resumen['retrenta']:.2f}"),
        celda(''), celda('')
    ])
    table=Table(data,repeatRows=1,colWidths=[22,105,68,48,72,76,52,52,42,52,45,50,52,60])
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#21333e')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e0e3')),('ALIGN',(0,0),(-1,-1),'CENTER'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#eef5f5'))]))
    doc.build([Paragraph('REPORTE DE VENTAS',title),Paragraph(f"VENTAS DESDE {filtros['fecha_desde']} A {filtros['fecha_hasta']}",head),Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}",head),Spacer(1,10),table])
    response=HttpResponse(buf.getvalue(),content_type='application/pdf'); response['Content-Disposition']='attachment; filename="ventas_administrativo_v2.pdf"'; response['Cache-Control']='no-store, no-cache, must-revalidate, max-age=0'; response['Pragma']='no-cache'; response['Expires']='0'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)



def _admin_notas_credito_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }



@admin_required
def admin_notas_credito_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _notas_credito_query, _notas_credito_resumen
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    filas = _notas_credito_query(where, params.copy(), cliente)
    resumen = _notas_credito_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Recibidas'
    headers = ['N°','PROVEEDOR','RUC','TIPO','FECHA','N° NOTA','AUTORIZACIÓN',
               'BASES SIN IVA','BASES CON IVA','IVA','TOTAL','COD MOD',
               'DOC. MODIFICADO','AUT. MODIFICACIÓN']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))
    ws.append([])
    ws.append(['','','','','','','RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])
    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_recibidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)

    try:
        filas = _notas_credito_query(where, params.copy(), cliente)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )

    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    headers = [
        'N°', 'PROVEEDOR', 'RUC', 'TIPO', 'FECHA', 'N° NOTA',
        'AUTORIZACIÓN', 'BASES SIN IVA', 'BASES CON IVA', 'IVA',
        'TOTAL', 'COD MOD', 'DOC. MODIFICADO', 'AUT. MODIFICACIÓN',
    ]

    data = [[Paragraph(label, enc) for label in headers]]

    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 11, 12, 13):
                values.append(
                    Paragraph(str(value or ''), izq if i == 1 else tabla)
                )
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', 'RESUMEN',
        _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']),
        _num(resumen['iva']),
        _num(resumen['total']),
        '', '', '',
    ])

    table = Table(
        data,
        repeatRows=1,
        colWidths=[22, 105, 65, 38, 48, 70, 70, 55, 55, 45, 55, 45, 75, 75],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (10, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (10, -1), 'Helvetica-Bold'),
    ]))

    elements = [
        Paragraph('REPORTE DE NOTAS DE CRÉDITO RECIBIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ]

    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = (
        'attachment; filename="notas_credito_recibidas_administrativo.pdf"'
    )
    return response

@admin_required
def admin_notas_credito_recibidas(request, ruc):
    from .views import _cliente_db, _notas_credito_base_sql, _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_notas_credito_base_sql()}) notas_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _notas_credito_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_recibidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


def _admin_notas_credito_emitidas_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')

    where = []
    params = []

    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecnc::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecnc::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    }


@admin_required
def admin_notas_credito_emitidas(request, ruc):
    from .views import _cliente_db
    from .ingresos_views import _ingresos_nc_base_sql, _ingresos_nc_query, _ingresos_nc_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_ingresos_nc_base_sql()}) nc_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_emitidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_notas_credito_emitidas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    filas = _ingresos_nc_query(where, params.copy(), cliente)
    resumen = _ingresos_nc_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Emitidas'
    ws.append([label for _, label in INGRESOS_NC_COLUMNS])

    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')

    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])

    for column, width in enumerate([7, 35, 17, 13, 22, 28, 16, 16, 13, 16, 22, 18], 1):
        ws.column_dimensions[chr(64 + column)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_emitidas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCEEmitTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCEEmitCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCEEmitTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5.2, leading=6, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCEEmitIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEEmitEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    data = [[Paragraph(label, enc) for _, label in INGRESOS_NC_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 10, 11):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']), _num(resumen['iva']),
        _num(resumen['total']), '', '',
    ])

    table = Table(
        data, repeatRows=1,
        colWidths=[22, 100, 68, 48, 70, 78, 58, 58, 45, 55, 65, 60],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (6, 1), (9, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (9, -1), 'Helvetica-Bold'),
    ]))

    doc.build([
        Paragraph('REPORTE DE NOTAS DE CRÉDITO EMITIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ])

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.pdf"'
    return response


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])

        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root
    ruc_documentos_dir = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    # Compatibilidad con certificados cargados con el nombre físico generado
    # automáticamente por la versión anterior del almacenamiento.
    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }
    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'legales' / nombre_archivo
        documentos_legales[clave] = (
            ruta_legal.is_file()
            and Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=f'{str(cliente.ruccedcli).strip()}/documentos/legales/{nombre_archivo}',
                activo=True,
            ).exists()
        )

    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


@admin_required
def admin_cliente_certificado_ruc(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)
    if request.method == 'POST':
        certificado_ruc = request.FILES.get('certificado_ruc')
        if not certificado_ruc:
            messages.error(request, 'Selecciona un archivo PDF de Certificado de RUC.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if certificado_ruc.size > 10 * 1024 * 1024:
                raise ValueError('El Certificado de RUC no puede superar los 10 MB.')

            extension = Path(certificado_ruc.name).suffix.lower()
            content_type = (certificado_ruc.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError('El Certificado de RUC debe ser un archivo PDF.')

            if certificado_ruc.size <= 0:
                raise ValueError('El archivo PDF está vacío.')

            from .models.archivo import Archivo
            from .services.archivos.storage import guardar_archivo, eliminar_archivo

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa__startswith=f'{cliente.ruccedcli}/documentos/ruc/'
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=certificado_ruc,
                tipo=Archivo.Tipo.PDF,
                subcarpeta='documentos/ruc',
                nombre_fisico='certificado_ruc.pdf',
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, 'Certificado de RUC cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar el Certificado de RUC: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    directorio = Path(settings.TOTALCOUNTS_DATA_ROOT) / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    archivo = directorio / 'certificado_ruc.pdf'

    # Soporta también archivos cargados con el nombre generado por versiones anteriores.
    if not archivo.is_file() and directorio.is_dir():
        candidatos_ruc = sorted(
            directorio.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        archivo = candidatos_ruc[0] if candidatos_ruc else archivo

    if not archivo.is_file():
        raise Http404('No existe un Certificado de RUC cargado para este cliente.')
    response = FileResponse(archivo.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="certificado_ruc.pdf"'
    return response


@admin_required
def admin_cliente_documento_legal(request, ruc, tipo):
    cliente = get_object_or_404(Cliente, pk=ruc)

    documentos = {
        'contrato_constitutivo': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'contrato_constitutivo.pdf',
            'titulo': 'Contrato Constitutivo',
        },
        'nombramiento_rep_legal': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nombramiento_rep_legal.pdf',
            'titulo': 'Nombramiento Rep. Legal',
        },
        'nomina_socios': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nomina_socios.pdf',
            'titulo': 'Nómina de Socios',
        },
    }
    documento = documentos.get(tipo)
    if not documento:
        raise Http404('Documento legal no válido.')

    from .models.archivo import Archivo
    from .services.archivos.storage import guardar_archivo, eliminar_archivo

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruta_relativa = f'{ruc_cliente}/{documento["subcarpeta"]}/{documento["nombre"]}'

    if request.method == 'POST':
        archivo_subido = request.FILES.get('documento_legal')
        if not archivo_subido:
            messages.error(request, f'Selecciona el archivo de {documento["titulo"]}.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if archivo_subido.size <= 0:
                raise ValueError('El archivo está vacío.')
            if archivo_subido.size > 10 * 1024 * 1024:
                raise ValueError('El archivo no puede superar los 10 MB.')

            extension = Path(archivo_subido.name).suffix.lower()
            content_type = (archivo_subido.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError(f'{documento["titulo"]} debe ser un archivo PDF.')

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=ruta_relativa,
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=archivo_subido,
                tipo=Archivo.Tipo.PDF,
                subcarpeta=documento['subcarpeta'],
                nombre_fisico=documento['nombre'],
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, f'{documento["titulo"]} cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar {documento["titulo"]}: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    ruta = Path(settings.TOTALCOUNTS_DATA_ROOT) / ruc_cliente / documento['subcarpeta'] / documento['nombre']
    if not ruta.is_file():
        raise Http404(f'No existe {documento["titulo"]}.')

    response = FileResponse(ruta.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{documento["nombre"]}"'
    return response



def _conta_descargar_certificados_ruc(usuario):
    """Solicita a Conta descargar los Certificados de RUC de todos los clientes activos."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/certificados-ruc/descargar-todos',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_reparar_ventas_diferencias(usuario, ruc, anio, mes, dias_objetivo):
    """Inicia en Conta la reparación selectiva de días con diferencias."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'dias_objetivo': dias_objetivo,
    }).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/reparar-diferencias',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_validar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la validación día por día de ventas contra el SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/validar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito emitidas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc,
        'anio': int(anio),
        'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_retenciones_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones emitidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones-emitidas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito recibidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sincronizar_retenciones_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones recibidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_cliente_obtener_ruc_sri(request, ruc):
    """Obtiene directamente desde el SRI el Certificado de RUC del cliente."""
    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'mensaje': 'Método no permitido.'},
            status=405,
        )

    ruc = ''.join(
        char for char in str(ruc)
        if char.isdigit()
    )

    cliente = Cliente.objects.filter(
        ruccedcli=ruc,
        activo=True,
    ).first()

    if cliente is None:
        return JsonResponse(
            {'ok': False, 'mensaje': 'Cliente no encontrado o inactivo.'},
            status=404,
        )

    if not str(cliente.clavesri or '').strip():
        return JsonResponse(
            {'ok': False, 'mensaje': 'El cliente no tiene clave SRI registrada.'},
            status=400,
        )

    import threading

    def _procesar():
        try:
            from .services.sri_certificado_ruc import (
                obtener_certificado_ruc_sync,
            )

            resultado = obtener_certificado_ruc_sync(ruc)

            import logging
            logging.getLogger(__name__).info(
                'Certificado RUC directo | RUC=%s | resultado=%s',
                ruc,
                resultado,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'Certificado RUC directo | error | RUC=%s',
                ruc,
            )

    threading.Thread(
        target=_procesar,
        name=f'TtCWeb-SRI-RUC-{ruc}',
        daemon=True,
    ).start()

    return JsonResponse({
        'ok': True,
        'estado': 'procesando',
        'mensaje': (
            'Se inició la obtención del Certificado de RUC '
            'directamente desde el SRI. Chromium se ejecutará '
            'en segundo plano.'
        ),
    })


@admin_required
def admin_conta_certificados_ruc(request):
    """Inicia la descarga masiva de Certificados de RUC y responde siempre en JSON."""
    from django.http import JsonResponse

    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'mensaje': 'Método no permitido.'},
            status=405,
        )

    usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

    try:
        import threading

        def _iniciar():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud',
                )

        threading.Thread(
            target=_iniciar,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        return JsonResponse({
            'ok': True,
            'estado': 'enviado',
            'mensaje': (
                'La solicitud de descarga de Certificados de RUC fue enviada '
                'a Conta. El proceso continúa en segundo plano.'
            ),
        })
    except Exception as exc:
        return JsonResponse(
            {'ok': False, 'mensaje': str(exc)},
            status=500,
        )


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') == 'descargar_certificados_ruc':
        import threading

        usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

        def _iniciar_certificados_ruc():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud'
                )

        threading.Thread(
            target=_iniciar_certificados_ruc,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        mensaje_certificados = (
            'La solicitud de descarga de Certificados de RUC fue enviada a Conta. '
            'El proceso continúa en segundo plano.'
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            from django.http import JsonResponse
            return JsonResponse({
                'ok': True,
                'estado': 'enviado',
                'mensaje': mensaje_certificados,
            })

        messages.success(request, mensaje_certificados)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas', 'reparar_ventas_diferencias'):
        accion = request.POST.get('accion', '').strip()
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'reparar_ventas_diferencias':
                    import json
                    try:
                        dias_objetivo = json.loads(request.POST.get('dias_objetivo', '[]'))
                    except (TypeError, ValueError):
                        dias_objetivo = []
                    if not isinstance(dias_objetivo, list) or not dias_objetivo:
                        raise ValueError('No se recibieron días con diferencias para reparar.')
                    resultado = _conta_reparar_ventas_diferencias(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        dias_objetivo=dias_objetivo,
                    )
                    messages.success(request, 'La reparación selectiva de ventas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=1,
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
                if accion == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({
                        'ok': True,
                        'job_id': sri_job,
                        'estado': resultado.get('estado', 'pendiente'),
                        'mensaje': 'La reparación selectiva fue enviada a Conta.',
                    })
            except (ValueError, RuntimeError) as exc:
                error = str(exc)
                if request.POST.get('accion') == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=400)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Error inesperado en acción de Conta")
                error = 'Error inesperado al iniciar la operación. Revise el registro de TtCWeb.'
                if request.POST.get('accion') == 'reparar_ventas_diferencias' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=500)

    # Las solicitudes AJAX de reparación siempre deben recibir JSON,
    # incluso si alguna rama de procesamiento no devolvió una respuesta antes.
    if (
        request.method == 'POST'
        and request.POST.get('accion') == 'reparar_ventas_diferencias'
    ):
        from django.http import JsonResponse
        if sri_job:
            return JsonResponse({
                'ok': True,
                'job_id': sri_job,
                'estado': (resultado or {}).get('estado', 'pendiente'),
                'mensaje': 'La reparación selectiva fue enviada a Conta.',
            })
        return JsonResponse({
            'ok': False,
            'error': error or 'La solicitud llegó a TtCWeb, pero no se obtuvo un identificador de trabajo de Conta. Revise los registros del servicio.',
        }, status=400)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'accion': request.POST.get('accion', 'sincronizar_compras') if request.method == 'POST' else 'sincronizar_compras',
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )

def _admin_conciliacion_cliente(cliente, anio=None):
    """Obtiene la conciliación mensual de ventas y compras."""
    db_name = str(cliente.ruccedcli).strip()
    alias = f'cliente_{db_name}'
    if alias not in connections.databases:
        base = settings.DATABASES['default'].copy()
        base['NAME'] = db_name
        connections.databases[alias] = base

    db = connections[alias]

    with db.cursor() as cursor:
        cursor.execute("""
            SELECT DISTINCT anio
            FROM (
                SELECT EXTRACT(YEAR FROM fecfactur::date)::integer AS anio
                FROM ventas
                WHERE fecfactur IS NOT NULL
                UNION
                SELECT TRIM("año"::text)::integer AS anio
                FROM comprasnue
                WHERE TRIM("año"::text) ~ '^\\d{4}$'
            ) periodos
            WHERE anio IS NOT NULL
            ORDER BY anio DESC
        """)
        anios = [int(row[0]) for row in cursor.fetchall()]

    if not anios:
        return {
            'anio': anio or 0, 'anios': [], 'meses': [],
            'mes_final_nombre': '',
            'totales': {
                'ventas': 0, 'compras': 0, 'retrenta': 0,
                'retiva': 0, 'resultado': 0, 'retenciones': 0,
            },
        }

    try:
        anio = int(anio)
    except (TypeError, ValueError):
        anio = anios[0]

    if anio not in anios:
        anio = anios[0]

    with db.cursor() as cursor:
        cursor.execute("""
            WITH meses AS (
                SELECT generate_series(1, 12) AS mes
            ),
            ventas_mes AS (
                SELECT
                    EXTRACT(MONTH FROM fecfactur::date)::integer AS mes,
                    COALESCE(SUM(
                        COALESCE(NULLIF(NULLIF(TRIM(basenoobj::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva0::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva5::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva8::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva12::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva14::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva15::text), ''), '.'), '0')::numeric
                    ), 0) AS ventas,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retrenta::text), ''), '.'), '0')::numeric), 0) AS retrenta,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retiva::text), ''), '.'), '0')::numeric), 0) AS retiva
                FROM ventas
                WHERE fecfactur IS NOT NULL
                  AND EXTRACT(YEAR FROM fecfactur::date)::integer = %s
                GROUP BY EXTRACT(MONTH FROM fecfactur::date)::integer
            ),
            compras_mes AS (
                SELECT
                    TRIM(mes::text)::integer AS mes,
                    COALESCE(SUM(
                        CASE
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '11') THEN
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') = '04' THEN -(
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            )
                            ELSE 0
                        END
                    ), 0) AS compras
                FROM comprasnue
                WHERE TRIM("año"::text) = %s
                  AND TRIM(mes::text) ~ '^\\d{1,2}$'
                  AND TRIM(mes::text)::integer BETWEEN 1 AND 12
                  AND LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '04', '11')
                GROUP BY TRIM(mes::text)::integer
            )
            SELECT
                m.mes,
                COALESCE(v.ventas, 0),
                COALESCE(c.compras, 0),
                COALESCE(v.retrenta, 0),
                COALESCE(v.retiva, 0)
            FROM meses m
            LEFT JOIN ventas_mes v ON v.mes = m.mes
            LEFT JOIN compras_mes c ON c.mes = m.mes
            ORDER BY m.mes
        """, [str(anio), str(anio)])
        rows = cursor.fetchall()

    nombres = [
        'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
        'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE'
    ]

    meses = []
    for mes, ventas, compras, retrenta, retiva in rows:
        meses.append({
            'nombre': nombres[int(mes) - 1],
            'ventas': ventas or 0,
            'compras': compras or 0,
            'retrenta': retrenta or 0,
            'retiva': retiva or 0,
        })

    totales = {
        campo: sum((m[campo] for m in meses), 0)
        for campo in ('ventas', 'compras', 'retrenta', 'retiva')
    }
    totales['resultado'] = totales['ventas'] - totales['compras']
    totales['retenciones'] = totales['retrenta'] + totales['retiva']

    return {
        'anio': anio,
        'anios': anios,
        'meses': meses,
        'mes_final_nombre': 'DICIEMBRE',
        'totales': totales,
    }


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Los documentos del popup deben calcularse en la definición efectiva de
    # admin_cliente (esta es la última definición del archivo y por tanto la
    # que Python utiliza).
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruc_documentos_dir = data_root() / ruc_cliente / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }

    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = (
            data_root()
            / ruc_cliente
            / 'documentos'
            / 'legales'
            / nombre_archivo
        )
        documentos_legales[clave] = ruta_legal.is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Estado de los documentos legales del cliente.
    # Esta es la definición efectiva de admin_cliente (el archivo conserva
    # definiciones históricas), por lo que el contexto debe construirse aquí.
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    documentos_root = data_root() / ruc_cliente / 'documentos'
    ruc_root = documentos_root / 'ruc'
    certificado_ruc_path = ruc_root / 'certificado_ruc.pdf'

    # Compatibilidad con archivos creados con nombres físicos anteriores.
    if not certificado_ruc_path.is_file() and ruc_root.is_dir():
        candidatos = sorted(
            ruc_root.glob('*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos[0] if candidatos else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    for clave, nombre_archivo in {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }.items():
        documentos_legales[clave] = (
            documentos_root / 'legales' / nombre_archivo
        ).is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_rebefics(request, ruc):
    """Gestiona los archivos APS/REBEFICS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    total_socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).count()
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'rebefics'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
        except (TypeError, ValueError):
            anio = 0

        subido = request.FILES.get('archivo_rebefics')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not subido:
            error = 'Selecciona el archivo APS/REBEFICS.'
        elif not subido.name.lower().endswith(('.zip', '.xml')):
            error = 'Solo se permiten archivos .ZIP o .XML.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            extension = Path(subido.name).suffix.lower()
            # Conservar el nombre original del archivo enviado por el usuario/SRI.
            nombre = Path(subido.name).name.strip()
            if not nombre or nombre in {'.', '..'}:
                error = 'El nombre del archivo no es válido.'
            else:
                carpeta = raiz / str(anio)
                destino = carpeta / nombre
                relativo = (Path(ruc_cliente) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
                existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
                if existente or destino.exists():
                    error = f'Ya existe un archivo con el nombre {nombre} para el año {anio}. Puedes cargar otro anexo usando su nombre original.'
                else:
                    contenido = subido.read()
                    valido = True
                    if extension == '.xml':
                        try:
                            ET.fromstring(contenido)
                        except ET.ParseError:
                            valido = False
                    else:
                        import io
                        import zipfile
                        try:
                            with zipfile.ZipFile(io.BytesIO(contenido)) as paquete:
                                valido = paquete.testzip() is None
                        except zipfile.BadZipFile:
                            valido = False
                    if not valido:
                        error = 'El archivo seleccionado no es un XML válido o un ZIP íntegro.'
                    else:
                        carpeta.mkdir(parents=True, exist_ok=True)
                        destino.write_bytes(contenido)
                        try:
                            Archivo.objects.create(
                                cliente=cliente,
                                tipo=Archivo.Tipo.XML if extension == '.xml' else Archivo.Tipo.DOCUMENTO,
                                nombre_original=nombre,
                                nombre_fisico=nombre,
                                ruta_relativa=relativo,
                                extension=extension,
                                mime_type='application/xml' if extension == '.xml' else 'application/zip',
                                tamano=len(contenido),
                                sha256=hashlib.sha256(contenido).hexdigest(),
                                creado_por=None,
                                activo=True,
                            )
                        except Exception:
                            destino.unlink(missing_ok=True)
                            raise
                        exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for ruta in raiz.glob('*/*') if raiz.is_dir() else []:
        if not ruta.is_file() or not ruta.name.upper().startswith('APS'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        stat = ruta.stat()
        registros.append({
            'nombre': ruta.name, 'anio': anio_archivo, 'tamano': stat.st_size,
            'fecha': datetime.fromtimestamp(stat.st_mtime),
        })

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/rebefics.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_rebefics': error, 'exito_rebefics': exito,
        'total_registros': len(registros), 'total_socios': total_socios,
    })


@admin_required
def admin_rebefics_descargar(request, ruc, anio, nombre):
    """Descarga un archivo APS/REBEFICS usando el año de su carpeta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if not str(anio).isdigit() or not 2000 <= int(anio) <= 2100:
        raise Http404('Año no válido.')
    if Path(nombre).name != nombre or Path(nombre).suffix.lower() not in ('.xml', '.zip'):
        raise Http404('Archivo APS/REBEFICS no válido.')
    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/zip' if ruta.suffix.lower() == '.zip' else 'application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_ats(request, ruc):
    """Carga, lista y descarga los archivos ATS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'ats'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
            mes = int(request.POST.get('mes', ''))
        except (TypeError, ValueError):
            anio, mes = 0, 0

        subido = request.FILES.get('archivo_ats')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not 1 <= mes <= 12:
            error = 'Selecciona un mes válido.'
        elif not subido:
            error = 'Selecciona el archivo XML del ATS.'
        elif not subido.name.lower().endswith('.xml'):
            error = 'Solo se permiten archivos con extensión .xml.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            nombre = f'AT-{mes:02d}{anio}.xml'
            carpeta = raiz / str(anio)
            destino = carpeta / nombre
            relativo = (Path(ruc_cliente) / 'anexos' / 'ats' / str(anio) / nombre).as_posix()
            existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
            if existente or destino.exists():
                error = f'Ya existe un ATS registrado para {mes:02d}/{anio}. Descarga el archivo existente antes de cargar otro.'
            else:
                contenido = subido.read()
                try:
                    ET.fromstring(contenido)
                except ET.ParseError:
                    error = 'El archivo seleccionado no contiene un XML válido o está incompleto.'
                else:
                    carpeta.mkdir(parents=True, exist_ok=True)
                    destino.write_bytes(contenido)
                    try:
                        Archivo.objects.create(
                            cliente=cliente, tipo=Archivo.Tipo.XML,
                            nombre_original=nombre, nombre_fisico=nombre,
                            ruta_relativa=relativo, extension='.xml',
                            mime_type='application/xml', tamano=len(contenido),
                            sha256=hashlib.sha256(contenido).hexdigest(),
                            creado_por=None, activo=True,
                        )
                    except Exception:
                        destino.unlink(missing_ok=True)
                        raise
                    exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for archivo in Archivo.objects.filter(
        cliente=cliente, tipo=Archivo.Tipo.XML, activo=True,
        ruta_relativa__contains='/anexos/ats/'
    ).order_by('-creado_en'):
        ruta = data_root() / Path(archivo.ruta_relativa)
        if not ruta.is_file() or not ruta.name.upper().startswith('AT-'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                          'tamano': archivo.tamano, 'fecha': archivo.creado_en})

    # Incluye XML históricos presentes en disco aunque aún no estén registrados en la tabla.
    if raiz.is_dir():
        for ruta in raiz.glob('*/*.xml'):
            if not ruta.name.upper().startswith('AT-'):
                continue
            try:
                anio_archivo = int(ruta.parent.name)
            except ValueError:
                continue
            if not any(item['nombre'] == ruta.name and item['anio'] == anio_archivo for item in registros):
                stat = ruta.stat()
                registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                                  'tamano': stat.st_size, 'fecha': datetime.fromtimestamp(stat.st_mtime)})
            anios_disponibles.add(anio_archivo)

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/ats.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_ats': error, 'exito_ats': exito,
        'total_registros': len(registros),
    })


@admin_required
def admin_ats_descargar(request, ruc, nombre):
    """Entrega el XML ATS desde la carpeta privada del cliente."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_rebefics_socios(request, ruc):
    """Administra la base de datos reutilizable de socios y beneficiarios finales."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).select_related('relacionado_con')
    editar_id = request.GET.get('editar')
    socio_edicion = get_object_or_404(socios, pk=editar_id) if editar_id else None

    preview_key = f'rebefics_import_preview_{ruc}'
    preview = request.session.get(preview_key)

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')

        if accion == 'importar_previsualizar':
            archivo = request.FILES.get('archivo_aps_importar')
            if not archivo:
                messages.error(request, 'Selecciona un archivo XML APS.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            if archivo.size > MAX_APS_XML_BYTES:
                messages.error(request, 'El XML supera el límite de 20 MB.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            try:
                resultado = parse_aps_xml(archivo.read(), str(cliente.ruccedcli).strip())
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('admin_rebefics_socios', ruc=ruc)
            filas = resultado['rows']
            identificaciones = [fila['identificacion'] for fila in filas]
            existentes = {
                obj.identificacion: obj
                for obj in RebeficsSocio.objects.filter(
                    cliente=cliente, identificacion__in=identificaciones
                ).order_by('id')
            }
            for fila in filas:
                fila['ya_existe'] = fila['identificacion'] in existentes
            request.session[preview_key] = filas
            request.session[f'{preview_key}_meta'] = {
                'anio': resultado['anio'],
                'advertencias': resultado['advertencias'],
                'total': len(filas),
            }
            messages.success(request, f"XML validado. Se encontraron {len(filas)} personas únicas para revisar.")
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_cancelar':
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, 'Se canceló la importación; no se guardaron cambios.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_confirmar':
            filas = request.session.get(preview_key) or []
            if not filas:
                messages.error(request, 'La vista previa expiró. Vuelve a cargar el XML.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            from django.db import transaction
            creados = actualizados = 0
            try:
                with transaction.atomic():
                    for fila in filas:
                        defaults = {
                            campo: fila.get(campo, '')
                            for campo in (
                                'tipo_sujeto', 'tipo_identificacion', 'primer_nombre',
                                'segundo_nombre', 'primer_apellido', 'segundo_apellido',
                                'razon_social', 'nacionalidad', 'pais_residencia_fiscal',
                                'tipo_regimen_fiscal', 'sujeto_extranjero_tipo',
                                'figura_juridica', 'otra_figura_juridica',
                                'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion',
                                'numero_domicilio', 'codigo_postal', 'referencia_direccion',
                                'tipo_relacion_sujeto', 'porcentaje_participacion',
                                'porcentaje_participacion_efectiva', 'observaciones',
                            )
                        }
                        defaults.update({
                            'fecha_nacimiento': fila.get('fecha_nacimiento') or None,
                            'es_sujeto_extranjero': fila.get('es_sujeto_extranjero', False),
                            'ultimo_nivel_cadena': fila.get('ultimo_nivel_cadena', False),
                            'es_beneficiario_final': fila.get('es_beneficiario_final', False),
                            'beneficiario_por_propiedad': fila.get('beneficiario_por_propiedad', False),
                            'beneficiario_por_control': fila.get('beneficiario_por_control', False),
                            'beneficiario_por_administracion': fila.get('beneficiario_por_administracion', False),
                            'activo': True,
                        })
                        socio_existente = RebeficsSocio.objects.filter(
                            cliente=cliente, identificacion=fila['identificacion']
                        ).order_by('id').first()
                        if socio_existente:
                            # Conserva la categoría interna de relación que ya tenga el registro;
                            # el detalle exacto de relaciones APS queda en observaciones.
                            defaults.pop('tipo_relacion_sujeto', None)
                            for campo, valor in defaults.items():
                                setattr(socio_existente, campo, valor)
                            socio_existente.save()
                            actualizados += 1
                        else:
                            RebeficsSocio.objects.create(
                                cliente=cliente,
                                identificacion=fila['identificacion'],
                                **defaults,
                            )
                            creados += 1
            except Exception:
                messages.error(request, 'No se completó la importación porque ocurrió un error al guardar. No se aplicaron cambios.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, f'Importación completada: {creados} nuevos y {actualizados} actualizados.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        socio_id = request.POST.get('socio_id', '').strip()
        socio = get_object_or_404(RebeficsSocio, pk=socio_id, cliente=cliente) if socio_id else RebeficsSocio(cliente=cliente)

        if accion == 'eliminar':
            socio.activo = False
            socio.save(update_fields=['activo', 'actualizado_en'])
            messages.success(request, 'El registro fue archivado; se conserva para el historial.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        identificacion = request.POST.get('identificacion', '').strip()
        tipo_sujeto = request.POST.get('tipo_sujeto', 'PN')
        tipo_identificacion = request.POST.get('tipo_identificacion', 'CEDULA')
        tipo_relacion = request.POST.get('tipo_relacion_sujeto', 'SOCIO')
        nombre = request.POST.get('primer_nombre', '').strip()
        apellido = request.POST.get('primer_apellido', '').strip()
        razon_social = request.POST.get('razon_social', '').strip()
        if not identificacion or (tipo_sujeto == 'PN' and not (nombre or apellido)) or (tipo_sujeto != 'PN' and not razon_social):
            messages.error(request, 'Completa la identificación y el nombre o razón social según el tipo de sujeto.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        try:
            porcentaje = Decimal(request.POST.get('porcentaje_participacion', '0') or '0')
            porcentaje_efectivo_texto = request.POST.get('porcentaje_participacion_efectiva', '').strip()
            porcentaje_efectivo = Decimal(porcentaje_efectivo_texto) if porcentaje_efectivo_texto else None
            if porcentaje < 0 or porcentaje > 100 or (porcentaje_efectivo is not None and (porcentaje_efectivo < 0 or porcentaje_efectivo > 100)):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, 'Los porcentajes deben ser números entre 0 y 100.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        fecha_nacimiento = None
        fecha_texto = request.POST.get('fecha_nacimiento', '').strip()
        if fecha_texto:
            try:
                fecha_nacimiento = datetime.strptime(fecha_texto, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'La fecha de nacimiento no es válida.')
                return redirect('admin_rebefics_socios', ruc=ruc)

        socio.tipo_sujeto = tipo_sujeto
        socio.tipo_identificacion = tipo_identificacion
        socio.identificacion = identificacion
        for campo in (
            'primer_nombre', 'segundo_nombre', 'primer_apellido', 'segundo_apellido',
            'razon_social', 'nacionalidad', 'pais_residencia_fiscal', 'tipo_regimen_fiscal',
            'sujeto_extranjero_tipo', 'figura_juridica', 'otra_figura_juridica',
            'pais_relacionado_paraiso', 'pais_regimen_fiscal_preferente', 'regimen_fiscal_preferente',
            'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion', 'numero_domicilio',
            'codigo_postal', 'referencia_direccion', 'observaciones',
        ):
            setattr(socio, campo, request.POST.get(campo, '').strip())
        socio.fecha_nacimiento = fecha_nacimiento
        socio.es_sujeto_extranjero = request.POST.get('es_sujeto_extranjero') == 'on'
        socio.ultimo_nivel_cadena = request.POST.get('ultimo_nivel_cadena') == 'on'
        socio.es_parte_relacionada = request.POST.get('es_parte_relacionada') == 'on'
        socio.regimen_paraiso_fiscal = request.POST.get('regimen_paraiso_fiscal') == 'on'
        socio.tipo_relacion_sujeto = tipo_relacion
        socio.porcentaje_participacion = porcentaje
        socio.porcentaje_participacion_efectiva = porcentaje_efectivo
        socio.es_beneficiario_final = request.POST.get('es_beneficiario_final') == 'on'
        socio.beneficiario_por_propiedad = request.POST.get('beneficiario_por_propiedad') == 'on'
        socio.beneficiario_por_control = request.POST.get('beneficiario_por_control') == 'on'
        socio.beneficiario_por_administracion = request.POST.get('beneficiario_por_administracion') == 'on'
        relacionado_id = request.POST.get('relacionado_con', '').strip()
        socio.relacionado_con = socios.filter(pk=relacionado_id).first() if relacionado_id else None
        try:
            socio.save()
        except Exception as exc:
            # Mantener la página funcional y mostrar un error de validación al usuario.
            messages.error(request, 'No se pudo guardar el registro. Verifica que no exista otro registro con la misma identificación y relación.')
            return redirect('admin_rebefics_socios', ruc=ruc)
        messages.success(request, 'Los datos del socio/beneficiario fueron guardados.')
        return redirect('admin_rebefics_socios', ruc=ruc)

    context = {
        'cliente': cliente,
        'socios': socios,
        'socio_edicion': socio_edicion,
        'total_socios': socios.count(),
        'tipos_sujeto': RebeficsSocio.TipoSujeto.choices,
        'tipos_identificacion': RebeficsSocio.TipoIdentificacion.choices,
        'tipos_relacion': RebeficsSocio.TipoRelacion.choices,
        'import_preview': preview,
        'import_preview_meta': request.session.get(f'{preview_key}_meta'),
    }
    return render(request, 'admin/rebefics_socios.html', context)


@admin_required
def admin_requerimientos_contacto(request):
    from django.db.models import Q

    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    tema = request.GET.get('tema', '').strip()
    requerimientos = RequerimientoContacto.objects.all()

    if query:
        requerimientos = requerimientos.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query) |
            Q(celular__icontains=query) |
            Q(mensaje__icontains=query)
        )
    if estado:
        requerimientos = requerimientos.filter(estado=estado)
    if tema:
        requerimientos = requerimientos.filter(tema=tema)

    return render(request, 'admin/requerimientos_contacto.html', {
        'requerimientos': requerimientos[:500],
        'query': query,
        'estado': estado,
        'tema': tema,
        'estados': RequerimientoContacto.ESTADOS,
        'temas': RequerimientoContacto.TIPOS,
        'total': RequerimientoContacto.objects.count(),
        'pendientes': RequerimientoContacto.objects.filter(estado='PENDIENTE').count(),
        'seguimiento': RequerimientoContacto.objects.filter(estado='EN_SEGUIMIENTO').count(),
        'resueltos': RequerimientoContacto.objects.filter(estado='RESUELTO').count(),
    })


@admin_required
def admin_requerimiento_contacto_detalle(request, requerimiento_id):
    item = get_object_or_404(RequerimientoContacto, pk=requerimiento_id)

    if request.method == 'POST':
        estado_nuevo = request.POST.get('estado', '').strip()
        nota = request.POST.get('nota', '').strip()
        notas_internas = request.POST.get('notas_internas', '').strip()

        estados_validos = dict(RequerimientoContacto.ESTADOS)
        if estado_nuevo not in estados_validos:
            messages.error(request, 'Selecciona un estado válido.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)
        if len(nota) > 3000 or len(notas_internas) > 5000:
            messages.error(request, 'Las notas superan la longitud permitida.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

        estado_anterior = item.estado
        item.estado = estado_nuevo
        item.notas_internas = notas_internas
        item.gestionado_por = request.session.get(ADMIN_NAME_KEY, request.session.get(ADMIN_USERNAME_KEY, 'Administración'))
        item.save(update_fields=['estado', 'notas_internas', 'gestionado_por', 'actualizado_en'])

        if estado_anterior != estado_nuevo or nota:
            HistorialRequerimientoContacto.objects.create(
                requerimiento=item,
                estado_anterior=estado_anterior,
                estado_nuevo=estado_nuevo,
                nota=nota,
                usuario=item.gestionado_por,
            )
        messages.success(request, 'La gestión del requerimiento fue guardada.')
        return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

    return render(request, 'admin/requerimiento_contacto_detalle.html', {
        'item': item,
        'estados': RequerimientoContacto.ESTADOS,
        'historial': item.historial.all(),
    })






@admin_required
def admin_workers(request):
    """Administra qué usuarios administrativos tienen habilitado el worker SRI."""
    if request.method == 'POST':
        usuario = request.POST.get('usuario', '').strip()
        accion = request.POST.get('accion', '').strip()

        if usuario and accion in ('activar', 'desactivar'):
            valor = accion == 'activar'
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE seguridad
                    SET worker = %s
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    """,
                    [valor, usuario],
                )
            messages.success(
                request,
                f'Worker {"activado" if valor else "desactivado"} para {usuario}.'
            )

        return redirect('admin_workers')

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                TRIM(usrname::text) AS usuario,
                COALESCE(TRIM(nomusuari::text), '') AS nombre,
                COALESCE(worker, FALSE) AS worker
            FROM seguridad
            ORDER BY worker DESC, nomusuari, usrname
            """
        )
        trabajadores = [
            {
                'usuario': row[0],
                'nombre': row[1],
                'worker': bool(row[2]),
            }
            for row in cursor.fetchall()
        ]

    return render(
        request,
        'admin/workers.html',
        {
            'trabajadores': trabajadores,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_datos_usuario(request):
    """Muestra y permite editar los datos del usuario administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    nombre_sesion = request.session.get(ADMIN_NAME_KEY, '').strip()

    perfil, _ = AdminPerfil.objects.get_or_create(
        usuario=usuario,
        defaults={'nombres': nombre_sesion},
    )

    if request.method == 'POST':
        perfil.nombres = request.POST.get('nombres', '').strip()
        perfil.direccion = request.POST.get('direccion', '').strip()
        perfil.telefono = request.POST.get('telefono', '').strip()
        perfil.email = request.POST.get('email', '').strip()

        fecha_nacimiento = request.POST.get('fecha_nacimiento', '').strip()
        perfil.fecha_nacimiento = fecha_nacimiento or None

        nueva_foto = request.FILES.get('foto')
        if nueva_foto:
            perfil.foto = nueva_foto

        perfil.save()

        # Mantiene el nombre mostrado en la barra superior sincronizado
        # con el nombre guardado en el perfil.
        request.session[ADMIN_NAME_KEY] = perfil.nombres or usuario

        messages.success(request, 'Datos de usuario actualizados correctamente.')
        return redirect('admin_datos_usuario')

    return render(
        request,
        'admin/datos_usuario.html',
        {
            'admin_usuario': usuario,
            'admin_nombre': perfil.nombres or nombre_sesion,
            'perfil': perfil,
        },
    )


@admin_required
def admin_cambiar_contrasena(request):
    """Permite cambiar la contraseña del usuario administrativo en la tabla legacy seguridad."""
    usuario_sesion = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    error = ''

    if request.method == 'POST':
        actual = request.POST.get('old_password', '')
        nueva = request.POST.get('new_password1', '')
        confirmacion = request.POST.get('new_password2', '')

        if not actual or not nueva or not confirmacion:
            error = 'Completa todos los campos.'
        elif len(nueva) < 8:
            error = 'La nueva contraseña debe tener al menos 8 caracteres.'
        elif nueva != confirmacion:
            error = 'La confirmación de la nueva contraseña no coincide.'
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    '''
                    SELECT conusuari
                    FROM seguridad
                    WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                    LIMIT 1
                    ''',
                    [usuario_sesion],
                )
                fila = cursor.fetchone()

            if not fila:
                error = 'No se encontró el usuario administrativo.'
            else:
                clave_actual = '' if fila[0] is None else str(fila[0])
                es_hash = clave_actual.startswith(
                    ('pbkdf2_', 'argon2', 'bcrypt', 'scrypt')
                )

                if es_hash:
                    try:
                        valido = check_password(actual, clave_actual)
                    except Exception:
                        valido = False
                else:
                    valido = actual == clave_actual

                if not valido:
                    error = 'La contraseña actual no es correcta.'
                elif nueva == actual:
                    error = 'La nueva contraseña debe ser diferente a la actual.'
                else:
                    nueva_guardada = make_password(nueva) if es_hash else nueva

                    with connection.cursor() as cursor:
                        cursor.execute(
                            '''
                            UPDATE seguridad
                            SET conusuari = %s
                            WHERE UPPER(TRIM(usrname::text)) = UPPER(TRIM(%s))
                            ''',
                            [nueva_guardada, usuario_sesion],
                        )

                    messages.success(
                        request,
                        'Tu contraseña fue actualizada correctamente.',
                    )
                    return redirect('admin_cambiar_contrasena')


    return render(
        request,
        'admin/cambiar_contrasena.html',
        {
            'admin_usuario': usuario_sesion,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'password_error': error,
        },
    )


@admin_required
def admin_foto_usuario(request):
    """Entrega la foto del perfil administrativo autenticado."""
    usuario = request.session.get(ADMIN_USERNAME_KEY, '').strip()
    perfil = AdminPerfil.objects.filter(usuario=usuario).first()

    if not perfil or not perfil.foto:
        raise Http404

    try:
        return FileResponse(
            perfil.foto.open('rb'),
            content_type=mimetypes.guess_type(perfil.foto.name)[0] or 'application/octet-stream',
        )
    except FileNotFoundError:
        raise Http404


def _admin_dashboard_saldos():
    """Obtiene los saldos globales que se muestran en el panel administrativo."""
    cuentas_por_cobrar = (
        Cliente.objects.aggregate(
            total=__import__('django.db.models', fromlist=['Sum']).Sum('salcuenta')
        )['total'] or 0
    )

    # Los valores pendientes de facturar se encuentran en la tabla
    # prefactura de la base maestra y se calculan sumando preitefac.
    saldo_por_facturar = 0
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COALESCE(SUM(preitefac), 0) FROM prefactura"
            )
            saldo_por_facturar = cursor.fetchone()[0] or 0
    except Exception:
        saldo_por_facturar = 0

    return {
        'cuentas_por_cobrar': cuentas_por_cobrar,
        'saldo_por_facturar': saldo_por_facturar,
    }

def admin_dashboard(request):
    clientes_qs = Cliente.objects.all()
    clientes = clientes_qs.order_by('nomclient')[:12]

    hoy = timezone.localdate()
    inicio_mes = hoy.replace(day=1)
    inicio_mes_anterior = (inicio_mes - timedelta(days=1)).replace(day=1)

    visitas_hoy_qs = VisitaWeb.objects.filter(fecha_hora__date=hoy)
    visitas_mes_qs = VisitaWeb.objects.filter(fecha_hora__date__gte=inicio_mes)
    visitas_mes_anterior_qs = VisitaWeb.objects.filter(
        fecha_hora__date__gte=inicio_mes_anterior,
        fecha_hora__date__lt=inicio_mes,
    )

    inicio_grafica = hoy - timedelta(days=6)
    visitas_grafica = (
        VisitaWeb.objects
        .filter(fecha_hora__date__gte=inicio_grafica, fecha_hora__date__lte=hoy)
        .annotate(dia=TruncDate('fecha_hora'))
        .values('dia')
        .annotate(total=Count('id'))
        .order_by('dia')
    )
    visitas_por_dia = {item['dia']: item['total'] for item in visitas_grafica}

    grafica_visitas = [
        {
            'fecha': inicio_grafica + timedelta(days=i),
            'total': visitas_por_dia.get(inicio_grafica + timedelta(days=i), 0),
        }
        for i in range(7)
    ]

    # Solo mostramos páginas públicas reales del sitio. Las rutas técnicas,
    # administrativas, del portal y solicitudes de scanners quedan fuera.
    paginas_publicas = (
        '/',
        '/about/',
        '/contactanos/',
        '/avisos-legales/',
        '/servicios/',
        '/blog/',
    )
    paginas_mas_visitadas = (
        visitas_mes_qs
        .filter(pagina__in=paginas_publicas)
        .values('pagina')
        .annotate(total=Count('id'))
        .order_by('-total')[:8]
    )

    saldos = _admin_dashboard_saldos()

    context = {
        'clientes_total': clientes_qs.count(),
        'clientes_activos': clientes_qs.filter(activo=True).count(),
        'clientes_inactivos': clientes_qs.filter(activo=False).count(),
        'usuarios_clientes': UsuarioCliente.objects.filter(activo=True).count(),
        'cuentas_por_cobrar': saldos['cuentas_por_cobrar'],
        'saldo_por_facturar': saldos['saldo_por_facturar'],
        'clientes': clientes,
        'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
        'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        'visitas_hoy': visitas_hoy_qs.count(),
        'visitantes_hoy': visitas_hoy_qs.values('visitor_id').distinct().count(),
        'visitas_mes': visitas_mes_qs.count(),
        'visitas_mes_anterior': visitas_mes_anterior_qs.count(),
        'grafica_visitas': grafica_visitas,
        'paginas_mas_visitadas': paginas_mas_visitadas,
    }
    return render(request, 'admin/dashboard.html', context)


@admin_required
def admin_contrasenas_editar(request, ruc):
    """Edita únicamente las credenciales del cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    campos = (
        'clavesri',
        'cediess',
        'claveiess',
        'mrlcon',
        'mrlsal',
        'clavesuper',
        'iessdomestica',
    )

    for campo in campos:
        setattr(cliente, campo, request.POST.get(campo, '').strip())

    tipdec = request.POST.get('tipdec', '').strip().upper()
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        # El campo existente en el modelo es semensual (TipDec).
        cliente.semensual = tipdec

    campos_guardar = list(campos)
    if tipdec in ('MENSUAL', 'SEMESTRAL', 'ANUAL'):
        campos_guardar.append('semensual')

    cliente.save(update_fields=campos_guardar)

    messages.success(
        request,
        f'Las contraseñas de {cliente.nomclient} fueron actualizadas correctamente.',
    )

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += '?' + urlencode({'q': query})
    return url


@admin_required
def admin_contrasenas_toggle_activo(request, ruc):
    """Activa o desactiva un cliente desde el módulo Contraseñas."""
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method != 'POST':
        return redirect('admin_contrasenas')

    cliente.activo = not bool(cliente.activo)
    cliente.save(update_fields=['activo'])

    estado = 'activado' if cliente.activo else 'desactivado'
    messages.success(request, f'El cliente {cliente.nomclient} fue {estado} correctamente.')

    query = request.POST.get('q', '').strip()
    url = redirect('admin_contrasenas')
    if query:
        url['Location'] += f'?q={query}'
    return url


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_trabajadores(request, ruc):
    """Listado de trabajadores del cliente para el portal administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        from .views import _cliente_db
        db = _cliente_db(cliente)
        sql = """
            SELECT
                ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
                TRIM(cedula::text) AS cedula,
                TRIM(nombres::text) AS trabajador,
                TRIM(COALESCE(cargo::text, '')) AS cargo,
                TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
                fecentrada,
                sueldo
            FROM trabajadores
            WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
              AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
            ORDER BY nombres, cedula
        """
        with db.cursor() as cursor:
            cursor.execute(sql)
            filas = cursor.fetchall()
    except Exception as exc:
        return HttpResponse(
            f'Error consultando trabajadores: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/trabajadores_admin.html', {
        'cliente': cliente,
        'filas': filas,
        'total_registros': len(filas),
    })


@admin_required
def admin_trabajador_detalle(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    try:
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(sql, [cedula.strip()])
            row = cursor.fetchone()
    except Exception as exc:
        return JsonResponse({'error': f'Error consultando trabajador: {type(exc).__name__}: {exc}'}, status=500)

    if row is None:
        return JsonResponse({'error': 'Trabajador no encontrado.'}, status=404)

    campos = [
        'cedula', 'nombres', 'sexo', 'fecnac', 'cargas', 'direccion',
        'telefono', 'activo', 'fecentrada', 'comisionsec', 'cargo',
        'tipojornada', 'sueldo', 'codcomision', 'fecsalida', 'motivos',
        'fr', 'xiv', 'xiii', 'notastra', 'jn', 'horaslab',
    ]

    def serializar(valor):
        return valor.isoformat() if hasattr(valor, 'isoformat') else valor

    return JsonResponse({
        campo: serializar(valor)
        for campo, valor in zip(campos, row)
    })


@admin_required
def admin_trabajador_pdf(request, ruc, cedula):
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db
    sql = """
        SELECT
            cedula, nombres, sexo, fecnac, cargas, direccion, telefono,
            activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
            codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
            jn, horaslab
        FROM trabajadores
        WHERE TRIM(cedula::text) = %s
          AND (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        LIMIT 1
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql, [cedula.strip()])
        row = cursor.fetchone()

    if row is None:
        return HttpResponse('Trabajador no encontrado.', status=404, content_type='text/plain; charset=utf-8')

    (
        cedula_db, nombres, sexo, fecnac, cargas, direccion, telefono,
        activo, fecentrada, comisionsec, cargo, tipojornada, sueldo,
        codcomision, fecsalida, motivos, fr, xiv, xiii, notastra,
        jn, horaslab
    ) = row

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    def valor(v):
        return '' if v is None else str(v)
    def fecha(v):
        return v.strftime('%d/%m/%Y') if v else ''
    def si_no(v):
        return 'Sí' if v else 'No'

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=35, bottomMargin=35)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminTrabajadorPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold', fontSize=16, leading=19, alignment=TA_CENTER, spaceAfter=4)
    subtitulo = ParagraphStyle('AdminTrabajadorPDFSubtitulo', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9, leading=12, alignment=TA_CENTER, spaceAfter=10)
    etiqueta = ParagraphStyle('AdminTrabajadorPDFEtiqueta', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10)
    dato = ParagraphStyle('AdminTrabajadorPDFDato', parent=styles['Normal'], fontName='Helvetica', fontSize=9, leading=11)

    elements = [
        Paragraph('FICHA DEL TRABAJADOR', titulo),
        Paragraph(f'{valor(nombres)} | CÉDULA {valor(cedula_db)}', subtitulo),
    ]
    datos = [
        ('Cédula', cedula_db), ('Nombres', nombres), ('Sexo', sexo),
        ('Fecha de nacimiento', fecha(fecnac)), ('Cargas familiares', cargas),
        ('Dirección de contacto', direccion), ('Teléfono de contacto', telefono),
        ('Estado', si_no(activo)), ('Fecha de ingreso', fecha(fecentrada)),
        ('Comisión sectorial', comisionsec), ('Cargo', cargo),
        ('Jornada laboral', tipojornada), ('Horas de jornada', horaslab),
        ('Sueldo', f'{float(sueldo or 0):,.2f}'), ('Código sectorial', codcomision),
        ('Fecha de salida', fecha(fecsalida)), ('Motivos', motivos),
        ('Acumulación F.P.', si_no(fr)), ('XIV mensualizado', si_no(xiv)),
        ('XIII mensualizado', si_no(xiii)), ('Jornada nocturna', si_no(jn)),
        ('Notas', notastra),
    ]
    data = [[Paragraph(etiqueta_texto, etiqueta), Paragraph(valor(dato_valor), dato)] for etiqueta_texto, dato_valor in datos]
    table = Table(data, colWidths=[145, 365])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#eef5f5')),
        ('GRID', (0, 0), (-1, -1), .3, colors.HexColor('#d8e0e3')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.extend([table, Spacer(1, 12), Paragraph(f'{cliente.nomclient} | RUC. {cliente.ruccedcli}', subtitulo)])
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="trabajador_{cedula_db}.pdf"'
    return response


@admin_required
def admin_trabajadores_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    cliente = get_object_or_404(Cliente, pk=ruc)
    from .views import _cliente_db

    sql = """
        SELECT
            ROW_NUMBER() OVER (ORDER BY nombres, cedula) AS numero,
            TRIM(cedula::text) AS cedula,
            TRIM(nombres::text) AS trabajador,
            TRIM(COALESCE(cargo::text, '')) AS cargo,
            TRIM(COALESCE(tipojornada::text, '')) AS tipojornada,
            fecentrada,
            sueldo
        FROM trabajadores
        WHERE (COALESCE((SELECT UPPER(TRIM(trabacti::text)) FROM parametros LIMIT 1), 'NO') = 'SI' OR activo = TRUE)
          AND COALESCE(TRIM(comisionsec::text), '') <> 'SERVICIO DOMESTICO'
        ORDER BY nombres, cedula
    """
    with _cliente_db(cliente).cursor() as cursor:
        cursor.execute(sql)
        filas = cursor.fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = 'Trabajadores'
    ws.append(['N°', 'CÉDULA', 'TRABAJADOR', 'CARGO', 'TIPO JORNADA', 'FECHA ENTRADA', 'SUELDO'])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append([row[0], row[1], row[2], row[3], row[4], row[5], float(row[6] or 0)])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for col, width in {'A':8,'B':16,'C':40,'D':25,'E':20,'F':18,'G':15}.items():
        ws.column_dimensions[col].width = width
    for cell in ws['F'][1:]:
        if cell.value:
            cell.number_format = 'DD/MM/YYYY'
    for cell in ws['G'][1:]:
        if cell.value is not None:
            cell.number_format = '#,##0.00'
    ws.append([])
    ws.append(['', '', '', '', '', 'TOTAL TRABAJADORES', len(filas)])

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="listado_trabajadores_{cliente.ruccedcli}.xlsx"'
    return response


@admin_required
def admin_laboral(request, ruc):
    """Muestra las categorías de gestión laboral disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/adminlaboral.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


def _admin_ventas_query(where, params, cliente, limit=None, offset=None):
    """
    Usa exactamente la misma consulta de ventas que el portal.

    La tabla ventas de este sistema almacena la base gravada en baseiva12
    y el IVA total en iva. No debemos reconstruirlos sumando columnas iva5,
    iva8, iva12, etc., porque esas columnas no son la fuente usada por este
    reporte y pueden venir vacías.
    """
    from .views import _ventas_query
    return _ventas_query(where, params, cliente, limit, offset)


def _admin_ventas_resumen(where, params, cliente):
    """
    Usa exactamente el mismo resumen tributario que el reporte de ventas
    del portal.
    """
    from .views import _ventas_resumen
    return _ventas_resumen(where, params, cliente)

def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_admin_ventas_query(where,params.copy(),cliente); resumen=_admin_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape,A4
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer
    from .views import _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=20,rightMargin=20,topMargin=20,bottomMargin=20)
    styles=getSampleStyleSheet(); title=ParagraphStyle('avt',parent=styles['Title'],fontName='Helvetica-Bold',fontSize=14,alignment=TA_CENTER)
    head=ParagraphStyle('avh',parent=styles['Normal'],fontName='Helvetica-Bold',fontSize=8,alignment=TA_CENTER)
    cell=ParagraphStyle('avc',parent=styles['Normal'],fontName='Helvetica',fontSize=5.4,leading=6,alignment=TA_CENTER,wordWrap='CJK')
    # Un solo estilo para TODAS las celdas: texto y valores numéricos.
    def celda(valor='', estilo=cell):
        return Paragraph(str(valor if valor is not None else ''), estilo)

    data=[[celda(x[1], head) for x in VENTAS_COLUMNS]]
    for row in filas:
        values=[]
        for i,v in enumerate(row):
            if i in (0,1,2,3,4,5,12,13):
                texto = str(v or '')
            else:
                try:
                    texto = f'{float(v or 0):.2f}'
                except (TypeError,ValueError):
                    texto = str(v or '')
            values.append(celda(texto))
        data.append(values)
    data.append([
        celda(''), celda(''), celda(''), celda(''), celda(''), celda(''),
        celda(f"{resumen['base0']:.2f}"),
        celda(f"{resumen['baseiva']:.2f}"),
        celda(f"{resumen['iva']:.2f}"),
        celda(f"{resumen['total']:.2f}"),
        celda(f"{resumen['retiva']:.2f}"),
        celda(f"{resumen['retrenta']:.2f}"),
        celda(''), celda('')
    ])
    table=Table(data,repeatRows=1,colWidths=[22,105,68,48,72,76,52,52,42,52,45,50,52,60])
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#21333e')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e0e3')),('ALIGN',(0,0),(-1,-1),'CENTER'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#eef5f5'))]))
    doc.build([Paragraph('REPORTE DE VENTAS',title),Paragraph(f"VENTAS DESDE {filtros['fecha_desde']} A {filtros['fecha_hasta']}",head),Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}",head),Spacer(1,10),table])
    response=HttpResponse(buf.getvalue(),content_type='application/pdf'); response['Content-Disposition']='attachment; filename="ventas_administrativo_v2.pdf"'; response['Cache-Control']='no-store, no-cache, must-revalidate, max-age=0'; response['Pragma']='no-cache'; response['Expires']='0'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva5','baseiva8','baseiva12','baseiva14','baseiva15','iva5','iva8','iva12','iva14','iva15','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)



def _admin_notas_credito_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }



@admin_required
def admin_notas_credito_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _notas_credito_query, _notas_credito_resumen
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    filas = _notas_credito_query(where, params.copy(), cliente)
    resumen = _notas_credito_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Recibidas'
    headers = ['N°','PROVEEDOR','RUC','TIPO','FECHA','N° NOTA','AUTORIZACIÓN',
               'BASES SIN IVA','BASES CON IVA','IVA','TOTAL','COD MOD',
               'DOC. MODIFICADO','AUT. MODIFICACIÓN']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))
    ws.append([])
    ws.append(['','','','','','','RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])
    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_recibidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)

    try:
        filas = _notas_credito_query(where, params.copy(), cliente)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )

    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    headers = [
        'N°', 'PROVEEDOR', 'RUC', 'TIPO', 'FECHA', 'N° NOTA',
        'AUTORIZACIÓN', 'BASES SIN IVA', 'BASES CON IVA', 'IVA',
        'TOTAL', 'COD MOD', 'DOC. MODIFICADO', 'AUT. MODIFICACIÓN',
    ]

    data = [[Paragraph(label, enc) for label in headers]]

    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 11, 12, 13):
                values.append(
                    Paragraph(str(value or ''), izq if i == 1 else tabla)
                )
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', 'RESUMEN',
        _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']),
        _num(resumen['iva']),
        _num(resumen['total']),
        '', '', '',
    ])

    table = Table(
        data,
        repeatRows=1,
        colWidths=[22, 105, 65, 38, 48, 70, 70, 55, 55, 45, 55, 45, 75, 75],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (10, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (10, -1), 'Helvetica-Bold'),
    ]))

    elements = [
        Paragraph('REPORTE DE NOTAS DE CRÉDITO RECIBIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ]

    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = (
        'attachment; filename="notas_credito_recibidas_administrativo.pdf"'
    )
    return response

@admin_required
def admin_notas_credito_recibidas(request, ruc):
    from .views import _cliente_db, _notas_credito_base_sql, _notas_credito_query, _notas_credito_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_notas_credito_base_sql()}) notas_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _notas_credito_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _notas_credito_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito recibidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_recibidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


def _admin_notas_credito_emitidas_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')

    where = []
    params = []

    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecnc::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecnc::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    }


@admin_required
def admin_notas_credito_emitidas(request, ruc):
    from .views import _cliente_db
    from .ingresos_views import _ingresos_nc_base_sql, _ingresos_nc_query, _ingresos_nc_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_ingresos_nc_base_sql()}) nc_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente, por_pagina, offset)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error consultando notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    return render(request, 'admin/notas_credito_emitidas.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_notas_credito_emitidas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)
    filas = _ingresos_nc_query(where, params.copy(), cliente)
    resumen = _ingresos_nc_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'N_C Emitidas'
    ws.append([label for _, label in INGRESOS_NC_COLUMNS])

    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')

    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'],
               resumen['iva'], resumen['total']])

    for column, width in enumerate([7, 35, 17, 13, 22, 28, 16, 16, 13, 16, 22, 18], 1):
        ws.column_dimensions[chr(64 + column)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.xlsx"'
    return response


@admin_required
def admin_notas_credito_emitidas_pdf(request, ruc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .ingresos_views import _ingresos_nc_query, _ingresos_nc_resumen, INGRESOS_NC_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_notas_credito_emitidas_filtros(request)

    try:
        filas = _ingresos_nc_query(where, params.copy(), cliente)
        resumen = _ingresos_nc_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(
            f'Error generando PDF de notas de crédito emitidas: {type(exc).__name__}: {exc}',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    def _num(value):
        try:
            return f"{float(value or 0):.2f}"
        except (TypeError, ValueError):
            return "0.00"

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18,
    )
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle(
        'AdminNCEEmitTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3,
    )
    cab = ParagraphStyle(
        'AdminNCEEmitCab', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10, alignment=TA_CENTER,
    )
    tabla = ParagraphStyle(
        'AdminNCEEmitTabla', parent=styles['Normal'], fontName='Helvetica',
        fontSize=5.2, leading=6, alignment=TA_CENTER, wordWrap='CJK',
    )
    izq = ParagraphStyle('AdminNCEEmitIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle(
        'AdminNCEEmitEnc', parent=tabla, fontName='Helvetica-Bold',
        textColor=colors.white, leading=6,
    )

    data = [[Paragraph(label, enc) for _, label in INGRESOS_NC_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 10, 11):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(_num(value), tabla))
        data.append(values)

    data.append([
        '', '', '', '', '', '', _num(resumen['bases_sin_iva']),
        _num(resumen['bases_con_iva']), _num(resumen['iva']),
        _num(resumen['total']), '', '',
    ])

    table = Table(
        data, repeatRows=1,
        colWidths=[22, 100, 68, 48, 70, 78, 58, 58, 45, 55, 65, 60],
    )
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (6, 1), (9, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
        ('FONTNAME', (6, -1), (9, -1), 'Helvetica-Bold'),
    ]))

    doc.build([
        Paragraph('REPORTE DE NOTAS DE CRÉDITO EMITIDAS - ADMINISTRATIVO', titulo),
        Paragraph(
            f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}",
            cab,
        ),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
        table,
    ])

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="notas_credito_emitidas_administrativo.pdf"'
    return response


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])

        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root
    ruc_documentos_dir = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    # Compatibilidad con certificados cargados con el nombre físico generado
    # automáticamente por la versión anterior del almacenamiento.
    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }
    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = data_root() / str(cliente.ruccedcli).strip() / 'documentos' / 'legales' / nombre_archivo
        documentos_legales[clave] = (
            ruta_legal.is_file()
            and Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=f'{str(cliente.ruccedcli).strip()}/documentos/legales/{nombre_archivo}',
                activo=True,
            ).exists()
        )

    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


@admin_required
def admin_cliente_certificado_ruc(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)
    if request.method == 'POST':
        certificado_ruc = request.FILES.get('certificado_ruc')
        if not certificado_ruc:
            messages.error(request, 'Selecciona un archivo PDF de Certificado de RUC.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if certificado_ruc.size > 10 * 1024 * 1024:
                raise ValueError('El Certificado de RUC no puede superar los 10 MB.')

            extension = Path(certificado_ruc.name).suffix.lower()
            content_type = (certificado_ruc.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError('El Certificado de RUC debe ser un archivo PDF.')

            if certificado_ruc.size <= 0:
                raise ValueError('El archivo PDF está vacío.')

            from .models.archivo import Archivo
            from .services.archivos.storage import guardar_archivo, eliminar_archivo

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa__startswith=f'{cliente.ruccedcli}/documentos/ruc/'
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=certificado_ruc,
                tipo=Archivo.Tipo.PDF,
                subcarpeta='documentos/ruc',
                nombre_fisico='certificado_ruc.pdf',
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, 'Certificado de RUC cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar el Certificado de RUC: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    directorio = Path(settings.TOTALCOUNTS_DATA_ROOT) / str(cliente.ruccedcli).strip() / 'documentos' / 'ruc'
    archivo = directorio / 'certificado_ruc.pdf'

    # Soporta también archivos cargados con el nombre generado por versiones anteriores.
    if not archivo.is_file() and directorio.is_dir():
        candidatos_ruc = sorted(
            directorio.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        archivo = candidatos_ruc[0] if candidatos_ruc else archivo

    if not archivo.is_file():
        raise Http404('No existe un Certificado de RUC cargado para este cliente.')
    response = FileResponse(archivo.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="certificado_ruc.pdf"'
    return response


@admin_required
def admin_cliente_documento_legal(request, ruc, tipo):
    cliente = get_object_or_404(Cliente, pk=ruc)

    documentos = {
        'contrato_constitutivo': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'contrato_constitutivo.pdf',
            'titulo': 'Contrato Constitutivo',
        },
        'nombramiento_rep_legal': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nombramiento_rep_legal.pdf',
            'titulo': 'Nombramiento Rep. Legal',
        },
        'nomina_socios': {
            'subcarpeta': 'documentos/legales',
            'nombre': 'nomina_socios.pdf',
            'titulo': 'Nómina de Socios',
        },
    }
    documento = documentos.get(tipo)
    if not documento:
        raise Http404('Documento legal no válido.')

    from .models.archivo import Archivo
    from .services.archivos.storage import guardar_archivo, eliminar_archivo

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruta_relativa = f'{ruc_cliente}/{documento["subcarpeta"]}/{documento["nombre"]}'

    if request.method == 'POST':
        archivo_subido = request.FILES.get('documento_legal')
        if not archivo_subido:
            messages.error(request, f'Selecciona el archivo de {documento["titulo"]}.')
            return redirect('admin_cliente', ruc=cliente.ruccedcli)

        try:
            if archivo_subido.size <= 0:
                raise ValueError('El archivo está vacío.')
            if archivo_subido.size > 10 * 1024 * 1024:
                raise ValueError('El archivo no puede superar los 10 MB.')

            extension = Path(archivo_subido.name).suffix.lower()
            content_type = (archivo_subido.content_type or '').lower()
            if extension != '.pdf' or content_type not in ('application/pdf', 'application/octet-stream'):
                raise ValueError(f'{documento["titulo"]} debe ser un archivo PDF.')

            anteriores = Archivo.objects.filter(
                cliente=cliente,
                tipo=Archivo.Tipo.PDF,
                ruta_relativa=ruta_relativa,
            )
            for anterior in anteriores:
                eliminar_archivo(anterior)

            guardar_archivo(
                cliente=cliente,
                uploaded_file=archivo_subido,
                tipo=Archivo.Tipo.PDF,
                subcarpeta=documento['subcarpeta'],
                nombre_fisico=documento['nombre'],
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
            )
            messages.success(request, f'{documento["titulo"]} cargado correctamente.')
        except Exception as exc:
            messages.error(request, f'No se pudo guardar {documento["titulo"]}: {type(exc).__name__}: {exc}')

        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    ruta = Path(settings.TOTALCOUNTS_DATA_ROOT) / ruc_cliente / documento['subcarpeta'] / documento['nombre']
    if not ruta.is_file():
        raise Http404(f'No existe {documento["titulo"]}.')

    response = FileResponse(ruta.open('rb'), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{documento["nombre"]}"'
    return response



def _conta_descargar_certificados_ruc(usuario):
    """Solicita a Conta descargar los Certificados de RUC de todos los clientes activos."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/certificados-ruc/descargar-todos',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_reparar_ventas_diferencias(usuario, ruc, anio, mes, dias_objetivo):
    """Inicia en Conta la reparación selectiva de días con diferencias."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'dias_objetivo': dias_objetivo,
    }).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/reparar-diferencias',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_validar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la validación día por día de ventas contra el SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/validar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito emitidas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc,
        'anio': int(anio),
        'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_retenciones_emitidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones emitidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones-emitidas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sincronizar_notas_credito_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de notas de crédito recibidas hacia comprasnue."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/notas-credito/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sincronizar_retenciones_recibidas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de retenciones recibidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'ruc': ruc, 'anio': int(anio), 'mes': int(mes)}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/retenciones/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_cliente_obtener_ruc_sri(request, ruc):
    """Obtiene directamente desde el SRI el Certificado de RUC del cliente."""
    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'mensaje': 'Método no permitido.'},
            status=405,
        )

    ruc = ''.join(
        char for char in str(ruc)
        if char.isdigit()
    )

    cliente = Cliente.objects.filter(
        ruccedcli=ruc,
        activo=True,
    ).first()

    if cliente is None:
        return JsonResponse(
            {'ok': False, 'mensaje': 'Cliente no encontrado o inactivo.'},
            status=404,
        )

    if not str(cliente.clavesri or '').strip():
        return JsonResponse(
            {'ok': False, 'mensaje': 'El cliente no tiene clave SRI registrada.'},
            status=400,
        )

    import threading

    def _procesar():
        try:
            from .services.sri_certificado_ruc import (
                obtener_certificado_ruc_sync,
            )

            resultado = obtener_certificado_ruc_sync(ruc)

            import logging
            logging.getLogger(__name__).info(
                'Certificado RUC directo | RUC=%s | resultado=%s',
                ruc,
                resultado,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'Certificado RUC directo | error | RUC=%s',
                ruc,
            )

    threading.Thread(
        target=_procesar,
        name=f'TtCWeb-SRI-RUC-{ruc}',
        daemon=True,
    ).start()

    return JsonResponse({
        'ok': True,
        'estado': 'procesando',
        'mensaje': (
            'Se inició la obtención del Certificado de RUC '
            'directamente desde el SRI. Chromium se ejecutará '
            'en segundo plano.'
        ),
    })


@admin_required
def admin_conta_certificados_ruc(request):
    """Inicia la descarga masiva de Certificados de RUC y responde siempre en JSON."""
    from django.http import JsonResponse

    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'mensaje': 'Método no permitido.'},
            status=405,
        )

    usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

    try:
        import threading

        def _iniciar():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud',
                )

        threading.Thread(
            target=_iniciar,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        return JsonResponse({
            'ok': True,
            'estado': 'enviado',
            'mensaje': (
                'La solicitud de descarga de Certificados de RUC fue enviada '
                'a Conta. El proceso continúa en segundo plano.'
            ),
        })
    except Exception as exc:
        return JsonResponse(
            {'ok': False, 'mensaje': str(exc)},
            status=500,
        )


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') == 'descargar_certificados_ruc':
        import threading

        usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')

        def _iniciar_certificados_ruc():
            try:
                respuesta = _conta_descargar_certificados_ruc(usuario=usuario)
                import logging
                logging.getLogger(__name__).info(
                    'Conta certificados RUC | solicitud enviada | respuesta=%s',
                    respuesta,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Conta certificados RUC | error enviando solicitud'
                )

        threading.Thread(
            target=_iniciar_certificados_ruc,
            name='TtCWeb-Conta-Certificados-RUC',
            daemon=True,
        ).start()

        mensaje_certificados = (
            'La solicitud de descarga de Certificados de RUC fue enviada a Conta. '
            'El proceso continúa en segundo plano.'
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            from django.http import JsonResponse
            return JsonResponse({
                'ok': True,
                'estado': 'enviado',
                'mensaje': mensaje_certificados,
            })

        messages.success(request, mensaje_certificados)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas', 'reparar_ventas_diferencias'):
        accion = request.POST.get('accion', '').strip()
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'reparar_ventas_diferencias':
                    import json
                    try:
                        dias_objetivo = json.loads(request.POST.get('dias_objetivo', '[]'))
                    except (TypeError, ValueError):
                        dias_objetivo = []
                    if not isinstance(dias_objetivo, list) or not dias_objetivo:
                        raise ValueError('No se recibieron días con diferencias para reparar.')
                    resultado = _conta_reparar_ventas_diferencias(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        dias_objetivo=dias_objetivo,
                    )
                    messages.success(request, 'La reparación selectiva de ventas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=1,
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
                if accion == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({
                        'ok': True,
                        'job_id': sri_job,
                        'estado': resultado.get('estado', 'pendiente'),
                        'mensaje': 'La reparación selectiva fue enviada a Conta.',
                    })
            except (ValueError, RuntimeError) as exc:
                error = str(exc)
                if request.POST.get('accion') == 'reparar_ventas_diferencias':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=400)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Error inesperado en acción de Conta")
                error = 'Error inesperado al iniciar la operación. Revise el registro de TtCWeb.'
                if request.POST.get('accion') == 'reparar_ventas_diferencias' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False, 'error': error}, status=500)

    # Las solicitudes AJAX de reparación siempre deben recibir JSON,
    # incluso si alguna rama de procesamiento no devolvió una respuesta antes.
    if (
        request.method == 'POST'
        and request.POST.get('accion') == 'reparar_ventas_diferencias'
    ):
        from django.http import JsonResponse
        if sri_job:
            return JsonResponse({
                'ok': True,
                'job_id': sri_job,
                'estado': (resultado or {}).get('estado', 'pendiente'),
                'mensaje': 'La reparación selectiva fue enviada a Conta.',
            })
        return JsonResponse({
            'ok': False,
            'error': error or 'La solicitud llegó a TtCWeb, pero no se obtuvo un identificador de trabajo de Conta. Revise los registros del servicio.',
        }, status=400)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'accion': request.POST.get('accion', 'sincronizar_compras') if request.method == 'POST' else 'sincronizar_compras',
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )

def _admin_conciliacion_cliente(cliente, anio=None):
    """Obtiene la conciliación mensual de ventas y compras."""
    db_name = str(cliente.ruccedcli).strip()
    alias = f'cliente_{db_name}'
    if alias not in connections.databases:
        base = settings.DATABASES['default'].copy()
        base['NAME'] = db_name
        connections.databases[alias] = base

    db = connections[alias]

    with db.cursor() as cursor:
        cursor.execute("""
            SELECT DISTINCT anio
            FROM (
                SELECT EXTRACT(YEAR FROM (CASE WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 1)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 2)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '____-__-__' THEN TRIM(fecfactur::text)::date ELSE NULL END))::integer AS anio
                FROM ventas
                WHERE fecfactur IS NOT NULL
                UNION
                SELECT TRIM("año"::text)::integer AS anio
                FROM comprasnue
                WHERE TRIM("año"::text) ~ '^\\d{4}$'
            ) periodos
            WHERE anio IS NOT NULL
            ORDER BY anio DESC
        """)
        anios = [int(row[0]) for row in cursor.fetchall()]

    if not anios:
        return {
            'anio': anio or 0, 'anios': [], 'meses': [],
            'mes_final_nombre': '',
            'totales': {
                'ventas': 0, 'compras': 0, 'retrenta': 0,
                'retiva': 0, 'resultado': 0, 'retenciones': 0,
            },
        }

    try:
        anio = int(anio)
    except (TypeError, ValueError):
        anio = anios[0]

    if anio not in anios:
        anio = anios[0]

    with db.cursor() as cursor:
        cursor.execute("""
            WITH meses AS (
                SELECT generate_series(1, 12) AS mes
            ),
            ventas_mes AS (
                SELECT
                    EXTRACT(MONTH FROM (CASE WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 1)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 2)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '____-__-__' THEN TRIM(fecfactur::text)::date ELSE NULL END))::integer AS mes,
                    COALESCE(SUM(
                        COALESCE(NULLIF(NULLIF(TRIM(basenoobj::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva0::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva5::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva8::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva12::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva14::text), ''), '.'), '0')::numeric +
                        COALESCE(NULLIF(NULLIF(TRIM(baseiva15::text), ''), '.'), '0')::numeric
                    ), 0) AS ventas,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retrenta::text), ''), '.'), '0')::numeric), 0) AS retrenta,
                    COALESCE(SUM(COALESCE(NULLIF(NULLIF(TRIM(retiva::text), ''), '.'), '0')::numeric), 0) AS retiva
                FROM ventas
                WHERE fecfactur IS NOT NULL
                  AND EXTRACT(YEAR FROM (CASE WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 1)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 2)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '____-__-__' THEN TRIM(fecfactur::text)::date ELSE NULL END))::integer = %s
                GROUP BY EXTRACT(MONTH FROM (CASE WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 1)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' AND split_part(TRIM(fecfactur::text), '/', 2)::integer > 12 THEN to_date(TRIM(fecfactur::text), 'MM/DD/YYYY') WHEN TRIM(fecfactur::text) LIKE '%%/%%' THEN to_date(TRIM(fecfactur::text), 'DD/MM/YYYY') WHEN TRIM(fecfactur::text) LIKE '____-__-__' THEN TRIM(fecfactur::text)::date ELSE NULL END))::integer
            ),
            compras_mes AS (
                SELECT
                    TRIM(mes::text)::integer AS mes,
                    COALESCE(SUM(
                        CASE
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '11') THEN
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            WHEN LPAD(TRIM(tipcom::text), 2, '0') = '04' THEN -(
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpnoobj::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva0::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseexenta::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva5::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva8::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva12::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva14::text), ''), '.'), '0')::numeric +
                                COALESCE(NULLIF(NULLIF(TRIM(baseimpiva15::text), ''), '.'), '0')::numeric
                            )
                            ELSE 0
                        END
                    ), 0) AS compras
                FROM comprasnue
                WHERE TRIM("año"::text) = %s
                  AND TRIM(mes::text) ~ '^\\d{1,2}$'
                  AND TRIM(mes::text)::integer BETWEEN 1 AND 12
                  AND LPAD(TRIM(tipcom::text), 2, '0') IN ('01', '02', '03', '04', '11')
                GROUP BY TRIM(mes::text)::integer
            )
            SELECT
                m.mes,
                COALESCE(v.ventas, 0),
                COALESCE(c.compras, 0),
                COALESCE(v.retrenta, 0),
                COALESCE(v.retiva, 0)
            FROM meses m
            LEFT JOIN ventas_mes v ON v.mes = m.mes
            LEFT JOIN compras_mes c ON c.mes = m.mes
            ORDER BY m.mes
        """, [str(anio), str(anio)])
        rows = cursor.fetchall()

    nombres = [
        'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
        'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE'
    ]

    meses = []
    for mes, ventas, compras, retrenta, retiva in rows:
        meses.append({
            'nombre': nombres[int(mes) - 1],
            'ventas': ventas or 0,
            'compras': compras or 0,
            'retrenta': retrenta or 0,
            'retiva': retiva or 0,
        })

    totales = {
        campo: sum((m[campo] for m in meses), 0)
        for campo in ('ventas', 'compras', 'retrenta', 'retiva')
    }
    totales['resultado'] = totales['ventas'] - totales['compras']
    totales['retenciones'] = totales['retrenta'] + totales['retiva']

    return {
        'anio': anio,
        'anios': anios,
        'meses': meses,
        'mes_final_nombre': 'DICIEMBRE',
        'totales': totales,
    }


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()
        cliente.save(update_fields=[
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ])
        messages.success(request, 'Datos básicos del cliente actualizados correctamente.')
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # La conexión y la consulta de conciliación se manejan por separado.
    # Un error en una consulta no debe hacer aparecer la base como desconectada.
    try:
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
    except Exception as exc:
        db_status = 'No disponible'
        db_error = str(exc)

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            db_error = f'Error consultando datos: {exc}'

    # Los documentos del popup deben calcularse en la definición efectiva de
    # admin_cliente (esta es la última definición del archivo y por tanto la
    # que Python utiliza).
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    ruc_documentos_dir = data_root() / ruc_cliente / 'documentos' / 'ruc'
    certificado_ruc_path = ruc_documentos_dir / 'certificado_ruc.pdf'

    if not certificado_ruc_path.is_file() and ruc_documentos_dir.is_dir():
        candidatos_ruc = sorted(
            ruc_documentos_dir.glob('certificado_ruc*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos_ruc[0] if candidatos_ruc else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    documentos_legales_config = {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }

    for clave, nombre_archivo in documentos_legales_config.items():
        ruta_legal = (
            data_root()
            / ruc_cliente
            / 'documentos'
            / 'legales'
            / nombre_archivo
        )
        documentos_legales[clave] = ruta_legal.is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


def _admin_compras_filtros(request):
    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    fecha_desde = request.GET.get('fecha_desde', '').strip() or primer_dia_mes.strftime('%Y-%m-%d')
    fecha_hasta = request.GET.get('fecha_hasta', '').strip() or hoy.strftime('%Y-%m-%d')
    proveedor = request.GET.get('proveedor', '').strip()

    where = []
    params = []
    try:
        datetime.strptime(fecha_desde, '%Y-%m-%d')
        where.append('fecemi::date >= %s::date')
        params.append(fecha_desde)
    except ValueError:
        fecha_desde = ''

    try:
        datetime.strptime(fecha_hasta, '%Y-%m-%d')
        where.append("fecemi::date < (%s::date + INTERVAL '1 day')")
        params.append(fecha_hasta)
    except ValueError:
        fecha_hasta = ''

    if proveedor:
        where.append('(ruccedprovee ILIKE %s OR nomprovee ILIKE %s)')
        params.extend([f'%{proveedor}%', f'%{proveedor}%'])

    return (' AND '.join(where) if where else '1=1'), params, {
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'proveedor': proveedor,
    }


@admin_required
def admin_ventas(request, ruc):
    from .views import _cliente_db, _ventas_base_sql, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_ventas_filtros(request)
    try:
        base = _ventas_base_sql()
        with _cliente_db(cliente).cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({base}) ventas_reporte WHERE {where}", params)
            total_registros = cursor.fetchone()[0]
        try:
            pagina = max(1, int(request.GET.get('pagina','1')))
        except ValueError:
            pagina = 1
        por_pagina = 50
        filas = _ventas_query(where, params.copy(), cliente, por_pagina, (pagina-1)*por_pagina)
        resumen = _ventas_resumen(where, params.copy(), cliente)
        total_paginas = max(1, (total_registros + por_pagina - 1)//por_pagina)
    except Exception as exc:
        return HttpResponse(f"Error en reporte de ventas: {type(exc).__name__}: {exc}", status=500, content_type='text/plain; charset=utf-8')
    return render(request, 'admin/ventas.html', {
        'cliente': cliente, 'filas': filas, 'resumen': resumen, 'filtros': filtros,
        'pagina': pagina, 'total_paginas': total_paginas, 'total_registros': total_registros,
        'ventas_columns': VENTAS_COLUMNS,
    })


def _admin_ventas_filtros(request):
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    desde = request.GET.get('fecha_desde','').strip() or primer_dia.strftime('%Y-%m-%d')
    hasta = request.GET.get('fecha_hasta','').strip() or hoy.strftime('%Y-%m-%d')
    cliente_busqueda = request.GET.get('cliente_busqueda','').strip()
    where=[]; params=[]
    try:
        datetime.strptime(desde,'%Y-%m-%d'); where.append('fecfactur::date >= %s::date'); params.append(desde)
    except ValueError: desde=''
    try:
        datetime.strptime(hasta,'%Y-%m-%d'); where.append("fecfactur::date < (%s::date + INTERVAL '1 day')"); params.append(hasta)
    except ValueError: hasta=''
    if cliente_busqueda:
        where.append('(ruccedcli ILIKE %s OR nomcli ILIKE %s)')
        params.extend([f'%{cliente_busqueda}%',f'%{cliente_busqueda}%'])
    return (' AND '.join(where) if where else '1=1'), params, {'fecha_desde':desde,'fecha_hasta':hasta,'cliente_busqueda':cliente_busqueda}


@admin_required
def admin_ventas_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _ventas_query, _ventas_resumen, VENTAS_COLUMNS
    cliente=get_object_or_404(Cliente,pk=ruc); where,params,filtros=_admin_ventas_filtros(request)
    filas=_ventas_query(where,params.copy(),cliente); resumen=_ventas_resumen(where,params.copy(),cliente)
    wb=Workbook(); ws=wb.active; ws.title='Ventas'
    ws.append([x[1] for x in VENTAS_COLUMNS])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='21333E'); cell.alignment=Alignment(horizontal='center')
    for row in filas: ws.append(list(row))
    ws.append([]); ws.append(['','','','','','RESUMEN',resumen['base0'],resumen['baseiva'],resumen['iva'],resumen['total'],resumen['retiva'],resumen['retrenta']])
    buffer=BytesIO(); wb.save(buffer)
    response=HttpResponse(buffer.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'); response['Content-Disposition']='attachment; filename="ventas_administrativo.xlsx"'; return response


@admin_required
def admin_ventas_editar(request, ruc):
    from .views import _cliente_db
    cliente=get_object_or_404(Cliente,pk=ruc)
    numfactur=(request.POST.get('numfactur') if request.method=='POST' else request.GET.get('numfactur','')).strip()
    db=_cliente_db(cliente)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='ventas' ORDER BY ordinal_position")
            cols=[x[0] for x in cur.fetchall()]
            if 'numfactur' not in cols: return JsonResponse({'ok':False,'error':'El campo numfactur no existe en ventas.'},status=500)
            wanted=['fecfactur','numfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret']
            select=[x for x in wanted if x in cols]
            cur.execute(f'SELECT {",".join(chr(34)+x+chr(34) for x in select)} FROM ventas WHERE "numfactur"::text=%s LIMIT 1',[numfactur])
            row=cur.fetchone()
            if not row: return JsonResponse({'ok':False,'error':f'No se encontró la factura {numfactur}.'},status=404)
            data=dict(zip(select,row))
            if request.method=='GET':
                for k,v in data.items(): data[k]='' if v is None else (v.isoformat() if hasattr(v,'isoformat') else str(v))
                return JsonResponse({'ok':True,'venta':data})
            editable=[x for x in ['fecfactur','autorizacion','basenoobj','baseiva0','baseiva12','iva','retiva','retrenta','numret','autret','codret'] if x in cols and x in request.POST]
            vals={x:(request.POST.get(x,'').strip() or None) for x in editable}
            if not vals: return JsonResponse({'ok':False,'error':'No hay cambios para guardar.'},status=400)
            sets=', '.join(f'"{x}"=%s' for x in vals)
            cur.execute(f'UPDATE ventas SET {sets} WHERE "numfactur"::text=%s',[*vals.values(),numfactur])
            db.commit()
            return JsonResponse({'ok':True})
    except Exception as exc:
        try: db.rollback()
        except Exception: pass
        return JsonResponse({'ok':False,'error':f'Error actualizando venta: {type(exc).__name__}: {exc}'},status=500)


@admin_required
def admin_compras(request, ruc):
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    db = _cliente_db(cliente)

    try:
        with db.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM ({_compras_base_sql()}) compras_reporte WHERE {where}",
                params,
            )
            total_registros = cursor.fetchone()[0]
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    try:
        pagina = max(1, int(request.GET.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 50
    total_paginas = max(1, (total_registros + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    try:
        filas = _compras_query(where, params.copy(), cliente, por_pagina, offset, include_numcompra=True)
        resumen = _compras_resumen(where, params.copy(), cliente)
    except Exception as exc:
        return HttpResponse(f'Error consultando compras: {type(exc).__name__}: {exc}', status=500,
                            content_type='text/plain; charset=utf-8')

    return render(request, 'admin/compras.html', {
        'cliente': cliente,
        'filas': filas,
        'resumen': resumen,
        'filtros': filtros,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'total_registros': total_registros,
    })


@admin_required
def admin_compras_editar(request, ruc):
    """Carga y actualiza una compra desde el módulo administrativo."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    numcompra = request.POST.get('numcompra', '').strip() if request.method == 'POST' else request.GET.get('numcompra', '').strip()
    autorizacion = request.POST.get('autorizacion', '').strip() if request.method == 'POST' else request.GET.get('autorizacion', '').strip()
    proveedor_ruc = request.POST.get('proveedor_ruc', '').strip() if request.method == 'POST' else request.GET.get('proveedor_ruc', '').strip()
    documento = request.POST.get('documento', '').strip() if request.method == 'POST' else request.GET.get('documento', '').strip()

    try:
        # Conexión local al PostgreSQL de la base del cliente.
        # Se construye aquí para que el módulo administrativo no dependa
        # de la función privada de views.py.
        alias = f'cliente_{cliente.ruccedcli}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = cliente.ruccedcli
            connections.databases[alias] = base
        db = connections[alias]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error conectando a la base del cliente: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor_ctx = db.cursor()
        cursor = cursor_ctx.__enter__()
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error abriendo cursor de compras: {type(exc).__name__}: {exc}'
        }, status=500)

    try:
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public' AND table_name='comprasnue'
            ORDER BY ordinal_position
        """)
        columnas = [r[0] for r in cursor.fetchall()]
    except Exception as exc:
        return JsonResponse({
            'ok': False,
            'error': f'Error consultando estructura de comprasnue: {type(exc).__name__}: {exc}'
        }, status=500)

    if not columnas:
        return JsonResponse({'ok': False, 'error': 'No se encontró la tabla comprasnue.'}, status=404)
    
    cols = set(columnas)
    # Identifica, sin asumir un nombre único, los campos usados por instalaciones antiguas.
    mes_col = next((x for x in ('mesdeclaracion','mesdeclara','mesdec','mes_declaracion','mes') if x in cols), None)
    anio_col = next((x for x in ('aniodeclaracion','aniodeclara','aniodec','anio_declaracion','anio','ano','año') if x in cols), None)
    
    select_cols = [
        'numcompra','fecemi','ruccedprovee','nomprovee','tipcom','numest','numptoemi','numsec','numaut',
        'baseimpnoobj','baseimpiva0','baseexenta','baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    select_cols = [x for x in select_cols if x in cols]
    if mes_col: select_cols.append(mes_col)
    if anio_col: select_cols.append(anio_col)
    
    if 'numcompra' not in cols:
        return JsonResponse({'ok': False, 'error': 'El campo numcompra no existe en comprasnue.'}, status=500)
    if numcompra:
        where = '"numcompra"::text=%s'
        params = [numcompra]
    elif proveedor_ruc and documento:
        partes = documento.split('-')
        if len(partes) != 3:
            return JsonResponse({'ok': False, 'error': 'Número de factura inválido.'}, status=400)
        numest, numptoemi, numsec = [p.strip() for p in partes]
        where = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
        params = [proveedor_ruc, numest, numptoemi, numsec]
    else:
        return JsonResponse({'ok': False, 'error': 'No se recibió el identificador de la compra.'}, status=400)
    
    try:
        select_sql = f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where} LIMIT 1'
        cursor.execute(select_sql, params)
        row = cursor.fetchone()
    
        if not row and numcompra and proveedor_ruc and documento:
            partes = documento.split('-')
            if len(partes) == 3:
                numest, numptoemi, numsec = [p.strip() for p in partes]
                where_fallback = '"ruccedprovee"::text=%s AND "numest"::text=%s AND "numptoemi"::text=%s AND "numsec"::text=%s'
                params_fallback = [proveedor_ruc, numest, numptoemi, numsec]
                cursor.execute(
                    f'SELECT {", ".join(chr(34)+x+chr(34) for x in select_cols)} FROM comprasnue WHERE {where_fallback} LIMIT 1',
                    params_fallback
                )
                row = cursor.fetchone()
    except Exception as exc:
        db.rollback()
        return JsonResponse({'ok': False, 'error': f'Error consultando la compra: {type(exc).__name__}: {exc}'}, status=500)
    if not row:
        return JsonResponse({
            'ok': False,
            'error': f'No se encontró la compra. numcompra recibido: {numcompra or "(vacío)"}; RUC: {proveedor_ruc or "(vacío)"}; factura: {documento or "(vacía)"}'
        }, status=404)
    
    data = dict(zip(select_cols, row))
    if request.method == 'GET':
        for k, v in list(data.items()):
            if hasattr(v, 'isoformat'):
                data[k] = v.isoformat()
            elif v is None:
                data[k] = ''
            else:
                data[k] = str(v)
        data['_mes_col'] = mes_col or ''
        data['_anio_col'] = anio_col or ''
        return JsonResponse({'ok': True, 'compra': data})
    
    editable = [
        'fecemi','tipcom','numaut','baseimpnoobj','baseimpiva0','baseexenta',
        'baseimpiva5','baseimpiva8','baseimpiva12','baseimpiva14','baseimpiva15',
        'montoiva5','montoiva8','montoiva12','montoiva14','montoiva15',
        'retencioniva10','retencioniva20','retencioniva30','retencioniva70','retencioniva100',
        'codret','valret','numestret','numptoemiret','numsecret'
    ]
    values = {}
    for field in editable:
        if field in cols and field in request.POST:
            values[field] = request.POST.get(field, '').strip() or None
    # IVA se recalcula en servidor a partir de los subtotales.
    tasas = {'baseimpiva5': ('montoiva5', 0.05), 'baseimpiva8': ('montoiva8', 0.08),
             'baseimpiva12': ('montoiva12', 0.12), 'baseimpiva14': ('montoiva14', 0.14),
             'baseimpiva15': ('montoiva15', 0.15)}
    for base, (iva, tasa) in tasas.items():
        if base in cols:
            try:
                base_val = float(values.get(base) or 0)
                values[iva] = round(base_val * tasa, 2)
            except (TypeError, ValueError):
                values[iva] = 0
    
    if mes_col and 'mes_declaracion' in request.POST:
        values[mes_col] = request.POST.get('mes_declaracion') or None
    if anio_col and 'anio_declaracion' in request.POST:
        values[anio_col] = request.POST.get('anio_declaracion') or None
    
    if not values:
        return JsonResponse({'ok': False, 'error': 'No hay cambios para guardar.'}, status=400)
    
    sets = ', '.join(f'"{k}"=%s' for k in values)
    cursor.execute(f'UPDATE comprasnue SET {sets} WHERE {where}', [*values.values(), *params])
    db.commit()
    return JsonResponse({'ok': True, 'message': 'Compra actualizada correctamente.'})


@admin_required
def admin_compras_excel(request, ruc):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from .views import _cliente_db, _compras_base_sql, _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Compras'
    ws.append([label for _, label in COMPRAS_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='21333E')
        cell.alignment = Alignment(horizontal='center')
    for row in filas:
        ws.append(list(row))

    ws.append([])
    ws.append(['', '', '', '', '', '', '', 'RESUMEN',
               resumen['bases_sin_iva'], resumen['bases_con_iva'], resumen['iva'],
               resumen['total'], resumen['retiva'], '', resumen['retrenta'], ''])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    widths = [7, 38, 17, 10, 13, 25, 18, 16, 16, 13, 16, 13, 11, 16, 18]
    for i, width in enumerate(widths, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.xlsx"'
    return response


@admin_required
def admin_compras_pdf(request, ruc):
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .views import _compras_query, _compras_resumen, COMPRAS_COLUMNS

    cliente = get_object_or_404(Cliente, pk=ruc)
    where, params, filtros = _admin_compras_filtros(request)
    filas = _compras_query(where, params.copy(), cliente)
    resumen = _compras_resumen(where, params.copy(), cliente)

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
    styles = getSampleStyleSheet()
    titulo = ParagraphStyle('AdminComprasPDFTitulo', parent=styles['Title'], fontName='Helvetica-Bold',
                            fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=3)
    cab = ParagraphStyle('AdminComprasPDFCab', parent=styles['Normal'], fontName='Helvetica-Bold',
                         fontSize=8, leading=10, alignment=TA_CENTER)
    tabla = ParagraphStyle('AdminComprasPDFTabla', parent=styles['Normal'], fontName='Helvetica',
                           fontSize=5, leading=5.8, alignment=TA_CENTER, wordWrap='CJK')
    izq = ParagraphStyle('AdminComprasPDFIzq', parent=tabla, alignment=0)
    enc = ParagraphStyle('AdminComprasPDFEnc', parent=tabla, fontName='Helvetica-Bold',
                         textColor=colors.white, leading=6)

    elements = [
        Paragraph('REPORTE DE COMPRAS - ADMINISTRATIVO', titulo),
        Paragraph(f"DESDE {filtros['fecha_desde'] or '—'} A {filtros['fecha_hasta'] or '—'}", cab),
        Paragraph(f"{cliente.nomclient} | RUC. {cliente.ruccedcli}", cab),
        Spacer(1, 8),
    ]

    data = [[Paragraph(label, enc) for _, label in COMPRAS_COLUMNS]]
    for row in filas:
        values = []
        for i, value in enumerate(row):
            if i in (1, 2, 3, 4, 5, 6, 12, 14):
                values.append(Paragraph(str(value or ''), izq if i == 1 else tabla))
            else:
                values.append(Paragraph(f"{float(value or 0):.2f}", tabla))
        data.append(values)

    data.append(['', '', '', '', '', '', '', f"{resumen['bases_sin_iva']:.2f}",
                 f"{resumen['bases_con_iva']:.2f}", f"{resumen['iva']:.2f}",
                 f"{resumen['total']:.2f}", f"{resumen['retiva']:.2f}", '',
                 f"{resumen['retrenta']:.2f}", ''])

    table = Table(data, repeatRows=1,
                  colWidths=[22, 105, 65, 38, 48, 70, 70, 50, 50, 40, 50, 42, 38, 48, 52])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#21333e')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), .25, colors.HexColor('#d8e0e3')),
        ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
        ('ALIGN', (7, 1), (11, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#eef5f5')),
    ]))
    elements.append(table)
    doc.build(elements)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="compras_administrativo.pdf"'
    return response


@admin_required
def admin_clientes(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    clientes = Cliente.objects.all().order_by('nomclient')

    if query:
        from django.db.models import Q
        clientes = clientes.filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if estado == 'activos':
        clientes = clientes.filter(activo=True)
    elif estado == 'inactivos':
        clientes = clientes.filter(activo=False)

    if dia != 'todos':
        clientes = clientes.filter(diadeclaracion=dia)

    if tipdec:
        clientes = clientes.filter(tipdec__iexact=tipdec)

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/clientes.html',
        {
            'clientes': clientes,
            'query': query,
            'estado': estado,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
        },
    )


@admin_required
def admin_suscriptores(request):
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    suscriptores = Suscriptor.objects.all()

    if query:
        from django.db.models import Q
        suscriptores = suscriptores.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query)
        )

    if estado == 'activos':
        suscriptores = suscriptores.filter(activo=True)
    elif estado == 'inactivos':
        suscriptores = suscriptores.filter(activo=False)

    return render(
        request,
        'admin/suscriptores.html',
        {
            'suscriptores': suscriptores,
            'query': query,
            'estado': estado,
            'suscriptores_total': Suscriptor.objects.count(),
            'suscriptores_activos': Suscriptor.objects.filter(activo=True).count(),
        },
    )


@admin_required
def admin_contrasenas(request):
    """Listado administrativo de clientes activos y sus credenciales tributarias/laborales."""
    query = request.GET.get('q', '').strip()
    dia = request.GET.get('dia', 'todos').strip() or 'todos'
    tipdec = request.GET.get('tipdec', '').strip()

    # Al entrar se muestran únicamente clientes activos.
    # Cuando se realiza una búsqueda, se consulta toda la base de datos,
    # incluyendo clientes inactivos.
    clientes_qs = Cliente.objects.filter(activo=True)

    if query:
        from django.db.models import Q
        clientes_qs = Cliente.objects.all().filter(
            Q(nomclient__icontains=query) |
            Q(ruccedcli__icontains=query)
        )

    if dia != 'todos':
        clientes_qs = clientes_qs.filter(diadeclaracion=str(dia))

    if tipdec:
        clientes_qs = clientes_qs.filter(semensual__iexact=tipdec)

    clientes_qs = clientes_qs.order_by('nomclient')

    dias = (10, 12, 14, 16, 18, 20, 22, 24, 26, 28)
    tipos_dec = ('MENSUAL', 'SEMESTRAL', 'ANUAL')

    return render(
        request,
        'admin/contrasenas.html',
        {
            'clientes': clientes_qs,
            'pestanas': [
                {
                    'dia': dia_item,
                    'clientes': clientes_qs.filter(diadeclaracion=str(dia_item)),
                }
                for dia_item in dias
            ],
            'clientes_busqueda': clientes_qs if query else Cliente.objects.none(),
            'query': query,
            'dia': dia,
            'tipdec': tipdec,
            'dias': dias,
            'tipos_dec': tipos_dec,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_documentacion(request, ruc):
    """Muestra las categorías de documentación disponibles para el cliente."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    return render(
        request,
        'admin/documentacion.html',
        {
            'cliente': cliente,
            'db_name': str(cliente.ruccedcli).strip(),
        },
    )


@admin_required
def admin_cliente(request, ruc):
    cliente = get_object_or_404(Cliente, pk=ruc)

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_datos_cliente':
        cliente.dirclient = request.POST.get('dirclient', '').strip()
        cliente.teldomcli = request.POST.get('teldomcli', '').strip()
        cliente.teloficli = request.POST.get('teloficli', '').strip()
        cliente.telcelcli = request.POST.get('telcelcli', '').strip()
        cliente.corelectr = request.POST.get('corelectr', '').strip()
        cliente.ocuclient = request.POST.get('ocuclient', '').strip()

        # Esta es la última definición de admin_cliente en el módulo y, por
        # tanto, la que queda activa al cargar Django.
        es_persona_juridica = cliente.tipo_contribuyente == 'PERSONA JURIDICA'
        campos_actualizar = [
            'dirclient', 'teldomcli', 'teloficli',
            'telcelcli', 'corelectr', 'ocuclient',
        ]

        if es_persona_juridica:
            if 'rep_legal' not in request.POST:
                messages.error(
                    request,
                    'El formulario no envió el campo Representante Legal. '
                    'No se guardaron los cambios.',
                )
                return redirect('admin_cliente', ruc=cliente.ruccedcli)
            cliente.rep_legal = request.POST.get('rep_legal', '').strip()
            campos_actualizar.append('rep_legal')

        cliente.save(update_fields=campos_actualizar)

        if es_persona_juridica:
            cliente.refresh_from_db(fields=['rep_legal'])
            if cliente.rep_legal != request.POST.get('rep_legal', '').strip():
                messages.error(
                    request,
                    'Los datos generales se guardaron, pero Representante Legal no coincide '
                    'con el valor leído nuevamente desde la base de datos. '
                    f'Valor enviado: {request.POST.get("rep_legal", "").strip()!r}; '
                    f'valor leído: {cliente.rep_legal!r}.',
                )
                return redirect('admin_cliente', ruc=cliente.ruccedcli)

        messages.success(
            request,
            'Datos actualizados correctamente.'
            if es_persona_juridica
            else 'Datos básicos del cliente actualizados correctamente.',
        )
        return redirect('admin_cliente', ruc=cliente.ruccedcli)

    usuarios = (
        UsuarioCliente.objects
        .filter(cliente=cliente)
        .select_related('usuario')
        .order_by('usuario__username')
    )

    db_name = str(cliente.ruccedcli).strip()
    db_status = 'No verificada'
    db_error = ''
    conciliacion = {
        'anio': 0,
        'anios': [],
        'meses': [],
        'totales': {
            'ventas': 0,
            'compras': 0,
            'retrenta': 0,
            'retiva': 0,
            'resultado': 0,
            'retenciones': 0,
        },
    }

    # Gestionar verifica la base por RUC; si no existe, la crea e instala
    # el esquema inicial antes de abrir la conexión dinámica de Django.
    try:
        from .services.client_database import ensure_client_database

        _, db_created = ensure_client_database(db_name)
        alias = f'cliente_{db_name}'
        if alias not in connections.databases:
            base = settings.DATABASES['default'].copy()
            base['NAME'] = db_name
            connections.databases[alias] = base
        client_connection = connections[alias]
        client_connection.ensure_connection()
        db_status = 'Conectada'
        if db_created:
            messages.success(
                request,
                f'Base de datos {db_name} creada e inicializada correctamente.',
            )
    except Exception as exc:
        db_status = 'No disponible'
        db_error = f'No se pudo preparar o conectar la base {db_name}: {exc}'

    if db_status == 'Conectada':
        try:
            conciliacion = _admin_conciliacion_cliente(cliente, request.GET.get('anio'))
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception(
                'Error en conciliación del cliente | RUC=%s | anio=%s',
                getattr(cliente, 'ruccedcli', None), request.GET.get('anio'),
            )
            db_error = f'Error consultando datos: {exc}'

    # Los servicios por facturar se consultan en la base central BdTotal.
    # Localizar prefactura por esquema para no asumir que pertenece a public.
    servicios_por_facturar_total = Decimal('0.00')
    ruc_cliente = str(cliente.ruccedcli).strip()
    try:
        # En producción, la conexión default ya apunta a BdTotal (DB_NAME=BdTotal).
        # Reutilizarla evita abrir una segunda sesión PostgreSQL en cada panel de cliente.
        conexion_default = connections['default']
        nombre_bd_default = str(
            conexion_default.settings_dict.get('NAME') or ''
        ).strip().lower()

        if nombre_bd_default == 'bdtotal':
            conexion_bdtotal = conexion_default
        else:
            # Compatibilidad con instalaciones donde la base default sea distinta.
            alias_bdtotal = 'bdtotal_servicios'
            if alias_bdtotal not in connections.databases:
                config_bdtotal = settings.DATABASES['default'].copy()
                config_bdtotal['NAME'] = 'BdTotal'
                connections.databases[alias_bdtotal] = config_bdtotal
            conexion_bdtotal = connections[alias_bdtotal]
            conexion_bdtotal.ensure_connection()
        with conexion_bdtotal.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE lower(table_name) = lower(%s)
                  AND table_type = 'BASE TABLE'
                  AND table_schema NOT IN ('pg_catalog', 'information_schema')
                ORDER BY (table_schema = 'public') DESC, table_schema
                LIMIT 1
                """,
                ['prefactura'],
            )
            tabla_prefactura = cursor.fetchone()
            if not tabla_prefactura:
                raise RuntimeError(
                    f'No existe una tabla prefactura en la base {conexion_bdtotal.settings_dict.get("NAME")}.'
                )
            esquema, nombre_tabla = tabla_prefactura
            quote = conexion_bdtotal.ops.quote_name
            tabla_sql = f'{quote(esquema)}.{quote(nombre_tabla)}'
            cursor.execute(
                f"""
                SELECT COALESCE(SUM(COALESCE(preitefac, 0)), 0)
                FROM {tabla_sql}
                WHERE LPAD(TRIM(COALESCE(ruc::text, '')), 13, '0') =
                      LPAD(%s, 13, '0')
                """,
                [ruc_cliente],
            )
            servicios_por_facturar_total = Decimal(str(cursor.fetchone()[0] or 0))
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception(
            'Error consultando servicios por facturar en BdTotal | RUC=%s',
            ruc_cliente,
        )
        db_error = f'No se pudo consultar servicios por facturar en BdTotal: {exc}'

    # Estado de los documentos legales del cliente.
    # Esta es la definición efectiva de admin_cliente (el archivo conserva
    # definiciones históricas), por lo que el contexto debe construirse aquí.
    from .services.archivos.storage import data_root

    ruc_cliente = str(cliente.ruccedcli).strip()
    documentos_root = data_root() / ruc_cliente / 'documentos'
    ruc_root = documentos_root / 'ruc'
    certificado_ruc_path = ruc_root / 'certificado_ruc.pdf'

    # Compatibilidad con archivos creados con nombres físicos anteriores.
    if not certificado_ruc_path.is_file() and ruc_root.is_dir():
        candidatos = sorted(
            ruc_root.glob('*.pdf'),
            key=lambda ruta: ruta.stat().st_mtime,
            reverse=True,
        )
        certificado_ruc_path = candidatos[0] if candidatos else certificado_ruc_path

    certificado_ruc_exists = certificado_ruc_path.is_file()

    documentos_legales = {}
    for clave, nombre_archivo in {
        'contrato_constitutivo': 'contrato_constitutivo.pdf',
        'nombramiento_rep_legal': 'nombramiento_rep_legal.pdf',
        'nomina_socios': 'nomina_socios.pdf',
    }.items():
        documentos_legales[clave] = (
            documentos_root / 'legales' / nombre_archivo
        ).is_file()

    return render(
        request,
        'admin/cliente.html',
        {
            'cliente': cliente,
            'usuarios': usuarios,
            'db_name': db_name,
            'db_status': db_status,
            'db_error': db_error,
            'servicios_por_facturar_total': servicios_por_facturar_total,
            'conciliacion': conciliacion,
            'certificado_ruc_exists': certificado_ruc_exists,
            'documentos_legales': documentos_legales,
        },
    )


def _conta_sincronizar_compras(usuario, ruc, anio, mes, tipo_comprobante=1):
    """Llama a Conta desde el servidor; el navegador nunca recibe el secreto."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
        'tipo_comprobante': int(tipo_comprobante),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc




def _conta_sincronizar_ventas(usuario, ruc, anio, mes):
    """Inicia en Conta la sincronización de facturas emitidas hacia ventas."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc, 'anio': int(anio), 'mes': int(mes),
    }).encode('utf-8')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/sincronizar',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_sri_status(usuario, job_id):
    """Consulta el estado de un trabajo SRI ya iniciado en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/compras/estado/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='GET',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


def _conta_sri_cancelar(usuario, job_id):
    """Solicita a Conta detener un trabajo SRI."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    req = request.Request(
        f'{base_url}/api/v1/admin/sri/cancelar/{job_id}',
        headers={
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}')


def _conta_chat(usuario, mensaje, conversation_id='admin'):
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({'mensaje': mensaje, 'conversation_id': conversation_id or 'admin'}).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/chat',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=180) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta_sri_cancelar(request):
    """Solicita la cancelación de un trabajo SRI en Conta."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_cancelar(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


@admin_required
def admin_conta_sri_status(request):
    """Endpoint AJAX del panel para consultar trabajos SRI en segundo plano."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    job_id = request.GET.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'error': 'Falta job_id.'}, status=400)
    try:
        resultado = _conta_sri_status(
            usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
            job_id=job_id,
        )
        return JsonResponse(resultado)
    except RuntimeError as exc:
        return JsonResponse({'error': str(exc)}, status=502)


def _conta_recuperar_venta_puntual(usuario, ruc, fecha_factura, numero_factura):
    """Encola la recuperación de una sola factura emitida en Conta."""
    import json
    import os
    from urllib import error, request

    base_url = os.getenv('CONTA_URL', 'http://127.0.0.1:2408').rstrip('/')
    token = os.getenv('CONTA_INTERNAL_TOKEN', '').strip()
    if not token:
        raise RuntimeError('CONTA_INTERNAL_TOKEN no está configurado en TotalCounts.')

    payload = json.dumps({
        'ruc': ruc,
        'fecha_factura': fecha_factura,
        'numero_factura': numero_factura,
    }).encode('utf-8')
    req = request.Request(
        f'{base_url}/api/v1/admin/sri/ventas/recuperar-factura',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-TotalCounts-Internal': token,
            'X-TotalCounts-User': usuario,
        },
        method='POST',
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail', body)
        except json.JSONDecodeError:
            detail = body
        raise RuntimeError(f'Conta respondió HTTP {exc.code}: {detail}') from exc
    except error.URLError as exc:
        raise RuntimeError(f'No se pudo conectar con Conta: {exc.reason}') from exc


@admin_required
def admin_conta(request):
    """Panel de Conta dentro del administrador autenticado de TotalCounts."""
    from datetime import datetime

    clientes = Cliente.objects.filter(activo=True).order_by('nomclient')
    ruc = request.POST.get('ruc', '').strip() if request.method == 'POST' else request.GET.get('ruc', '').strip()
    anio = request.POST.get('anio', '').strip() if request.method == 'POST' else request.GET.get('anio', '').strip()
    mes = request.POST.get('mes', '').strip() if request.method == 'POST' else request.GET.get('mes', '').strip()
    accion = request.POST.get('accion', '').strip() if request.method == 'POST' else request.GET.get('accion', '').strip()

    if not anio:
        anio = str(datetime.now().year)
    if not mes:
        mes = str(datetime.now().month)

    resultado = None
    sri_job = None
    respuesta_ia = None
    error = ''

    if request.method == 'POST' and request.POST.get('accion') == 'chat':
        mensaje = request.POST.get('mensaje', '').strip()
        if not mensaje:
            error = 'Escriba una consulta para Conta.'
        else:
            try:
                respuesta_ia = _conta_chat(
                    usuario=request.session.get(ADMIN_USERNAME_KEY, 'ADMIN'),
                    mensaje=mensaje,
                    conversation_id=request.session.session_key or 'admin',
                )
            except RuntimeError as exc:
                error = str(exc)

    elif request.method == 'POST' and accion == 'recuperar_venta_puntual':
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'El RUC no corresponde a un cliente activo.'
        else:
            try:
                fecha_factura = request.POST.get('fecha_factura', '').strip()
                numero_factura = request.POST.get('numero_factura', '').strip()
                if not fecha_factura:
                    raise ValueError('Selecciona la fecha de la factura.')
                if not numero_factura:
                    raise ValueError('Ingresa el número de factura.')
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                resultado = _conta_recuperar_venta_puntual(
                    usuario=usuario,
                    ruc=str(cliente.ruccedcli).strip(),
                    fecha_factura=fecha_factura,
                    numero_factura=numero_factura,
                )
                sri_job = resultado.get('job_id')
                messages.success(
                    request,
                    f'Recuperación puntual de la factura {numero_factura} enviada al worker SRI.',
                )
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    elif request.method == 'POST' and request.POST.get('accion') in ('sincronizar_compras', 'sincronizar_ventas', 'sincronizar_notas_credito_emitidas', 'sincronizar_notas_credito_recibidas', 'sincronizar_retenciones_recibidas', 'sincronizar_retenciones_emitidas', 'validar_ventas'):
        cliente = clientes.filter(ruccedcli=ruc).first()
        if cliente is None:
            error = 'Seleccione un cliente activo válido.'
        else:
            try:
                usuario = request.session.get(ADMIN_USERNAME_KEY, 'ADMIN')
                if request.POST.get('accion') == 'sincronizar_ventas':
                    resultado = _conta_sincronizar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de ventas emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'validar_ventas':
                    resultado = _conta_validar_ventas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La validación de ventas contra el SRI fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_recibidas':
                    resultado = _conta_sincronizar_notas_credito_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_recibidas':
                    resultado = _conta_sincronizar_retenciones_recibidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones recibidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_notas_credito_emitidas':
                    resultado = _conta_sincronizar_notas_credito_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de notas de crédito emitidas fue iniciada en segundo plano.')
                elif request.POST.get('accion') == 'sincronizar_retenciones_emitidas':
                    resultado = _conta_sincronizar_retenciones_emitidas(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                    )
                    messages.success(request, 'La sincronización de retenciones emitidas fue iniciada en segundo plano.')
                else:
                    resultado = _conta_sincronizar_compras(
                        usuario=usuario,
                        ruc=str(cliente.ruccedcli).strip(),
                        anio=int(anio),
                        mes=int(mes),
                        tipo_comprobante=int(request.POST.get('tipo_comprobante', '1')),
                    )
                    messages.success(request, 'La sincronización de compras fue iniciada en segundo plano.')
                sri_job = resultado.get('job_id')
            except (ValueError, RuntimeError) as exc:
                error = str(exc)

    return render(
        request,
        'admin/conta.html',
        {
            'clientes': clientes,
            'ruc': ruc,
            'anio': anio,
            'mes': mes,
            'accion': accion,
            'fecha_factura': request.POST.get('fecha_factura', '').strip() if request.method == 'POST' else '',
            'numero_factura': request.POST.get('numero_factura', '').strip() if request.method == 'POST' else '',
            'resultado': resultado,
            'sri_job': sri_job,
            'respuesta_ia': respuesta_ia,
            'error': error,
            'admin_nombre': request.session.get(ADMIN_NAME_KEY, ''),
            'admin_usuario': request.session.get(ADMIN_USERNAME_KEY, ''),
        },
    )


@admin_required
def admin_rebefics(request, ruc):
    """Gestiona los archivos APS/REBEFICS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    total_socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).count()
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'rebefics'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
        except (TypeError, ValueError):
            anio = 0

        subido = request.FILES.get('archivo_rebefics')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not subido:
            error = 'Selecciona el archivo APS/REBEFICS.'
        elif not subido.name.lower().endswith(('.zip', '.xml')):
            error = 'Solo se permiten archivos .ZIP o .XML.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            extension = Path(subido.name).suffix.lower()
            # Conservar el nombre original del archivo enviado por el usuario/SRI.
            nombre = Path(subido.name).name.strip()
            if not nombre or nombre in {'.', '..'}:
                error = 'El nombre del archivo no es válido.'
            else:
                carpeta = raiz / str(anio)
                destino = carpeta / nombre
                relativo = (Path(ruc_cliente) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
                existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
                if existente or destino.exists():
                    error = f'Ya existe un archivo con el nombre {nombre} para el año {anio}. Puedes cargar otro anexo usando su nombre original.'
                else:
                    contenido = subido.read()
                    valido = True
                    if extension == '.xml':
                        try:
                            ET.fromstring(contenido)
                        except ET.ParseError:
                            valido = False
                    else:
                        import io
                        import zipfile
                        try:
                            with zipfile.ZipFile(io.BytesIO(contenido)) as paquete:
                                valido = paquete.testzip() is None
                        except zipfile.BadZipFile:
                            valido = False
                    if not valido:
                        error = 'El archivo seleccionado no es un XML válido o un ZIP íntegro.'
                    else:
                        carpeta.mkdir(parents=True, exist_ok=True)
                        destino.write_bytes(contenido)
                        try:
                            Archivo.objects.create(
                                cliente=cliente,
                                tipo=Archivo.Tipo.XML if extension == '.xml' else Archivo.Tipo.DOCUMENTO,
                                nombre_original=nombre,
                                nombre_fisico=nombre,
                                ruta_relativa=relativo,
                                extension=extension,
                                mime_type='application/xml' if extension == '.xml' else 'application/zip',
                                tamano=len(contenido),
                                sha256=hashlib.sha256(contenido).hexdigest(),
                                creado_por=None,
                                activo=True,
                            )
                        except Exception:
                            destino.unlink(missing_ok=True)
                            raise
                        exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for ruta in raiz.glob('*/*') if raiz.is_dir() else []:
        if not ruta.is_file() or not ruta.name.upper().startswith('APS'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        stat = ruta.stat()
        registros.append({
            'nombre': ruta.name, 'anio': anio_archivo, 'tamano': stat.st_size,
            'fecha': datetime.fromtimestamp(stat.st_mtime),
        })

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/rebefics.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_rebefics': error, 'exito_rebefics': exito,
        'total_registros': len(registros), 'total_socios': total_socios,
    })


@admin_required
def admin_rebefics_descargar(request, ruc, anio, nombre):
    """Descarga un archivo APS/REBEFICS usando el año de su carpeta."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if not str(anio).isdigit() or not 2000 <= int(anio) <= 2100:
        raise Http404('Año no válido.')
    if Path(nombre).name != nombre or Path(nombre).suffix.lower() not in ('.xml', '.zip'):
        raise Http404('Archivo APS/REBEFICS no válido.')
    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'rebefics' / str(anio) / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/zip' if ruta.suffix.lower() == '.zip' else 'application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_ats(request, ruc):
    """Carga, lista y descarga los archivos ATS del cliente."""
    import hashlib
    import xml.etree.ElementTree as ET
    from datetime import datetime
    from pathlib import Path
    from .models.archivo import Archivo
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    raiz = data_root() / ruc_cliente / 'anexos' / 'ats'
    error = ''
    exito = ''

    if request.method == 'POST':
        try:
            anio = int(request.POST.get('anio', ''))
            mes = int(request.POST.get('mes', ''))
        except (TypeError, ValueError):
            anio, mes = 0, 0

        subido = request.FILES.get('archivo_ats')
        if not 2000 <= anio <= 2100:
            error = 'Selecciona un año válido.'
        elif not 1 <= mes <= 12:
            error = 'Selecciona un mes válido.'
        elif not subido:
            error = 'Selecciona el archivo XML del ATS.'
        elif not subido.name.lower().endswith('.xml'):
            error = 'Solo se permiten archivos con extensión .xml.'
        elif subido.size > 20 * 1024 * 1024:
            error = 'El archivo no puede superar los 20 MB.'
        else:
            nombre = f'AT-{mes:02d}{anio}.xml'
            carpeta = raiz / str(anio)
            destino = carpeta / nombre
            relativo = (Path(ruc_cliente) / 'anexos' / 'ats' / str(anio) / nombre).as_posix()
            existente = Archivo.objects.filter(ruta_relativa=relativo, activo=True).first()
            if existente or destino.exists():
                error = f'Ya existe un ATS registrado para {mes:02d}/{anio}. Descarga el archivo existente antes de cargar otro.'
            else:
                contenido = subido.read()
                try:
                    ET.fromstring(contenido)
                except ET.ParseError:
                    error = 'El archivo seleccionado no contiene un XML válido o está incompleto.'
                else:
                    carpeta.mkdir(parents=True, exist_ok=True)
                    destino.write_bytes(contenido)
                    try:
                        Archivo.objects.create(
                            cliente=cliente, tipo=Archivo.Tipo.XML,
                            nombre_original=nombre, nombre_fisico=nombre,
                            ruta_relativa=relativo, extension='.xml',
                            mime_type='application/xml', tamano=len(contenido),
                            sha256=hashlib.sha256(contenido).hexdigest(),
                            creado_por=None, activo=True,
                        )
                    except Exception:
                        destino.unlink(missing_ok=True)
                        raise
                    exito = f'El archivo {nombre} se cargó correctamente.'

    registros = []
    anios_disponibles = set()
    for archivo in Archivo.objects.filter(
        cliente=cliente, tipo=Archivo.Tipo.XML, activo=True,
        ruta_relativa__contains='/anexos/ats/'
    ).order_by('-creado_en'):
        ruta = data_root() / Path(archivo.ruta_relativa)
        if not ruta.is_file() or not ruta.name.upper().startswith('AT-'):
            continue
        try:
            anio_archivo = int(ruta.parent.name)
        except ValueError:
            continue
        anios_disponibles.add(anio_archivo)
        registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                          'tamano': archivo.tamano, 'fecha': archivo.creado_en})

    # Incluye XML históricos presentes en disco aunque aún no estén registrados en la tabla.
    if raiz.is_dir():
        for ruta in raiz.glob('*/*.xml'):
            if not ruta.name.upper().startswith('AT-'):
                continue
            try:
                anio_archivo = int(ruta.parent.name)
            except ValueError:
                continue
            if not any(item['nombre'] == ruta.name and item['anio'] == anio_archivo for item in registros):
                stat = ruta.stat()
                registros.append({'nombre': ruta.name, 'anio': anio_archivo,
                                  'tamano': stat.st_size, 'fecha': datetime.fromtimestamp(stat.st_mtime)})
            anios_disponibles.add(anio_archivo)

    registros.sort(key=lambda item: (item['anio'], item['nombre']), reverse=True)
    try:
        anio_filtro = int(request.GET.get('anio', ''))
    except (TypeError, ValueError):
        anio_filtro = 0
    if anio_filtro:
        registros = [item for item in registros if item['anio'] == anio_filtro]

    anio_actual = timezone.localdate().year
    anios_formulario = sorted(anios_disponibles | {anio_actual, anio_actual - 1}, reverse=True)
    return render(request, 'admin/ats.html', {
        'cliente': cliente, 'registros': registros,
        'anios': sorted(anios_disponibles, reverse=True),
        'anios_formulario': anios_formulario, 'anio_filtro': anio_filtro,
        'anio_actual': anio_actual, 'error_ats': error, 'exito_ats': exito,
        'total_registros': len(registros),
    })


@admin_required
def admin_ats_descargar(request, ruc, nombre):
    """Entrega el XML ATS desde la carpeta privada del cliente."""
    from pathlib import Path
    from .services.archivos.storage import data_root

    cliente = get_object_or_404(Cliente, pk=ruc)
    if Path(nombre).name != nombre or not nombre.upper().startswith('AT-') or not nombre.lower().endswith('.xml'):
        raise Http404('Archivo ATS no válido.')
    anio = nombre[-8:-4]
    mes = nombre[3:5]
    if not anio.isdigit() or not mes.isdigit() or not 1 <= int(mes) <= 12:
        raise Http404('Nombre de ATS no válido.')

    relativo = (Path(str(cliente.ruccedcli).strip()) / 'anexos' / 'ats' / anio / nombre).as_posix()
    ruta = data_root() / relativo
    if not ruta.is_file():
        raise Http404('El archivo ATS ya no está disponible.')
    response = FileResponse(ruta.open('rb'), content_type='application/xml')
    response['Content-Disposition'] = f'attachment; filename="{nombre}"'
    return response


@admin_required
def admin_rebefics_socios(request, ruc):
    """Administra la base de datos reutilizable de socios y beneficiarios finales."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    socios = RebeficsSocio.objects.filter(cliente=cliente, activo=True).select_related('relacionado_con')
    editar_id = request.GET.get('editar')
    socio_edicion = get_object_or_404(socios, pk=editar_id) if editar_id else None

    preview_key = f'rebefics_import_preview_{ruc}'
    preview = request.session.get(preview_key)

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')

        if accion == 'importar_previsualizar':
            archivo = request.FILES.get('archivo_aps_importar')
            if not archivo:
                messages.error(request, 'Selecciona un archivo XML APS.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            if archivo.size > MAX_APS_XML_BYTES:
                messages.error(request, 'El XML supera el límite de 20 MB.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            try:
                resultado = parse_aps_xml(archivo.read(), str(cliente.ruccedcli).strip())
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('admin_rebefics_socios', ruc=ruc)
            filas = resultado['rows']
            identificaciones = [fila['identificacion'] for fila in filas]
            existentes = {
                obj.identificacion: obj
                for obj in RebeficsSocio.objects.filter(
                    cliente=cliente, identificacion__in=identificaciones
                ).order_by('id')
            }
            for fila in filas:
                fila['ya_existe'] = fila['identificacion'] in existentes
            request.session[preview_key] = filas
            request.session[f'{preview_key}_meta'] = {
                'anio': resultado['anio'],
                'advertencias': resultado['advertencias'],
                'total': len(filas),
            }
            messages.success(request, f"XML validado. Se encontraron {len(filas)} personas únicas para revisar.")
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_cancelar':
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, 'Se canceló la importación; no se guardaron cambios.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        if accion == 'importar_confirmar':
            filas = request.session.get(preview_key) or []
            if not filas:
                messages.error(request, 'La vista previa expiró. Vuelve a cargar el XML.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            from django.db import transaction
            creados = actualizados = 0
            try:
                with transaction.atomic():
                    for fila in filas:
                        defaults = {
                            campo: fila.get(campo, '')
                            for campo in (
                                'tipo_sujeto', 'tipo_identificacion', 'primer_nombre',
                                'segundo_nombre', 'primer_apellido', 'segundo_apellido',
                                'razon_social', 'nacionalidad', 'pais_residencia_fiscal',
                                'tipo_regimen_fiscal', 'sujeto_extranjero_tipo',
                                'figura_juridica', 'otra_figura_juridica',
                                'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion',
                                'numero_domicilio', 'codigo_postal', 'referencia_direccion',
                                'tipo_relacion_sujeto', 'porcentaje_participacion',
                                'porcentaje_participacion_efectiva', 'observaciones',
                            )
                        }
                        defaults.update({
                            'fecha_nacimiento': fila.get('fecha_nacimiento') or None,
                            'es_sujeto_extranjero': fila.get('es_sujeto_extranjero', False),
                            'ultimo_nivel_cadena': fila.get('ultimo_nivel_cadena', False),
                            'es_beneficiario_final': fila.get('es_beneficiario_final', False),
                            'beneficiario_por_propiedad': fila.get('beneficiario_por_propiedad', False),
                            'beneficiario_por_control': fila.get('beneficiario_por_control', False),
                            'beneficiario_por_administracion': fila.get('beneficiario_por_administracion', False),
                            'activo': True,
                        })
                        socio_existente = RebeficsSocio.objects.filter(
                            cliente=cliente, identificacion=fila['identificacion']
                        ).order_by('id').first()
                        if socio_existente:
                            # Conserva la categoría interna de relación que ya tenga el registro;
                            # el detalle exacto de relaciones APS queda en observaciones.
                            defaults.pop('tipo_relacion_sujeto', None)
                            for campo, valor in defaults.items():
                                setattr(socio_existente, campo, valor)
                            socio_existente.save()
                            actualizados += 1
                        else:
                            RebeficsSocio.objects.create(
                                cliente=cliente,
                                identificacion=fila['identificacion'],
                                **defaults,
                            )
                            creados += 1
            except Exception:
                messages.error(request, 'No se completó la importación porque ocurrió un error al guardar. No se aplicaron cambios.')
                return redirect('admin_rebefics_socios', ruc=ruc)
            request.session.pop(preview_key, None)
            request.session.pop(f'{preview_key}_meta', None)
            messages.success(request, f'Importación completada: {creados} nuevos y {actualizados} actualizados.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        socio_id = request.POST.get('socio_id', '').strip()
        socio = get_object_or_404(RebeficsSocio, pk=socio_id, cliente=cliente) if socio_id else RebeficsSocio(cliente=cliente)

        if accion == 'eliminar':
            socio.activo = False
            socio.save(update_fields=['activo', 'actualizado_en'])
            messages.success(request, 'El registro fue archivado; se conserva para el historial.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        identificacion = request.POST.get('identificacion', '').strip()
        tipo_sujeto = request.POST.get('tipo_sujeto', 'PN')
        tipo_identificacion = request.POST.get('tipo_identificacion', 'CEDULA')
        tipo_relacion = request.POST.get('tipo_relacion_sujeto', 'SOCIO')
        nombre = request.POST.get('primer_nombre', '').strip()
        apellido = request.POST.get('primer_apellido', '').strip()
        razon_social = request.POST.get('razon_social', '').strip()
        if not identificacion or (tipo_sujeto == 'PN' and not (nombre or apellido)) or (tipo_sujeto != 'PN' and not razon_social):
            messages.error(request, 'Completa la identificación y el nombre o razón social según el tipo de sujeto.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        try:
            porcentaje = Decimal(request.POST.get('porcentaje_participacion', '0') or '0')
            porcentaje_efectivo_texto = request.POST.get('porcentaje_participacion_efectiva', '').strip()
            porcentaje_efectivo = Decimal(porcentaje_efectivo_texto) if porcentaje_efectivo_texto else None
            if porcentaje < 0 or porcentaje > 100 or (porcentaje_efectivo is not None and (porcentaje_efectivo < 0 or porcentaje_efectivo > 100)):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, 'Los porcentajes deben ser números entre 0 y 100.')
            return redirect('admin_rebefics_socios', ruc=ruc)

        fecha_nacimiento = None
        fecha_texto = request.POST.get('fecha_nacimiento', '').strip()
        if fecha_texto:
            try:
                fecha_nacimiento = datetime.strptime(fecha_texto, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'La fecha de nacimiento no es válida.')
                return redirect('admin_rebefics_socios', ruc=ruc)

        socio.tipo_sujeto = tipo_sujeto
        socio.tipo_identificacion = tipo_identificacion
        socio.identificacion = identificacion
        for campo in (
            'primer_nombre', 'segundo_nombre', 'primer_apellido', 'segundo_apellido',
            'razon_social', 'nacionalidad', 'pais_residencia_fiscal', 'tipo_regimen_fiscal',
            'sujeto_extranjero_tipo', 'figura_juridica', 'otra_figura_juridica',
            'pais_relacionado_paraiso', 'pais_regimen_fiscal_preferente', 'regimen_fiscal_preferente',
            'estado_jurisdiccion', 'ciudad', 'calle', 'interseccion', 'numero_domicilio',
            'codigo_postal', 'referencia_direccion', 'observaciones',
        ):
            setattr(socio, campo, request.POST.get(campo, '').strip())
        socio.fecha_nacimiento = fecha_nacimiento
        socio.es_sujeto_extranjero = request.POST.get('es_sujeto_extranjero') == 'on'
        socio.ultimo_nivel_cadena = request.POST.get('ultimo_nivel_cadena') == 'on'
        socio.es_parte_relacionada = request.POST.get('es_parte_relacionada') == 'on'
        socio.regimen_paraiso_fiscal = request.POST.get('regimen_paraiso_fiscal') == 'on'
        socio.tipo_relacion_sujeto = tipo_relacion
        socio.porcentaje_participacion = porcentaje
        socio.porcentaje_participacion_efectiva = porcentaje_efectivo
        socio.es_beneficiario_final = request.POST.get('es_beneficiario_final') == 'on'
        socio.beneficiario_por_propiedad = request.POST.get('beneficiario_por_propiedad') == 'on'
        socio.beneficiario_por_control = request.POST.get('beneficiario_por_control') == 'on'
        socio.beneficiario_por_administracion = request.POST.get('beneficiario_por_administracion') == 'on'
        relacionado_id = request.POST.get('relacionado_con', '').strip()
        socio.relacionado_con = socios.filter(pk=relacionado_id).first() if relacionado_id else None
        try:
            socio.save()
        except Exception as exc:
            # Mantener la página funcional y mostrar un error de validación al usuario.
            messages.error(request, 'No se pudo guardar el registro. Verifica que no exista otro registro con la misma identificación y relación.')
            return redirect('admin_rebefics_socios', ruc=ruc)
        messages.success(request, 'Los datos del socio/beneficiario fueron guardados.')
        return redirect('admin_rebefics_socios', ruc=ruc)

    context = {
        'cliente': cliente,
        'socios': socios,
        'socio_edicion': socio_edicion,
        'total_socios': socios.count(),
        'tipos_sujeto': RebeficsSocio.TipoSujeto.choices,
        'tipos_identificacion': RebeficsSocio.TipoIdentificacion.choices,
        'tipos_relacion': RebeficsSocio.TipoRelacion.choices,
        'import_preview': preview,
        'import_preview_meta': request.session.get(f'{preview_key}_meta'),
    }
    return render(request, 'admin/rebefics_socios.html', context)


@admin_required
def admin_requerimientos_contacto(request):
    from django.db.models import Q

    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    tema = request.GET.get('tema', '').strip()
    requerimientos = RequerimientoContacto.objects.all()

    if query:
        requerimientos = requerimientos.filter(
            Q(nombre__icontains=query) |
            Q(email__icontains=query) |
            Q(celular__icontains=query) |
            Q(mensaje__icontains=query)
        )
    if estado:
        requerimientos = requerimientos.filter(estado=estado)
    if tema:
        requerimientos = requerimientos.filter(tema=tema)

    return render(request, 'admin/requerimientos_contacto.html', {
        'requerimientos': requerimientos[:500],
        'query': query,
        'estado': estado,
        'tema': tema,
        'estados': RequerimientoContacto.ESTADOS,
        'temas': RequerimientoContacto.TIPOS,
        'total': RequerimientoContacto.objects.count(),
        'pendientes': RequerimientoContacto.objects.filter(estado='PENDIENTE').count(),
        'seguimiento': RequerimientoContacto.objects.filter(estado='EN_SEGUIMIENTO').count(),
        'resueltos': RequerimientoContacto.objects.filter(estado='RESUELTO').count(),
    })


@admin_required
def admin_requerimiento_contacto_detalle(request, requerimiento_id):
    item = get_object_or_404(RequerimientoContacto, pk=requerimiento_id)

    if request.method == 'POST':
        estado_nuevo = request.POST.get('estado', '').strip()
        nota = request.POST.get('nota', '').strip()
        notas_internas = request.POST.get('notas_internas', '').strip()

        estados_validos = dict(RequerimientoContacto.ESTADOS)
        if estado_nuevo not in estados_validos:
            messages.error(request, 'Selecciona un estado válido.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)
        if len(nota) > 3000 or len(notas_internas) > 5000:
            messages.error(request, 'Las notas superan la longitud permitida.')
            return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

        estado_anterior = item.estado
        item.estado = estado_nuevo
        item.notas_internas = notas_internas
        item.gestionado_por = request.session.get(ADMIN_NAME_KEY, request.session.get(ADMIN_USERNAME_KEY, 'Administración'))
        item.save(update_fields=['estado', 'notas_internas', 'gestionado_por', 'actualizado_en'])

        if estado_anterior != estado_nuevo or nota:
            HistorialRequerimientoContacto.objects.create(
                requerimiento=item,
                estado_anterior=estado_anterior,
                estado_nuevo=estado_nuevo,
                nota=nota,
                usuario=item.gestionado_por,
            )
        messages.success(request, 'La gestión del requerimiento fue guardada.')
        return redirect('admin_requerimiento_contacto_detalle', requerimiento_id=item.pk)

    return render(request, 'admin/requerimiento_contacto_detalle.html', {
        'item': item,
        'estados': RequerimientoContacto.ESTADOS,
        'historial': item.historial.all(),
    })






@admin_required
def admin_cliente_validar_identificacion(request):
    """Comprueba en la base maestra si una cédula o RUC ya está registrado."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)
    identificacion = request.POST.get('ruccedcli', '').strip()
    if not identificacion.isdigit() or len(identificacion) not in (10, 13):
        return JsonResponse({
            'ok': False,
            'error': 'Ingresa una cédula de 10 dígitos o un RUC de 13 dígitos.'
        }, status=400)
    if len(identificacion) == 13 and not identificacion.endswith('001'):
        return JsonResponse({
            'ok': False,
            'error': 'El RUC debe tener 13 dígitos y terminar en 001.'
        }, status=400)
    if Cliente.objects.filter(ruccedcli=identificacion).exists():
        return JsonResponse({
            'ok': False,
            'error': 'Ya existe un cliente registrado con esa cédula o RUC.'
        }, status=409)

    contribuyente = None
    if len(identificacion) == 13:
        try:
            # Consulta directa y parametrizada en la conexión independiente al catastro.
            with connections['catastro'].cursor() as cursor:
                cursor.execute("""
                    SELECT razon_social, direccion_detalle, email, telefono,
                           tipo_contribuyente, clase_contribuyente, actividad_economica
                    FROM public.contribuyentes
                    WHERE numero_ruc = %s
                    LIMIT 1
                """, [identificacion])
                fila = cursor.fetchone()
            if fila:
                # Mostrar una descripción comprensible sin alterar los códigos almacenados en CatastroNacional.
                clases_contribuyente = {
                    'GEN': 'Régimen General',
                    'RMP': 'Régimen RIMPE',
                    'SIM': 'Régimen Simplificado / Otros',
                }
                codigo_clase = str(fila[5] or '').strip().upper()
                contribuyente = {
                    'nomclient': fila[0] or '',
                    'dirclient': fila[1] or '',
                    'corelectr': fila[2] or '',
                    'teldomcli': fila[3] or '',
                    'tipo_contribuyente': fila[4] or '',
                    'clase_contribuyente': clases_contribuyente.get(codigo_clase, codigo_clase),
                    'ocuclient': fila[6] or '',
                }
        except Exception:
            # No bloquear el registro manual si el catastro no responde.
            return JsonResponse({
                'ok': True,
                'catastro_error': 'No se pudo consultar CatastroNacional. Puedes ingresar los datos manualmente.',
                'contribuyente': None,
            })

    return JsonResponse({
        'ok': True,
        'encontrado_catastro': contribuyente is not None,
        'contribuyente': contribuyente,
    })


def _migrar_declaraciones_legacy(ruc, carpeta_tipo):
    """Mueve de forma segura los PDF de declaraciones desde anexos a documentos."""
    import hashlib
    import logging
    import re
    import shutil
    from pathlib import Path
    from .services.archivos.storage import data_root

    logger = logging.getLogger(__name__)

    raiz_cliente = data_root() / str(ruc).strip()
    origen_raiz = raiz_cliente / 'anexos' / carpeta_tipo
    destino_raiz = raiz_cliente / 'documentos' / carpeta_tipo
    if not origen_raiz.is_dir():
        return 0

    movidos = 0

    def huella(ruta):
        digest = hashlib.sha256()
        with ruta.open('rb') as stream:
            for bloque in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(bloque)
        return digest.hexdigest()

    # Solo migramos PDFs guardados dentro de un directorio de año fiscal.
    for origen in origen_raiz.rglob('*.pdf'):
        if not origen.is_file():
            continue
        try:
            relativo = origen.relative_to(origen_raiz)
        except ValueError:
            continue
        if not relativo.parts or not re.fullmatch(r'20\d{2}', relativo.parts[0]):
            continue

        destino = destino_raiz / relativo
        try:
            destino.parent.mkdir(parents=True, exist_ok=True)
            if destino.exists():
                try:
                    iguales = huella(origen) == huella(destino)
                except OSError:
                    iguales = False
                if iguales:
                    origen.unlink(missing_ok=True)
                    movidos += 1
                    continue

                # Si ambos archivos tienen nombre igual pero contenido distinto,
                # conservamos los dos sin sobrescribir ninguna declaración.
                sufijo = huella(origen)[:10]
                destino = destino.with_name(f'{destino.stem}_migrado_{sufijo}{destino.suffix}')
                if destino.exists():
                    if huella(origen) == huella(destino):
                        origen.unlink(missing_ok=True)
                        movidos += 1
                        continue
                    destino = destino.with_name(
                        f'{destino.stem}_{datetime.now().strftime("%Y%m%d%H%M%S%f")}{destino.suffix}'
                    )

            shutil.move(str(origen), str(destino))
            movidos += 1
        except (OSError, ValueError):
            logger.exception(
                'No se pudo migrar una declaración del cliente | ruc=%s | archivo=%s',
                ruc, origen,
            )

    if movidos:
        logger.info(
            'Declaraciones migradas de anexos a documentos | ruc=%s | carpeta=%s | cantidad=%s',
            ruc, carpeta_tipo, movidos,
        )
    return movidos


def _admin_declaraciones_contexto(request, ruc, tipo, plantilla):
    """Lista las declaraciones archivadas para un cliente y año fiscal."""
    import logging
    from django.urls import reverse
    from django.utils import timezone
    from .services.archivos.storage import data_root

    logger = logging.getLogger(__name__)
    cliente = get_object_or_404(Cliente, pk=ruc)
    anio_actual = timezone.localdate().year
    anio_predeterminado = anio_actual if tipo == 'iva' else anio_actual - 1
    anio_maximo = anio_actual if tipo == 'iva' else anio_actual - 1
    try:
        anio = int(request.GET.get('anio', anio_predeterminado))
    except (TypeError, ValueError):
        anio = anio_predeterminado
    if anio < 2011 or anio > anio_maximo:
        anio = anio_predeterminado

    carpeta_tipo = 'declaraciones_iva' if tipo == 'iva' else 'declaraciones_renta'
    ruc_cliente = str(cliente.ruccedcli).strip()
    # Migra de forma segura archivos que hayan quedado bajo anexos en despliegues previos.
    _migrar_declaraciones_legacy(ruc_cliente, carpeta_tipo)

    raiz_cliente = (data_root() / ruc_cliente / 'documentos').resolve()
    raiz = raiz_cliente / carpeta_tipo
    carpeta_anio = raiz / str(anio)
    meses_nombres = {
        '00': 'General / Sin período identificado',
        '01': 'Enero', '02': 'Febrero', '03': 'Marzo',
        '04': 'Abril', '05': 'Mayo', '06': 'Junio',
        '07': 'Julio', '08': 'Agosto', '09': 'Septiembre',
        '10': 'Octubre', '11': 'Noviembre', '12': 'Diciembre',
        'S1': 'Primer semestre', 'S2': 'Segundo semestre',
    }
    archivos = []
    total_archivos_encontrados = 0
    pdf_candidatos = 0
    pdf_invalidos = 0
    directorio_existe = carpeta_anio.is_dir()

    # Enumerar todos los archivos y comprobar la extensión sin distinguir mayúsculas.
    # Así también se encuentran .PDF y PDF que estén directamente bajo el año.
    if directorio_existe:
        for ruta in sorted(carpeta_anio.rglob('*'), key=lambda item: str(item).lower()):
            if not ruta.is_file():
                continue
            total_archivos_encontrados += 1
            if ruta.suffix.lower() != '.pdf':
                continue
            pdf_candidatos += 1
            try:
                # La especificación PDF permite que el marcador aparezca dentro de
                # los primeros 1024 bytes; no exigimos que esté en offset cero.
                with ruta.open('rb') as documento:
                    cabecera = documento.read(1024)
                if b'%PDF-' not in cabecera:
                    pdf_invalidos += 1
                    continue

                relativa = ruta.relative_to(carpeta_anio)
                partes = relativa.parts
                mes = '00'
                if partes and partes[0] in meses_nombres and partes[0] != '00':
                    mes = partes[0]

                stat = ruta.stat()
                url = reverse('admin_declaracion_descargar', kwargs={
                    'ruc': ruc_cliente,
                    'tipo': tipo,
                    'anio': anio,
                    'mes': mes,
                    'nombre': ruta.name,
                })
            except (OSError, ValueError):
                logger.exception(
                    'No se pudo leer una declaración guardada | ruc=%s | tipo=%s | archivo=%s',
                    ruc_cliente, tipo, ruta,
                )
                continue

            archivos.append({
                'nombre': ruta.name,
                'mes': mes,
                'mes_nombre': meses_nombres.get(mes, 'General / Sin período identificado'),
                'tamano': (
                    f'{stat.st_size / 1024:.1f} KB'
                    if stat.st_size < 1024 * 1024
                    else f'{stat.st_size / (1024 * 1024):.2f} MB'
                ),
                'fecha': datetime.fromtimestamp(stat.st_mtime),
                'url': url,
            })

    archivos.sort(key=lambda item: (item['mes'], item['nombre'].lower()), reverse=True)
    if not archivos:
        logger.warning(
            'DECLARACIONES | página sin PDF | ruc=%s | tipo=%s | año=%s | ruta=%s | existe=%s | archivos=%s | pdf=%s | pdf_invalidos=%s',
            ruc_cliente, tipo, anio, carpeta_anio, directorio_existe,
            total_archivos_encontrados, pdf_candidatos, pdf_invalidos,
        )

    return render(request, plantilla, {
        'cliente': cliente,
        'tipo_declaracion': tipo,
        'titulo_declaracion': 'Declaraciones IVA' if tipo == 'iva' else 'Declaraciones Renta',
        'anio': anio,
        'anios': (
            list(range(anio_maximo, anio_maximo - 10, -1))
            if tipo == 'renta'
            else list(range(anio_maximo, anio_maximo - 8, -1))
        ),
        'archivos': archivos,
        'total_archivos': len(archivos),
        'diagnostico_ruta': str(carpeta_anio),
        'diagnostico_directorio_existe': directorio_existe,
        'diagnostico_archivos': total_archivos_encontrados,
        'diagnostico_pdfs': pdf_candidatos,
        'diagnostico_pdf_invalidos': pdf_invalidos,
    })


@admin_required
def admin_declaraciones_iva(request, ruc):
    """Página de declaraciones mensuales de IVA de un cliente."""
    return _admin_declaraciones_contexto(request, ruc, 'iva', 'admin/declaracionesiva.html')


@admin_required
def admin_declaraciones_renta(request, ruc):
    """Página de declaraciones anuales de Impuesto a la Renta de un cliente."""
    return _admin_declaraciones_contexto(request, ruc, 'renta', 'admin/declaracionesrenta.html')


@admin_required
def admin_declaracion_descargar(request, ruc, tipo, anio, mes, nombre):
    """Entrega un PDF de declaración del cliente, aunque tenga subcarpetas internas."""
    import logging
    from pathlib import Path
    from django.http import FileResponse, Http404
    from .services.archivos.storage import data_root

    logger = logging.getLogger(__name__)

    if tipo not in {'iva', 'renta'} or anio < 2011 or anio > 2100:
        raise Http404('Declaración no válida.')
    if mes not in {'00', '01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12', 'S1', 'S2'}:
        raise Http404('Período no válido.')
    if Path(nombre).name != nombre or not nombre.lower().endswith('.pdf'):
        raise Http404('Nombre de archivo no válido.')

    cliente = get_object_or_404(Cliente, pk=ruc)
    carpeta_tipo = 'declaraciones_iva' if tipo == 'iva' else 'declaraciones_renta'
    carpeta_anio = (
        data_root()
        / str(cliente.ruccedcli).strip()
        / 'documentos'
        / carpeta_tipo
        / str(anio)
    ).resolve()

    if not carpeta_anio.is_dir():
        logger.warning(
            'Descarga de declaración: no existe la carpeta del año | ruc=%s | tipo=%s | año=%s | ruta=%s',
            cliente.ruccedcli, tipo, anio, carpeta_anio,
        )
        raise Http404('No existe la carpeta de declaraciones de este período.')

    # La tabla puede listar archivos ubicados directamente en el año o dentro
    # de carpetas mensuales/subcarpetas. Buscamos el nombre exacto bajo ese año.
    # Se valida además que el archivo pertenezca al mes seleccionado en el enlace.
    candidatos = []
    for ruta in carpeta_anio.rglob(nombre):
        try:
            ruta_real = ruta.resolve()
            relativo = ruta_real.relative_to(carpeta_anio)
        except (OSError, ValueError):
            continue

        if not ruta_real.is_file() or carpeta_anio not in ruta_real.parents:
            continue

        partes = relativo.parts
        mes_en_ruta = partes[0] if len(partes) >= 2 else '00'
        if mes != '00' and mes_en_ruta != mes:
            continue
        candidatos.append(ruta_real)

    destino = None
    for candidato in candidatos:
        try:
            with candidato.open('rb') as documento:
                # Misma validación de PDF usada por el listado.
                cabecera = documento.read(1024)
            if b'%PDF-' in cabecera:
                destino = candidato
                break
        except OSError:
            logger.exception(
                'No se pudo leer el PDF de declaración | ruc=%s | archivo=%s',
                cliente.ruccedcli, candidato,
            )

    if destino is None:
        logger.warning(
            'Descarga de declaración: archivo no encontrado o PDF inválido | ruc=%s | tipo=%s | año=%s | mes=%s | nombre=%s | carpeta=%s | candidatos=%s',
            cliente.ruccedcli, tipo, anio, mes, nombre, carpeta_anio, len(candidatos),
        )
        raise Http404('No se encontró el PDF de declaración solicitado. Actualiza la lista y vuelve a intentarlo.')

    respuesta = FileResponse(destino.open('rb'), content_type='application/pdf')
    respuesta['Content-Disposition'] = f'inline; filename="{nombre}"'
    return respuesta


@admin_required
def admin_enviar_declaraciones_correo(request, ruc, tipo):
    """Envía por correo las últimas declaraciones PDF ya archivadas del cliente."""
    import logging
    import re
    from pathlib import Path
    from django.core.mail import EmailMessage
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    from django.http import JsonResponse
    from .services.archivos.storage import data_root

    logger = logging.getLogger(__name__)

    if request.method != 'POST':
        return JsonResponse({'ok': False, 'mensaje': 'Método no permitido.'}, status=405)
    if tipo not in {'iva', 'renta'}:
        return JsonResponse({'ok': False, 'mensaje': 'Tipo de declaración no válido.'}, status=404)

    cliente = get_object_or_404(Cliente, pk=ruc)
    ruc_cliente = str(cliente.ruccedcli).strip()
    try:
        anio_corte = int(request.POST.get('anio', ''))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'mensaje': 'Selecciona un año fiscal válido.'}, status=400)

    if anio_corte < 2011 or anio_corte > datetime.now().year:
        return JsonResponse({'ok': False, 'mensaje': 'El año fiscal seleccionado no es válido.'}, status=400)

    try:
        cantidad = int(request.POST.get('cantidad', ''))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'mensaje': 'Selecciona la cantidad de declaraciones que deseas enviar.'}, status=400)

    cantidades_permitidas = {3, 6, 9} if tipo == 'iva' else {1, 2, 3}
    if cantidad not in cantidades_permitidas:
        opciones = '3, 6 o 9' if tipo == 'iva' else '1, 2 o 3'
        return JsonResponse({
            'ok': False,
            'mensaje': f'La cantidad permitida para declaraciones de {"IVA" if tipo == "iva" else "Renta"} es {opciones}.',
        }, status=400)

    destinatario = str(request.POST.get('destinatario', '') or cliente.corelectr or '').strip()
    try:
        validate_email(destinatario)
    except ValidationError:
        return JsonResponse({
            'ok': False,
            'mensaje': 'El cliente no tiene un correo válido. Corrige el correo en el formulario antes de enviar.',
        }, status=400)

    carpeta_tipo = 'declaraciones_iva' if tipo == 'iva' else 'declaraciones_renta'
    try:
        _migrar_declaraciones_legacy(ruc_cliente, carpeta_tipo)
        raiz = (data_root() / ruc_cliente / 'documentos' / carpeta_tipo).resolve()
    except Exception as exc:
        logger.exception(
            'No se pudo preparar el envío de declaraciones | ruc=%s | tipo=%s',
            ruc_cliente, tipo,
        )
        return JsonResponse({
            'ok': False,
            'mensaje': f'No se pudo acceder a los documentos del cliente: {exc}',
        }, status=500)

    meses = {
        '01': 'Enero', '02': 'Febrero', '03': 'Marzo',
        '04': 'Abril', '05': 'Mayo', '06': 'Junio',
        '07': 'Julio', '08': 'Agosto', '09': 'Septiembre',
        '10': 'Octubre', '11': 'Noviembre', '12': 'Diciembre',
        'S1': 'Primer semestre', 'S2': 'Segundo semestre',
    }
    disponibles = []
    if raiz.is_dir():
        for archivo in raiz.rglob('*'):
            if not archivo.is_file() or archivo.suffix.lower() != '.pdf':
                continue
            try:
                relativa = archivo.relative_to(raiz)
                partes = relativa.parts
                if not partes or not re.fullmatch(r'20\d{2}', partes[0]):
                    continue
                anio_archivo = int(partes[0])
                if anio_archivo > anio_corte:
                    continue

                mes = '00'
                if len(partes) >= 3:
                    if partes[1] in {'S1', 'S2'}:
                        mes = partes[1]
                    elif partes[1].isdigit():
                        posible_mes = partes[1].zfill(2)
                        if posible_mes in meses:
                            mes = posible_mes

                with archivo.open('rb') as pdf:
                    cabecera = pdf.read(1024)
                if b'%PDF-' not in cabecera:
                    continue

                stat = archivo.stat()
                disponibles.append({
                    'ruta': archivo,
                    'nombre': archivo.name,
                    'anio': anio_archivo,
                    'mes': mes,
                    'tamano': stat.st_size,
                    'modificado': stat.st_mtime,
                })
            except (OSError, ValueError):
                logger.exception(
                    'No se pudo inspeccionar un PDF para envío | ruc=%s | archivo=%s',
                    ruc_cliente, archivo,
                )

    # Más recientes primero. En IVA se ordena por año/mes y luego por fecha de
    # modificación para distinguir rectificatorias del mismo período.
    orden_periodo = {
        'S1': 13, 'S2': 14,
        **{f'{numero:02d}': numero for numero in range(1, 13)},
        '00': 0,
    }
    disponibles.sort(
        key=lambda item: (
            item['anio'], orden_periodo.get(item['mes'], 0),
            item['modificado'], item['nombre'].lower(),
        ),
        reverse=True,
    )

    if len(disponibles) < cantidad:
        return JsonResponse({
            'ok': False,
            'mensaje': (
                f'Solicitaste {cantidad} declaración(es), pero solo hay {len(disponibles)} PDF válido(s) '
                f'hasta el año {anio_corte}. No se envió el correo.'
            ),
            'disponibles': len(disponibles),
        }, status=400)

    seleccionados = disponibles[:cantidad]
    total_bytes = sum(item['tamano'] for item in seleccionados)
    # 18 MiB de adjuntos deja margen para la codificación MIME del correo.
    limite_bytes = 18 * 1024 * 1024
    if total_bytes > limite_bytes:
        return JsonResponse({
            'ok': False,
            'mensaje': (
                f'Los {cantidad} documentos pesan {total_bytes / (1024 * 1024):.1f} MB en total. '
                'Superan el límite seguro de 18 MB para este envío. Selecciona una cantidad menor.'
            ),
            'tamano_mb': round(total_bytes / (1024 * 1024), 1),
        }, status=413)

    if tipo == 'iva':
        etiqueta = 'declaraciones de IVA'
        asunto = f'Envío de declaraciones de IVA - {cliente.nomclient} - {ruc_cliente}'
    else:
        etiqueta = 'declaraciones del Impuesto a la Renta'
        asunto = f'Envío de declaraciones de Impuesto a la Renta - {cliente.nomclient} - {ruc_cliente}'

    lineas_periodos = []
    for item in seleccionados:
        if tipo == 'iva':
            periodo = meses.get(item['mes'], 'Período general')
            lineas_periodos.append(f"- {periodo} {item['anio']} — {item['nombre']}")
        else:
            lineas_periodos.append(f"- Ejercicio fiscal {item['anio']} — {item['nombre']}")

    cuerpo = (
        f"Estimado/a {cliente.nomclient},\n\n"
        f"Adjuntamos las últimas {cantidad} {etiqueta} registradas hasta el año fiscal {anio_corte}.\n\n"
        "Documentos incluidos:\n"
        + "\n".join(lineas_periodos)
        + "\n\n"
        "Este mensaje fue enviado desde la plataforma TotalCounts.\n"
    )

    correo = EmailMessage(
        subject=asunto,
        body=cuerpo,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[destinatario],
    )
    try:
        for item in seleccionados:
            if tipo == 'iva':
                nombre_adjunto = f"IVA_{item['anio']}_{item['mes']}_{item['nombre']}"
            else:
                nombre_adjunto = f"RENTA_{item['anio']}_{item['nombre']}"
            correo.attach(nombre_adjunto, item['ruta'].read_bytes(), 'application/pdf')
        enviado = correo.send(fail_silently=False)
        if not enviado:
            raise RuntimeError('El servidor de correo no confirmó el envío.')
    except Exception as exc:
        logger.exception(
            'Falló el envío de declaraciones por correo | ruc=%s | tipo=%s | cantidad=%s',
            ruc_cliente, tipo, cantidad,
        )
        return JsonResponse({
            'ok': False,
            'mensaje': f'No se pudo enviar el correo. Verifica la configuración SMTP. Detalle: {exc}',
        }, status=502)

    logger.info(
        'Declaraciones enviadas por correo | ruc=%s | tipo=%s | destinatario=%s | cantidad=%s | anio_corte=%s | bytes=%s',
        ruc_cliente, tipo, destinatario, len(seleccionados), anio_corte, total_bytes,
    )
    return JsonResponse({
        'ok': True,
        'mensaje': f'Se enviaron {len(seleccionados)} PDF a {destinatario}.',
        'destinatario': destinatario,
        'cantidad': len(seleccionados),
        'archivos': [item['nombre'] for item in seleccionados],
        'tamano_mb': round(total_bytes / (1024 * 1024), 2),
    })


@admin_required
def admin_decimo_tercero(request, ruc):
    """Prepara la revisión del Décimo Tercero general o doméstico."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    modalidad = "DOMESTICA" if (request.POST.get("modalidad") or request.GET.get("modalidad")) == "domestica" or (request.POST.get("modalidad") or request.GET.get("modalidad")) == "DOMESTICA" else "GENERAL"
    es_domestica = modalidad == "DOMESTICA"
    carpeta_modalidad = "XIII_DOMESTICA" if es_domestica else "XIII"
    anio_actual = timezone.localdate().year
    anios_formulario = list(range(anio_actual - 5, anio_actual + 2))
    try:
        anio_seleccionado = int(request.POST.get('anio') if request.method == 'POST' else request.GET.get('anio', anio_actual))
    except (TypeError, ValueError):
        anio_seleccionado = anio_actual
    if anio_seleccionado not in anios_formulario:
        anio_seleccionado = anio_actual

    from .models.iess_decimo_tercero_job import IessDecimoTerceroJob
    iess_job = IessDecimoTerceroJob.objects.filter(
        cliente=cliente, anio=anio_seleccionado, modalidad=modalidad
    ).first()

    from .services.archivos.storage import data_root
    import json
    carpeta_resultados = (
        data_root() / str(cliente.ruccedcli).strip()
        / 'laboral' / carpeta_modalidad / str(anio_seleccionado)
    )
    resultado_path = (
        carpeta_resultados / f'resultado_iess_xiii_{modalidad.lower()}_{iess_job.pk}.json'
        if iess_job else None
    )
    manual_resultado_path = carpeta_resultados / f'resultado_manual_xiii_{modalidad.lower()}_{anio_seleccionado}.json'

    # Automático y manual comparten la misma pantalla de revisión. Si existen
    # ambos resultados, se presenta el último que fue procesado o actualizado.
    candidatos_resultado = []
    if (
        resultado_path
        and iess_job.estado == IessDecimoTerceroJob.Estado.COMPLETADO
        and resultado_path.is_file()
    ):
        candidatos_resultado.append(resultado_path)
    if manual_resultado_path.is_file():
        candidatos_resultado.append(manual_resultado_path)

    resultado_origen_path = (
        max(candidatos_resultado, key=lambda path: path.stat().st_mtime_ns)
        if candidatos_resultado else None
    )
    resultado_xiii = {}
    if resultado_origen_path:
        try:
            resultado_xiii = json.loads(resultado_origen_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            resultado_xiii = {}
            resultado_origen_path = None
    manual_resultado = (
        resultado_xiii
        if resultado_origen_path == manual_resultado_path
        else {}
    )
    error_xiii = ''
    exito_xiii = ''
    excluidos = []

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_credenciales_iess':
        nuevo_usuario = request.POST.get('cediess', '').strip()
        nueva_clave = request.POST.get('clave_iess', '')
        if not nuevo_usuario:
            error_xiii = 'El usuario IESS es obligatorio.'
        elif not nueva_clave.strip() and not str(
            (cliente.iessdomestica if es_domestica else cliente.claveiess) or ''
        ).strip():
            error_xiii = 'No existe una contraseña registrada. Ingresa la nueva contraseña para esta modalidad.'
        elif len(nuevo_usuario) > 150 or len(nueva_clave) > 255:
            error_xiii = 'El usuario o la contraseña exceden la longitud permitida.'
        else:
            cliente.cediess = nuevo_usuario
            campos_actualizados = ['cediess']
            if nueva_clave.strip():
                campo_clave = 'iessdomestica' if es_domestica else 'claveiess'
                setattr(cliente, campo_clave, nueva_clave)
                campos_actualizados.append(campo_clave)
            cliente.save(update_fields=campos_actualizados)
            messages.success(
                request,
                'Credenciales IESS actualizadas. Ya puedes volver a ejecutar la consulta.'
            )
            return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')

    if request.method == 'POST' and request.POST.get('accion') == 'reenviar_pdf_cliente':
        try:
            pdfs_ministerio = sorted(
                (
                    item for item in carpeta_resultados.glob('R.U.C._*.pdf')
                    if item.is_file()
                ),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            if not pdfs_ministerio:
                raise ValueError('No existe un PDF del Ministerio guardado para este año y modalidad.')
            pdf_guardado_path = pdfs_ministerio[0]
            destinatario = (cliente.corelectr or '').strip().lower()
            try:
                validate_email(destinatario)
            except ValidationError:
                raise ValueError('El cliente no tiene un correo electrónico válido registrado.')
            asunto = 'Formulario de Decimo Tercera Remuneración'
            cuerpo_texto = (
                f"Estimado/a {cliente.nomclient or 'cliente'},\n\n"
                "Adjuntamos nuevamente el formulario de Decimos Tercera Remuneración.\n\n"
                "Saludos cordiales,\nTotalCounts"
            )
            nombre_cliente = escape(cliente.nomclient or 'cliente')
            html = (
                '<div style="font-family:Arial,sans-serif;max-width:680px;margin:auto;color:#263238;background:#fff">'
                '<div style="padding:25px;text-align:center">'
                '<img src="https://www.totalcounts.com.ec/static/images/logosvg.svg" '
                'alt="TotalCounts" width="190" style="max-width:100%;height:auto">'
                '</div>'
                '<div style="padding:30px">'
                '<div style="color:#bd1020;font-weight:bold">COMUNICACIÓN A CLIENTES</div>'
                '<h1 style="font-size:24px;line-height:1.3">Formulario de Decimo Tercera Remuneración</h1>'
                f'<p style="font-size:15px;line-height:1.75">Estimado/a {nombre_cliente},</p>'
                '<p style="font-size:15px;line-height:1.75">Adjuntamos nuevamente el formulario de Decimos Tercera Remuneración.</p>'
                '</div>'
                '<div style="padding:18px;text-align:center;color:#718096;font-size:12px">'
                'TotalCounts · Cuentas con nosotros</div></div>'
            )
            correo = EmailMultiAlternatives(
                subject=asunto,
                body=cuerpo_texto,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[destinatario],
            )
            correo.attach_alternative(html, 'text/html')
            correo.attach(
                pdf_guardado_path.name,
                pdf_guardado_path.read_bytes(),
                'application/pdf',
            )
            enviado = correo.send(fail_silently=False)
            if not enviado:
                raise RuntimeError('El servidor de correo no confirmó el envío.')
            messages.success(request, f'Formulario reenviado correctamente a {destinatario}.')
        except Exception as exc:
            messages.error(request, f'No se pudo reenviar el formulario: {exc}')
        return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')

    if request.method == 'POST' and request.POST.get('accion') == 'subir_documentos':
        from .services.archivos.storage import data_root
        carpeta_documentos = (
            data_root() / str(cliente.ruccedcli).strip()
            / 'laboral' / carpeta_modalidad / str(anio_seleccionado)
        )
        documentos_subidos = [
            ('pdf_ministerio', 'ministerio', {'.pdf'}, 'PDF del Ministerio de Trabajo'),
            ('constancia_correo', 'constancia_correo', {'.pdf', '.png', '.jpg', '.jpeg'}, 'Constancia del correo electrónico'),
        ]
        pendientes = []
        pdf_guardado_path = None
        try:
            for campo, nombre_base, extensiones, etiqueta in documentos_subidos:
                archivo = request.FILES.get(campo)
                if not archivo:
                    continue
                extension = Path(archivo.name).suffix.lower()
                if extension not in extensiones:
                    permitidas = ', '.join(sorted(extensiones))
                    raise ValueError(f'{etiqueta}: formato no permitido. Usa {permitidas}.')
                if archivo.size <= 0:
                    raise ValueError(f'{etiqueta}: el archivo está vacío.')
                if archivo.size > 15 * 1024 * 1024:
                    raise ValueError(f'{etiqueta}: el tamaño máximo permitido es 15 MB.')
                if extension == '.pdf':
                    contenido = archivo.read()
                    archivo.seek(0)
                    if not contenido.startswith(b'%PDF-'):
                        raise ValueError(f'{etiqueta}: el archivo no parece ser un PDF válido.')
                pendientes.append((archivo, nombre_base, extension, etiqueta))
            if not pendientes:
                raise ValueError('Selecciona al menos uno de los documentos para cargar.')
            carpeta_documentos.mkdir(parents=True, exist_ok=True)
            for archivo, nombre_base, extension, etiqueta in pendientes:
                if nombre_base == 'constancia_correo':
                    for anterior in carpeta_documentos.glob('constancia_correo.*'):
                        if anterior.is_file():
                            anterior.unlink()
                    nombre = nombre_base + extension
                else:
                    # Conserva el nombre original del formulario emitido por el
                    # Ministerio (incluye RUC y número de formulario).
                    nombre = Path(archivo.name.replace('\\\\', '/')).name
                    if not nombre or nombre in {'.', '..'}:
                        raise ValueError('El nombre del PDF del Ministerio no es válido.')
                ruta_guardada = carpeta_documentos / nombre
                ruta_guardada.write_bytes(archivo.read())
                if nombre_base == 'ministerio':
                    pdf_guardado_path = ruta_guardada

            if pdf_guardado_path and request.POST.get('enviar_pdf_cliente') == 'si':
                destinatario = (cliente.corelectr or '').strip().lower()
                try:
                    validate_email(destinatario)
                except ValidationError:
                    messages.error(
                        request,
                        'El PDF se guardó, pero no se envió porque el cliente no tiene un correo electrónico válido registrado.',
                    )
                else:
                    asunto = 'Formulario de Decimo Tercera Remuneración'
                    cuerpo_texto = (
                        f"Estimado/a {cliente.nomclient or 'cliente'},\n\n"
                        "Adjuntamos el formulario de Decimos Tercera Remuneración.\n\n"
                        "Saludos cordiales,\nTotalCounts"
                    )
                    nombre_cliente = escape(cliente.nomclient or 'cliente')
                    html = (
                        '<div style="font-family:Arial,sans-serif;max-width:680px;margin:auto;color:#263238;background:#fff">'
                        '<div style="padding:25px;text-align:center">'
                        '<img src="https://www.totalcounts.com.ec/static/images/logosvg.svg" '
                        'alt="TotalCounts" width="190" style="max-width:100%;height:auto">'
                        '</div>'
                        '<div style="padding:30px">'
                        '<div style="color:#bd1020;font-weight:bold">COMUNICACIÓN A CLIENTES</div>'
                        '<h1 style="font-size:24px;line-height:1.3">Formulario de Decimo Tercera Remuneración</h1>'
                        f'<p style="font-size:15px;line-height:1.75">Estimado/a {nombre_cliente},</p>'
                        '<p style="font-size:15px;line-height:1.75">Adjuntamos el formulario de Decimos Tercera Remuneración.</p>'
                        '</div>'
                        '<div style="padding:18px;text-align:center;color:#718096;font-size:12px">'
                        'TotalCounts · Cuentas con nosotros</div></div>'
                    )
                    try:
                        correo = EmailMultiAlternatives(
                            subject=asunto,
                            body=cuerpo_texto,
                            from_email=settings.DEFAULT_FROM_EMAIL,
                            to=[destinatario],
                        )
                        correo.attach_alternative(html, 'text/html')
                        correo.attach(
                            pdf_guardado_path.name,
                            pdf_guardado_path.read_bytes(),
                            'application/pdf',
                        )
                        enviado = correo.send(fail_silently=False)
                        if not enviado:
                            raise RuntimeError('El servidor de correo no confirmó el envío.')
                        messages.success(
                            request,
                            f'PDF guardado y enviado correctamente a {destinatario}.',
                        )
                    except Exception as exc:
                        messages.error(
                            request,
                            f'El PDF se guardó, pero no se pudo enviar al cliente: {exc}',
                        )
            else:
                messages.success(
                    request,
                    'Documentos del Ministerio de Trabajo y constancia de correo guardados correctamente.',
                )
            return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')
        except Exception as exc:
            error_xiii = str(exc)

    # La ruta elegida identifica el resultado activo para guardar la revisión.

    if request.method == 'POST' and request.POST.get('accion') == 'guardar_revision_xiii':
        # Guardar sobre el mismo origen que se está mostrando, sea automático o manual.
        resultado_edicion_path = resultado_origen_path
        try:
            if not resultado_edicion_path.is_file():
                raise ValueError('No existe un resultado procesado para editar.')
            resultado_edicion = json.loads(resultado_edicion_path.read_text(encoding='utf-8'))
            filas_edicion = resultado_edicion.get('filas', [])
            for indice, fila in enumerate(filas_edicion):
                prefijo = f'fila_{indice}_'
                fila[1] = request.POST.get(prefijo + 'nombres', fila[1]).strip()
                fila[2] = request.POST.get(prefijo + 'apellidos', fila[2]).strip()
                sexo = request.POST.get(prefijo + 'sexo', fila[3]).strip().upper()
                if sexo not in {'', 'M', 'F'}:
                    raise ValueError(f'Fila {indice + 1}: el sexo debe ser M, F o quedar vacío.')
                fila[3] = sexo
                fila[4] = request.POST.get(prefijo + 'ocupacion', fila[4]).strip()
                for campo, etiqueta in ((5, 'total ganado'), (6, 'días laborados'), (9, 'horas semanales')):
                    valor = request.POST.get(prefijo + str(campo), fila[campo]).strip().replace(',', '.')
                    if valor:
                        try:
                            numero = Decimal(valor)
                            if not numero.is_finite() or numero < 0:
                                raise InvalidOperation
                        except (InvalidOperation, ValueError):
                            raise ValueError(f'Fila {indice + 1}: {etiqueta} debe ser un número válido no negativo.')
                    fila[campo] = valor
                deposito = request.POST.get(prefijo + 'deposito', fila[7]).strip().upper()
                if deposito and deposito not in {'P', 'A', 'RP', 'RA'}:
                    raise ValueError(f'Fila {indice + 1}: tipo de depósito no válido.')
                fila[7] = deposito
                for campo in (8, 12):
                    valor = request.POST.get(prefijo + str(campo), fila[campo]).strip().upper()
                    if valor not in {'', 'X'}:
                        raise ValueError(f'Fila {indice + 1}: usa X o deja el campo vacío.')
                    fila[campo] = valor
                # Reglas vigentes del formato: discapacidad y valor retenido
                # se mantienen vacíos en todos los registros.
                fila[10] = ''
                fila[11] = ''
            resultado_edicion_path.write_text(json.dumps(resultado_edicion, ensure_ascii=False), encoding='utf-8')
            # Un CSV anterior deja de ser vigente cuando se modifica la revisión.
            csv_revision = resultado_edicion_path.parent / f'decimo_tercero_{anio_seleccionado}.csv'
            if csv_revision.exists():
                csv_revision.unlink()
            resultado_xiii = resultado_edicion
            manual_resultado = resultado_edicion if 'resultado_manual' in str(resultado_edicion_path) else manual_resultado
            messages.success(request, 'Cambios guardados. Revisa nuevamente la información antes de generar el CSV.')
            return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')
        except Exception as exc:
            error_xiii = f'No se pudieron guardar los cambios: {exc}'

    if request.method == 'POST' and request.POST.get('accion') == 'procesar_archivos':
        rol = request.FILES.get('rol_iess')
        consolidado = request.FILES.get('consolidado_iess')
        if not rol or not consolidado:
            error_xiii = 'Selecciona los dos archivos Excel descargados del IESS.'
        elif any(Path(upload.name).suffix.lower() not in {'.xls', '.xlsx'} for upload in (rol, consolidado)):
            error_xiii = 'Formato no válido. Selecciona únicamente archivos Excel .xls o .xlsx.'
        elif any(upload.size <= 0 or upload.size > 25 * 1024 * 1024 for upload in (rol, consolidado)):
            error_xiii = 'Cada archivo debe tener contenido y pesar como máximo 25 MB.'
        else:
            try:
                from .views import _cliente_db
                from .services.decimo_tercero import obtener_cedulas_rol, procesar_archivos_iess
                cedulas = obtener_cedulas_rol(rol)
                datos_trabajadores = {}
                if cedulas:
                    marcadores = ','.join(['%s'] * len(cedulas))
                    with _cliente_db(cliente).cursor() as cursor:
                        cursor.execute(
                            f"""SELECT TRIM(cedula::text), sexo
                                FROM trabajadores
                                WHERE TRIM(cedula::text) IN ({marcadores})""",
                            cedulas,
                        )
                        datos_trabajadores = {
                            str(row[0]).strip(): {'sexo': row[1]}
                            for row in cursor.fetchall()
                        }
                rol.seek(0)
                consolidado.seek(0)
                resultado = procesar_archivos_iess(
                    rol, consolidado, anio_seleccionado, datos_trabajadores,
                    ruc=cliente.ruccedcli,
                )
                carpeta_manual = manual_resultado_path.parent
                carpeta_manual.mkdir(parents=True, exist_ok=True)
                # Un resultado nuevo invalida cualquier CSV aprobado anteriormente.
                csv_anterior = carpeta_manual / f'decimo_tercero_{anio_seleccionado}.csv'
                if csv_anterior.is_file():
                    csv_anterior.unlink()
                for upload, base in ((rol, 'rol_iess_manual'), (consolidado, 'consolidado_iess_manual')):
                    upload.seek(0)
                    extension = Path(upload.name).suffix.lower()
                    (carpeta_manual / f'{base}{extension}').write_bytes(upload.read())
                temporal = manual_resultado_path.with_suffix('.json.tmp')
                temporal.write_text(json.dumps(resultado, ensure_ascii=False), encoding='utf-8')
                temporal.replace(manual_resultado_path)
                resultado_xiii = resultado
                manual_resultado = resultado
                messages.success(
                    request,
                    f"Archivos procesados correctamente: {resultado.get('incluidos', 0)} trabajador(es) incluidos. Revisa los resultados y aprueba el CSV.",
                )
                return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')
            except Exception as exc:
                error_xiii = f'No se pudieron procesar los Excel: {type(exc).__name__}: {exc}'

    if not es_domestica and request.method == 'POST' and request.POST.get('accion') == 'aprobar_generar_csv':
        if not resultado_xiii or not resultado_origen_path or not resultado_origen_path.is_file():
            error_xiii = 'No hay resultados procesados pendientes de aprobación para este periodo.'
        elif request.POST.get('confirmacion') != 'APROBAR':
            error_xiii = 'Confirma expresamente la revisión antes de generar el CSV.'
        else:
            try:
                # La aprobación recibe también los campos de revisión del mismo
                # formulario; así no se pierden cambios al aprobar directamente.
                resultado_aprobacion = json.loads(
                    resultado_origen_path.read_text(encoding='utf-8')
                )
                if resultado_aprobacion.get('declaracion_cero'):
                    raise ValueError(
                        'El IESS confirmó que no hay trabajadores en el rol. '
                        'No corresponde generar un CSV: presenta el formulario del Ministerio '
                        'de Trabajo con valores en cero.'
                    )
                filas_aprobacion = resultado_aprobacion.get('filas', [])
                for indice, fila in enumerate(filas_aprobacion):
                    prefijo = f'fila_{indice}_'
                    fila[1] = request.POST.get(prefijo + 'nombres', fila[1]).strip()
                    fila[2] = request.POST.get(prefijo + 'apellidos', fila[2]).strip()
                    sexo = request.POST.get(prefijo + 'sexo', fila[3]).strip().upper()
                    if sexo not in {'', 'M', 'F'}:
                        raise ValueError(f'Fila {indice + 1}: el sexo debe ser M, F o quedar vacío.')
                    fila[3] = sexo
                    fila[4] = request.POST.get(prefijo + 'ocupacion', fila[4]).strip()
                    for campo, etiqueta in ((5, 'total ganado'), (6, 'días laborados'), (9, 'horas semanales')):
                        valor = request.POST.get(prefijo + str(campo), fila[campo]).strip().replace(',', '.')
                        if valor:
                            try:
                                numero = Decimal(valor)
                                if not numero.is_finite() or numero < 0:
                                    raise InvalidOperation
                            except (InvalidOperation, ValueError):
                                raise ValueError(f'Fila {indice + 1}: {etiqueta} debe ser un número válido no negativo.')
                        fila[campo] = valor
                    deposito = request.POST.get(prefijo + 'deposito', fila[7]).strip().upper()
                    if deposito and deposito not in {'P', 'A', 'RP', 'RA'}:
                        raise ValueError(f'Fila {indice + 1}: tipo de depósito no válido.')
                    fila[7] = deposito
                    for campo in (8, 12):
                        valor = request.POST.get(prefijo + str(campo), fila[campo]).strip().upper()
                        if valor not in {'', 'X'}:
                            raise ValueError(f'Fila {indice + 1}: usa X o deja el campo vacío.')
                        fila[campo] = valor
                    fila[10] = ''
                    fila[11] = ''
                from .services.archivos.storage import data_root
                from .services.decimo_tercero import generar_csv
                # Persistir la revisión aprobada antes de generar el archivo.
                resultado_origen_path.write_text(
                    json.dumps(resultado_aprobacion, ensure_ascii=False),
                    encoding='utf-8',
                )
                resultado_xiii = resultado_aprobacion
                carpeta_aprobacion = (
                    data_root() / str(cliente.ruccedcli).strip()
                    / 'laboral' / carpeta_modalidad / str(anio_seleccionado)
                )
                carpeta_aprobacion.mkdir(parents=True, exist_ok=True)
                ruta_csv = carpeta_aprobacion / f'decimo_tercero_{anio_seleccionado}.csv'
                ruta_csv.write_bytes(generar_csv(resultado_aprobacion))
                messages.success(request, f"CSV generado tras aprobación: {resultado_xiii.get('incluidos', 0)} trabajador(es).")
                return redirect(f'{request.path}?anio={anio_seleccionado}&modalidad={modalidad.lower()}')
            except Exception as exc:
                error_xiii = f'No se pudo generar el CSV: {exc}'

    from .services.archivos.storage import data_root
    carpeta = (
        data_root() / str(cliente.ruccedcli).strip()
        / 'laboral' / carpeta_modalidad / str(anio_seleccionado)
    )
    excluidos = request.session.get('xiii_excluidos', {}).get(str(anio_seleccionado), [])
    registros = []
    if carpeta.exists():
        registros = [
            {'nombre': item.name, 'tamano': item.stat().st_size}
            for item in sorted(carpeta.iterdir(), key=lambda item: item.name.lower())
            if item.is_file()
        ]
    return render(request, 'admin/decimo_tercero.html', {
        'cliente': cliente,
        'db_name': str(cliente.ruccedcli).strip(),
        'anio_actual': anio_seleccionado,
        'anio_anterior': anio_seleccionado - 1,
        'anios_formulario': anios_formulario,
        'registros': registros,
        'error_xiii': error_xiii,
        'exito_xiii': exito_xiii,
        'csv_disponible': (not es_domestica and (carpeta / f'decimo_tercero_{anio_seleccionado}.csv').exists()),
        'pdf_ministerio_disponible': any(
            item.is_file() and item.suffix.lower() == '.pdf' and item.name.startswith('R.U.C._')
            for item in carpeta.iterdir()
        ) if carpeta.exists() else False,
        'constancias_correo': [
            item.name for item in carpeta.glob('constancia_correo.*')
            if item.is_file() and item.suffix.lower() in {'.pdf', '.png', '.jpg', '.jpeg'}
        ] if carpeta.exists() else [],
        'excluidos': (resultado_xiii.get('excluidos', []) if resultado_xiii else excluidos),
        'resultado_xiii': resultado_xiii,
        'iess_job': iess_job,
        'iess_credenciales': bool(str(cliente.cediess or '').strip() and str((cliente.iessdomestica if es_domestica else cliente.claveiess) or '').strip()),
        'modalidad': modalidad,
        'es_domestica': es_domestica,
    })


@admin_required
def admin_decimo_tercero_archivo(request, ruc, accion, nombre):
    """Permite visualizar, descargar o eliminar un archivo del periodo XIII."""
    if accion not in {"ver", "descargar", "eliminar"}:
        raise Http404("Acción no válida.")
    if accion == "eliminar" and request.method != "POST":
        return HttpResponse("Método no permitido.", status=405)
    if accion != "eliminar" and request.method != "GET":
        return HttpResponse("Método no permitido.", status=405)

    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        anio = int(request.GET.get("anio") or request.POST.get("anio"))
    except (TypeError, ValueError):
        raise Http404("Año inválido.")
    if not 2000 <= anio <= 2100:
        raise Http404("Año inválido.")

    modalidad = str(request.GET.get("modalidad") or request.POST.get("modalidad") or "general").upper()
    if modalidad not in {"GENERAL", "DOMESTICA"}:
        raise Http404("Modalidad inválida.")
    carpeta_modalidad = "XIII_DOMESTICA" if modalidad == "DOMESTICA" else "XIII"

    # Solo se acepta el nombre de un archivo contenido directamente en la
    # carpeta del periodo; no se permiten rutas relativas ni traversal.
    nombre_seguro = Path(nombre).name
    if not nombre_seguro or nombre_seguro != nombre or nombre_seguro in {".", ".."}:
        raise Http404("Nombre de archivo inválido.")

    from .services.archivos.storage import data_root
    carpeta = (
        data_root() / str(cliente.ruccedcli).strip()
        / "laboral" / carpeta_modalidad / str(anio)
    ).resolve()
    ruta_original = carpeta / nombre_seguro
    if ruta_original.is_symlink():
        raise Http404("El archivo solicitado no existe.")
    ruta = ruta_original.resolve()
    if ruta.parent != carpeta or not ruta.is_file():
        raise Http404("El archivo solicitado no existe.")

    if accion == "eliminar":
        ruta.unlink()
        messages.success(request, f"Archivo eliminado: {nombre_seguro}")
        return redirect(
            f"/totalcounts/clientes/{cliente.ruccedcli}/laboral/xiii/"
            f"?anio={anio}&modalidad={modalidad.lower()}"
        )

    mime = mimetypes.guess_type(ruta.name)[0] or "application/octet-stream"
    respuesta = FileResponse(
        ruta.open("rb"),
        as_attachment=(accion == "descargar"),
        filename=ruta.name,
        content_type=mime,
    )
    if accion == "ver":
        respuesta["Content-Disposition"] = f'inline; filename="{ruta.name}"'
        respuesta["X-Content-Type-Options"] = "nosniff"
    return respuesta


@admin_required
def admin_decimo_tercero_descargar(request, ruc):
    """Descarga el CSV generado para el año seleccionado."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        anio = int(request.GET.get('anio'))
    except (TypeError, ValueError):
        raise Http404('Año inválido.')
    from .services.archivos.storage import data_root
    ruta = (
        data_root() / str(cliente.ruccedcli).strip()
        / 'laboral' / 'XIII' / str(anio)
        / f'decimo_tercero_{anio}.csv'
    )
    if not ruta.is_file():
        raise Http404('No existe un CSV generado para este año.')
    return FileResponse(
        ruta.open('rb'),
        as_attachment=True,
        filename=ruta.name,
        content_type='text/csv; charset=utf-8',
    )


@admin_required
def admin_decimo_tercero_documento(request, ruc, tipo):
    """Descarga los documentos de respaldo del Décimo Tercero del año seleccionado."""
    cliente = get_object_or_404(Cliente, pk=ruc)
    try:
        anio = int(request.GET.get('anio'))
    except (TypeError, ValueError):
        raise Http404('Año inválido.')
    if not 2000 <= anio <= 2100:
        raise Http404('Año inválido.')

    modalidad = 'DOMESTICA' if request.GET.get('modalidad') == 'domestica' else 'GENERAL'
    carpeta_modalidad = 'XIII_DOMESTICA' if modalidad == 'DOMESTICA' else 'XIII'
    from .services.archivos.storage import data_root
    carpeta = (
        data_root() / str(cliente.ruccedcli).strip()
        / 'laboral' / carpeta_modalidad / str(anio)
    )
    permitidos = {
        'ministerio': [
            item.name for item in carpeta.iterdir()
            if item.is_file() and item.suffix.lower() == '.pdf' and item.name.startswith('R.U.C._')
        ] if carpeta.exists() else [],
        'correo': ['constancia_correo.pdf', 'constancia_correo.png', 'constancia_correo.jpg', 'constancia_correo.jpeg'],
    }
    if tipo not in permitidos:
        raise Http404('Documento no válido.')
    ruta = next((carpeta / nombre for nombre in permitidos[tipo] if (carpeta / nombre).is_file()), None)
    if not ruta:
        raise Http404('El documento solicitado no está disponible.')
    mime = 'application/pdf' if ruta.suffix.lower() == '.pdf' else ('image/png' if ruta.suffix.lower() == '.png' else 'image/jpeg')
    return FileResponse(ruta.open('rb'), as_attachment=True, filename=ruta.name, content_type=mime)
