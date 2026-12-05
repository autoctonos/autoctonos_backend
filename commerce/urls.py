from django.urls import include, path
from .views import (
    CrearPedidoView,
    DetallePedidoViewSet,
    EnvioViewSet,
    PagoViewSet,
    PedidoViewSet,
    WompiEventosView,
    WompiTransaccionView,
)
from django.conf.urls.static import static
from django.conf import settings
from rest_framework import routers, permissions

router = routers.DefaultRouter()


router.register(r'pedidos', PedidoViewSet)
router.register(r'detalle_pedidos', DetallePedidoViewSet)
router.register(r'pagos', PagoViewSet)
router.register(r'envios', EnvioViewSet)

urlpatterns = [
    # Rutas literales antes del router: el lookup por defecto de DRF (`[^/.]+`) matchearía
    # "crear"/"wompi" como si fuera un pk.
    path('pedidos/crear/', CrearPedidoView.as_view(), name='pedidos-crear'),
    path('pagos/wompi/eventos/', WompiEventosView.as_view(), name='pagos-wompi-eventos'),
    path('pagos/wompi/transacciones/<str:id_transaccion>/', WompiTransaccionView.as_view(),
         name='pagos-wompi-transaccion'),
    path('', include(router.urls)),
]
