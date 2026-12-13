from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings

from .campos import CampoDecimal, CampoPesos, CampoPorcentajeFraccion, PesosInput, PorcentajeInput, DecimalInput


class CampoPesosTests(SimpleTestCase):
    def setUp(self):
        self.campo = CampoPesos(max_digits=12, decimal_places=2)

    def test_lee_lo_que_escribe_la_gente(self):
        casos = {
            '8.000': Decimal('8000'), '$ 1.234.567': Decimal('1234567'), '8000': Decimal('8000'),
            '8150,50': Decimal('8150.50'), '8.150,50': Decimal('8150.50'),
            # Pegado del formato anterior: el punto con 2 decimales no es de miles.
            '8150.00': Decimal('8150'), '800.5': Decimal('800.5'),
        }
        for texto, esperado in casos.items():
            with self.subTest(texto=texto):
                self.assertEqual(self.campo.clean(texto), esperado)

    def test_rechaza_texto(self):
        for texto in ('abc', '1.000.00', '8,000,5'):
            with self.subTest(texto=texto), self.assertRaises(ValidationError):
                self.campo.clean(texto)

    def test_muestra_con_punto_de_miles(self):
        widget = PesosInput()
        self.assertEqual(widget.format_value(Decimal('8150.00')), '8.150')
        self.assertEqual(widget.format_value(Decimal('1234567.50')), '1.234.567,50')
        self.assertIsNone(widget.format_value(None))
        self.assertIn('value="38.400"', widget.render('v', Decimal('38400.00')))
        self.assertNotIn('type="number"', widget.render('v', Decimal('1')))


class CampoDecimalTests(SimpleTestCase):
    def test_coma_o_punto(self):
        campo = CampoDecimal(max_digits=7, decimal_places=3)
        self.assertEqual(campo.clean('0,6'), Decimal('0.6'))
        self.assertEqual(campo.clean('0.6'), Decimal('0.6'))

    def test_sin_ceros_de_relleno(self):
        widget = DecimalInput()
        self.assertEqual(widget.format_value(Decimal('6.000')), '6')
        self.assertEqual(widget.format_value(Decimal('0.600')), '0,6')
        self.assertEqual(widget.format_value(Decimal('120.00')), '120')


class CampoPorcentajeFraccionTests(SimpleTestCase):
    def setUp(self):
        self.campo = CampoPorcentajeFraccion(max_digits=6, decimal_places=4)

    def test_muestra_porcentaje(self):
        widget = PorcentajeInput()
        self.assertEqual(widget.format_value(Decimal('0.0200')), '2')
        self.assertEqual(widget.format_value(Decimal('0.0250')), '2,5')

    def test_guarda_fraccion(self):
        self.assertEqual(self.campo.clean('2'), Decimal('0.0200'))
        self.assertEqual(self.campo.clean('2,5'), Decimal('0.0250'))

    def test_demasiados_decimales(self):
        with self.assertRaises(ValidationError):
            self.campo.clean('2,555')


# Sin collectstatic en tests: el admin renderiza `{% static %}` sin manifiesto.
_STORAGES_SIN_MANIFEST = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


class IpClienteTests(SimpleTestCase):
    """La IP para límites y bloqueos es la que agrega Caddy, no la que inventa el cliente."""

    def _ip(self, **meta):
        from django.test import RequestFactory
        from .seguridad import ip_cliente
        return ip_cliente(RequestFactory().get('/', **meta))

    def test_toma_la_ultima_de_x_forwarded_for(self):
        self.assertEqual(self._ip(HTTP_X_FORWARDED_FOR='1.1.1.1, 203.0.113.7'), '203.0.113.7')

    def test_sin_cabecera_usa_remote_addr(self):
        self.assertEqual(self._ip(REMOTE_ADDR='198.51.100.2'), '198.51.100.2')


@override_settings(STORAGES=_STORAGES_SIN_MANIFEST)
class BloqueoFuerzaBrutaTests(TestCase):
    """django-axes: tras 10 contraseñas fallidas desde una IP, admin y /api/token/ responden 429."""

    def setUp(self):
        from users.models import Usuario
        Usuario.objects.create_superuser('admin', password='correcta-larga-123')

    def test_admin_se_bloquea_y_tambien_el_token(self):
        for _ in range(10):
            self.client.post('/admin/login/', {'username': 'admin', 'password': 'mala'}, REMOTE_ADDR='203.0.113.9')
        bloqueado = self.client.post('/admin/login/', {'username': 'admin', 'password': 'correcta-larga-123'},
                                     REMOTE_ADDR='203.0.113.9')
        self.assertEqual(bloqueado.status_code, 429)
        token = self.client.post('/api/token/', {'username': 'admin', 'password': 'correcta-larga-123'},
                                 REMOTE_ADDR='203.0.113.9', content_type='application/json')
        self.assertNotEqual(token.status_code, 200)

    def test_otra_ip_sigue_entrando(self):
        for _ in range(10):
            self.client.post('/admin/login/', {'username': 'admin', 'password': 'mala'}, REMOTE_ADDR='203.0.113.9')
        token = self.client.post('/api/token/', {'username': 'admin', 'password': 'correcta-larga-123'},
                                 REMOTE_ADDR='198.51.100.4', content_type='application/json')
        self.assertEqual(token.status_code, 200)
