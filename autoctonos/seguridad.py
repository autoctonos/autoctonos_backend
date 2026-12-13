"""IP real del cliente detrás de Caddy.

Caddy es el único proxy y agrega la IP que ve al final de `X-Forwarded-For`. Lo que el
cliente mande en esa cabecera queda a la izquierda, así que se toma el **último** valor:
el primero lo puede inventar cualquiera para saltarse los límites por IP. Sin cabecera
(desarrollo local) se usa `REMOTE_ADDR`.
"""


def ip_cliente(request) -> str:
    reenviada = request.META.get("HTTP_X_FORWARDED_FOR", "")
    ultima = reenviada.split(",")[-1].strip()
    return ultima or request.META.get("REMOTE_ADDR", "")
