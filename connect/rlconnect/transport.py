"""Transporte WebSocket propio para nostr-sdk (CustomWebSocketTransport), basado en `websockets` + `ssl` de Python.

Motivos:
1. Antes de conectar se resuelve el nombre y se comprueban TODAS las IP (netsec). Luego se conecta a esa IP
   concreta con el nombre original para TLS (SNI y comprobación del certificado): el DNS no puede cambiar
   la IP entre la comprobación y la conexión.
2. TLS siempre con verificación completa: cadena de certificados contra el almacén del sistema (en Windows,
   el de Windows) y nombre del servidor. Nunca se desactiva.
3. Nodos fijados (agentes-nodo sin dominio, bloque 5): se exige además que el certificado coincida con la
   huella SHA-256 publicada en su anuncio firmado; si no coincide, se corta antes de enviar nada.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import ssl
from typing import Callable, Optional

import nostr_sdk as n
import websockets

from . import netsec

log = logging.getLogger("rlconnect.transport")

# url normalizada -> {"origin": "discovered"|"manual"|"manual-lan"|"own", "pin": sha256 hex o None}
Policy = Callable[[str], Optional[dict]]


def default_tls_context(extra_ca: str | None = None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)   # CERT_REQUIRED + check_hostname
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if extra_ca:                                                 # solo pruebas de laboratorio
        ctx.load_verify_locations(extra_ca)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    return ctx


def _pinned_context() -> ssl.SSLContext:
    """Para agentes-nodo sin dominio: la identidad la da la huella del anuncio firmado, no una CA.
    La comprobación de la huella es obligatoria y se hace antes de enviar ningún dato."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


_PINNED = _pinned_context()


class _Adapter(n.WebSocketAdapter):
    def __init__(self, ws):
        self.ws = ws

    async def send(self, msg):
        if msg.is_text():
            await self.ws.send(msg.text)
        elif msg.is_binary():
            await self.ws.send(msg.bytes)
        elif msg.is_close():
            await self.ws.close()

    async def recv(self):
        try:
            data = await self.ws.recv()
        except websockets.ConnectionClosed:
            return None
        return n.WebSocketMessage.TEXT(data) if isinstance(data, str) else n.WebSocketMessage.BINARY(data)

    async def close_connection(self):
        await self.ws.close()


class SecureTransport(n.CustomWebSocketTransport):
    def __init__(self, policy: Policy, tls: ssl.SSLContext | None = None, resolver=None, timeout: float = 10.0,
                 lab_public_ips: frozenset[str] = frozenset()):
        self.policy = policy
        self.lab_public_ips = lab_public_ips      # SOLO pruebas: IP locales que se tratan como públicas
        self.tls = tls or default_tls_context()
        self.resolver = resolver
        self.timeout = timeout
        self.refused: dict[str, str] = {}      # url -> motivo del último rechazo (para mostrarlo)

    def support_ping(self) -> bool:
        return False

    async def connect(self, url, proxy):
        try:
            ws = await asyncio.wait_for(self._open(url), self.timeout)
        except Exception as e:  # noqa: BLE001
            self.refused[url] = str(e) or type(e).__name__
            log.warning("conexión rechazada a %s: %s", url, self.refused[url])
            raise
        self.refused.pop(url, None)
        return n.WebSocketAdapterWrapper(_Adapter(ws))

    async def _open(self, url: str):
        nu = netsec.parse(url)
        rule = self.policy(nu.url)
        if rule is None:
            raise netsec.NodeUrlError("nodo no autorizado por el usuario ni descubierto")
        origin = rule.get("origin", "discovered")
        ips = await netsec.resolve_checked(nu, "manual" if origin == "own" else origin,
                                           own_local=(origin == "own"), resolver=self.resolver,
                                           treat_public=self.lab_public_ips)
        kw = dict(open_timeout=self.timeout, max_size=2 ** 20, proxy=None, compression=None,
                  host=ips[0], port=nu.port)
        pin = rule.get("pin")
        if nu.scheme == "wss":
            kw.update(ssl=_PINNED if pin else self.tls, server_hostname=nu.host)
        elif pin:
            raise netsec.NodeUrlError("un nodo con huella debe usar wss://")
        ws = await websockets.connect(nu.url, **kw)
        if pin:
            der = ws.transport.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if hashlib.sha256(der).hexdigest() != pin.lower():
                await ws.close()
                raise ssl.SSLError("el certificado no coincide con la huella anunciada por el nodo")
        return ws
