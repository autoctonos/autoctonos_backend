"""Cliente mínimo de la Bot API de Telegram (sólo `requests`, sin librerías).

- El token (`TELEGRAM_BOT_TOKEN`) vive sólo en el `.env`; nunca se escribe en logs ni en
  mensajes de error (las URLs que lo contienen no se registran).
- El grupo se vincula sin webhook público: el admin muestra un código de un uso, alguien
  lo escribe en el grupo como `/vincular@<bot> CODIGO` y el backend lo busca con
  `getUpdates`. El `@bot` es obligatorio: con el *privacy mode* por defecto el bot sólo
  recibe en grupos los comandos dirigidos a él.
- Si el grupo pasa a supergrupo, Telegram responde `migrate_to_chat_id`: se actualiza el
  `chat_id` y se reintenta una vez.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

from ..models import GrupoTelegram

logger = logging.getLogger(__name__)

API = 'https://api.telegram.org'
TIMEOUT = 10
MINUTOS_CODIGO = 15
MAX_TEXTO = 4096
# Sin 0/O/1/I para que se pueda dictar o copiar sin confusiones.
_ALFABETO_CODIGO = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
_COMANDO_RE = re.compile(r'^/vincular(?:@(?P<bot>\w+))?\s+(?P<codigo>[A-Za-z0-9]{6})\s*$')


class ErrorTelegram(Exception):
    """Error al hablar con Telegram. El mensaje nunca incluye el token."""


def token() -> str:
    return (getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or '').strip()


def configurado() -> bool:
    return bool(token())


def _llamar(metodo: str, datos: dict | None = None) -> dict:
    if not configurado():
        raise ErrorTelegram('Los avisos por Telegram todavía no están activos.')
    try:
        respuesta = requests.post(f'{API}/bot{token()}/{metodo}', json=datos or {}, timeout=TIMEOUT)
    except requests.RequestException as error:
        # El texto de la excepción puede contener la URL (con el token): sólo el tipo.
        raise ErrorTelegram(f'Telegram no respondió. Intenta de nuevo en unos minutos. ({type(error).__name__})') from None
    try:
        cuerpo = respuesta.json()
    except ValueError:
        raise ErrorTelegram(f'Respuesta inválida de Telegram (HTTP {respuesta.status_code}).') from None
    if not cuerpo.get('ok'):
        error = ErrorTelegram(
            f"Telegram rechazó {metodo} (HTTP {respuesta.status_code}): "
            f"{str(cuerpo.get('description', ''))[:150]}"
        )
        error.parametros = cuerpo.get('parameters') or {}
        raise error
    return cuerpo.get('result')


def usuario_bot() -> str:
    """`@usuario` del bot (sin la @), con `getMe`."""
    return _llamar('getMe').get('username', '')


def enviar(texto: str, botones: list[tuple[str, str]] | None = None, chat_id: int | None = None) -> None:
    """Envía `texto` (HTML ya escapado) al grupo vinculado.

    `protect_content` impide reenviar y guardar el mensaje (lleva datos de clientes).
    """
    grupo = GrupoTelegram.actual()
    destino = chat_id if chat_id is not None else grupo.chat_id
    if destino is None:
        raise ErrorTelegram('No hay un grupo de Telegram vinculado.')
    if chat_id is None and not grupo.activo:
        raise ErrorTelegram('Los avisos de Telegram están pausados.')
    datos = {
        'chat_id': destino,
        'text': texto[:MAX_TEXTO],
        'parse_mode': 'HTML',
        'protect_content': True,
        'link_preview_options': {'is_disabled': True},
    }
    if botones:
        datos['reply_markup'] = {'inline_keyboard': [[{'text': t, 'url': u}] for t, u in botones]}
    try:
        _llamar('sendMessage', datos)
    except ErrorTelegram as error:
        nuevo = getattr(error, 'parametros', {}).get('migrate_to_chat_id')
        if not nuevo or chat_id is not None:
            raise
        # El grupo se convirtió en supergrupo: nuevo chat_id.
        GrupoTelegram.objects.filter(pk=grupo.pk).update(chat_id=nuevo)
        datos['chat_id'] = nuevo
        _llamar('sendMessage', datos)


# ------------------------------------------------------------------ vinculación

def _hash(codigo: str) -> str:
    return hashlib.sha256(codigo.upper().encode()).hexdigest()


def nuevo_codigo() -> str:
    """Genera y guarda (hasheado) un código de vinculación de un uso."""
    codigo = ''.join(secrets.choice(_ALFABETO_CODIGO) for _ in range(6))
    grupo = GrupoTelegram.actual()
    grupo.codigo_hash = _hash(codigo)
    grupo.codigo_creado_en = timezone.now()
    grupo.save(update_fields=['codigo_hash', 'codigo_creado_en', 'updated_at'])
    return codigo


def codigo_vigente(grupo: GrupoTelegram) -> bool:
    return bool(
        grupo.codigo_hash
        and grupo.codigo_creado_en
        and timezone.now() - grupo.codigo_creado_en <= timedelta(minutes=MINUTOS_CODIGO)
    )


def buscar_vinculacion() -> GrupoTelegram | None:
    """Busca en `getUpdates` el comando con el código vigente; si lo encuentra, vincula el
    grupo, confirma en el chat y devuelve el grupo. None si todavía no llegó."""
    grupo = GrupoTelegram.actual()
    if not codigo_vigente(grupo):
        raise ErrorTelegram('El código venció (dura 15 minutos). Da clic en «Vincular grupo» para generar uno nuevo.')
    bot = usuario_bot().lower()
    actualizaciones = _llamar('getUpdates', {'allowed_updates': ['message'], 'timeout': 0}) or []
    encontrado = None
    for actualizacion in actualizaciones:
        mensaje = actualizacion.get('message') or {}
        chat = mensaje.get('chat') or {}
        m = _COMANDO_RE.match((mensaje.get('text') or '').strip())
        if not m or chat.get('type') not in ('group', 'supergroup'):
            continue
        if m.group('bot') and m.group('bot').lower() != bot:
            continue
        if secrets.compare_digest(_hash(m.group('codigo')), grupo.codigo_hash):
            encontrado = chat
    if actualizaciones:
        # Confirma lo leído para no volver a procesarlo.
        _llamar('getUpdates', {'offset': actualizaciones[-1]['update_id'] + 1, 'timeout': 0})
    if encontrado is None:
        return None

    grupo.chat_id = encontrado['id']
    grupo.titulo = str(encontrado.get('title') or '')[:255]
    grupo.activo = True
    grupo.vinculado_en = timezone.now()
    grupo.codigo_hash = ''
    grupo.codigo_creado_en = None
    grupo.save()
    enviar('✅ <b>Grupo vinculado.</b> Aquí llegarán los pedidos de Autóctonos.')
    return grupo


def desvincular() -> None:
    grupo = GrupoTelegram.actual()
    if grupo.chat_id is not None:
        try:
            enviar('Este grupo ya no recibirá los pedidos de Autóctonos.')
        except ErrorTelegram:
            logger.warning('No se pudo avisar la desvinculación en Telegram')
    grupo.chat_id = None
    grupo.titulo = ''
    grupo.vinculado_en = None
    grupo.codigo_hash = ''
    grupo.codigo_creado_en = None
    grupo.save()
