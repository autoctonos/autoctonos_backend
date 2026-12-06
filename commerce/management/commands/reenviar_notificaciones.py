"""Reintenta los avisos de pagos que no salieron (Telegram caído, SMTP mal configurado…).

Sólo los de los últimos `--dias` (default 3): un aviso de hace una semana ya no sirve.
Pensado para el cron diario, junto a `limpiar_pedidos_abandonados`.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from commerce.models import NotificacionEnviada
from commerce.services.notificaciones import enviar_aviso


class Command(BaseCommand):
    help = "Reintenta los avisos de pagos (Telegram / correo) que fallaron."

    def add_arguments(self, parser):
        parser.add_argument("--dias", type=int, default=3)

    def handle(self, *args, dias, **opciones):
        pendientes = NotificacionEnviada.objects.filter(
            enviado_en__isnull=True,
            created_at__gte=timezone.now() - timedelta(days=dias),
        ).order_by("created_at")
        enviados = fallidos = 0
        for id_aviso in pendientes.values_list("pk", flat=True):
            if enviar_aviso(id_aviso):
                enviados += 1
            else:
                fallidos += 1
        if enviados or fallidos:  # en silencio si no había nada: corre cada 30 min en cron
            self.stdout.write(f"{enviados} aviso(s) reenviados, {fallidos} siguen fallando.")
