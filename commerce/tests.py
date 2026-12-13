import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.checks import Error, Warning
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from shipping.services.quote import cotizar
from shipping.services.repository import construir_entrada
from shipping.tests import DatosEnvioMixin

from .checks import revisar_config_wompi
from .models import DetallePedido, Envio, NotificacionEnviada, Pago, Pedido
from .serializers import CompradorSerializer, digito_verificacion_nit
from .services import wompi
from .services.order_creation import crear_pedido_pendiente

COMPRADOR = {
    'nombre': 'Ana Pérez', 'email': 'ana@example.com', 'telefono': '3009998877',
    'tipo_documento': 'CC', 'documento': '123456789',
}

ENTREGA = {'direccion': 'Calle 10 # 5-23', 'codigo_postal': '150001'}
CONSENTIMIENTO = {'terminos': True, 'datos': True, 'version_terminos': '2026-12', 'version_politica': '2026-12'}

LLAVES_SANDBOX = {
    'WOMPI_PUBLIC_KEY': 'pub_test_llavePublica',
    'WOMPI_PRIVATE_KEY': 'prv_test_llavePrivada',
    'WOMPI_INTEGRITY_SECRET': 'test_integrity_secretoIntegridad',
    'WOMPI_EVENTS_SECRET': 'test_events_secretoEventos',
    'WOMPI_PERMITIR_SANDBOX': True,
}


def checksum_evento(valores, timestamp, secreto):
    """Checksum de la doc de Wompi, implementación independiente de la del servicio."""
    base = ''.join(str(v) for v in valores) + str(timestamp) + secreto
    return hashlib.sha256(base.encode('utf-8')).hexdigest()


def evento(tx, secreto=LLAVES_SANDBOX['WOMPI_EVENTS_SECRET'], ambiente='test', timestamp=1530291411):
    return {
        'event': 'transaction.updated',
        'data': {'transaction': tx},
        'environment': ambiente,
        'signature': {
            'properties': ['transaction.id', 'transaction.status', 'transaction.amount_in_cents'],
            'checksum': checksum_evento([tx['id'], tx['status'], tx['amount_in_cents']], timestamp, secreto),
        },
        'timestamp': timestamp,
        'sent_at': '2026-12-05T12:00:00.000Z',
    }


def respuesta_wompi(tx, status_code=200):
    respuesta = mock.Mock(status_code=status_code)
    respuesta.json.return_value = {'data': tx}
    return respuesta


class CrearPedidoServiceTests(DatosEnvioMixin, TestCase):
    """`crear_pedido_pendiente` debe persistir exactamente lo que `quote.cotizar` calcula:
    reusa `shipping.services.repository`/`quote` en vez de recalcular nada distinto."""

    def setUp(self):
        self.crear_datos()

    def test_crea_un_envio_por_grupo_y_totales_coinciden_con_la_cotizacion(self):
        datos = {
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [
                {'id_producto': self.queso.id_producto, 'cantidad': 5},
                {'id_producto': self.sabajon.id_producto, 'cantidad': 1},
            ],
        }
        pedido, pago = crear_pedido_pendiente(datos)

        entrada = construir_entrada(datos['id_municipio_destino'], datos['items'])
        esperado = cotizar(entrada)

        self.assertEqual(Pedido.objects.count(), 1)
        # Dos productores distintos (productor_a: queso, productor_b: sabajón) => 2 Envio.
        self.assertEqual(Envio.objects.filter(id_pedido=pedido).count(), 2)
        self.assertEqual(DetallePedido.objects.filter(id_pedido=pedido).count(), 2)

        self.assertEqual(pedido.total, esperado.totales.total)
        self.assertEqual(pedido.subtotal_productos, esperado.totales.subtotal_productos)
        self.assertEqual(pedido.flete, esperado.totales.flete)
        self.assertEqual(pedido.comprador_nombre, COMPRADOR['nombre'])
        self.assertEqual(pedido.estado, 'pendiente')

        self.assertEqual(pago.estado, 'pendiente')
        self.assertTrue(pago.referencia.startswith('PEDIDO-'))
        # No debe ser el PK secuencial: exponerlo filtraría el volumen de ventas.
        self.assertNotEqual(pago.referencia, f"PEDIDO-{pedido.id_pedido}")
        self.assertEqual(pago.monto, esperado.totales.total)

    def test_producto_no_cotizable_hace_rollback_completo(self):
        sin_peso = self.queso
        sin_peso.peso_kg = None
        sin_peso.save(update_fields=['peso_kg'])

        datos = {
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': sin_peso.id_producto, 'cantidad': 1}],
        }
        with self.assertRaises(Exception):
            crear_pedido_pendiente(datos)

        self.assertEqual(Pedido.objects.count(), 0)
        self.assertEqual(Envio.objects.count(), 0)
        self.assertEqual(Pago.objects.count(), 0)

    def test_referencia_opaca_y_unica(self):
        datos = {
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        }
        _, pago_1 = crear_pedido_pendiente(datos)
        _, pago_2 = crear_pedido_pendiente(datos)
        self.assertNotEqual(pago_1.referencia, pago_2.referencia)
        self.assertTrue(pago_1.referencia.startswith('PEDIDO-'))

    def test_guest_sin_usuario(self):
        datos = {
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        }
        pedido, _ = crear_pedido_pendiente(datos)
        self.assertIsNone(pedido.id_usuario)


