"""Formato de dinero para personas (admin, Telegram, correos)."""

from decimal import Decimal, InvalidOperation


def pesos(valor) -> str:
    """`Decimal('5700.00')` → `'$5.700'`; con centavos → `'$5.700,50'`; `None` → `'—'`."""
    if valor is None or valor == '':
        return '—'
    try:
        numero = Decimal(valor)
    except (InvalidOperation, TypeError, ValueError):
        return str(valor)
    signo = '-' if numero < 0 else ''
    numero = abs(numero).quantize(Decimal('0.01'))
    entero, centavos = divmod(numero, 1)
    texto = f'{int(entero):,}'.replace(',', '.')
    if centavos:
        texto += ',' + f'{centavos:.2f}'[2:]
    return f'{signo}${texto}'
