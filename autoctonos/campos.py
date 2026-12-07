"""Números legibles en el admin: pesos como `8.000`, kilos como `0,6`, porcentajes como `2`.

Django pinta los `DecimalField` con `<input type="number">`, que no admite punto de miles
y muestra todos los decimales del modelo (`8150,00`, `0,0200`). El equipo que usa el admin
no es técnico: lee y escribe los números como en Colombia. Aquí viven los campos de
formulario y el mixin que los aplica, sin depender de ninguna app.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import models

_MILES = re.compile(r"^\d{1,3}(\.\d{3})+$")


def miles(valor) -> str:
    """`Decimal('8150.00')` → `'8.150'`; con centavos → `'8.150,50'`. Sin signo de pesos."""
    numero = Decimal(valor)
    signo = "-" if numero < 0 else ""
    numero = abs(numero).quantize(Decimal("0.01"))
    entero, centavos = divmod(numero, 1)
    texto = f"{int(entero):,}".replace(",", ".")
    if centavos:
        texto += "," + f"{centavos:.2f}"[2:]
    return signo + texto


def decimal_coma(valor) -> str:
    """`Decimal('0.600')` → `'0,6'`; `Decimal('6.000')` → `'6'`. Sin ceros de relleno."""
    numero = Decimal(valor)
    texto = format(numero.normalize(), "f")
    return texto.replace(".", ",")


def leer_pesos(texto: str) -> str:
    """Pasa lo que escribe una persona a un número que entiende `Decimal`.

    El punto sólo es de miles cuando separa grupos de exactamente 3 dígitos (`8.000`,
    `1.234.567`); `8150.00` (pegado de antes) es decimal, nunca 815000. La coma siempre es
    decimal (`8.150,50`).
    """
    texto = texto.strip().replace("$", "").replace(" ", "").replace(" ", "")
    if "," in texto:
        entero, _, decimales = texto.partition(",")
        return entero.replace(".", "") + "." + decimales
    if _MILES.match(texto):
        return texto.replace(".", "")
    return texto


class PesosInput(forms.TextInput):
    def __init__(self, attrs=None):
        base = {"inputmode": "decimal", "autocomplete": "off", "size": "12"}
        super().__init__({**base, **(attrs or {})})

    def format_value(self, value):
        if value in (None, ""):
            return None
        try:
            return miles(value)
        except (InvalidOperation, TypeError, ValueError):
            return str(value)  # lo que la persona escribió y no pasó la validación


class DecimalInput(forms.TextInput):
    def __init__(self, attrs=None):
        base = {"inputmode": "decimal", "autocomplete": "off", "size": "8"}
        super().__init__({**base, **(attrs or {})})

    def format_value(self, value):
        if value in (None, ""):
            return None
        try:
            return decimal_coma(value)
        except (InvalidOperation, TypeError, ValueError):
            return str(value)


class CampoPesos(forms.DecimalField):
    """Pesos: muestra `8.000` y acepta `8.000`, `$ 8000`, `8150,50` o `8150.00`."""

    widget = PesosInput
    default_error_messages = {"invalid": "Escribe el valor en pesos, por ejemplo 8.000."}

    def to_python(self, value):
        if isinstance(value, str):
            value = leer_pesos(value)
        return super().to_python(value)

    def widget_attrs(self, widget):
        return {}  # sin step/min/max de <input type="number">


class CampoDecimal(forms.DecimalField):
    """Kilos, kilómetros, cantidades: muestra `0,6` y acepta coma o punto decimal."""

    widget = DecimalInput
    default_error_messages = {"invalid": "Escribe un número, por ejemplo 0,6."}

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip().replace(" ", "").replace(",", ".")
        return super().to_python(value)

    def widget_attrs(self, widget):
        return {}


class PorcentajeInput(DecimalInput):
    def format_value(self, value):
        if value in (None, ""):
            return None
        try:
            return decimal_coma(Decimal(value) * 100)
        except (InvalidOperation, TypeError, ValueError):
            return str(value)


class CampoPorcentajeFraccion(CampoDecimal):
    """Fracción guardada (`0.0200`) que se edita como porcentaje (`2` = 2 %)."""

    widget = PorcentajeInput
    default_error_messages = {"invalid": "Escribe el porcentaje, por ejemplo 2 o 2,5."}

    def __init__(self, *, max_digits=None, decimal_places=None, **kwargs):
        self.digitos_fraccion = (max_digits, decimal_places)
        # La validación de dígitos se hace sobre la fracción, en `clean`.
        super().__init__(**kwargs)

    def to_python(self, value):
        numero = super().to_python(value)
        return None if numero is None else numero / 100

    def clean(self, value):
        fraccion = super().clean(value)
        max_digits, decimal_places = self.digitos_fraccion
        if fraccion is not None and decimal_places is not None:
            redondeada = fraccion.quantize(Decimal(1).scaleb(-decimal_places))
            if redondeada != fraccion:
                raise ValidationError(
                    f"Máximo {max(decimal_places - 2, 0)} decimales en el porcentaje."
                )
            fraccion = redondeada
            if max_digits is not None and len(fraccion.as_tuple().digits) > max_digits:
                raise ValidationError("El porcentaje es demasiado grande.")
        return fraccion


class NumerosLegiblesAdmin:
    """Mixin para `ModelAdmin` e inlines: cambia el input de cada `DecimalField`.

    `campos_pesos` → `CampoPesos`; `campos_porcentaje_fraccion` → `CampoPorcentajeFraccion`;
    cualquier otro `DecimalField` → `CampoDecimal`. Aplica también en `list_editable`.
    """

    campos_pesos: tuple[str, ...] = ()
    campos_porcentaje_fraccion: tuple[str, ...] = ()

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, models.DecimalField):
            if db_field.name in self.campos_pesos:
                kwargs["form_class"] = CampoPesos
            elif db_field.name in self.campos_porcentaje_fraccion:
                kwargs["form_class"] = CampoPorcentajeFraccion
                # El help_text del modelo habla de la fracción guardada (0.0200).
                kwargs["help_text"] = "En porcentaje: 2 = 2 %."
            else:
                kwargs["form_class"] = CampoDecimal
            kwargs.pop("widget", None)
        return super().formfield_for_dbfield(db_field, request, **kwargs)


def en_pesos(campo, etiqueta):
    """Columna o campo de solo lectura que muestra un valor de dinero como `$5.700`."""

    @admin.display(description=etiqueta, ordering=campo)
    def mostrar(self, obj):
        valor = getattr(obj, campo)
        return "—" if valor in (None, "") else "$" + miles(valor)

    return mostrar


def en_unidad(campo, etiqueta, unidad):
    """Columna o campo de solo lectura: `Decimal('1.500')` → `1,5 kg`."""

    @admin.display(description=etiqueta, ordering=campo)
    def mostrar(self, obj):
        valor = getattr(obj, campo)
        return "—" if valor in (None, "") else f"{decimal_coma(valor)} {unidad}"

    return mostrar
