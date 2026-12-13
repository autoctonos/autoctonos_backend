from django.test import TestCase
from rest_framework.test import APIClient

from .models import Productor


class ProductorApiPublicaTests(TestCase):
    """La lista de productores es pública: no debe exponer datos de contacto."""

    def setUp(self):
        self.productor = Productor.objects.create(
            nombre='Productor de prueba', descripcion='Quesos', telefono='3001234567', correo='p@correo.co',
        )

    def test_lista_y_detalle_sin_telefono_ni_correo(self):
        cliente = APIClient()
        for url in ('/api/productores/', f'/api/productores/{self.productor.pk}/'):
            cuerpo = cliente.get(url).content.decode()
            self.assertNotIn('3001234567', cuerpo, url)
            self.assertNotIn('p@correo.co', cuerpo, url)
            self.assertNotIn('telefono', cuerpo, url)

    def test_anonimo_no_escribe(self):
        respuesta = APIClient().post('/api/productores/', {'nombre': 'X'}, format='json')
        self.assertEqual(respuesta.status_code, 401)
