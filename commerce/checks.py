"""System check de la configuración de Wompi (corre en `runserver`, `migrate`, `check`).

- Sin ninguna llave: Warning. El sitio funciona; el checkout responde 503.
- Llaves presentes pero mal (prefijo inválido, ambientes mezclados, sandbox con
  DEBUG=False sin `WOMPI_PERMITIR_SANDBOX`): Error, para que el `migrate` del deploy
  falle antes de reiniciar gunicorn y nunca se cobre con una configuración rota.

Los mensajes nunca incluyen el valor de una llave.
"""

from django.conf import settings
from django.core.checks import Error, Warning, register

from .services.wompi import _PREFIJOS, ConfiguracionWompiInvalida, obtener_config


@register()
def revisar_config_wompi(app_configs, **kwargs):
    if not any((getattr(settings, nombre, '') or '').strip() for nombre in _PREFIJOS):
        return [Warning(
            "Wompi no está configurado: el checkout responderá 503.",
            hint="Define WOMPI_PUBLIC_KEY, WOMPI_PRIVATE_KEY, WOMPI_INTEGRITY_SECRET y WOMPI_EVENTS_SECRET.",
            id='commerce.W001',
        )]
    try:
        obtener_config()
    except ConfiguracionWompiInvalida as error:
        return [Error(str(error), id='commerce.E001')]
    return []
