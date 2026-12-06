from datetime import timedelta

from django.contrib import admin, messages
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone
from django.utils.html import format_html

from .models import DetallePedido, Envio, Pago, Pedido


# -----------------------
# Filtros personalizados de fecha
# -----------------------
class FechaRecenteFilter(admin.SimpleListFilter):
    title = "período"
    parameter_name = "periodo"

    def lookups(self, request, model_admin):
        return (
            ("7d", "Últimos 7 días"),
            ("30d", "Últimos 30 días"),
            ("mes_actual", "Mes actual"),
            ("mes_anterior", "Mes anterior"),
        )

    def queryset(self, request, queryset):
        hoy = timezone.now()
        if self.value() == "7d":
            return queryset.filter(created_at__gte=hoy - timedelta(days=7))
        if self.value() == "30d":
            return queryset.filter(created_at__gte=hoy - timedelta(days=30))
        if self.value() == "mes_actual":
            return queryset.filter(created_at__year=hoy.year, created_at__month=hoy.month)
        if self.value() == "mes_anterior":
            primer_dia_mes = hoy.replace(day=1)
            ultimo_mes = primer_dia_mes - timedelta(days=1)
            return queryset.filter(created_at__year=ultimo_mes.year, created_at__month=ultimo_mes.month)
        return queryset


class EstadoPagoFilter(admin.SimpleListFilter):
    """Filtra pedidos por el estado de su último pago (el que manda la pasarela)."""

    title = "pago"
    parameter_name = "pago"

    def lookups(self, request, model_admin):
        return (*ESTADO_PAGO_TEXTO.items(), ("sin_pago", "Sin pago"))

    def queryset(self, request, queryset):
        if self.value() == "sin_pago":
            return queryset.filter(pago_estado__isnull=True)
        if self.value() in ESTADO_PAGO_TEXTO:
            return queryset.filter(pago_estado=self.value())
        return queryset


ESTADO_PAGO_TEXTO = {
    "aprobado": "Aprobado",
    "pendiente": "Pendiente",
    "rechazado": "Rechazado",
}

# Colores del admin (fondo, texto): verde = cobrado, ámbar = esperando, rojo = no cobrado.
COLOR_ESTADO_PAGO = {
    "aprobado": ("#e3f1e8", "#1f5a3a"),
    "pendiente": ("#fbf1d9", "#7a5200"),
    "rechazado": ("#f8e3e1", "#8f2a24"),
}


def _ultimo_pago(campo):
    """Subquery con `campo` del pago más reciente del pedido."""
    return Subquery(
        Pago.objects.filter(id_pedido=OuterRef("pk")).order_by("-created_at").values(campo)[:1]
    )


# -----------------------
# Acciones masivas sobre Pedido
# -----------------------
# Un pedido sólo se despacha si su pago está aprobado. Las acciones omiten (y cuentan)
# los que no cumplen, en vez de cambiarlos a ciegas.
def _con_pago_aprobado(queryset):
    return queryset.filter(Exists(Pago.objects.filter(id_pedido=OuterRef("pk"), estado="aprobado")))


def _avisar_omitidos(request, omitidos, motivo):
    if omitidos:
        messages.warning(request, f"{omitidos} pedido(s) omitidos: {motivo}.")


@admin.action(description="Marcar como enviados (sólo pagados y pendientes)")
def marcar_enviado(modeladmin, request, queryset):
    total = queryset.count()
    aptos = _con_pago_aprobado(queryset.filter(estado="pendiente"))
    ids = list(aptos.values_list("pk", flat=True))
    actualizados = Pedido.objects.filter(pk__in=ids).update(estado="enviado", updated_at=timezone.now())
    Envio.objects.filter(id_pedido__in=ids, estado="preparación").update(estado="camino")
    if actualizados:
        messages.success(request, f"{actualizados} pedido(s) marcados como enviados.")
    _avisar_omitidos(request, total - actualizados, "sólo se envían pedidos pendientes con pago aprobado")


@admin.action(description="Marcar como entregados (sólo pagados y no cancelados)")
def marcar_entregado(modeladmin, request, queryset):
    total = queryset.count()
    aptos = _con_pago_aprobado(queryset.filter(estado__in=("pendiente", "enviado")))
    ids = list(aptos.values_list("pk", flat=True))
    actualizados = Pedido.objects.filter(pk__in=ids).update(estado="entregado", updated_at=timezone.now())
    Envio.objects.filter(id_pedido__in=ids).update(estado="entregado")
    if actualizados:
        messages.success(request, f"{actualizados} pedido(s) marcados como entregados.")
    _avisar_omitidos(request, total - actualizados, "sólo se entregan pedidos pendientes o enviados con pago aprobado")


@admin.action(description="Cancelar pedidos sin pago aprobado")
def cancelar_pedidos(modeladmin, request, queryset):
    total = queryset.count()
    pagados = _con_pago_aprobado(queryset).values("pk")
    aptos = queryset.filter(estado="pendiente").exclude(pk__in=pagados)
    actualizados = Pedido.objects.filter(pk__in=list(aptos.values_list("pk", flat=True))).update(
        estado="cancelado", updated_at=timezone.now()
    )
    if actualizados:
        messages.success(request, f"{actualizados} pedido(s) cancelados.")
    _avisar_omitidos(
        request,
        total - actualizados,
        "sólo se cancelan pedidos pendientes sin pago aprobado. Un pedido pagado se "
        "reembolsa primero en Wompi y luego se cancela desde su página",
    )


# -----------------------
# Inline: DetallePedido dentro de Pedido
# -----------------------
class DetallePedidoInline(admin.TabularInline):
    model = DetallePedido
    extra = 0
    fields = ("id_producto", "id_envio", "cantidad", "precio", "subtotal")
    readonly_fields = ("id_producto", "id_envio", "cantidad", "precio", "subtotal")
    can_delete = False
    show_change_link = True