@override_settings(**LLAVES_SANDBOX)
class CrearPedidoAPITests(DatosEnvioMixin, TestCase):

    def setUp(self):
        self.crear_datos()
        self.url = reverse('pedidos-crear')

    def test_crear_pedido_end_to_end(self):
        respuesta = self.client.post(self.url, {
            'comprador': COMPRADOR, 'entrega': ENTREGA, 'consentimiento': CONSENTIMIENTO,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 5}],
        }, content_type='application/json')
        self.assertEqual(respuesta.status_code, 201)
        cuerpo = respuesta.json()
        self.assertEqual(cuerpo['total'], '178100.00')
        self.assertTrue(cuerpo['referencia'].startswith('PEDIDO-'))

        checkout = cuerpo['checkout']
        self.assertEqual(checkout['url'], 'https://checkout.wompi.co/p/')
        self.assertEqual(checkout['llave_publica'], 'pub_test_llavePublica')
        self.assertEqual(checkout['referencia'], cuerpo['referencia'])
        self.assertEqual(checkout['monto_en_centavos'], 17810000)
        self.assertEqual(checkout['moneda'], 'COP')
        esperada = hashlib.sha256(
            f"{cuerpo['referencia']}17810000COP{checkout['expiracion']}test_integrity_secretoIntegridad"
            .encode('utf-8')).hexdigest()
        self.assertEqual(checkout['firma_integridad'], esperada)
        # Ningún secreto sale en la respuesta.
        texto = json.dumps(cuerpo)
        for secreto in ('prv_test_', 'test_integrity_', 'test_events_'):
            self.assertNotIn(secreto, texto)

    def test_sin_configuracion_de_wompi_responde_503_sin_crear_pedido(self):
        with override_settings(WOMPI_PRIVATE_KEY=''):
            respuesta = self.client.post(self.url, {
                'comprador': COMPRADOR, 'entrega': ENTREGA, 'consentimiento': CONSENTIMIENTO,
                'id_municipio_destino': self.tunja.id_municipio,
                'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
            }, content_type='application/json')
        self.assertEqual(respuesta.status_code, 503)
        self.assertEqual(respuesta.json()['code'], 'pasarela_no_disponible')
        self.assertEqual(Pedido.objects.count(), 0)

    def test_destino_no_soportado_devuelve_422(self):
        respuesta = self.client.post(self.url, {
            'comprador': COMPRADOR, 'entrega': ENTREGA, 'consentimiento': CONSENTIMIENTO,
            'id_municipio_destino': 999999,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        }, content_type='application/json')
        self.assertEqual(respuesta.status_code, 422)
        self.assertEqual(respuesta.json()['code'], 'destino_no_soportado')


    def _post(self, **cambios):
        cuerpo = {
            'comprador': COMPRADOR, 'entrega': ENTREGA, 'consentimiento': CONSENTIMIENTO,
            'ip_cliente': '190.85.10.20',
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        }
        cuerpo.update(cambios)
        return self.client.post(self.url, cuerpo, content_type='application/json')

    def test_guarda_direccion_y_prueba_de_autorizacion(self):
        respuesta = self._post(notas='Portería')
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        pedido = Pedido.objects.get(pk=respuesta.json()['id_pedido'])
        self.assertEqual(pedido.direccion_entrega, 'Calle 10 # 5-23')
        self.assertEqual(pedido.codigo_postal, '150001')
        self.assertIsNotNone(pedido.acepto_terminos_en)
        self.assertIsNotNone(pedido.autorizo_datos_en)
        self.assertEqual(pedido.version_terminos, '2026-12')
        self.assertEqual(pedido.version_politica_datos, '2026-12')
        self.assertEqual(pedido.ip_consentimiento, '190.85.10.20')

    def test_sin_autorizacion_no_crea_pedido(self):
        for consentimiento in (
            None,
            {**CONSENTIMIENTO, 'datos': False},
            {**CONSENTIMIENTO, 'terminos': False},
            {'terminos': True, 'datos': True},  # sin versiones
        ):
            cuerpo = {} if consentimiento is None else {'consentimiento': consentimiento}
            if consentimiento is None:
                respuesta = self.client.post(self.url, {
                    'comprador': COMPRADOR, 'entrega': ENTREGA,
                    'id_municipio_destino': self.tunja.id_municipio,
                    'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
                }, content_type='application/json')
            else:
                respuesta = self._post(**cuerpo)
            self.assertEqual(respuesta.status_code, 400, consentimiento)
        self.assertEqual(Pedido.objects.count(), 0)

    def test_direccion_obligatoria_y_valida(self):
        for entrega in ({'direccion': ''}, {'direccion': 'Calle sin número'}, {'direccion': '12345'},
                        {'direccion': 'Calle 10 <script>'}, {'direccion': 'Calle 10 # 5', 'codigo_postal': '123'}):
            self.assertEqual(self._post(entrega=entrega).status_code, 400, entrega)
        self.assertEqual(Pedido.objects.count(), 0)


class ConfigWompiTests(TestCase):

    def test_sandbox_valido(self):
        with override_settings(**LLAVES_SANDBOX):
            config = wompi.obtener_config()
        self.assertEqual(config.ambiente, 'test')
        self.assertEqual(config.api_base, 'https://sandbox.wompi.co/v1')
        # El repr no filtra secretos (logs, tracebacks).
        self.assertNotIn('prv_test_', repr(config))
        self.assertNotIn('integrity', repr(config))

    def test_produccion_valido(self):
        llaves = {
            'WOMPI_PUBLIC_KEY': 'pub_prod_a', 'WOMPI_PRIVATE_KEY': 'prv_prod_a',
            'WOMPI_INTEGRITY_SECRET': 'prod_integrity_a', 'WOMPI_EVENTS_SECRET': 'prod_events_a',
        }
        with override_settings(WOMPI_EXIGIR_PRODUCCION=True, **llaves):
            config = wompi.obtener_config()
        self.assertEqual(config.ambiente, 'prod')
        self.assertEqual(config.api_base, 'https://production.wompi.co/v1')

    def test_mezcla_de_ambientes_falla_sin_mostrar_llaves(self):
        with override_settings(**{**LLAVES_SANDBOX, 'WOMPI_PRIVATE_KEY': 'prv_prod_secretisimo'}):
            with self.assertRaises(wompi.ConfiguracionWompiInvalida) as ctx:
                wompi.obtener_config()
        self.assertNotIn('secretisimo', str(ctx.exception))

    def test_prefijo_invalido(self):
        with override_settings(**{**LLAVES_SANDBOX, 'WOMPI_EVENTS_SECRET': 'otra_cosa'}):
            with self.assertRaises(wompi.ConfiguracionWompiInvalida):
                wompi.obtener_config()

    def test_sandbox_con_debug_false_exige_permiso_explicito(self):
        with override_settings(WOMPI_EXIGIR_PRODUCCION=True, **{**LLAVES_SANDBOX, 'WOMPI_PERMITIR_SANDBOX': False}):
            with self.assertRaises(wompi.ConfiguracionWompiInvalida):
                wompi.obtener_config()
        with override_settings(WOMPI_EXIGIR_PRODUCCION=False, **{**LLAVES_SANDBOX, 'WOMPI_PERMITIR_SANDBOX': False}):
            self.assertEqual(wompi.obtener_config().ambiente, 'test')
        with override_settings(WOMPI_EXIGIR_PRODUCCION=True, **LLAVES_SANDBOX):
            self.assertEqual(wompi.obtener_config().ambiente, 'test')

    def test_system_check(self):
        vacias = {k: '' for k in LLAVES_SANDBOX if k != 'WOMPI_PERMITIR_SANDBOX'}
        with override_settings(**vacias):
            self.assertIsInstance(revisar_config_wompi(None)[0], Warning)
        with override_settings(**{**LLAVES_SANDBOX, 'WOMPI_PUBLIC_KEY': 'pub_prod_x'}):
            self.assertIsInstance(revisar_config_wompi(None)[0], Error)
        with override_settings(**LLAVES_SANDBOX):
            self.assertEqual(revisar_config_wompi(None), [])


