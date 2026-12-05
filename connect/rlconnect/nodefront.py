"""Puerta de entrada de un nodo Connect: TLS propio + NIP-42 + control de lecturas de privados.

Se pone delante del relé local de nostr-sdk (que escucha solo en 127.0.0.1). Motivo: el relé de nostr-sdk
compara la etiqueta "relay" de NIP-42 con su dirección interna, así que detrás de TLS la autenticación
fallaría siempre. Aquí:
- Se envía el reto AUTH y se comprueba la respuesta (firma con nostr-sdk, clase 22242, reto, dirección
  pública del nodo y hora).
- Los sobres de privados (1059) solo se entregan a quien se autentica como su destinatario (#p = su clave),
  o a otro nodo Connect verificado (para la federación).
- Solo se aceptan los mensajes EVENT, REQ, CLOSE y AUTH; COUNT y negentropy no, porque permitirían contar
  privados ajenos.
- Límites por IP: conexiones simultáneas y mensajes por minuto.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import secrets
import ssl
import time
from typing import Callable

import nostr_sdk as n
import websockets

from . import netsec

log = logging.getLogger("rlconnect.nodefront")
DM_KINDS = {4, 13, 14, 1059}
MAX_MSG = 128 * 1024


def _norm(url: str) -> str:
    try:
        return netsec.parse(url).url
    except netsec.NodeUrlError:
        return ""


class NodeFront:
    def __init__(self, backend_url: str, public_url: str, is_node: Callable[[str], bool] = lambda pk: False,
                 max_conns_per_ip: int = 8, msgs_per_min_per_ip: int = 600):
        self.backend_url = backend_url
        self.public_url = _norm(public_url) or public_url
        self.is_node = is_node
        self.max_conns, self.rate = max_conns_per_ip, msgs_per_min_per_ip
        self.conns: collections.Counter = collections.Counter()
        self.hits: dict[str, collections.deque] = collections.defaultdict(collections.deque)
        self.server = None
        self.stats = collections.Counter()

    async def start(self, host: str, port: int, tls: ssl.SSLContext | None) -> int:
        self.server = await websockets.serve(self._handle, host, port, ssl=tls, max_size=MAX_MSG,
                                             compression=None, ping_interval=30)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def _limited(self, ip: str) -> bool:
        q, now = self.hits[ip], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        q.append(now)
        return len(q) > self.rate

    def _auth_ok(self, ev_json: dict, challenge: str) -> str | None:
        try:
            ev = n.Event.from_json(json.dumps(ev_json))
            if not ev.verify() or ev.kind().as_u16() != 22242:
                return None
            tags = {t.to_vec()[0]: t.to_vec()[1] for t in ev.tags() if len(t.to_vec()) > 1}
            if tags.get("challenge") != challenge or _norm(tags.get("relay", "")) != self.public_url:
                return None
            if abs(ev.created_at().as_secs() - time.time()) > 600:
                return None
            return ev.author().to_hex()
        except Exception:  # noqa: BLE001
            return None

    def _filter_ok(self, f: dict, authed: str | None) -> str | None:
        """None si se puede servir; si no, el motivo (formato NIP-01)."""
        kinds = f.get("kinds")
        if kinds is None:
            return "restricted: indica las clases (kinds) que pides"
        if not DM_KINDS & set(kinds):
            return None
        if authed and self.is_node(authed):
            return None
        if not authed:
            return "auth-required: autentícate para leer tus privados"
        if f.get("#p") != [authed]:
            return "restricted: solo puedes leer los privados dirigidos a ti"
        return None

    async def _handle(self, ws) -> None:
        ip = ws.remote_address[0] if ws.remote_address else "?"
        if self.conns[ip] >= self.max_conns:
            self.stats["rechazo:conexiones"] += 1
            await ws.close(1008, "demasiadas conexiones")
            return
        self.conns[ip] += 1
        challenge, authed = secrets.token_hex(16), None
        try:
            async with websockets.connect(self.backend_url, proxy=None, max_size=MAX_MSG, compression=None) as be:
                async def down():
                    async for m in be:
                        await ws.send(m)
                pipe = asyncio.create_task(down())
                await ws.send(json.dumps(["AUTH", challenge]))
                async for raw in ws:
                    if self._limited(ip):
                        self.stats["rechazo:ritmo"] += 1
                        await ws.send(json.dumps(["NOTICE", "rate-limited: demasiados mensajes"]))
                        continue
                    try:
                        m = json.loads(raw)
                        typ = m[0]
                    except Exception:  # noqa: BLE001
                        await ws.send(json.dumps(["NOTICE", "invalid: mensaje no válido"]))
                        continue
                    if typ == "AUTH" and len(m) == 2 and isinstance(m[1], dict):
                        pk = self._auth_ok(m[1], challenge)
                        authed = pk or authed
                        await ws.send(json.dumps(["OK", m[1].get("id", ""), bool(pk),
                                                  "" if pk else "auth-required: autenticación no válida"]))
                    elif typ == "REQ" and len(m) >= 3 and isinstance(m[1], str):
                        why = next((w for f in m[2:] if (w := self._filter_ok(f if isinstance(f, dict) else {}, authed))), None)
                        if why:
                            self.stats["rechazo:lectura"] += 1
                            await ws.send(json.dumps(["CLOSED", m[1], why]))
                        else:
                            await be.send(raw)
                    elif typ in ("EVENT", "CLOSE"):
                        await be.send(raw)
                    else:
                        await ws.send(json.dumps(["NOTICE", f"restricted: {typ} no admitido"]))
                pipe.cancel()
        except Exception as e:  # noqa: BLE001
            log.debug("conexión %s terminada: %r", ip, e)
        finally:
            self.conns[ip] -= 1