class EnvioInline(admin.TabularInline):
    model = Envio
    extra = 0
    fields = ("id_productor", "id_municipio_origen", "trayecto_aplicado", "flete", "sobreflete", "total_grupo", "estado")
    readonly_fields = ("id_productor", "id_municipio_origen", "trayecto_aplicado", "flete", "sobreflete", "total_grupo")
    can_delete = False
    show_change_link = True


class PagoInline(admin.TabularInline):
    """El pago del pedido, sólo lectura: su estado lo fija la pasarela, no el equipo."""

    model = Pago
    extra = 0
    fields = ("referencia", "metodo_pago", "estado", "estado_pasarela", "monto", "transaction_id", "confirmado_en", "created_at")
    readonly_fields = fields
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False


# -----------------------
# Admin de Pedido
# -----------------------
@admin.register(Pedido)
class PedidoAdmin(admin.ModelAdmin):
    list_display = ("id_pedido", "referencia", "comprador_nombre", "estado_pago", "estado", "total", "num_items", "created_at")
    list_filter = (FechaRecenteFilter, EstadoPagoFilter, "estado")
    search_fields = ("pago__referencia", "pago__transaction_id", "id_usuario__username", "id_usuario__email", "comprador_nombre", "comprador_email")
    ordering = ("-created_at",)
    list_select_related = ("id_usuario",)
    list_per_page = 20
    list_max_show_all = 100
    show_full_result_count = False
    actions = [marcar_enviado, marcar_entregado, cancelar_pedidos]
    inlines = [PagoInline, EnvioInline, DetallePedidoInline]
    date_hierarchy = "created_at"

    # Parámetros que significan «el usuario ya eligió qué ver»: con cualquiera de ellos
    # no se aplica el recorte por defecto a 30 días.
    _PARAMETROS_DE_FILTRO = ("periodo", "pago", "estado", "q")

    def get_queryset(self, request):
        qs = super().get_queryset(request).annotate(
            pago_estado=_ultimo_pago("estado"),
            pago_referencia=_ultimo_pago("referencia"),
        )
        # Por defecto el listado muestra sólo los últimos 30 días. Sólo el listado: la
        # página de un pedido (y sus acciones) debe abrir aunque sea más viejo.
        es_listado = getattr(request.resolver_match, "url_name", "") == "commerce_pedido_changelist"
        filtrado = any(request.GET.get(p) for p in self._PARAMETROS_DE_FILTRO) or any(
            clave.startswith("created_at__") for clave in request.GET
        )
        if es_listado and not filtrado:
            qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=30))
        return qs

    @admin.display(description="Referencia", ordering="pago_referencia")
    def referencia(self, obj):
        return obj.pago_referencia or "—"

    @admin.display(description="Pago", ordering="pago_estado")
    def estado_pago(self, obj):
        if not obj.pago_estado:
            return "—"
        fondo, texto = COLOR_ESTADO_PAGO.get(obj.pago_estado, ("#eef0ee", "#3d4541"))
        return format_html(
            '<span style="background:{};color:{};padding:2px 8px;border-radius:999px;'
            'font-weight:600;font-size:11px;white-space:nowrap">{}</span>',
            fondo,
            texto,
            ESTADO_PAGO_TEXTO.get(obj.pago_estado, obj.pago_estado),
        )

    @admin.display(description="Artículos")
    def num_items(self, obj):
        return obj.detallepedido_set.count()


# -----------------------
# Admin de DetallePedido
# -----------------------
@admin.register(DetallePedido)
class DetallePedidoAdmin(admin.ModelAdmin):
    """Registrado sólo para el enlace desde el inline del pedido; oculto del índice
    (los artículos se ven dentro de cada pedido)."""

    def get_model_perms(self, request):
        return {}

    list_display = ("id_detalle_pedido", "id_pedido", "id_producto", "cantidad", "precio")
    search_fields = ("id_pedido__id_pedido", "id_producto__nombre")
    list_select_related = ("id_pedido", "id_pedido__id_usuario", "id_producto")
    list_per_page = 50
    list_max_show_all = 200
    show_full_result_count = False


# -----------------------
# Admin de Pago
# -----------------------
@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    list_display = ("id_pago", "id_pedido", "referencia", "monto", "metodo_pago", "estado", "estado_pasarela", "firma_valida", "created_at")
    list_filter = (FechaRecenteFilter, "estado", "metodo_pago", "firma_valida")
    search_fields = ("id_usuario__username", "id_usuario__email", "id_pedido__id_pedido", "referencia", "transaction_id")
    ordering = ("-created_at",)
    list_select_related = ("id_pedido", "id_usuario")
    list_per_page = 20
    list_max_show_all = 100
    show_full_result_count = False
    date_hierarchy = "created_at"


# -----------------------
# Admin de Envio
# -----------------------
@admin.register(Envio)
class EnvioAdmin(admin.ModelAdmin):
    list_display = ("id_envio", "id_pedido", "id_productor", "id_municipio_origen", "trayecto_aplicado", "total_grupo", "estado", "created_at")
    list_filter = (FechaRecenteFilter, "estado", "trayecto_aplicado")
    search_fields = ("id_productor__nombre", "id_pedido__id_pedido", "id_pedido__id_usuario__username")
    ordering = ("-created_at",)
    list_select_related = ("id_pedido", "id_pedido__id_usuario", "id_productor", "id_municipio_origen")
    list_per_page = 20
    list_max_show_all = 100
    show_full_result_count = False
    date_hierarchy = "created_at"
