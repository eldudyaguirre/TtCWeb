from django.urls import path

from . import gestion_views, views

app_name = "certificados_sut"

urlpatterns = [
    path("", gestion_views.inicio, name="inicio"),
    path("gestion/guardar/", gestion_views.guardar_gestion, name="guardar_gestion"),
    path("gestion/importar/", gestion_views.importar_nomina, name="importar_nomina"),
    path("gestion/registros/guardar/", gestion_views.guardar_registros, name="guardar_registros"),
    path("documentos/", views.inicio, name="documentos"),
    path("documentos/cargar/", views.cargar_excel, name="cargar"),
    path("documentos/generar/", views.generar_zip, name="generar"),
    path("documentos/limpiar/", views.limpiar, name="limpiar"),
]
