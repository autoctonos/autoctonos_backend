from datetime import timedelta

from django.contrib import admin, messages
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from autoctonos.campos import en_pesos, en_unidad

from .models import DetallePedido, Envio, GrupoTelegram, MensajeContacto, NotificacionEnviada, Pago, Pedido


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


_en_pesos = en_pesos


def _en_kg(campo, etiqueta):
    return en_unidad(campo, etiqueta, "kg")


class DetallePedidoInline(admin.TabularInline):
    model = DetallePedido
    extra = 0
    fields = ("id_producto", "id_envio", "cantidad", "precio_cop", "subtotal_cop")
    readonly_fields = fields
    precio_cop = _en_pesos("precio", "Precio")
    subtotal_cop = _en_pesos("subtotal", "Subtotal")
    can_delete = False
    show_change_link = True


class EnvioInline(admin.TabularInline):
    model = Envio
    extra = 0
    fields = ("id_productor", "id_municipio_origen", "trayecto_aplicado", "flete_cop", "sobreflete_cop", "total_grupo_cop", "estado")
    readonly_fields = ("id_productor", "id_municipio_origen", "trayecto_aplicado", "flete_cop", "sobreflete_cop", "total_grupo_cop")
    flete_cop = _en_pesos("flete", "Flete")
    sobreflete_cop = _en_pesos("sobreflete", "Sobreflete")
    total_grupo_cop = _en_pesos("total_grupo", "Total del envío")
    can_delete = False
    show_change_link = True


class PagoInline(admin.TabularInline):
    """El pago del pedido, sólo lectura: su estado lo fija la pasarela, no el equipo."""

    model = Pago
    extra = 0
    fields = ("referencia", "metodo_pago", "estado", "estado_pasarela", "monto_cop", "transaction_id", "confirmado_en", "created_at")
    readonly_fields = fields
    monto_cop = _en_pesos("monto", "Monto")
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False


class NotificacionInline(admin.TabularInline):
    """Avisos del pago (Telegram al equipo, correo al comprador): si salieron o fallaron."""

    model = NotificacionEnviada
    extra = 0
    fields = ("tipo", "enviado_en", "intentos", "error")
    readonly_fields = fields
    can_delete = False
    verbose_name_plural = "Avisos"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Pedido)
class PedidoAdmin(admin.ModelAdmin):
    list_display = ("id_pedido", "referencia", "comprador_nombre", "estado_pago", "estado", "total_cop", "num_items", "created_at")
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
    fieldsets = (
        (None, {"fields": ("estado", "avisos")}),
        ("Comprador", {"fields": (
            "comprador_nombre", "comprador_telefono", "comprador_email",
            ("comprador_tipo_documento", "comprador_documento"), "id_usuario",
        )}),
        ("Entrega", {"fields": (
            "direccion_entrega", ("municipio_destino_nombre", "departamento_destino_nombre"),
            "codigo_postal", ("entrega_dias_min", "entrega_dias_max"), "notas",
        )}),
        ("Valores en pesos (cotizados al crear el pedido)", {"fields": (
            ("subtotal_productos_cop", "envio_cop", "descuento_envio_cop", "total_cop"),
            ("flete_cop", "sobreflete_cop", "empaque_cop"),
        )}),
        ("Autorizaciones del comprador (Ley 1581)", {"classes": ("collapse",), "fields": (
            ("acepto_terminos_en", "version_terminos"),
            ("autorizo_datos_en", "version_politica_datos"),
            "ip_consentimiento", "created_at",
        )}),
    )
    readonly_fields = (
        "avisos", "id_usuario", "municipio_destino_nombre", "departamento_destino_nombre",
        "entrega_dias_min", "entrega_dias_max",
        "subtotal_productos_cop", "envio_cop", "descuento_envio_cop", "total_cop", "flete_cop",
        "sobreflete_cop", "empaque_cop", "acepto_terminos_en", "version_terminos", "autorizo_datos_en",
        "version_politica_datos", "ip_consentimiento", "created_at",
    )

    def has_add_permission(self, request):
        return False  # los pedidos solo se crean desde el checkout (precios del backend)

    subtotal_productos_cop = _en_pesos("subtotal_productos", "Subtotal productos")
    envio_cop = _en_pesos("envio", "Envío")
    descuento_envio_cop = _en_pesos("descuento_envio", "Descuento envío")
    total_cop = _en_pesos("total", "Total")
    flete_cop = _en_pesos("flete", "Flete")
    sobreflete_cop = _en_pesos("sobreflete", "Sobreflete")
    empaque_cop = _en_pesos("empaque", "Empaque")

    @admin.display(description="Avisos")
    def avisos(self, obj):
        avisos = NotificacionEnviada.objects.filter(id_pago__id_pedido=obj).order_by("created_at")
        if not avisos:
            return "—"
        partes = []
        for aviso in avisos:
            ok = aviso.enviado_en is not None
            fondo, texto = COLOR_ESTADO_PAGO["aprobado" if ok else "rechazado"]
            partes.append(format_html(
                '<span title="{}" style="background:{};color:{};padding:2px 8px;border-radius:999px;'
                'font-weight:600;font-size:11px;white-space:nowrap;margin-right:6px">{} {}</span>',
                aviso.error, fondo, texto, "✓" if ok else "✗", aviso.get_tipo_display(),
            ))
        return format_html_join("", "{}", ((p,) for p in partes))

    _PARAMETROS_DE_FILTRO = ("periodo", "pago", "estado", "q")

    def get_queryset(self, request):
        qs = super().get_queryset(request).annotate(
            pago_estado=_ultimo_pago("estado"),
            pago_referencia=_ultimo_pago("referencia"),
        )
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