class FirmasWompiTests(TestCase):

    def test_monto_en_centavos_exacto(self):
        self.assertEqual(wompi.monto_en_centavos(Decimal('18950.00')), 1895000)
        self.assertEqual(wompi.monto_en_centavos(Decimal('150.25')), 15025)
        self.assertEqual(wompi.monto_en_centavos(Decimal('178100')), 17810000)
        with self.assertRaises(ValueError):
            wompi.monto_en_centavos(Decimal('10.005'))
        with self.assertRaises(ValueError):
            wompi.monto_en_centavos(Decimal('0'))
        with self.assertRaises(TypeError):
            wompi.monto_en_centavos(189.5)

    def test_firma_integridad_como_la_doc(self):
        # Ejemplo de https://docs.wompi.co/docs/colombia/widget-checkout-web/
        base = 'sk8-438k4-xmxm392-sn2m2490000COP2023-06-09T20:28:50.000Ztest_integrity_Z5mMke9x0k8gpErbDqwrJXMqsI6SFli6'
        self.assertEqual(
            wompi.firma_integridad('sk8-438k4-xmxm392-sn2m', 2490000, 'COP', '2023-06-09T20:28:50.000Z',
                                   'test_integrity_Z5mMke9x0k8gpErbDqwrJXMqsI6SFli6'),
            hashlib.sha256(base.encode('utf-8')).hexdigest(),
        )

    def test_formato_expiracion_utc(self):
        from datetime import datetime, timezone as tz
        fecha = datetime(2023, 6, 9, 15, 28, 50, 123456, tzinfo=tz(timedelta(hours=-5)))
        self.assertEqual(wompi.formatear_expiracion(fecha), '2023-06-09T20:28:50.000Z')


@override_settings(**LLAVES_SANDBOX)
class EventoWompiTests(TestCase):

    def setUp(self):
        self.config = wompi.obtener_config()
        self.tx = {'id': '1234-1610641025-49201', 'status': 'APPROVED', 'amount_in_cents': 4490000,
                   'reference': 'PEDIDO-X', 'currency': 'COP'}

    def test_checksum_valido(self):
        self.assertTrue(wompi.verificar_evento(evento(self.tx), self.config))

    def test_checksum_en_mayusculas_tambien_vale(self):
        payload = evento(self.tx)
        payload['signature']['checksum'] = payload['signature']['checksum'].upper()
        self.assertTrue(wompi.verificar_evento(payload, self.config))

    def test_respeta_el_orden_de_properties(self):
        payload = evento(self.tx)
        payload['signature']['properties'] = ['transaction.status', 'transaction.id', 'transaction.amount_in_cents']
        payload['signature']['checksum'] = checksum_evento(
            ['APPROVED', self.tx['id'], 4490000], payload['timestamp'], LLAVES_SANDBOX['WOMPI_EVENTS_SECRET'])
        self.assertTrue(wompi.verificar_evento(payload, self.config))

    def test_secreto_equivocado(self):
        self.assertFalse(wompi.verificar_evento(evento(self.tx, secreto='test_events_otro'), self.config))

    def test_dato_alterado(self):
        payload = evento(self.tx)
        payload['data']['transaction']['amount_in_cents'] = 100
        self.assertFalse(wompi.verificar_evento(payload, self.config))

    def test_otro_ambiente(self):
        self.assertFalse(wompi.verificar_evento(evento(self.tx, ambiente='prod'), self.config))

    def test_firma_que_no_cubre_el_id(self):
        payload = evento(self.tx)
        payload['signature']['properties'] = ['transaction.status']
        payload['signature']['checksum'] = checksum_evento(
            ['APPROVED'], payload['timestamp'], LLAVES_SANDBOX['WOMPI_EVENTS_SECRET'])
        self.assertFalse(wompi.verificar_evento(payload, self.config))

    def test_payload_incompleto(self):
        for roto in ({}, {'environment': 'test'}, {**evento(self.tx), 'signature': None},
                     {**evento(self.tx), 'timestamp': None}):
            self.assertFalse(wompi.verificar_evento(roto, self.config))


class ProcesarTransaccionTests(DatosEnvioMixin, TestCase):

    def setUp(self):
        self.crear_datos()
        self.pedido, self.pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })

    def tx(self, status='APPROVED', centavos=None, id_tx='tx-1', moneda='COP'):
        return {
            'id': id_tx, 'status': status, 'reference': self.pago.referencia, 'currency': moneda,
            'amount_in_cents': centavos if centavos is not None else wompi.monto_en_centavos(self.pago.monto),
        }

    def test_aprobado_actualiza_pago(self):
        wompi.procesar_transaccion(self.tx())
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')
        self.assertEqual(self.pago.estado_pasarela, 'APPROVED')
        self.assertEqual(self.pago.transaction_id, 'tx-1')
        self.assertTrue(self.pago.firma_valida)
        self.assertIsNotNone(self.pago.confirmado_en)

    def test_idempotente(self):
        wompi.procesar_transaccion(self.tx())
        primera = Pago.objects.get(pk=self.pago.pk).confirmado_en
        wompi.procesar_transaccion(self.tx())
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.confirmado_en, primera)

    def test_rechazos_cancelan_el_pedido(self):
        for status in ('DECLINED', 'ERROR', 'VOIDED'):
            Pago.objects.filter(pk=self.pago.pk).update(estado='pendiente', estado_pasarela='')
            Pedido.objects.filter(pk=self.pedido.pk).update(estado='pendiente')
            wompi.procesar_transaccion(self.tx(status=status))
            self.pago.refresh_from_db()
            self.pedido.refresh_from_db()
            self.assertEqual(self.pago.estado, 'rechazado', status)
            self.assertEqual(self.pedido.estado, 'cancelado', status)

    def test_pendiente_guarda_transaccion_sin_confirmar(self):
        wompi.procesar_transaccion(self.tx(status='PENDING'))
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')
        self.assertEqual(self.pago.transaction_id, 'tx-1')
        self.assertIsNone(self.pago.confirmado_en)

    def test_aprobado_tras_rechazo_reactiva_pedido(self):
        wompi.procesar_transaccion(self.tx(status='DECLINED'))
        wompi.procesar_transaccion(self.tx(status='APPROVED', id_tx='tx-2'))
        self.pago.refresh_from_db()
        self.pedido.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')
        self.assertEqual(self.pago.transaction_id, 'tx-2')
        self.assertEqual(self.pedido.estado, 'pendiente')

    def test_aprobado_es_final(self):
        wompi.procesar_transaccion(self.tx())
        wompi.procesar_transaccion(self.tx(status='DECLINED', id_tx='tx-viejo'))
        self.pago.refresh_from_db()
        self.pedido.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')
        self.assertEqual(self.pago.transaction_id, 'tx-1')
        self.assertEqual(self.pedido.estado, 'pendiente')

    def test_aprobado_con_monto_distinto_no_se_aplica(self):
        wompi.procesar_transaccion(self.tx(centavos=100000))
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')
        self.assertEqual(self.pago.raw_response['amount_in_cents'], 100000)

    def test_aprobado_con_otra_moneda_no_se_aplica(self):
        wompi.procesar_transaccion(self.tx(moneda='USD'))
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')

    def test_referencia_inexistente(self):
        tx = self.tx()
        tx['reference'] = 'PEDIDO-NOEXISTE'
        self.assertIsNone(wompi.procesar_transaccion(tx))


