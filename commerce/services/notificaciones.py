"""Avisos de pagos: Telegram al equipo y correo al comprador.

| Evento del pago | Aviso                                                       |
|-----------------|-------------------------------------------------------------|
| aprobado        | Telegram «Nuevo pedido pagado» + correo «Recibimos tu pago» |
| rechazado       | Telegram «Pago rechazado · contactar cliente»               |
| pendiente       | nada                                                        |

`registrar_eventos` se llama desde `wompi.procesar_transaccion` dentro de su transacción:
crea una fila `NotificacionEnviada` por (pago, tipo) — la restricción única garantiza que
los reintentos de Wompi o la reconciliación de `/checkout/response` no dupliquen avisos — y
programa el envío para después del commit. Un fallo de envío nunca afecta el pago: queda en
`error` y `reenviar_notificaciones` lo reintenta.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from urllib.parse import quote

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from ..models import DetallePedido, NotificacionEnviada, Pago
from . import telegram

logger = logging.getLogger(__name__)

TIPOS_POR_ESTADO = {
    'aprobado': ('aprobado_equipo', 'aprobado_comprador'),
    'rechazado': ('rechazado_equipo',),
}
_MARCAS = {'VISA': 'Visa', 'MASTERCARD': 'Mastercard', 'AMEX': 'American Express'}
_MEDIOS = {
    'CARD': 'Tarjeta', 'NEQUI': 'Nequi', 'PSE': 'PSE', 'BANCOLOMBIA_TRANSFER': 'Bancolombia',
    'BANCOLOMBIA_QR': 'QR Bancolombia', 'DAVIPLATA': 'DaviPlata', 'PCOL': 'Puntos Colombia',
}


# ---------------------------------------------------------------- formato

def _cop(valor) -> str:
    entero = int(Decimal(valor or 0).quantize(Decimal('1')))
    return '$' + f'{entero:,}'.replace(',', '.')


def _url_backend(nombre: str, *args) -> str:
    return (getattr(settings, 'ADMIN_BASE_URL', '') or '').rstrip('/') + reverse(nombre, args=args)


def _url_tienda(ruta: str) -> str:
    return (getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/') + ruta


def _medio_pago(pago: Pago) -> str:
    tx = pago.raw_response or {}
    tipo = tx.get('payment_method_type') or ''
    medio = _MEDIOS.get(tipo, tipo.title() or '—')
    extra = (tx.get('payment_method') or {}).get('extra') or {}
    if tipo == 'CARD' and extra.get('last_four'):
        marca = str(extra.get('brand') or '').upper()
        return f"{_MARCAS.get(marca, marca.title() or 'Tarjeta')} •••• {extra['last_four']}"
    return medio


def _entrega(pedido) -> str:
    dmin, dmax = pedido.entrega_dias_min, pedido.entrega_dias_max
    if not (dmin and dmax):
        return ''
    if dmin == dmax:
        return f'{dmin} día hábil' if dmin == 1 else f'{dmin} días hábiles'
    return f'{dmin} a {dmax} días hábiles'


def _destino(pedido) -> str:
    return ', '.join(x for x in (pedido.municipio_destino_nombre, pedido.departamento_destino_nombre) if x)


def _detalles(pedido):
    return list(
        DetallePedido.objects.filter(id_pedido=pedido)
        .select_related('id_producto', 'id_envio__id_productor')
        .order_by('id_envio_id', 'pk')
    )


def _productor(detalle) -> str:
    envio = detalle.id_envio if detalle.id_envio_id else None
    return getattr(getattr(envio, 'id_productor', None), 'nombre', '') or 'Sin productor'


def _primer_nombre(pedido) -> str:
    return pedido.comprador_nombre.split(' ')[0] if pedido.comprador_nombre else ''


def _whatsapp(pedido, referencia: str) -> str | None:
    telefono = ''.join(c for c in pedido.comprador_telefono if c.isdigit())
    if len(telefono) != 10:
        return None
    saludo = f'Hola {_primer_nombre(pedido)}, te escribimos de Autóctonos sobre tu pedido {referencia}.'
    return f'https://wa.me/57{telefono}?text={quote(saludo)}'


def _lineas_productos(detalles, limite: int = 25) -> list[str]:
    lineas, productor_actual = [], None
    for d in detalles[:limite]:
        productor = _productor(d)
        if productor != productor_actual:
            lineas.append(f'<i>{escape(productor)}</i>')
            productor_actual = productor
        lineas.append(f'  • {d.cantidad} × {escape(d.id_producto.nombre)} — {_cop(d.subtotal)}')
    if len(detalles) > limite:
        lineas.append(f'  … y {len(detalles) - limite} producto(s) más (ver en el admin)')
    return lineas


def _unir(lineas) -> str:
    return '\n'.join(linea for linea in lineas if linea is not None)


# ---------------------------------------------------------------- mensajes

def mensaje_aprobado(pago: Pago) -> tuple[str, list[tuple[str, str]]]:
    pedido = pago.id_pedido
    e = escape
    entrega = _entrega(pedido)
    texto = _unir([
        f'✅ <b>Nuevo pedido pagado</b> · {_cop(pedido.total)}',
        f'<code>{e(pago.referencia)}</code>',
        '',
        '<b>Cliente</b>',
        e(pedido.comprador_nombre),
        f'📞 {e(pedido.comprador_telefono)}' if pedido.comprador_telefono else None,
        f'✉️ {e(pedido.comprador_email)}',
        (f'🪪 {e(pedido.comprador_tipo_documento)} {e(pedido.comprador_documento)}'
         if pedido.comprador_documento else None),
        '',
        '<b>Entrega</b>',
        e(pedido.direccion_entrega) if pedido.direccion_entrega else '(sin dirección registrada)',
        e(_destino(pedido)) + (f' · CP {e(pedido.codigo_postal)}' if pedido.codigo_postal else ''),
        f'Estimado: {entrega}' if entrega else None,
        '',
        '<b>Productos</b>',
        *_lineas_productos(_detalles(pedido)),
        '',
        f'Productos {_cop(pedido.subtotal_productos)} · Envío {_cop(pedido.envio)}',
        f'<b>Total {_cop(pedido.total)}</b> · {e(_medio_pago(pago))}',
        f'📝 {e(pedido.notas)}' if pedido.notas else None,
    ])
    botones = [('Abrir en el admin', _url_backend('admin:commerce_pedido_change', pedido.pk))]
    if wa := _whatsapp(pedido, pago.referencia):
        botones.append(('WhatsApp al cliente', wa))
    return texto, botones


def mensaje_rechazado(pago: Pago) -> tuple[str, list[tuple[str, str]]]:
    pedido = pago.id_pedido
    e = escape
    tx = pago.raw_response or {}
    motivo = str(tx.get('status_message') or '').strip() or 'Wompi no indicó el motivo'
    texto = _unir([
        f'❌ <b>Pago rechazado</b> · {_cop(pedido.total)}',
        f'<code>{e(pago.referencia)}</code>',
        f'Motivo: {e(motivo[:200])} ({e(_medio_pago(pago))})',
        '',
        '<b>Contactar al cliente</b>',
        e(pedido.comprador_nombre),
        f'📞 {e(pedido.comprador_telefono)}' if pedido.comprador_telefono else None,
        f'✉️ {e(pedido.comprador_email)}',
        f'Destino: {e(_destino(pedido))}' if _destino(pedido) else None,
        '',
        '<b>Intentó comprar</b>',
        *[f'  • {d.cantidad} × {e(d.id_producto.nombre)}' for d in _detalles(pedido)[:25]],
        '',
        'Escríbele para ayudarle a completar la compra.',
    ])
    botones = []
    if wa := _whatsapp(pedido, pago.referencia):
        botones.append(('WhatsApp al cliente', wa))
    botones.append(('Abrir en el admin', _url_backend('admin:commerce_pedido_change', pedido.pk)))
    return texto, botones


def correo_comprador(pago: Pago) -> EmailMultiAlternatives:
    pedido = pago.id_pedido
    contexto = {
        'nombre': _primer_nombre(pedido),
        'referencia': pago.referencia,
        'items': [
            {'nombre': d.id_producto.nombre, 'cantidad': d.cantidad, 'subtotal': _cop(d.subtotal)}
            for d in _detalles(pedido)
        ],
        'subtotal': _cop(pedido.subtotal_productos),
        'envio': _cop(pedido.envio),
        'descuento': _cop(pedido.descuento_envio) if pedido.descuento_envio else '',
        'total': _cop(pedido.total),
        'medio_pago': _medio_pago(pago),
        'destino': _destino(pedido),
        'direccion': pedido.direccion_entrega,
        'entrega': _entrega(pedido),
        'url_tienda': _url_tienda('/'),
        'url_politica': _url_tienda('/legal/tratamiento-de-datos'),
        'url_terminos': _url_tienda('/legal/terminos'),
        'correo_contacto': settings.EMAIL_REPLY_TO,
    }
    correo = EmailMultiAlternatives(
        subject=f'Recibimos tu pago · Pedido {pago.referencia}',
        body=render_to_string('commerce/email/pago_recibido.txt', contexto),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[pedido.comprador_email],
        reply_to=[settings.EMAIL_REPLY_TO] if settings.EMAIL_REPLY_TO else None,
    )
    correo.attach_alternative(render_to_string('commerce/email/pago_recibido.html', contexto), 'text/html')
    return correo


# ---------------------------------------------------------------- envío

def correo_configurado() -> bool:
    """Hay cuenta SMTP. Sin ella no se registra el correo al comprador: Django usaría el
    backend de consola y dejaría los datos del comprador en los logs del servidor."""
    return bool(settings.EMAIL_HOST_USER)


def registrar_eventos(pago: Pago, nuevo_estado: str) -> None:
    """Crea los avisos del cambio de estado y programa su envío tras el commit.

    Llamar dentro de la transacción que cambió el estado del pago.
    """
    for tipo in TIPOS_POR_ESTADO.get(nuevo_estado, ()):
        if tipo == 'aprobado_comprador' and not correo_configurado():
            continue
        try:
            with transaction.atomic():
                aviso = NotificacionEnviada.objects.create(id_pago=pago, tipo=tipo)
        except IntegrityError:
            continue  # ya se registró este aviso: no se repite
        transaction.on_commit(lambda id_aviso=aviso.pk: enviar_aviso(id_aviso))


def enviar_aviso(id_aviso: int) -> bool:
    """Envía un aviso registrado. Devuelve True si salió; nunca lanza."""
    aviso = NotificacionEnviada.objects.select_related('id_pago__id_pedido').get(pk=id_aviso)
    if aviso.enviado_en:
        return True
    pago = aviso.id_pago
    try:
        if aviso.tipo == 'aprobado_equipo':
            telegram.enviar(*mensaje_aprobado(pago))
        elif aviso.tipo == 'rechazado_equipo':
            telegram.enviar(*mensaje_rechazado(pago))
        elif aviso.tipo == 'aprobado_comprador':
            correo_comprador(pago).send(fail_silently=False)
        error = ''
    except telegram.ErrorTelegram as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001 — un aviso jamás rompe el flujo del pago
        error = f'{type(e).__name__}: {str(e)[:200]}'
    NotificacionEnviada.objects.filter(pk=aviso.pk).update(
        enviado_en=None if error else timezone.now(),
        error=error[:300],
        intentos=aviso.intentos + 1,
        updated_at=timezone.now(),
    )
    if error:
        logger.error('Aviso %s de %s no enviado: %s', aviso.tipo, pago.referencia, error)
    return not error


# ---------------------------------------------------------------- contacto

def mensaje_contacto(contacto) -> tuple[str, list[tuple[str, str]]]:
    e = escape
    texto = _unir([
        '✉️ <b>Nuevo mensaje de contacto</b>',
        f'<b>{e(contacto.asunto)}</b>',
        '',
        e(contacto.nombre),
        f'📞 {e(contacto.telefono)}' if contacto.telefono else None,
        f'✉️ {e(contacto.email)}',
        f'Pedido: <code>{e(contacto.referencia_pedido)}</code>' if contacto.referencia_pedido else None,
        '',
        e(contacto.mensaje[:1500]),
    ])
    botones = [('Abrir en el admin', _url_backend('admin:commerce_mensajecontacto_change', contacto.pk))]
    telefono = ''.join(c for c in contacto.telefono if c.isdigit())
    if len(telefono) == 10:
        saludo = f'Hola {contacto.nombre.split(" ")[0]}, te escribimos de Autóctonos por tu mensaje.'
        botones.append(('WhatsApp', f'https://wa.me/57{telefono}?text={quote(saludo)}'))
    return texto, botones


def notificar_contacto(id_mensaje: int) -> bool:
    """Avisa al grupo un mensaje de contacto. Nunca lanza: el mensaje ya quedó guardado."""
    from ..models import MensajeContacto
    try:
        telegram.enviar(*mensaje_contacto(MensajeContacto.objects.get(pk=id_mensaje)))
        return True
    except Exception as error:  # noqa: BLE001
        logger.error('Aviso de contacto %s no enviado: %s', id_mensaje, str(error)[:200])
        return False
