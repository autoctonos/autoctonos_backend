import logging

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework import status, viewsets, permissions
from rest_framework.permissions import AllowAny, BasePermission, SAFE_METHODS
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from autoctonos.seguridad import ip_cliente
from products.models import ImagenProducto
from shipping.services.exceptions import ErrorCotizacion

from .models import Pedido, DetallePedido, MensajeContacto, Pago, Envio
from .serializers import (
    ContactoSerializer,
    CrearPedidoRequestSerializer,
    CrearPedidoResponseSerializer,
    DetallePedidoSerializer,
    EnvioSerializer,
    PagoSerializer,
    PedidoSerializer,
)
from .services import notificaciones
from .services.order_creation import crear_pedido_pendiente
from .services.wompi import (
    ConfiguracionWompiInvalida,
    ErrorConsultaWompi,
    consultar_transaccion,
    datos_checkout,
    id_transaccion_valido,
    obtener_config,
    procesar_transaccion,
    verificar_evento,
)

logger = logging.getLogger(__name__)

_PASARELA_NO_DISPONIBLE = {
    'code': 'pasarela_no_disponible',
    'detail': 'Los pagos no están disponibles en este momento. Intenta más tarde.',
}


class IsAdminOrOwner(BasePermission):
    """Admins ven todo; cada usuario solo lo suyo. Los viewsets que la usan son de solo
    lectura: pedidos y pagos se crean por `pedidos/crear/` y cambian por Wompi o el admin.
    Nunca volverlos `ModelViewSet`: DRF no revisa permisos de objeto en `create`, y un
    usuario con sesión podría registrar un `Pago` aprobado para cualquier pedido."""
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated

    def has_object_permission(self, request, view, obj):
        if request.user.is_staff:
            return True
        if hasattr(obj, 'id_usuario'):
            return obj.id_usuario == request.user
        if hasattr(obj, 'id_pedido') and hasattr(obj.id_pedido, 'id_usuario'):
            return obj.id_pedido.id_usuario == request.user
        return False


class PedidoViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Pedido.objects.all()
    serializer_class = PedidoSerializer
    permission_classes = [IsAdminOrOwner]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Pedido.objects.all()
        return Pedido.objects.filter(id_usuario=user)


class DetallePedidoViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = DetallePedido.objects.all()
    serializer_class = DetallePedidoSerializer
    permission_classes = [IsAdminOrOwner]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return DetallePedido.objects.all()
        return DetallePedido.objects.filter(id_pedido__id_usuario=user)


class PagoViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Pago.objects.all()
    serializer_class = PagoSerializer
    permission_classes = [IsAdminOrOwner]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Pago.objects.all()
        return Pago.objects.filter(id_pedido__id_usuario=user)


class EnvioViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Envio.objects.all()
    serializer_class = EnvioSerializer
    permission_classes = [IsAdminOrOwner]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Envio.objects.all()
        return Envio.objects.filter(id_pedido__id_usuario=user)


class CrearPedidoView(APIView):
    """Cotiza server-side (mismo camino que `shipping.views.CotizarView`) y crea
    Pedido + Envio(s) + DetallePedido + Pago pendiente de forma atómica.

    Checkout guest: no exige JWT. El comprador se guarda como snapshot en `Pedido`.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crear_pedido'

    def post(self, request):
        peticion = CrearPedidoRequestSerializer(data=request.data)
        peticion.is_valid(raise_exception=True)

        # Antes de crear nada: sin pasarela bien configurada no se deja un Pedido huérfano.
        try:
            config = obtener_config()
        except ConfiguracionWompiInvalida as error:
            logger.error("Checkout deshabilitado: %s", error)
            return Response(_PASARELA_NO_DISPONIBLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        datos = dict(peticion.validated_data)
        if request.user and request.user.is_authenticated:
            datos['id_usuario'] = request.user

        try:
            pedido, pago = crear_pedido_pendiente(datos)
        except ErrorCotizacion as error:
            return Response(error.as_dict(), status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        serializer = CrearPedidoResponseSerializer({
            'id_pedido': pedido.id_pedido,
            'referencia': pago.referencia,
            'total': pedido.total,
            'moneda': pedido.moneda,
            'checkout': datos_checkout(pago, config),
        })
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class WompiEventosView(APIView):
    """URL de eventos de Wompi (se configura en el dashboard, una por ambiente).

    El evento es sólo un aviso: se verifica su checksum y luego el estado se lee de la API
    autenticada de Wompi (ver `services/wompi.py`). Respuestas:
    - 200: procesado o ignorado a propósito (otro tipo de evento, transacción desconocida).
    - 401: checksum inválido o de otro ambiente. Sin detalle. Wompi reintenta (3 veces en
      24 h), así que si el secreto estaba mal configurado, los eventos se recuperan al
      corregirlo.
    - 502/503: Wompi no respondió o falta configuración → Wompi reintenta.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'confirmar_pago'

    def post(self, request):
        try:
            config = obtener_config()
        except ConfiguracionWompiInvalida as error:
            logger.error("Evento de Wompi sin configuración: %s", error)
            return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE)

        payload = request.data
        if not isinstance(payload, dict):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        if payload.get('event') != 'transaction.updated':
            return Response({'ok': True})
        if not verificar_evento(payload, config):
            logger.warning("Evento de Wompi con checksum inválido o de otro ambiente")
            return Response(status=status.HTTP_401_UNAUTHORIZED)

        id_transaccion = str(((payload.get('data') or {}).get('transaction') or {}).get('id') or '')
        try:
            tx = consultar_transaccion(id_transaccion, config)
        except ErrorConsultaWompi as error:
            logger.error("No se pudo consultar la transacción del evento: %s", error)
            return Response(status=status.HTTP_502_BAD_GATEWAY)
        if tx is None:
            logger.warning("Evento de Wompi con una transacción que la API no conoce")
            return Response({'ok': True})

        procesar_transaccion(tx)
        return Response({'ok': True})