@override_settings(**LLAVES_SANDBOX)
class EventosWompiAPITests(DatosEnvioMixin, TestCase):

    def setUp(self):
        self.crear_datos()
        self.pedido, self.pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })
        self.url = reverse('pagos-wompi-eventos')
        self.tx = {
            'id': '1234-1610641025-49201', 'status': 'APPROVED', 'reference': self.pago.referencia,
            'currency': 'COP', 'amount_in_cents': wompi.monto_en_centavos(self.pago.monto),
        }

    def post(self, payload):
        return self.client.post(self.url, payload, content_type='application/json')

    @mock.patch('commerce.services.wompi.requests.get')
    def test_evento_valido_aprueba_con_la_transaccion_de_la_api(self, get):
        get.return_value = respuesta_wompi(self.tx)
        respuesta = self.post(evento(self.tx))
        self.assertEqual(respuesta.status_code, 200)
        get.assert_called_once()
        url, = get.call_args.args
        self.assertEqual(url, 'https://sandbox.wompi.co/v1/transactions/1234-1610641025-49201')
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer prv_test_llavePrivada')
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')

    @mock.patch('commerce.services.wompi.requests.get')
    def test_el_cuerpo_del_evento_no_manda(self, get):
        # El evento dice APPROVED pero la API dice DECLINED: gana la API.
        get.return_value = respuesta_wompi({**self.tx, 'status': 'DECLINED'})
        self.assertEqual(self.post(evento(self.tx)).status_code, 200)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'rechazado')

    @mock.patch('commerce.services.wompi.requests.get')
    def test_checksum_invalido_401_sin_consultar(self, get):
        respuesta = self.post(evento(self.tx, secreto='test_events_falso'))
        self.assertEqual(respuesta.status_code, 401)
        get.assert_not_called()
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')

    @mock.patch('commerce.services.wompi.requests.get')
    def test_otro_tipo_de_evento_se_ignora(self, get):
        payload = evento(self.tx)
        payload['event'] = 'nequi_token.updated'
        self.assertEqual(self.post(payload).status_code, 200)
        get.assert_not_called()

    @mock.patch('commerce.services.wompi.requests.get')
    def test_wompi_caido_502_para_que_reintente(self, get):
        import requests
        get.side_effect = requests.ConnectionError('caído')
        self.assertEqual(self.post(evento(self.tx)).status_code, 502)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')

    def test_sin_configuracion_503(self):
        with override_settings(WOMPI_EVENTS_SECRET=''):
            self.assertEqual(self.post(evento(self.tx)).status_code, 503)


@override_settings(**LLAVES_SANDBOX)
class TransaccionWompiAPITests(DatosEnvioMixin, TestCase):

    def setUp(self):
        self.crear_datos()
        _, self.pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })
        self.tx = {
            'id': '01-1531231271-19365', 'status': 'APPROVED', 'reference': self.pago.referencia,
            'currency': 'COP', 'amount_in_cents': wompi.monto_en_centavos(self.pago.monto),
            'customer_email': 'ana@example.com',
        }

    def url(self, id_tx):
        return reverse('pagos-wompi-transaccion', args=[id_tx])

    @mock.patch('commerce.services.wompi.requests.get')
    def test_reconcilia_y_devuelve_resumen_sin_datos_personales(self, get):
        tx = {**self.tx, 'payment_method_type': 'CARD',
              'payment_method': {'type': 'CARD', 'extra': {'brand': 'VISA', 'last_four': '4242', 'name': 'VISA-4242'}}}
        get.return_value = respuesta_wompi(tx)
        respuesta = self.client.get(self.url(self.tx['id']))
        self.assertEqual(respuesta.status_code, 200)
        cuerpo = respuesta.json()
        self.assertEqual(cuerpo['estado'], 'aprobado')
        self.assertEqual(cuerpo['referencia'], self.pago.referencia)
        self.assertEqual(cuerpo['medio_pago'], {'tipo': 'CARD', 'marca': 'VISA', 'ultimos4': '4242'})

        pedido = cuerpo['pedido']
        self.assertEqual(pedido['total'], str(self.pago.monto))
        self.assertEqual(pedido['municipio_destino'], 'Tunja')
        self.assertEqual(len(pedido['items']), 1)
        self.assertEqual(pedido['items'][0]['cantidad'], 1)
        self.assertIn('imagen', pedido['items'][0])

        texto = json.dumps(cuerpo)
        for dato_personal in (COMPRADOR['nombre'], COMPRADOR['email'], COMPRADOR['telefono'], COMPRADOR['documento']):
            self.assertNotIn(dato_personal, texto)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')

    @mock.patch('commerce.services.wompi.requests.get')
    def test_nequi_no_expone_el_celular(self, get):
        tx = {**self.tx, 'payment_method_type': 'NEQUI',
              'payment_method': {'type': 'NEQUI', 'phone_number': '3991111111', 'extra': {'last_four': '1111'}}}
        get.return_value = respuesta_wompi(tx)
        cuerpo = self.client.get(self.url(self.tx['id'])).json()
        self.assertEqual(cuerpo['medio_pago'], {'tipo': 'NEQUI', 'marca': '', 'ultimos4': ''})
        self.assertNotIn('3991111111', json.dumps(cuerpo))

    @mock.patch('commerce.services.wompi.requests.get')
    def test_transaccion_desconocida_404(self, get):
        get.return_value = respuesta_wompi(None, status_code=404)
        self.assertEqual(self.client.get(self.url('99-1-1')).status_code, 404)

    @mock.patch('commerce.services.wompi.requests.get')
    def test_id_con_caracteres_raros_no_llega_a_wompi(self, get):
        self.assertEqual(self.client.get(self.url('abc..def')).status_code, 404)
        get.assert_not_called()


