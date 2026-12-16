"""Modelos del portal de clientes TotalCounts."""

from .aceptacion_legal import AceptacionLegal
from .archivo import Archivo
from .cliente import Cliente
from .parametros import Establecimiento, ParametrosCliente, PuntoEmision, SecuencialDocumento
from .usuario_cliente import UsuarioCliente

from .visita import VisitaWeb

from .admin_perfil import AdminPerfil

from .suscriptor import Suscriptor

from .rebefics_socio import RebeficsSocio

from .requerimiento_contacto import RequerimientoContacto, HistorialRequerimientoContacto

from .noticia import CategoriaNoticia, EtiquetaNoticia, Noticia

from .comunicacion_cliente import ComunicacionCliente
from .cobranza_envio_masivo import CobranzaEnvioMasivo

from .iess_rdep_job import IessRdepJob
from .iess_decimo_tercero_job import IessDecimoTerceroJob
from .iess_rdep_declaracion import IessRdepDeclaracion, IessRdepEmpleado