class WompiTransaccionView(APIView):
    """`GET pagos/wompi/transacciones/<id>/`: lo usa la página de respuesta del checkout
    (Wompi redirige con `?id=<transacción>`). Consulta a Wompi con la llave privada,
    reconcilia el Pago (red de seguridad si el evento no llegó) y devuelve el estado, la
    referencia y un resumen del pedido sin datos personales del comprador (ver
    `_resumen_pedido_publico`).
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'consultar_pago'

    def get(self, request, id_transaccion):
        if not id_transaccion_valido(id_transaccion):
            return Response(status=status.HTTP_404_NOT_FOUND)
        try:
            config = obtener_config()
        except ConfiguracionWompiInvalida as error:
            logger.error("Consulta de pago sin configuración de Wompi: %s", error)
            return Response(_PASARELA_NO_DISPONIBLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            tx = consultar_transaccion(id_transaccion, config)
        except ErrorConsultaWompi as error:
            logger.error("No se pudo consultar la transacción: %s", error)
            return Response(status=status.HTTP_502_BAD_GATEWAY)
        if tx is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        pago = procesar_transaccion(tx)
        if pago is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response({
            'estado': pago.estado,
            'referencia': pago.referencia,
            'medio_pago': _medio_pago_publico(tx),
            'pedido': _resumen_pedido_publico(pago.id_pedido_id),
        })


def _medio_pago_publico(tx: dict) -> dict:
    """Tipo de medio de pago y, en tarjetas, marca + últimos 4 dígitos (lo mismo que
    muestra el comprobante de Wompi). Nunca el número de Nequi/DaviPlata ni el banco."""
    metodo = tx.get('payment_method') if isinstance(tx.get('payment_method'), dict) else {}
    extra = metodo.get('extra') if isinstance(metodo.get('extra'), dict) else {}
    tipo = str(tx.get('payment_method_type') or metodo.get('type') or '')
    ultimos = str(extra.get('last_four') or '')
    return {
        'tipo': tipo,
        'marca': str(extra.get('brand') or '') if tipo == 'CARD' else '',
        'ultimos4': ultimos if tipo == 'CARD' and ultimos.isdigit() and len(ultimos) == 4 else '',
    }


def _resumen_pedido_publico(id_pedido: int) -> dict | None:
    """Lo que la página de respuesta puede mostrar a quien tenga el id de la transacción:
    productos, montos, destino (municipio) y plazo de entrega. Sin nombre, correo,
    teléfono, documento, dirección ni notas del comprador."""
    pedido = (
        Pedido.objects.filter(pk=id_pedido)
        .prefetch_related(
            Prefetch(
                'detallepedido_set',
                queryset=DetallePedido.objects.select_related('id_producto').prefetch_related(
                    Prefetch('id_producto__imagenproducto_set',
                             queryset=ImagenProducto.objects.order_by('orden', 'id_imagen'))
                ).order_by('id_detalle_pedido'),
            )
        )
        .first()
    )
    if pedido is None:
        return None

    items = []
    for linea in pedido.detallepedido_set.all():
        imagenes = list(linea.id_producto.imagenproducto_set.all())
        portada = next((img.url_imagen for img in imagenes if img.url_imagen), None)
        items.append({
            'nombre': linea.nombre_producto or linea.id_producto.nombre,
            'cantidad': linea.cantidad,
            'subtotal': str(linea.subtotal),
            'imagen': portada.url if portada else None,
        })

    return {
        'items': items,
        'subtotal_productos': str(pedido.subtotal_productos),
        'envio': str(pedido.envio),
        'descuento_envio': str(pedido.descuento_envio),
        'total': str(pedido.total),
        'moneda': pedido.moneda,
        'municipio_destino': pedido.municipio_destino_nombre,
        'departamento_destino': pedido.departamento_destino_nombre,
        'entrega_dias_min': pedido.entrega_dias_min,
        'entrega_dias_max': pedido.entrega_dias_max,
        'creado': pedido.created_at.isoformat(),
    }


class ContactoView(APIView):
    """Formulario /contacto de la tienda: guarda el mensaje y avisa al equipo por Telegram."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'contacto'

    def post(self, request):
        datos = ContactoSerializer(data=request.data)
        datos.is_valid(raise_exception=True)
        v = datos.validated_data
        if v['sitio_web']:
            # Bot: se responde como si nada para no darle pistas.
            return Response({'ok': True}, status=status.HTTP_201_CREATED)
        mensaje = MensajeContacto.objects.create(
            nombre=v['nombre'], email=v['email'], telefono=v['telefono'], asunto=v['asunto'],
            mensaje=v['mensaje'], referencia_pedido=v['referencia_pedido'],
            autorizo_datos_en=timezone.now(), version_politica_datos=v['version_politica'],
            ip=ip_cliente(request) or None,
        )
        transaction.on_commit(lambda: notificaciones.notificar_contacto(mensaje.pk))
        return Response({'ok': True}, status=status.HTTP_201_CREATED)