class LimpiarPedidosAbandonadosTests(DatosEnvioMixin, TestCase):

    def setUp(self):
        self.crear_datos()

    def _pedido_viejo(self, estado_pago):
        pedido, pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })
        Pago.objects.filter(pk=pago.pk).update(estado=estado_pago)
        Pedido.objects.filter(pk=pedido.pk).update(created_at=timezone.now() - timedelta(hours=48))
        return pedido

    def test_cancela_abandonados_pero_nunca_pagados(self):
        from django.core.management import call_command
        abandonado = self._pedido_viejo('pendiente')
        pagado = self._pedido_viejo('aprobado')
        call_command('limpiar_pedidos_abandonados', '--apply', stdout=open('/dev/null', 'w'))
        abandonado.refresh_from_db()
        pagado.refresh_from_db()
        self.assertEqual(abandonado.estado, 'cancelado')
        self.assertEqual(pagado.estado, 'pendiente')

    @override_settings(**LLAVES_SANDBOX)
    @mock.patch('commerce.services.wompi.requests.get')
    def test_reconcilia_con_wompi_antes_de_cancelar(self, get):
        aprobado_sin_evento = self._pedido_viejo('pendiente')
        en_curso = self._pedido_viejo('pendiente')
        Pago.objects.filter(id_pedido=aprobado_sin_evento).update(transaction_id='tx-a')
        Pago.objects.filter(id_pedido=en_curso).update(transaction_id='tx-b')
        pagos = {p.transaction_id: p for p in Pago.objects.filter(transaction_id__in=['tx-a', 'tx-b'])}

        def responder(url, **kwargs):
            id_tx = url.rsplit('/', 1)[-1]
            pago = pagos[id_tx]
            return respuesta_wompi({
                'id': id_tx, 'status': 'APPROVED' if id_tx == 'tx-a' else 'PENDING',
                'reference': pago.referencia, 'currency': 'COP',
                'amount_in_cents': wompi.monto_en_centavos(pago.monto),
            })
        get.side_effect = responder

        call_command('limpiar_pedidos_abandonados', '--apply', stdout=StringIO())
        aprobado_sin_evento.refresh_from_db()
        en_curso.refresh_from_db()
        self.assertEqual(aprobado_sin_evento.estado, 'pendiente')
        self.assertEqual(Pago.objects.get(id_pedido=aprobado_sin_evento).estado, 'aprobado')
        self.assertEqual(en_curso.estado, 'pendiente')


class ApiPedidosSoloLecturaTests(DatosEnvioMixin, TestCase):
    """Pedidos, pagos, envíos y detalles: solo lectura por API, y cada quien ve lo suyo."""

    def setUp(self):
        from rest_framework.test import APIClient
        from users.models import Usuario
        self.crear_datos()
        self.cliente = APIClient()
        self.dueno = Usuario.objects.create_user('dueno', password='x')
        self.otro = Usuario.objects.create_user('otro', password='x')
        self.staff = Usuario.objects.create_user('equipo', password='x', is_staff=True)
        self.pedido, self.pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })
        Pedido.objects.filter(pk=self.pedido.pk).update(id_usuario=self.dueno)

    def test_no_se_puede_crear_ni_modificar_un_pago(self):
        self.cliente.force_authenticate(self.dueno)
        url = '/api/commerce/pagos/'
        creado = self.cliente.post(url, {
            'id_pedido': self.pedido.pk, 'metodo_pago': 'wompi', 'estado': 'aprobado',
            'monto': '1.00', 'moneda': 'COP',
        }, format='json')
        self.assertEqual(creado.status_code, 405)
        detalle = f'{url}{self.pago.pk}/'
        self.assertEqual(self.cliente.patch(detalle, {'estado': 'aprobado'}, format='json').status_code, 405)
        self.assertEqual(self.cliente.delete(detalle).status_code, 405)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'pendiente')
        self.assertEqual(Pago.objects.count(), 1)

    def test_ni_siquiera_staff_escribe_por_api(self):
        self.cliente.force_authenticate(self.staff)
        for ruta in ('pedidos', 'pagos', 'envios', 'detalle_pedidos'):
            self.assertEqual(self.cliente.post(f'/api/commerce/{ruta}/', {}, format='json').status_code, 405, ruta)

    def test_cada_quien_ve_solo_lo_suyo(self):
        self.cliente.force_authenticate(self.dueno)
        self.assertEqual(self.cliente.get('/api/commerce/pedidos/').json()['count'], 1)
        self.cliente.force_authenticate(self.otro)
        self.assertEqual(self.cliente.get('/api/commerce/pedidos/').json()['count'], 0)
        self.assertEqual(self.cliente.get(f'/api/commerce/pedidos/{self.pedido.pk}/').status_code, 404)
        self.cliente.force_authenticate(None)
        self.assertEqual(self.cliente.get('/api/commerce/pagos/').status_code, 401)


class CompradorSerializerTests(TestCase):
    """Espejo de `astro_frontend/src/lib/validation/checkout.ts`."""

    def validar(self, **cambios):
        s = CompradorSerializer(data={**COMPRADOR, **cambios})
        return s.is_valid(), s.validated_data if s.is_valid() else s.errors

    def test_comprador_valido_se_normaliza(self):
        ok, datos = self.validar(
            nombre='  Ana   Pérez ', email='Ana@Example.com',
            telefono='+57 300 999 8877', documento='1.012.345.678',
        )
        self.assertTrue(ok)
        self.assertEqual(datos['nombre'], 'Ana Pérez')
        self.assertEqual(datos['email'], 'ana@example.com')
        self.assertEqual(datos['telefono'], '3009998877')
        self.assertEqual(datos['documento'], '1012345678')

    def test_celular_invalido(self):
        for tel in ('0000000', '3401234567', '3000000000', '300123', '6012345678'):
            with self.subTest(tel=tel):
                ok, errores = self.validar(telefono=tel)
                self.assertFalse(ok)
                self.assertIn('telefono', errores)

    def test_nombre_con_numeros(self):
        ok, errores = self.validar(nombre='Fabian Prueba1')
        self.assertFalse(ok)
        self.assertIn('nombre', errores)

    def test_documento_segun_tipo(self):
        invalidos = [
            ('CC', '0123456'), ('CC', '11111111'), ('CC', '1234'), ('CE', '12345678901'),
            ('NIT', '900123456-0'), ('PP', 'ABCDEF'), ('Passport', 'AB123456'),
        ]
        for tipo, doc in invalidos:
            with self.subTest(tipo=tipo, doc=doc):
                ok, _ = self.validar(tipo_documento=tipo, documento=doc)
                self.assertFalse(ok)
        dv = digito_verificacion_nit('900123456')
        for tipo, doc in [('NIT', f'900123456-{dv}'), ('NIT', '900123456'), ('PP', 'ab123456')]:
            with self.subTest(tipo=tipo, doc=doc):
                ok, _ = self.validar(tipo_documento=tipo, documento=doc)
                self.assertTrue(ok)

    def test_digito_verificacion_nit_conocido(self):
        # NIT de la DIAN: 800197268-4.
        self.assertEqual(digito_verificacion_nit('800197268'), 4)


