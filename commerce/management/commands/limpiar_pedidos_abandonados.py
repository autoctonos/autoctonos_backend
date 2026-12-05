"""Marca como `cancelado` los Pedido pendientes que nadie terminó de pagar.

`crear_pedido_pendiente` (services/order_creation.py) persiste el Pedido ANTES de que el
comprador llegue a Wompi: si abandona el checkout, cierra la pestaña, o el precio le
cambió y nunca confirmó, el Pedido queda en `pendiente` para siempre — nadie vuelve a
tocarlo porque el evento de Wompi (`services/wompi.py`) sólo llega si el comprador de
verdad inicia un pago.

Antes de cancelar, los Pago que ya tienen una transacción de Wompi asociada se
reconcilian contra la API (un PSE puede seguir en curso, o el evento pudo perderse): si
Wompi la da por aprobada o pendiente, el pedido no se cancela. Si Wompi no responde, ese
pedido se deja para la próxima corrida.

Sólo reporta por defecto. Escribe con `--apply`. Pensado para correr por cron
(diariamente basta: un pedido "pendiente" con más de un día casi seguro fue abandonado).
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...models import Pago, Pedido
from ...services.wompi import (
    ConfiguracionWompiInvalida,
    ErrorConsultaWompi,
    consultar_transaccion,
    obtener_config,
    procesar_transaccion,
)


class Command(BaseCommand):
    help = "Cancela los Pedido pendientes más viejos que --horas (abandonados en el checkout)."

    def add_arguments(self, parser):
        parser.add_argument(
            '--horas', type=int, default=24,
            help="Antigüedad mínima en horas para considerar un pedido abandonado (default: 24).",
        )
        parser.add_argument(
            '--apply', action='store_true',
            help="Escribe los cambios. Sin esta bandera sólo reporta.",
        )

    def handle(self, *args, **options):
        limite = timezone.now() - timedelta(hours=options['horas'])
        # Un pedido pagado sigue en `pendiente` (logística) hasta que se despacha: nunca
        # se cancela por viejo.
        candidatos = (
            Pedido.objects.filter(estado='pendiente', created_at__lt=limite)
            .exclude(pago__estado='aprobado')
        )

        if options['apply']:
            no_cancelar = self._reconciliar(candidatos)
            candidatos = candidatos.exclude(pk__in=no_cancelar)
        total = candidatos.count()

        if not options['apply']:
            self.stdout.write(self.style.WARNING(
                f"Dry-run: {total} pedido(s) pendientes de hace más de {options['horas']}h "
                "se cancelarían (antes de reconciliar con Wompi). Corre con --apply para escribir."
            ))
            return

        actualizados = candidatos.update(estado='cancelado')
        self.stdout.write(self.style.SUCCESS(
            f"{actualizados} pedido(s) pendientes marcados como cancelados."
        ))

    def _reconciliar(self, candidatos) -> set[int]:
        """Pedidos que NO se deben cancelar: su transacción de Wompi está aprobada, sigue
        pendiente, o no se pudo consultar."""
        pagos = Pago.objects.filter(id_pedido__in=candidatos, metodo_pago='wompi').exclude(transaction_id='')
        if not pagos.exists():
            return set()
        try:
            config = obtener_config()
        except ConfiguracionWompiInvalida as error:
            self.stdout.write(self.style.WARNING(
                f"Sin configuración de Wompi ({error}): no se cancelan los pedidos con transacción."
            ))
            return set(pagos.values_list('id_pedido_id', flat=True))

        no_cancelar = set()
        for pago in pagos:
            try:
                tx = consultar_transaccion(pago.transaction_id, config)
            except ErrorConsultaWompi:
                no_cancelar.add(pago.id_pedido_id)
                continue
            if tx is None:
                continue
            actualizado = procesar_transaccion(tx)
            if actualizado is not None and actualizado.estado in ('aprobado', 'pendiente'):
                no_cancelar.add(pago.id_pedido_id)
        return no_cancelar
