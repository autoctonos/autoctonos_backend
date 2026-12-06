"""Integración con Wompi: Web Checkout (redirect) + eventos + consulta de transacciones.

Docs: https://docs.wompi.co/docs/colombia/widget-checkout-web/ y .../eventos/

Reglas de seguridad que este módulo sostiene:

- Las cuatro credenciales viven sólo en Django (settings). El navegador recibe la llave
  pública y la firma de integridad ya calculada; nunca el secreto.
- El monto que se firma sale de `Pago.monto`, que `order_creation` copió de la
  cotización del backend. En centavos y con `Decimal`, nunca con `float`.
- Un evento sólo sirve de aviso: se verifica su checksum y, aun así, el estado se toma
  de la consulta autenticada a la API de Wompi (`consultar_transaccion`, con la llave
  privada). El checksum de Wompi no cubre la referencia (por defecto firma id, status y
  monto), así que confiar en el cuerpo del evento permitiría redirigir un evento real
  hacia otro pedido.
- `aprobado` es final; un aprobado cuyo monto o moneda no coincide con el Pago no se
  aplica.
- El ambiente (sandbox / producción) lo deciden los prefijos de las llaves. No hay una
  bandera aparte que pueda quedar desalineada con ellas.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import Pago, Pedido
from .notificaciones import registrar_eventos

logger = logging.getLogger(__name__)

CHECKOUT_URL = 'https://checkout.wompi.co/p/'
MONEDA = 'COP'
TIMEOUT_API_SEGUNDOS = 8

_API_BASE = {
    'test': 'https://sandbox.wompi.co/v1',
    'prod': 'https://production.wompi.co/v1',
}

# Prefijos documentados en https://docs.wompi.co/docs/colombia/ambientes-y-llaves/
_PREFIJOS = {
    'WOMPI_PUBLIC_KEY': ('pub_test_', 'pub_prod_'),
    'WOMPI_PRIVATE_KEY': ('prv_test_', 'prv_prod_'),
    'WOMPI_INTEGRITY_SECRET': ('test_integrity_', 'prod_integrity_'),
    'WOMPI_EVENTS_SECRET': ('test_events_', 'prod_events_'),
}

ESTADO_POR_STATUS = {
    'APPROVED': 'aprobado',
    'DECLINED': 'rechazado',
    'ERROR': 'rechazado',
    'VOIDED': 'rechazado',
    'PENDING': 'pendiente',
}

# Ids de transacción de Wompi: `01-1531231271-19365`, `15113-1667311627-28290`…
_ID_TRANSACCION_RE = re.compile(r'^[A-Za-z0-9-]{1,64}$')


class ConfiguracionWompiInvalida(Exception):
    """Faltan llaves, tienen prefijos inválidos o mezclan ambientes. El mensaje nunca
    incluye el valor de ninguna llave."""


class ErrorConsultaWompi(Exception):
    """La API de Wompi no respondió o respondió algo inesperado."""


@dataclass(frozen=True)
class ConfigWompi:
    ambiente: str  # 'test' | 'prod'
    llave_publica: str
    # repr=False: que un log o un traceback de la config no imprima los secretos.
    llave_privada: str = field(repr=False)
    secreto_integridad: str = field(repr=False)
    secreto_eventos: str = field(repr=False)

    @property
    def api_base(self) -> str:
        return _API_BASE[self.ambiente]


def obtener_config() -> ConfigWompi:
    valores = {nombre: (getattr(settings, nombre, '') or '').strip() for nombre in _PREFIJOS}

    faltan = [nombre for nombre, valor in valores.items() if not valor]
    if faltan:
        raise ConfiguracionWompiInvalida(f"Faltan variables de Wompi: {', '.join(faltan)}.")

    ambientes = set()
    for nombre, valor in valores.items():
        prefijo_test, prefijo_prod = _PREFIJOS[nombre]
        if valor.startswith(prefijo_test):
            ambientes.add('test')
        elif valor.startswith(prefijo_prod):
            ambientes.add('prod')
        else:
            raise ConfiguracionWompiInvalida(
                f"{nombre} no tiene un prefijo de Wompi válido ({prefijo_test}… o {prefijo_prod}…)."
            )
    if len(ambientes) != 1:
        raise ConfiguracionWompiInvalida(
            "Las variables de Wompi mezclan llaves de sandbox (test) y de producción (prod)."
        )

    ambiente = ambientes.pop()
    exigir_produccion = getattr(settings, 'WOMPI_EXIGIR_PRODUCCION', not settings.DEBUG)
    if ambiente == 'test' and exigir_produccion and not getattr(settings, 'WOMPI_PERMITIR_SANDBOX', False):
        raise ConfiguracionWompiInvalida(
            "Llaves de sandbox con DEBUG=False. Si es un ensayo en el servidor, define "
            "WOMPI_PERMITIR_SANDBOX=1; para cobrar de verdad usa las llaves de producción."
        )

    return ConfigWompi(
        ambiente=ambiente,
        llave_publica=valores['WOMPI_PUBLIC_KEY'],
        llave_privada=valores['WOMPI_PRIVATE_KEY'],
        secreto_integridad=valores['WOMPI_INTEGRITY_SECRET'],
        secreto_eventos=valores['WOMPI_EVENTS_SECRET'],
    )


# ------------------------------------------------------------------ checkout


def monto_en_centavos(monto: Decimal) -> int:
    """`18950.00` → `1895000`. Exacto: falla si sobra una fracción de centavo."""
    if isinstance(monto, float):
        raise TypeError("El monto debe ser Decimal, no float.")
    centavos = Decimal(monto) * 100
    if centavos != centavos.to_integral_value():
        raise ValueError(f"El monto {monto} tiene fracciones de centavo.")
    if centavos <= 0:
        raise ValueError("El monto debe ser positivo.")
    return int(centavos)


def formatear_expiracion(fecha) -> str:
    """ISO 8601 en UTC, el formato de los ejemplos de Wompi: `2023-06-09T20:28:50.000Z`."""
    return fecha.astimezone(dt_timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def firma_integridad(referencia: str, centavos: int, moneda: str, expiracion: str, secreto: str) -> str:
    """SHA256 de `<referencia><centavos><moneda><expiracion><secreto>`, sin separadores."""
    base = f"{referencia}{centavos}{moneda}{expiracion}{secreto}"
    return hashlib.sha256(base.encode('utf-8')).hexdigest()


def datos_checkout(pago: Pago, config: ConfigWompi) -> dict:
    """Lo que el frontend necesita para armar el formulario de Web Checkout. No incluye
    ningún secreto: la firma ya va calculada."""
    centavos = monto_en_centavos(pago.monto)
    expiracion = formatear_expiracion(
        pago.created_at + timedelta(hours=settings.WOMPI_EXPIRACION_HORAS)
    )
    return {
        'url': CHECKOUT_URL,
        'llave_publica': config.llave_publica,
        'referencia': pago.referencia,
        'monto_en_centavos': centavos,
        'moneda': pago.moneda,
        'expiracion': expiracion,
        'firma_integridad': firma_integridad(
            pago.referencia, centavos, pago.moneda, expiracion, config.secreto_integridad
        ),
    }


# ------------------------------------------------------------------ eventos


def _valor_en(data: dict, ruta: str):
    valor = data
    for clave in ruta.split('.'):
        if not isinstance(valor, dict) or clave not in valor:
            raise KeyError(ruta)
        valor = valor[clave]
    return valor


def verificar_evento(payload: dict, config: ConfigWompi) -> bool:
    """Checksum de https://docs.wompi.co/docs/colombia/eventos/: SHA256 de los valores
    de `data` que lista `signature.properties` (en ese orden; la lista no se hardcodea
    porque Wompi puede cambiarla) + `timestamp` + secreto de eventos.

    Exige además que el evento sea del mismo ambiente que las llaves y que la firma
    cubra el id de la transacción, que es lo único que se usa del cuerpo.
    """
    if not isinstance(payload, dict) or payload.get('environment') != config.ambiente:
        return False
    firma = payload.get('signature')
    data = payload.get('data')
    timestamp = payload.get('timestamp')
    if not isinstance(firma, dict) or not isinstance(data, dict) or timestamp is None:
        return False
    propiedades = firma.get('properties')
    recibido = firma.get('checksum')
    if not isinstance(propiedades, list) or not propiedades or not isinstance(recibido, str):
        return False
    if 'transaction.id' not in propiedades:
        return False

    partes = []
    try:
        for propiedad in propiedades:
            valor = _valor_en(data, str(propiedad))
            partes.append('' if valor is None else str(valor))
    except KeyError:
        return False
    partes.append(str(timestamp))
    partes.append(config.secreto_eventos)

    esperado = hashlib.sha256(''.join(partes).encode('utf-8')).hexdigest()
    return hmac.compare_digest(esperado.lower(), recibido.strip().lower())


def id_transaccion_valido(id_transaccion) -> bool:
    return isinstance(id_transaccion, str) and bool(_ID_TRANSACCION_RE.match(id_transaccion))


# ------------------------------------------------------------------ API


def consultar_transaccion(id_transaccion: str, config: ConfigWompi) -> dict | None:
    """`GET /v1/transactions/{id}` autenticado con la llave privada (Wompi ya no responde
    a consultas sin autenticar). `None` si Wompi no conoce la transacción."""
    if not id_transaccion_valido(id_transaccion):
        return None
    try:
        respuesta = requests.get(
            f"{config.api_base}/transactions/{id_transaccion}",
            headers={'Authorization': f"Bearer {config.llave_privada}", 'Accept': 'application/json'},
            timeout=TIMEOUT_API_SEGUNDOS,
        )
    except requests.RequestException as error:
        raise ErrorConsultaWompi(f"Wompi no respondió: {type(error).__name__}") from None

    if respuesta.status_code == 404:
        return None
    if respuesta.status_code != 200:
        raise ErrorConsultaWompi(f"Wompi respondió HTTP {respuesta.status_code}")
    try:
        datos = respuesta.json().get('data')
    except (ValueError, AttributeError):
        datos = None
    if not isinstance(datos, dict):
        raise ErrorConsultaWompi("Respuesta de Wompi sin `data`.")
    return datos


# ------------------------------------------------------------------ estado del pago


def _monto_coincide(tx: dict, pago: Pago) -> bool:
    try:
        return (
            int(tx.get('amount_in_cents')) == monto_en_centavos(pago.monto)
            and tx.get('currency') == pago.moneda
        )
    except (TypeError, ValueError):
        return False


@transaction.atomic
def procesar_transaccion(tx: dict) -> Pago | None:
    """Aplica al Pago el estado de una transacción **obtenida de la API de Wompi**.

    Idempotente: la misma transacción con el mismo estado no repite efectos.
    - `aprobado` es final: nada posterior lo cambia.
    - Un rechazo cancela el Pedido; si luego se aprueba un reintento con la misma
      referencia, el Pedido vuelve a `pendiente`.
    - Un aprobado cuyo monto o moneda no coincide con el Pago no se aplica (queda en
      `raw_response` para revisión).
    """
    referencia = tx.get('reference') or ''
    try:
        pago = Pago.objects.select_for_update().get(referencia=referencia)
    except Pago.DoesNotExist:
        logger.warning("Wompi: transacción con referencia desconocida")
        return None

    if pago.estado == 'aprobado':
        return pago

    status = str(tx.get('status') or '').upper()
    nuevo_estado = ESTADO_POR_STATUS.get(status)
    id_transaccion = str(tx.get('id') or '')
    if nuevo_estado is None:
        logger.warning("Wompi: estado desconocido %r para %s", status, pago.referencia)
        return pago

    if nuevo_estado == 'aprobado' and not _monto_coincide(tx, pago):
        logger.error("Wompi: aprobado con monto/moneda distintos para %s; no se aplica", pago.referencia)
        pago.raw_response = tx
        pago.save(update_fields=['raw_response', 'updated_at'])
        return pago

    if (
        pago.estado == nuevo_estado
        and pago.estado_pasarela == status
        and pago.transaction_id == id_transaccion
        and pago.firma_valida
    ):
        return pago

    pago.estado = nuevo_estado
    pago.estado_pasarela = status
    pago.transaction_id = id_transaccion or pago.transaction_id
    pago.raw_response = tx
    # «Verificado contra la pasarela»: el estado vino de la API autenticada de Wompi.
    pago.firma_valida = True
    if nuevo_estado != 'pendiente':
        pago.confirmado_en = timezone.now()
    pago.save()
    logger.info("Wompi: pago %s → %s", pago.referencia, nuevo_estado)

    # Avisos (Telegram al equipo, correo al comprador): una vez por pago y evento, después
    # del commit; un fallo de envío no afecta el pago.
    registrar_eventos(pago, nuevo_estado)

    # El estado de Pago (cobro) y el de Pedido (logística) son cosas distintas: un pago
    # aprobado no adelanta el pedido a "enviado"/"entregado", eso lo decide el despacho.
    if nuevo_estado == 'rechazado':
        Pedido.objects.filter(pk=pago.id_pedido_id, estado='pendiente').update(estado='cancelado')
    elif nuevo_estado == 'aprobado':
        Pedido.objects.filter(pk=pago.id_pedido_id, estado='cancelado').update(estado='pendiente')

    return pago
