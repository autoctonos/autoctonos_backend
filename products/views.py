from django.http import HttpResponseForbidden, HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from rest_framework import viewsets, permissions
from rest_framework.permissions import BasePermission, SAFE_METHODS
from .models import Producto, Categoria, ImagenProducto
from .serializers import (
    ProductoConImagenSerializer,
    ProductoSerializer,
    CategoriaSerializer,
    ImagenProductoSerializer,
)
from rest_framework.response import Response
from rest_framework import status
from rest_framework.views import APIView
from django.db.models import Q
from django.contrib.auth.decorators import login_required
import logging

logger = logging.getLogger(__name__)


class IsAdminOrReadOnly(BasePermission):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return request.user and request.user.is_staff


class ProductoViewSet(viewsets.ModelViewSet):
    queryset = Producto.objects.select_related('id_categoria').prefetch_related('imagenproducto_set').filter(estado='aprobado', deleted_at__isnull=True)
    serializer_class = ProductoSerializer
    permission_classes = [IsAdminOrReadOnly]


class CategoriaViewSet(viewsets.ModelViewSet):
    queryset = Categoria.objects.all()
    serializer_class = CategoriaSerializer
    permission_classes = [IsAdminOrReadOnly]


class ImagenProductoViewSet(viewsets.ModelViewSet):
    queryset = ImagenProducto.objects.all()
    serializer_class = ImagenProductoSerializer
    permission_classes = [IsAdminOrReadOnly]

    def create(self, request, *args, **kwargs):
        id_producto = request.data.get('id_producto')
        if id_producto:
            count = ImagenProducto.objects.filter(id_producto=id_producto).count()
            if count >= 4:
                return Response(
                    {"error": "El producto ya tiene el máximo de 4 imágenes permitidas."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return super().create(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        imagen = self.get_object()
        count = ImagenProducto.objects.filter(id_producto=imagen.id_producto).count()
        if count <= 2:
            return Response(
                {"error": "El producto debe mantener al menos 2 imágenes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)


class ProductosConImagenView(APIView):
    permission_classes = [IsAdminOrReadOnly]

    def get(self, request):
        productos = Producto.objects.select_related('id_categoria').prefetch_related('imagenproducto_set').filter(estado='aprobado', deleted_at__isnull=True)[:8]
        serializer = ProductoConImagenSerializer(productos, many=True)
        return Response(serializer.data)


class ProductoDetalleView(viewsets.ModelViewSet):
    queryset = Producto.objects.select_related('id_categoria').prefetch_related('imagenproducto_set').filter(estado='aprobado', deleted_at__isnull=True)
    serializer_class = ProductoConImagenSerializer
    permission_classes = [IsAdminOrReadOnly]

    def retrieve(self, request, pk=None):
        try:
            producto = self.get_object()
            serializer = self.get_serializer(producto)
            return Response(serializer.data)
        except Producto.DoesNotExist:
            return Response({"error": "Producto no encontrado."}, status=status.HTTP_404_NOT_FOUND)


class ProductosCategoriaView(APIView):
    permission_classes = [IsAdminOrReadOnly]

    def get(self, request):
        value = (request.query_params.get('id_categoria') or '').strip()
        qs = Producto.objects.select_related('id_categoria').prefetch_related('imagenproducto_set').filter(estado='aprobado', deleted_at__isnull=True)
        if value:
            if value.isdigit():
                qs = qs.filter(id_categoria=int(value))
            else:
                # Slug canónico (/categories/lacteos-quesos) o el nombre, por compatibilidad.
                qs = qs.filter(Q(id_categoria__slug=value.lower()) | Q(id_categoria__nombre__iexact=value))
        serializer = ProductoConImagenSerializer(qs, many=True)
        return Response(serializer.data)


@login_required(login_url='/admin/login/')
def product_export(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()

    queryset = (
        Producto.objects
        .select_related('id_categoria', 'id_productor__id_municipio__id_departamento',
                        'id_municipio__id_departamento')
        .order_by("-created_at")
    )

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Productos")
    ws.append([
        "Nombre", "Categoría", "Precio", "Precio con descuento", "% Descuento",
        "Stock", "Presentación", "Peso (kg)", "Requiere frío",
        "Municipio de origen", "Departamento de origen", "Fabricante", "Estado", "Creado",
        "Productor", "Correo productor", "Teléfono productor", "Ubicación productor",
    ])

    def celda(valor, formato):
        """Número de verdad (se puede sumar en Excel) que se ve como $18.000 o 0,6."""
        if valor is None:
            return None
        c = WriteOnlyCell(ws, value=valor)
        c.number_format = formato
        return c

    pesos_xlsx = '"$"#,##0'
    for producto in queryset.iterator():
        municipio_origen = producto.municipio_origen
        productor = producto.id_productor
        precio_con_descuento = None
        if producto.es_promocionado and producto.porcentaje_descuento:
            precio_con_descuento = float(producto.precio_con_descuento())
        ws.append([
            producto.nombre,
            producto.id_categoria.nombre if producto.id_categoria else "",
            celda(float(producto.precio), pesos_xlsx),
            celda(precio_con_descuento, pesos_xlsx),
            celda(float(producto.porcentaje_descuento) if producto.porcentaje_descuento else None, "0"),
            producto.stock,
            producto.get_presentacion_completa(),
            float(producto.peso_kg) if producto.peso_kg else None,
            "sí" if producto.requiere_frio else "no",
            municipio_origen.nombre if municipio_origen else "",
            municipio_origen.id_departamento.nombre if municipio_origen and municipio_origen.id_departamento else "",
            producto.fabricante or "",
            producto.estado,
            timezone.localtime(producto.created_at).strftime("%Y-%m-%d %H:%M") if producto.created_at else "",
            productor.nombre if productor else "",
            productor.correo if productor else "",
            productor.telefono if productor else "",
            productor.ubicacion_completa if productor else "",
        ])

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    filename = f"productos_productores_{timezone.localtime(timezone.now()).strftime('%Y%m%d_%H%M')}.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response