@override_settings(STORAGES={
    **settings.STORAGES,
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class PedidoAdminTests(DatosEnvioMixin, TestCase):
    """El admin de pedidos muestra el pago y no deja despachar ni cancelar a ciegas."""

    def setUp(self):
        from users.models import Usuario
        self.crear_datos()
        self.admin = Usuario.objects.create_superuser('jefe', 'jefe@example.com', 'clave-segura-123')
        self.client.force_login(self.admin)
        self.url_listado = reverse('admin:commerce_pedido_changelist')

    def _pedido(self, estado_pago='pendiente', dias=0):
        pedido, pago = crear_pedido_pendiente({
            'comprador': COMPRADOR,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 1}],
        })
        Pago.objects.filter(pk=pago.pk).update(estado=estado_pago)
        if dias:
            Pedido.objects.filter(pk=pedido.pk).update(created_at=timezone.now() - timedelta(days=dias))
        pago.refresh_from_db()
        return pedido, pago

    def _accion(self, accion, *pedidos):
        return self.client.post(self.url_listado, {
            'action': accion,
            '_selected_action': [p.pk for p in pedidos],
        }, follow=True)

    def _estado(self, pedido):
        pedido.refresh_from_db()
        return pedido.estado

    def test_listado_muestra_pago_y_referencia(self):
        _, pago = self._pedido('aprobado')
        res = self.client.get(self.url_listado)
        self.assertContains(res, pago.referencia)
        self.assertContains(res, 'Aprobado')

    def test_busca_por_referencia_aunque_sea_viejo(self):
        _, pago = self._pedido('aprobado', dias=90)
        self.assertNotContains(self.client.get(self.url_listado), pago.referencia)
        self.assertContains(self.client.get(self.url_listado, {'q': pago.referencia}), pago.referencia)

    def test_filtra_por_estado_de_pago(self):
        _, aprobado = self._pedido('aprobado')
        _, pendiente = self._pedido('pendiente')
        res = self.client.get(self.url_listado, {'pago': 'aprobado'})
        self.assertContains(res, aprobado.referencia)
        self.assertNotContains(res, pendiente.referencia)

    def test_pagina_de_pedido_viejo_abre_y_muestra_el_pago(self):
        pedido, pago = self._pedido('aprobado', dias=90)
        res = self.client.get(reverse('admin:commerce_pedido_change', args=[pedido.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, pago.referencia)

    def test_valores_en_pesos(self):
        from .formato import pesos
        pedido, pago = self._pedido('aprobado')
        res = self.client.get(reverse('admin:commerce_pedido_change', args=[pedido.pk]))
        self.assertContains(res, pesos(pedido.total))
        self.assertContains(res, pesos(pedido.subtotal_productos))
        self.assertNotContains(res, f'{pedido.total:.2f}')
        self.assertContains(self.client.get(self.url_listado), pesos(pedido.total))
        for nombre in ('admin:commerce_pago_changelist', 'admin:commerce_envio_changelist'):
            self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)
        # Página del pago: monto formateado y sin casilla editable.
        res = self.client.get(reverse('admin:commerce_pago_change', args=[pago.pk]))
        self.assertContains(res, pesos(pago.monto))
        self.assertNotContains(res, 'name="monto"')
        envio = pedido.envios.first() if hasattr(pedido, 'envios') else Envio.objects.filter(id_pedido=pedido).first()
        res = self.client.get(reverse('admin:commerce_envio_change', args=[envio.pk]))
        self.assertContains(res, pesos(envio.total_grupo))
        self.assertNotContains(res, 'name="flete"')
        self.assertContains(res, 'name="estado"')

    def test_enviar_solo_pagados(self):
        pagado, _ = self._pedido('aprobado')
        sin_pagar, _ = self._pedido('pendiente')
        self._accion('marcar_enviado', pagado, sin_pagar)
        self.assertEqual(self._estado(pagado), 'enviado')
        self.assertEqual(self._estado(sin_pagar), 'pendiente')
        self.assertFalse(Envio.objects.filter(id_pedido=pagado).exclude(estado='camino').exists())

    def test_entregar_solo_pagados_no_cancelados(self):
        pagado, _ = self._pedido('aprobado')
        sin_pagar, _ = self._pedido('pendiente')
        self._accion('marcar_entregado', pagado, sin_pagar)
        self.assertEqual(self._estado(pagado), 'entregado')
        self.assertEqual(self._estado(sin_pagar), 'pendiente')

    def test_cancelar_omite_pagados(self):
        pagado, _ = self._pedido('aprobado')
        sin_pagar, _ = self._pedido('pendiente')
        res = self._accion('cancelar_pedidos', pagado, sin_pagar)
        self.assertEqual(self._estado(pagado), 'pendiente')
        self.assertEqual(self._estado(sin_pagar), 'cancelado')
        self.assertContains(res, 'omitidos')

    def test_grupos_fuera_del_admin(self):
        self.assertEqual(self.client.get('/admin/auth/group/').status_code, 404)
        res = self.client.get(reverse('admin:users_usuario_change', args=[self.admin.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'name="groups"')



class _RespuestaTelegram:
    def __init__(self, resultado=None, ok=True, status_code=200, description='', parameters=None):
        self.status_code = status_code
        self._json = {'ok': ok, 'result': resultado, 'description': description}
        if parameters:
            self._json['parameters'] = parameters

    def json(self):
        return self._json


TOKEN_PRUEBA = '123456:TOKEN-SECRETO-de-prueba'


@override_settings(
    TELEGRAM_BOT_TOKEN=TOKEN_PRUEBA,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_HOST_USER='productos@example.com',
    DEFAULT_FROM_EMAIL='Autóctonos <productos@example.com>',
    EMAIL_REPLY_TO='productos@example.com',
    ADMIN_BASE_URL='https://api.example.com',
    FRONTEND_URL='https://tienda.example.com',
)
class AvisosDePagoTests(DatosEnvioMixin, TestCase):
    """Aprobado → Telegram al equipo + correo al comprador; rechazado → Telegram; una vez."""

    def setUp(self):
        from .models import GrupoTelegram
        self.crear_datos()
        GrupoTelegram.objects.create(pk=1, chat_id=-100123, titulo='Pedidos', vinculado_en=timezone.now())
        self.pedido, self.pago = crear_pedido_pendiente({
            'comprador': {**COMPRADOR, 'nombre': 'Ana <b>Pérez</b>'},
            'entrega': {'direccion': 'Calle 10 # 5-23', 'codigo_postal': '150001'},
            'consentimiento': CONSENTIMIENTO,
            'id_municipio_destino': self.tunja.id_municipio,
            'items': [{'id_producto': self.queso.id_producto, 'cantidad': 2}],
            'notas': 'Dejar en portería',
        })
        self.enviados = []

    def _post_telegram(self, url, json=None, timeout=None):
        self.enviados.append((url, json))
        return _RespuestaTelegram({'message_id': 1})

    def tx(self, status='APPROVED', **extra):
        return {
            'id': 'tx-1', 'status': status, 'reference': self.pago.referencia, 'currency': 'COP',
            'amount_in_cents': wompi.monto_en_centavos(self.pago.monto),
            'payment_method_type': 'CARD',
            'payment_method': {'extra': {'brand': 'VISA', 'last_four': '4242'}},
            **extra,
        }

    def _procesar(self, status='APPROVED', **extra):
        with mock.patch('commerce.services.telegram.requests.post', side_effect=self._post_telegram):
            with self.captureOnCommitCallbacks(execute=True):
                wompi.procesar_transaccion(self.tx(status, **extra))

    def test_aprobado_avisa_al_equipo_y_al_comprador(self):
        from django.core import mail
        self._procesar()
        self.assertEqual(len(self.enviados), 1)
        url, datos = self.enviados[0]
        self.assertTrue(url.endswith('/sendMessage'))
        self.assertEqual(datos['chat_id'], -100123)
        self.assertTrue(datos['protect_content'])
        texto = datos['text']
        for esperado in (self.pago.referencia, '3009998877', 'ana@example.com', 'CC 123456789',
                         'Calle 10 # 5-23', 'CP 150001', self.queso.nombre, 'Visa •••• 4242', 'Dejar en portería'):
            self.assertIn(esperado, texto)
        # Los datos del cliente van escapados (parse_mode HTML).
        self.assertIn('Ana &lt;b&gt;Pérez&lt;/b&gt;', texto)
        botones = [b[0]['url'] for b in datos['reply_markup']['inline_keyboard']]
        self.assertIn(f'https://api.example.com/admin/commerce/pedido/{self.pedido.pk}/change/', botones)
        self.assertTrue(any(b.startswith('https://wa.me/573009998877?text=') for b in botones))

        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['ana@example.com'])
        self.assertEqual(correo.reply_to, ['productos@example.com'])
        self.assertIn(self.pago.referencia, correo.subject)
        self.assertIn('Calle 10 # 5-23', correo.body)
        html = correo.alternatives[0][0]
        self.assertIn('https://tienda.example.com/legal/tratamiento-de-datos', html)
        self.assertNotIn('123456789', correo.body + html)  # sin documento en el correo

        from .models import NotificacionEnviada
        self.assertEqual(NotificacionEnviada.objects.filter(enviado_en__isnull=False).count(), 2)

    @override_settings(EMAIL_HOST_USER='')
    def test_sin_gmail_no_registra_correo_al_comprador(self):
        """Sin SMTP no hay correo: ni se marca enviado ni se escribe en los logs."""
        from django.core import mail
        self._procesar()
        self.assertEqual(len(self.enviados), 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(list(NotificacionEnviada.objects.values_list('tipo', flat=True)), ['aprobado_equipo'])

    def test_rechazado_avisa_solo_al_equipo_con_motivo(self):
        from django.core import mail
        self._procesar('DECLINED', status_message='Fondos insuficientes')
        self.assertEqual(len(self.enviados), 1)
        texto = self.enviados[0][1]['text']
        self.assertIn('Pago rechazado', texto)
        self.assertIn('Fondos insuficientes', texto)
        self.assertIn('3009998877', texto)
        self.assertNotIn('123456789', texto)       # sin documento
        self.assertNotIn('Calle 10 # 5-23', texto)  # sin dirección
        self.assertEqual(len(mail.outbox), 0)

    def test_reintentos_no_duplican(self):
        from django.core import mail
        self._procesar()
        self._procesar()
        self.assertEqual(len(self.enviados), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_pendiente_no_avisa(self):
        self._procesar('PENDING')
        self.assertEqual(self.enviados, [])

    def test_fallo_queda_registrado_sin_token_y_se_reintenta(self):
        from io import StringIO
        from .models import NotificacionEnviada

        def caido(url, json=None, timeout=None):
            import requests
            raise requests.ConnectionError(f'no se pudo conectar a {url}')

        with mock.patch('commerce.services.telegram.requests.post', side_effect=caido):
            with self.assertLogs('commerce.services.notificaciones', 'ERROR') as logs:
                with self.captureOnCommitCallbacks(execute=True):
                    wompi.procesar_transaccion(self.tx())
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, 'aprobado')  # el pago no se afecta
        aviso = NotificacionEnviada.objects.get(tipo='aprobado_equipo')
        self.assertIsNone(aviso.enviado_en)
        self.assertIn('ConnectionError', aviso.error)
        self.assertNotIn('TOKEN-SECRETO', aviso.error + ''.join(logs.output))

        with mock.patch('commerce.services.telegram.requests.post', side_effect=self._post_telegram):
            call_command('reenviar_notificaciones', stdout=StringIO())
        aviso.refresh_from_db()
        self.assertIsNotNone(aviso.enviado_en)
        self.assertEqual(aviso.intentos, 2)

    def test_pausado_no_envia(self):
        from .models import GrupoTelegram, NotificacionEnviada
        GrupoTelegram.objects.update(activo=False)
        with self.assertLogs('commerce.services.notificaciones', 'ERROR'):
            self._procesar()
        self.assertEqual(self.enviados, [])
        self.assertIn('pausados', NotificacionEnviada.objects.get(tipo='aprobado_equipo').error)

    def test_grupo_migrado_a_supergrupo(self):
        from .models import GrupoTelegram
        llamadas = []

        def migra(url, json=None, timeout=None):
            llamadas.append(json['chat_id'])
            if json['chat_id'] == -100123:
                return _RespuestaTelegram(ok=False, status_code=400, description='group upgraded',
                                          parameters={'migrate_to_chat_id': -1009999})
            return _RespuestaTelegram({'message_id': 2})

        with mock.patch('commerce.services.telegram.requests.post', side_effect=migra):
            with self.captureOnCommitCallbacks(execute=True):
                wompi.procesar_transaccion(self.tx())
        self.assertEqual(llamadas, [-100123, -1009999])
        self.assertEqual(GrupoTelegram.actual().chat_id, -1009999)


@override_settings(
    TELEGRAM_BOT_TOKEN=TOKEN_PRUEBA,
    STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
)
class VincularTelegramTests(TestCase):
    """El grupo se vincula con un código de un uso escrito en el grupo."""

    def setUp(self):
        from users.models import Usuario
        self.admin = Usuario.objects.create_superuser('jefe', 'jefe@example.com', 'clave-segura-123')
        self.client.force_login(self.admin)
        self.url = reverse('admin:commerce_grupotelegram_changelist')
        self.actualizaciones = []
        self.enviados = []

    def _api(self, url, json=None, timeout=None):
        metodo = url.rsplit('/', 1)[-1]
        if metodo == 'getMe':
            return _RespuestaTelegram({'username': 'AutoctonosBot'})
        if metodo == 'getUpdates':
            return _RespuestaTelegram([] if json.get('offset') else self.actualizaciones)
        self.enviados.append(json)
        return _RespuestaTelegram({'message_id': 1})

    def _mensaje(self, texto, chat_id=-100555, tipo='supergroup', update_id=10):
        self.actualizaciones.append({'update_id': update_id, 'message': {
            'text': texto, 'chat': {'id': chat_id, 'type': tipo, 'title': 'Pedidos Autóctonos'}}})

    def _accion(self, accion):
        with mock.patch('commerce.services.telegram.requests.post', side_effect=self._api):
            return self.client.post(self.url, {'accion': accion}, follow=True)

    def _codigo(self, respuesta):
        import re
        return re.search(r'/vincular@AutoctonosBot ([A-Z0-9]{6})', respuesta.content.decode()).group(1)

    def test_vincula_con_el_codigo_correcto(self):
        from .models import GrupoTelegram
        codigo = self._codigo(self._accion('vincular'))
        self._mensaje('hola', update_id=9)
        self._mensaje(f'/vincular@AutoctonosBot {codigo}')
        respuesta = self._accion('verificar')
        self.assertContains(respuesta, 'Grupo vinculado')
        grupo = GrupoTelegram.actual()
        self.assertEqual(grupo.chat_id, -100555)
        self.assertEqual(grupo.titulo, 'Pedidos Autóctonos')
        self.assertEqual(grupo.codigo_hash, '')  # un solo uso
        self.assertEqual(self.enviados[-1]['chat_id'], -100555)  # el bot confirmó en el grupo
        self.assertNotIn(codigo, grupo.codigo_hash)

    def test_codigo_falso_de_otro_bot_o_privado_no_vincula(self):
        from .models import GrupoTelegram
        codigo = self._codigo(self._accion('vincular'))
        self._mensaje('/vincular@AutoctonosBot ZZZZZZ', update_id=1)
        self._mensaje(f'/vincular@OtroBot {codigo}', update_id=2)
        self._mensaje(f'/vincular@AutoctonosBot {codigo}', chat_id=777, tipo='private', update_id=3)
        self.assertContains(self._accion('verificar'), 'Todavía no vemos el mensaje')
        self.assertIsNone(GrupoTelegram.actual().chat_id)

    def test_codigo_vencido(self):
        from .models import GrupoTelegram
        codigo = self._codigo(self._accion('vincular'))
        GrupoTelegram.objects.update(codigo_creado_en=timezone.now() - timedelta(minutes=16))
        self._mensaje(f'/vincular@AutoctonosBot {codigo}')
        self.assertContains(self._accion('verificar'), 'venció')
        self.assertIsNone(GrupoTelegram.actual().chat_id)

    def test_sin_token_lo_explica(self):
        with override_settings(TELEGRAM_BOT_TOKEN=''):
            self.assertContains(self.client.get(self.url), 'todavía no están activos')

    def test_desvincular_avisa_en_el_grupo(self):
        from .models import GrupoTelegram
        GrupoTelegram.objects.create(pk=1, chat_id=-100555, titulo='Pedidos', vinculado_en=timezone.now())
        self._accion('desvincular')
        self.assertIsNone(GrupoTelegram.actual().chat_id)
        self.assertIn('ya no recibirá', self.enviados[-1]['text'])


@override_settings(TELEGRAM_BOT_TOKEN=TOKEN_PRUEBA, ADMIN_BASE_URL='https://api.example.com')
class ContactoAPITests(TestCase):
    """El formulario de contacto guarda el mensaje y avisa al grupo de Telegram."""

    def setUp(self):
        from .models import GrupoTelegram
        GrupoTelegram.objects.create(pk=1, chat_id=-100123, vinculado_en=timezone.now())
        self.url = reverse('contacto')
        self.enviados = []
        self.datos = {
            'nombre': 'Ana  Pérez', 'email': 'ANA@example.com', 'telefono': '300 999 8877',
            'asunto': 'Mi pedido', 'mensaje': '¿Cuándo llega mi pedido <b>urgente</b>?',
            'referencia_pedido': 'pedido-1a2b3c4d', 'autorizo_datos': True, 'version_politica': '2026-12',
        }

    def _post(self, **cambios):
        def api(url, json=None, timeout=None):
            self.enviados.append(json)
            return _RespuestaTelegram({'message_id': 1})
        with mock.patch('commerce.services.telegram.requests.post', side_effect=api):
            with self.captureOnCommitCallbacks(execute=True):
                return self.client.post(self.url, {**self.datos, **cambios}, content_type='application/json')

    def test_guarda_y_avisa(self):
        from .models import MensajeContacto
        self.assertEqual(self._post().status_code, 201)
        m = MensajeContacto.objects.get()
        self.assertEqual((m.nombre, m.email, m.telefono, m.referencia_pedido),
                         ('Ana Pérez', 'ana@example.com', '3009998877', 'PEDIDO-1A2B3C4D'))
        self.assertIsNotNone(m.autorizo_datos_en)
        self.assertIn('&lt;b&gt;urgente&lt;/b&gt;', self.enviados[0]['text'])
        self.assertTrue(self.enviados[0]['protect_content'])

    def test_sin_autorizacion_rechaza(self):
        from .models import MensajeContacto
        self.assertEqual(self._post(autorizo_datos=False).status_code, 400)
        self.assertFalse(MensajeContacto.objects.exists())

    def test_mismas_reglas_que_el_checkout(self):
        from .models import MensajeContacto
        self.assertEqual(self._post(nombre='Ana 123').status_code, 400)
        self.assertEqual(self._post(telefono='3000000000').status_code, 400)
        self.assertFalse(MensajeContacto.objects.exists())

    def test_bot_trampa_no_guarda(self):
        from .models import MensajeContacto
        self.assertEqual(self._post(sitio_web='http://spam').status_code, 201)
        self.assertFalse(MensajeContacto.objects.exists())
        self.assertEqual(self.enviados, [])

    def test_telegram_caido_igual_guarda(self):
        from .models import MensajeContacto
        import requests

        def caido(url, json=None, timeout=None):
            raise requests.ConnectionError('x')
        with mock.patch('commerce.services.telegram.requests.post', side_effect=caido):
            with self.assertLogs('commerce.services.notificaciones', 'ERROR'):
                with self.captureOnCommitCallbacks(execute=True):
                    r = self.client.post(self.url, self.datos, content_type='application/json')
        self.assertEqual(r.status_code, 201)
        self.assertTrue(MensajeContacto.objects.exists())


class FormatoPesosTests(SimpleTestCase):
    def test_formatos(self):
        from .formato import pesos
        self.assertEqual(pesos(Decimal('5700.00')), '$5.700')
        self.assertEqual(pesos(Decimal('1234567')), '$1.234.567')
        self.assertEqual(pesos(Decimal('5700.50')), '$5.700,50')
        self.assertEqual(pesos(Decimal('0')), '$0')
        self.assertEqual(pesos(Decimal('-1000')), '-$1.000')
        self.assertEqual(pesos(None), '—')
