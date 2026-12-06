from django.db import models
from users.models import Usuario
from products.models import Producto
from locations.models import Municipio

ESTADO_CHOICES = [
    ('pendiente', 'Pendiente'),
    ('enviado', 'Enviado'),
    ('entregado', 'Entregado'),
    ('cancelado', 'Cancelado'),
]
ESTADO_PAGO_CHOICES = [
    ('pendiente', 'Pendiente'),
    ('aprobado', 'aprobado'),
    ('rechazado', 'rechazado'),
]
ESTADO_ENVIO_CHOICES = [
    ('preparación', 'Preparación'),
    ('camino', 'Camino'),
    ('entregado', 'Entregado'),
]

class Pedido(models.Model):
    id_pedido = models.AutoField(primary_key=True)
    # Checkout es guest: el comprador no siempre está logueado.
    id_usuario = models.ForeignKey(Usuario, on_delete=models.CASCADE, null=True, blank=True, db_index=True)
    estado = models.CharField(
        max_length=25,
        choices=ESTADO_CHOICES,
        default='pendiente',
    )

    # Snapshot del comprador al momento de la compra (no depende de que exista un Usuario).
    comprador_nombre = models.CharField(max_length=255, default='')
    comprador_email = models.EmailField(default='')
    comprador_telefono = models.CharField(max_length=30, blank=True, default='')
    comprador_tipo_documento = models.CharField(max_length=20, blank=True, default='')
    comprador_documento = models.CharField(max_length=30, blank=True, default='')
    notas = models.TextField(blank=True, default='')

    direccion_entrega = models.CharField('dirección de entrega', max_length=255, blank=True, default='')
    codigo_postal = models.CharField('código postal', max_length=10, blank=True, default='')

    acepto_terminos_en = models.DateTimeField('aceptó términos el', null=True, blank=True)
    autorizo_datos_en = models.DateTimeField('autorizó tratamiento de datos el', null=True, blank=True)
    version_terminos = models.CharField('versión de los términos', max_length=20, blank=True, default='')
    version_politica_datos = models.CharField('versión de la política de datos', max_length=20, blank=True, default='')
    ip_consentimiento = models.GenericIPAddressField('IP de la autorización', null=True, blank=True)

    id_municipio_destino = models.ForeignKey(
        Municipio, on_delete=models.PROTECT, null=True, blank=True, related_name='pedidos',
    )
    municipio_destino_nombre = models.CharField(max_length=100, blank=True, default='')
    departamento_destino_nombre = models.CharField(max_length=100, blank=True, default='')

    subtotal_productos = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    flete = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    sobreflete = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    empaque = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    descuento_envio = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    envio = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    moneda = models.CharField(max_length=3, default='COP')

    entrega_dias_min = models.PositiveSmallIntegerField(null=True, blank=True)
    entrega_dias_max = models.PositiveSmallIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, null=False)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(default=None, null=True)

    def __str__(self):
        quien = self.id_usuario.username if self.id_usuario_id else self.comprador_nombre
        return f"Pedido {self.id_pedido} - {quien}"

    class Meta:
        verbose_name = "Pedido"
        verbose_name_plural = "Pedidos"
        ordering = ['-created_at']


class Envio(models.Model):
    """Una guía: todo lo que un productor despacha desde un mismo municipio de origen.

    Un Pedido puede tener varios Envios (uno por cada `GrupoEnvio` que devuelve
    `shipping.services.quote.cotizar`). La dirección/teléfono de entrega es una sola por
    pedido (vive en `Pedido`); lo que cambia por grupo es el origen y su tarifa.
    """
    id_envio = models.AutoField(primary_key=True)
    id_pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, null=False, db_index=True, related_name='envios')

    id_productor = models.ForeignKey(
        'productores.Productor', on_delete=models.PROTECT, related_name='envios',
    )
    id_municipio_origen = models.ForeignKey(
        Municipio, on_delete=models.PROTECT, related_name='envios_origen',
    )

    # Snapshot del GrupoEnvio cotizado: nunca se recalcula después.
    trayecto_aplicado = models.CharField(max_length=20, default='')
    jerarquia = models.PositiveSmallIntegerField(default=0)
    peso_bruto_kg = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    peso_facturable_kg = models.PositiveIntegerField(default=0)
    kilos_adicionales = models.PositiveIntegerField(default=0)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    valor_kilo_inicial = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    valor_kilo_adicional = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    flete = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    sobreflete = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    peso_frio_kg = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    neveras = models.PositiveSmallIntegerField(default=0)
    empaque = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_grupo = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    entrega_dias_min = models.PositiveSmallIntegerField(null=True, blank=True)
    entrega_dias_max = models.PositiveSmallIntegerField(null=True, blank=True)

    # Tracking logístico: ciclo de vida operativo, independiente del snapshot de cotización.
    estado = models.CharField(
        max_length=255, choices=ESTADO_ENVIO_CHOICES, default='preparación')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Envio {self.id_envio} - Pedido {self.id_pedido_id} - {self.id_productor.nombre}"

    class Meta:
        verbose_name = "Envío"
        verbose_name_plural = "Envíos"
        ordering = ['-created_at']


class DetallePedido(models.Model):
    id_detalle_pedido = models.AutoField(primary_key=True)
    id_pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, null=False, db_index=True)
    id_producto = models.ForeignKey(Producto, on_delete=models.CASCADE, null=False, db_index=True)
    id_envio = models.ForeignKey(
        Envio, on_delete=models.CASCADE, null=True, blank=True, related_name='detalles',
        help_text="Grupo de envío (productor + origen) que despacha esta línea.",
    )
    cantidad = models.IntegerField(null=False)
    precio = models.DecimalField(max_digits=10, decimal_places=2, null=False)

    # Snapshots: el producto puede cambiar de nombre/peso/categoría después de la compra.
    nombre_producto = models.CharField(max_length=255, blank=True, default='')
    peso_unitario_kg = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    requiere_frio = models.BooleanField(default=False)

    def __str__(self):
        return f"Detalle de pedido {self.id_detalle_pedido} - {self.id_pedido.id_pedido} - {self.id_producto.nombre}"

    class Meta:
        verbose_name = "Detalle de Pedido"
        verbose_name_plural = "Detalles de Pedidos"