@admin.register(DetallePedido)
class DetallePedidoAdmin(admin.ModelAdmin):
    """Registrado sólo para el enlace desde el inline del pedido; oculto del índice
    (los artículos se ven dentro de cada pedido)."""

    def get_model_perms(self, request):
        return {}

    list_display = ("id_detalle_pedido", "id_pedido", "id_producto", "cantidad", "precio_cop")
    precio_cop = _en_pesos("precio", "Precio")
    subtotal_cop = _en_pesos("subtotal", "Subtotal")
    peso_unitario_kg_txt = _en_kg("peso_unitario_kg", "Peso unitario")
    fields = ("id_pedido", "id_envio", "id_producto", "cantidad", "precio_cop", "subtotal_cop", "peso_unitario_kg_txt")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False
    search_fields = ("id_pedido__id_pedido", "id_producto__nombre")
    list_select_related = ("id_pedido", "id_pedido__id_usuario", "id_producto")
    list_per_page = 50
    list_max_show_all = 200
    show_full_result_count = False


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    """Solo lectura: el estado y el monto los fija la pasarela (Wompi), nunca el equipo."""

    inlines = [NotificacionInline]
    monto_cop = _en_pesos("monto", "Monto")
    fieldsets = (
        (None, {"fields": ("id_pedido", "referencia", "estado", "monto_cop", "metodo_pago")}),
        ("Pasarela", {"fields": (
            "estado_pasarela", "transaction_id", "firma_valida", "confirmado_en", "created_at",
        )}),
        ("Respuesta técnica de la pasarela", {"classes": ("collapse",), "fields": ("raw_response",)}),
    )
    readonly_fields = (
        "id_pedido", "referencia", "estado", "monto_cop", "metodo_pago", "estado_pasarela",
        "transaction_id", "firma_valida", "confirmado_en", "created_at", "raw_response",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
    list_display = ("id_pago", "id_pedido", "referencia", "monto_cop", "metodo_pago", "estado", "estado_pasarela", "firma_valida", "created_at")
    list_filter = (FechaRecenteFilter, "estado", "metodo_pago", "firma_valida")
    search_fields = ("id_usuario__username", "id_usuario__email", "id_pedido__id_pedido", "referencia", "transaction_id")
    ordering = ("-created_at",)
    list_select_related = ("id_pedido", "id_usuario")
    list_per_page = 20
    list_max_show_all = 100
    show_full_result_count = False
    date_hierarchy = "created_at"


@admin.register(Envio)
class EnvioAdmin(admin.ModelAdmin):
    list_display = ("id_envio", "id_pedido", "id_productor", "id_municipio_origen", "trayecto_aplicado", "total_grupo_cop", "estado", "created_at")
    total_grupo_cop = _en_pesos("total_grupo", "Total del envío")
    subtotal_cop = _en_pesos("subtotal", "Subtotal productos")
    valor_kilo_inicial_cop = _en_pesos("valor_kilo_inicial", "Valor primer kilo")
    valor_kilo_adicional_cop = _en_pesos("valor_kilo_adicional", "Valor kilo adicional")
    flete_cop = _en_pesos("flete", "Flete")
    sobreflete_cop = _en_pesos("sobreflete", "Sobreflete")
    empaque_cop = _en_pesos("empaque", "Empaque")
    peso_bruto_kg_txt = _en_kg("peso_bruto_kg", "Peso bruto")
    peso_frio_kg_txt = _en_kg("peso_frio_kg", "Peso en frío")
    # Solo el estado logístico se edita; lo demás es la cotización congelada del pedido.
    fieldsets = (
        (None, {"fields": ("estado", "id_pedido", "id_productor", "id_municipio_origen")}),
        ("Cotización en pesos (al crear el pedido)", {"fields": (
            ("subtotal_cop", "flete_cop", "sobreflete_cop", "empaque_cop", "total_grupo_cop"),
            ("trayecto_aplicado", "valor_kilo_inicial_cop", "valor_kilo_adicional_cop"),
        )}),
        ("Peso y entrega", {"fields": (
            ("peso_bruto_kg_txt", "peso_facturable_kg", "kilos_adicionales"),
            ("peso_frio_kg_txt", "neveras"), ("entrega_dias_min", "entrega_dias_max"), "created_at",
        )}),
    )
    readonly_fields = (
        "id_pedido", "id_productor", "id_municipio_origen", "subtotal_cop", "flete_cop",
        "sobreflete_cop", "empaque_cop", "total_grupo_cop", "trayecto_aplicado",
        "valor_kilo_inicial_cop", "valor_kilo_adicional_cop", "peso_bruto_kg_txt",
        "peso_facturable_kg", "kilos_adicionales", "peso_frio_kg_txt", "neveras",
        "entrega_dias_min", "entrega_dias_max", "created_at",
    )
    list_filter = (FechaRecenteFilter, "estado", "trayecto_aplicado")
    search_fields = ("id_productor__nombre", "id_pedido__id_pedido", "id_pedido__id_usuario__username")
    ordering = ("-created_at",)
    list_select_related = ("id_pedido", "id_pedido__id_usuario", "id_productor", "id_municipio_origen")
    list_per_page = 20
    list_max_show_all = 100
    show_full_result_count = False
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False



@admin.register(GrupoTelegram)
class GrupoTelegramAdmin(admin.ModelAdmin):

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        from django.urls import path
        nombre = f"{self.opts.app_label}_{self.opts.model_name}"
        return [
            path("", self.admin_site.admin_view(self.estado_view), name=f"{nombre}_changelist"),
            path("<path:object_id>/", self.admin_site.admin_view(self.redirigir), name=f"{nombre}_change"),
        ]

    def redirigir(self, request, object_id):
        from django.shortcuts import redirect
        return redirect("admin:commerce_grupotelegram_changelist")

    def estado_view(self, request):
        from django.shortcuts import redirect
        from django.template.response import TemplateResponse

        from .services import telegram

        if not self.has_change_permission(request):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied

        grupo = GrupoTelegram.actual()
        codigo = None
        bot = ""
        if request.method == "POST":
            accion = request.POST.get("accion")
            try:
                if accion == "vincular":
                    bot = telegram.usuario_bot()
                    codigo = telegram.nuevo_codigo()
                elif accion == "verificar":
                    if telegram.buscar_vinculacion():
                        messages.success(request, "Grupo vinculado. El bot confirmó en el grupo.")
                        return redirect(request.path)
                    bot = telegram.usuario_bot()
                    messages.warning(
                        request,
                        "Todavía no vemos el mensaje en el grupo. Revisa que el bot @" + bot + " esté "
                        "en el grupo y que pegaste el mensaje completo, y vuelve a intentar.",
                    )
                    grupo.refresh_from_db()
                elif accion == "probar":
                    telegram.enviar(
                        "🔔 <b>Mensaje de prueba</b> desde el admin de Autóctonos. "
                        "Los avisos de pedidos llegan a este grupo.",
                        chat_id=grupo.chat_id,
                    )
                    messages.success(request, "Mensaje de prueba enviado al grupo.")
                    return redirect(request.path)
                elif accion in ("pausar", "reanudar"):
                    GrupoTelegram.objects.filter(pk=grupo.pk).update(activo=accion == "reanudar")
                    messages.success(request, "Avisos reanudados." if accion == "reanudar" else "Avisos pausados.")
                    return redirect(request.path)
                elif accion == "desvincular":
                    telegram.desvincular()
                    messages.success(request, "Grupo desvinculado. Ya no se enviarán avisos.")
                    return redirect(request.path)
            except telegram.ErrorTelegram as error:
                messages.error(request, str(error))
                grupo.refresh_from_db()

        contexto = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": "Avisos de pedidos por Telegram",
            "grupo": grupo,
            "configurado": telegram.configurado(),
            "codigo": codigo,
            "bot": bot,
            "codigo_pendiente": telegram.codigo_vigente(grupo),
            "minutos_codigo": telegram.MINUTOS_CODIGO,
            "fallidos": NotificacionEnviada.objects.filter(enviado_en__isnull=True).exclude(error="").count(),
        }
        return TemplateResponse(request, "admin/commerce/grupotelegram/estado.html", contexto)


@admin.action(description="Marcar como atendidos")
def marcar_atendido(modeladmin, request, queryset):
    messages.success(request, f"{queryset.update(atendido=True)} mensaje(s) marcados como atendidos.")


@admin.register(MensajeContacto)
class MensajeContactoAdmin(admin.ModelAdmin):
    list_display = ("created_at", "nombre", "asunto", "email", "telefono", "referencia_pedido", "atendido")
    list_filter = ("atendido", FechaRecenteFilter)
    search_fields = ("nombre", "email", "asunto", "mensaje", "referencia_pedido")
    list_editable = ("atendido",)
    actions = [marcar_atendido]
    readonly_fields = (
        "nombre", "email", "telefono", "asunto", "mensaje", "referencia_pedido",
        "autorizo_datos_en", "version_politica_datos", "ip", "created_at",
    )
    fieldsets = (
        (None, {"fields": ("atendido", "created_at", "asunto", "mensaje", "referencia_pedido")}),
        ("Contacto", {"fields": ("nombre", "email", "telefono")}),
        ("Autorización (Ley 1581)", {"classes": ("collapse",), "fields": ("autorizo_datos_en", "version_politica_datos", "ip")}),
    )

    def has_add_permission(self, request):
        return False
