"""Formato de dinero para personas (admin, Telegram, correos)."""

from decimal import Decimal, InvalidOperation

from autoctonos.campos import miles


def pesos(valor) -> str:
    """`Decimal('5700.00')` → `'$5.700'`; con centavos → `'$5.700,50'`; `None` → `'—'`."""
    if valor is None or valor == '':
        return '—'
    try:
        texto = miles(Decimal(valor))
    except (InvalidOperation, TypeError, ValueError):
        return str(valor)
    return f'-${texto[1:]}' if texto.startswith('-') else f'${texto}'