class Pago(models.Model):
    id_pago = models.AutoField(primary_key=True)
    id_pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, null=False, db_index=True)
    id_usuario = models.ForeignKey(Usuario, on_delete=models.CASCADE, null=True, blank=True, db_index=True)
    metodo_pago = models.CharField(max_length=25, null=False)
    estado = models.CharField(
        max_length=25, choices=ESTADO_PAGO_CHOICES, default='pendiente')

    # Vínculo con la pasarela (Wompi; los pagos históricos son de PayU, `metodo_pago`
    # lo dice): referencia propia (nunca la que mande el cliente) + lo que la pasarela
    # reporta de la transacción. Los `db_column` conservan los nombres de columna de la
    # época de PayU: renombrar sólo en Django evita que el deploy rompa a los procesos
    # viejos que siguen corriendo mientras se aplica la migración.
    referencia = models.CharField(max_length=64, unique=True, db_index=True, db_column='referencia_payu')
    transaction_id = models.CharField(max_length=64, blank=True, default='')
    # Obsoleto (sólo PayU lo llenaba). Nada lo lee; la columna se borra en un release
    # posterior, no en el mismo que dejó de usarla.
    order_id_payu = models.CharField(max_length=64, blank=True, default='')
    monto = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    moneda = models.CharField(max_length=3, default='COP')
    # Estado crudo de la pasarela (`APPROVED`, `DECLINED`, `PENDING`…).
    estado_pasarela = models.CharField(max_length=10, blank=True, default='', db_column='estado_payu')
    raw_response = models.JSONField(null=True, blank=True)
    firma_valida = models.BooleanField(default=False)
    confirmado_en = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, null=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        quien = self.id_usuario.username if self.id_usuario_id else self.referencia
        return f"Pago {self.id_pago} - {self.id_pedido.id_pedido} - {quien}"

    class Meta:
        verbose_name = "Pago"
        verbose_name_plural = "Pagos"
        ordering = ['-created_at']



class NotificacionEnviada(models.Model):
    """Registro de cada aviso de un pago: garantiza que salga una sola vez por evento y deja
    ver en el admin si salió o falló (los fallidos los reintenta `reenviar_notificaciones`)."""

    TIPO_CHOICES = [
        ('aprobado_equipo', 'Telegram: pedido pagado'),
        ('rechazado_equipo', 'Telegram: pago rechazado'),
        ('aprobado_comprador', 'Correo al comprador: pago recibido'),
    ]

    id_pago = models.ForeignKey(Pago, on_delete=models.CASCADE, related_name='notificaciones')
    tipo = models.CharField(max_length=30, choices=TIPO_CHOICES)
    enviado_en = models.DateTimeField('enviado el', null=True, blank=True)
    intentos = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.get_tipo_display()} · {self.id_pago.referencia}'

    class Meta:
        verbose_name = 'Aviso'
        verbose_name_plural = 'Avisos'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['id_pago', 'tipo'], name='notificacion_unica_por_pago_y_tipo'),
        ]


class GrupoTelegram(models.Model):
    """Grupo de Telegram del equipo que recibe los avisos de pedidos (una sola fila).

    El token del bot NO vive aquí: es una credencial y va en `TELEGRAM_BOT_TOKEN` (.env).
    El `chat_id` lo guarda el backend al vincular el grupo con un código de un uso.
    """

    chat_id = models.BigIntegerField(null=True, blank=True)
    titulo = models.CharField('grupo', max_length=255, blank=True, default='')
    activo = models.BooleanField(default=True)
    vinculado_en = models.DateTimeField('vinculado el', null=True, blank=True)
    codigo_hash = models.CharField(max_length=64, blank=True, default='')
    codigo_creado_en = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.titulo or 'Grupo de Telegram'

    @classmethod
    def actual(cls) -> 'GrupoTelegram':
        grupo, _ = cls.objects.get_or_create(pk=1)
        return grupo

    @property
    def vinculado(self) -> bool:
        return self.chat_id is not None

    class Meta:
        verbose_name = 'Telegram'
        verbose_name_plural = 'Telegram'


class MensajeContacto(models.Model):
    """Mensaje del formulario /contacto. Se guarda aquí (fuente de verdad) y se avisa al
    grupo de Telegram del equipo."""

    nombre = models.CharField(max_length=80)
    email = models.EmailField(max_length=254)
    telefono = models.CharField('teléfono', max_length=20, blank=True, default='')
    asunto = models.CharField(max_length=120)
    mensaje = models.TextField(max_length=1000)
    referencia_pedido = models.CharField('referencia del pedido', max_length=64, blank=True, default='')
    # Prueba de la autorización de tratamiento de datos (Ley 1581).
    autorizo_datos_en = models.DateTimeField('autorizó tratamiento de datos el')
    version_politica_datos = models.CharField('versión de la política de datos', max_length=20)
    ip = models.GenericIPAddressField(null=True, blank=True)
    atendido = models.BooleanField(default=False)
    created_at = models.DateTimeField('recibido el', auto_now_add=True)

    def __str__(self):
        return f'{self.nombre} · {self.asunto}'

    class Meta:
        verbose_name = 'Mensaje de contacto'
        verbose_name_plural = 'Mensajes de contacto'
        ordering = ['-created_at']
