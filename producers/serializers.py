from rest_framework import serializers
from .models import Productor
from locations.models import Departamento, Municipio

class DepartamentoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Departamento
        fields = ['id_departamento', 'nombre']

class MunicipioSerializer(serializers.ModelSerializer):
    class Meta:
        model = Municipio
        fields = ['id_municipio', 'id_departamento', 'nombre']

class ProductorSerializer(serializers.ModelSerializer):
    ubicacion = serializers.CharField(source='ubicacion_completa', read_only=True)
    municipio_nombre = serializers.CharField(source='id_municipio.nombre', read_only=True, default=None)
    departamento_nombre = serializers.CharField(
        source='id_municipio.id_departamento.nombre', read_only=True, default=None
    )

    class Meta:
        model = Productor
        fields = [
            'id_productor',
            'nombre',
            'descripcion',
            'imagen',
            'telefono',
            'correo',
            'id_municipio',
            'municipio_nombre',
            'departamento_nombre',
            'ubicacion',
            'created_at',
        ]
        # Datos personales del productor (Ley 1581): la lista es pública, así que nunca se
        # devuelven. Staff puede escribirlos por API y los ve en el admin.
        extra_kwargs = {
            'telefono': {'write_only': True},
            'correo': {'write_only': True},
        }