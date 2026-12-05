"""Modo nodo del agente: DESACTIVADO por defecto. Solo se activa si el usuario lo pide.

- UPnP solo con consentimiento explícito (ajuste `upnp_consent`). Sin él, el agente solo puede ser nodo si el
  equipo ya tiene IP pública.
- La asignación UPnP se crea con caducidad (1 h) y se renueva cada 20 min; al cerrar el agente se borra.
  Si el agente se cierra de golpe, el router la elimina sola al caducar.
- Detrás de CGNAT (IP externa 100.64.0.0/10 u otra no pública) no se intenta: el agente sigue como cliente.
- Escucha en todas las interfaces solo mientras el modo nodo está activo (Windows puede mostrar el aviso del
  cortafuegos; el usuario decide).
"""
from __future__ import annotations

import asyncio
import logging
import socket

from . import certs, netsec
from .node import Node
from .store import Store

log = logging.getLogger("rlconnect.nodemode")
LEASE, RENEW = 3600, 1200
DESC = "RadioLog Connect"


def local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))          # no envía nada: solo elige la interfaz de salida
        return s.getsockname()[0]
    finally:
        s.close()


def default_upnp():
    import miniupnpc
    u = miniupnpc.UPnP()
    u.discoverdelay = 2000
    return u


class NodeMode:
    def __init__(self, store: Store, agent_dir: str, keys, port: int = 7777, upnp_factory=default_upnp,
                 local_ip_fn=local_ip, node_kwargs: dict | None = None):
        self.s, self.dir, self.keys, self.port = store, agent_dir, keys, port
        self.upnp_factory, self.local_ip_fn = upnp_factory, local_ip_fn
        self.node_kwargs = node_kwargs or {}
        self.node: Node | None = None
        self.mapping = None                   # (upnp, puerto externo)
        self.state = {"estado": "desactivado", "motivo": ""}
        self._renew: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return self.s.get("node_mode", "off") == "on"

    def set_enabled(self, on: bool, upnp_consent: bool | None = None) -> None:
        self.s.put("node_mode", "on" if on else "off")
        if upnp_consent is not None:
            self.s.put("upnp_consent", bool(upnp_consent))

    def _plan(self) -> tuple[str | None, str]:
        ip = self.local_ip_fn()
        if netsec.classify(ip) == "public":
            return ip, "ip-publica"
        lan = ip if netsec.classify(ip) == "private" else None
        if not self.s.get("upnp_consent", False):
            return (lan, "red-local") if lan else (None, "sin IP pública y sin permiso para usar UPnP")
        u = self.upnp_factory()
        if not u.discover():
            return (lan, "red-local") if lan else (None, "el router no ofrece UPnP")
        u.selectigd()
        ext = u.externalipaddress()
        kind = netsec.classify(ext) if ext else "forbidden"
        if kind != "public":
            if lan:
                return lan, "red-local"
            return None, f"la IP externa del router ({ext}) no es pública: probablemente CGNAT"
        if not u.addportmapping(self.port, "TCP", u.lanaddr, self.port, DESC, "", LEASE):
            return (lan, "red-local") if lan else (None, "el router no aceptó abrir el puerto")
        self.mapping = (u, self.port)
        return ext, "upnp"

    async def start(self) -> dict:
        if not self.enabled:
            self.state = {"estado": "desactivado", "motivo": "el usuario no lo ha activado"}
            return self.state
        try:
            ip, how = await asyncio.get_running_loop().run_in_executor(None, self._plan)
        except Exception as e:  # noqa: BLE001
            ip, how = None, f"error comprobando la conexión: {e}"
        if not ip:
            self.state = {"estado": "solo-cliente", "motivo": how}
            return self.state
        cert, key, pin = certs.ensure_self_signed(self.dir)
        url = f"wss://{ip}:{self.port}"
        self.node = Node(self.dir, self.keys, url, certs.server_context(cert, key), pin=pin, port=self.port,
                         **self.node_kwargs)
        try:
            await self.node.start()
        except Exception:
            await self.stop()
            raise
        self.s.put("own_node_url", self.node.backend_url)
        if self.mapping:
            self._renew = asyncio.create_task(self._renew_loop())
        self.state = {"estado": "nodo-activo", "motivo": how, "url": url, "huella": pin}
        return self.state

    async def _renew_loop(self) -> None:
        while True:
            await asyncio.sleep(RENEW)
            u, p = self.mapping
            try:
                u.addportmapping(p, "TCP", u.lanaddr, p, DESC, "", LEASE)
            except Exception as e:  # noqa: BLE001
                log.warning("renovar UPnP: %r", e)

    async def stop(self) -> None:
        if self._renew:
            self._renew.cancel()
            self._renew = None
        if self.node:
            try:
                await self.node.stop()
            finally:
                self.node = None
        if self.mapping:
            u, p = self.mapping
            try:
                u.deleteportmapping(p, "TCP")
            except Exception as e:  # noqa: BLE001
                log.warning("borrar UPnP: %r", e)
            self.mapping = None
        self.s.put("own_node_url", None)
        self.state = {"estado": "desactivado", "motivo": "detenido"}
