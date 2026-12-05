"""Qué direcciones de nodo se aceptan (protección frente a conexiones hacia redes privadas o servicios internos).

Reglas:
- Solo `wss://` (TLS). `ws://` únicamente hacia 127.0.0.1/::1 (el nodo propio del agente).
- Sin usuario/contraseña en la URL, sin parámetros ni fragmentos.
- Nodos DESCUBIERTOS (anuncios de la red): solo direcciones públicas, tanto si la URL trae una IP como si trae un
  nombre (se comprueban TODAS las IP que devuelve el DNS).
- Nodos AÑADIDOS A MANO por el usuario: puede permitir su red local (p. ej. una Raspberry en casa) marcándolo
  explícitamente; nunca se permite loopback salvo el nodo propio, ni direcciones reservadas o de multidifusión.
- El transporte (transport.py) se conecta a la IP ya comprobada, así que un cambio de DNS posterior (DNS
  rebinding) no puede desviar la conexión hacia la red interna.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

CGNAT = ipaddress.ip_network("100.64.0.0/10")
LAN = [ipaddress.ip_network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]


class NodeUrlError(ValueError):
    pass


@dataclass(frozen=True)
class NodeUrl:
    url: str          # forma normalizada, la que se usa como identificador
    scheme: str
    host: str         # nombre o IP tal como venía (sin corchetes)
    port: int
    path: str


def parse(url: str) -> NodeUrl:
    if not isinstance(url, str) or len(url) > 255 or any(c.isspace() for c in url):
        raise NodeUrlError("dirección no válida")
    u = urlsplit(url)
    scheme = u.scheme.lower()
    if scheme not in ("wss", "ws"):
        raise NodeUrlError("solo se admiten direcciones wss://")
    if u.username or u.password or "@" in u.netloc:
        raise NodeUrlError("la dirección no puede llevar usuario o contraseña")
    if u.query or u.fragment:
        raise NodeUrlError("la dirección no puede llevar parámetros")
    host = (u.hostname or "").rstrip(".").lower()
    if not host:
        raise NodeUrlError("falta el servidor")
    try:
        port = u.port or (443 if scheme == "wss" else 80)
    except ValueError as e:
        raise NodeUrlError("puerto no válido") from e
    if not 0 < port < 65536:
        raise NodeUrlError("puerto no válido")
    path = u.path or "/"
    if scheme == "ws" and not _is_loopback_literal(host):
        raise NodeUrlError("sin TLS solo se permite el nodo propio en 127.0.0.1")
    shown = f"[{host}]" if ":" in host else host
    default = (scheme == "wss" and port == 443) or (scheme == "ws" and port == 80)
    norm = f"{scheme}://{shown}{'' if default else f':{port}'}{'' if path == '/' else path}"
    return NodeUrl(norm, scheme, host, port, path)


def _is_loopback_literal(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def classify(ip: str) -> str:
    """'public', 'private' (LAN), 'loopback' o 'forbidden' (reservada, multidifusión, CGNAT, etc.)."""
    a = ipaddress.ip_address(ip.split("%")[0])
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.is_loopback:
        return "loopback"
    if a.is_unspecified or a.is_multicast or a.is_reserved or a.is_link_local:
        return "forbidden"
    if isinstance(a, ipaddress.IPv4Address) and a in CGNAT:
        return "forbidden"
    if isinstance(a, ipaddress.IPv6Address) and (a.sixtofour or a.teredo):
        return "forbidden"
    if any(a in net for net in LAN if net.version == a.version):
        return "private"
    return "public" if a.is_global else "forbidden"


def allowed(kind: str, origin: str, own_local: bool = False) -> bool:
    """origin: 'discovered' (de la red) o 'manual' (lo escribió el usuario) o 'manual-lan' (permitió su red)."""
    if kind == "public":
        return True
    if kind == "loopback":
        return own_local
    if kind == "private":
        return origin == "manual-lan"
    return False


async def resolve_checked(nu: NodeUrl, origin: str, own_local: bool = False, resolver=None,
                          treat_public: frozenset[str] = frozenset()) -> list[str]:
    """Devuelve las IP permitidas para conectar. Si ALGUNA IP resuelta no está permitida, se rechaza todo."""
    import asyncio
    try:
        ipaddress.ip_address(nu.host)
        ips = [nu.host]
    except ValueError:
        if resolver is None:
            infos = await asyncio.get_running_loop().getaddrinfo(nu.host, nu.port, type=socket.SOCK_STREAM)
            ips = sorted({i[4][0] for i in infos})
        else:
            ips = await resolver(nu.host)
    if not ips:
        raise NodeUrlError("el nombre no resuelve")
    for ip in ips:
        k = "public" if ip in treat_public else classify(ip)
        if not allowed(k, origin, own_local):
            raise NodeUrlError(f"dirección no permitida para un nodo {origin}: {ip} ({k})")
    return ips
