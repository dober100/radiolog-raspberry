"""Nodo Connect: relé de nostr-sdk (solo 127.0.0.1) + puerta nodefront (TLS, NIP-42) + federación.

Lo usa el modo nodo del agente y sirve también como nodo comunitario independiente.
- Política de escritura: solo clases de Connect, tamaño, hora, salas conocidas y ritmo por autor.
- Un anuncio de nodo (30777) solo se acepta tras comprobar EN SEGUNDO PLANO que en esa dirección (pública,
  con TLS válido o la huella anunciada) hay un nodo con esa clave (reto firmado). Así el reto no bloquea la
  política (riesgo de denegación de servicio visto en la fase 0) ni puede apuntar a redes internas.
- Federación: un cliente "puente" conectado a los vecinos, autenticado con la clave del nodo, reenvía eventos.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import secrets
import ssl
import time
from datetime import timedelta

import nostr_sdk as n

from . import netsec, proto as P
from .nodefront import NodeFront
from .transport import SecureTransport, default_tls_context

log = logging.getLogger("rlconnect.node")
ALLOWED = {P.K_DELETE, P.K_ROOM, P.K_GIFTWRAP, P.K_DM_RELAYS, P.K_PRESENCE, P.K_CHALLENGE, P.K_CHALLENGE_OK, P.K_NODE}
FEDERATED = [P.K_DELETE, P.K_ROOM, P.K_DM_RELAYS, P.K_PRESENCE, P.K_NODE]
MAX_CONTENT, MAX_GIFTWRAP, RATE_PER_MIN = 8 * 1024, 64 * 1024, 60
MAX_PEERS, VERIFY_TTL, CATCHUP = 8, 3600, 7 * 86400


def announcement(keys: n.Keys, url: str, pin: str | None, name: str = "") -> n.Event:
    tags = [P.tag("d", keys.public_key().to_hex()), P.tag("u", url), P.tag("t", P.APP_TAG)]
    if pin:
        tags.append(P.tag("x", pin))
    return n.EventBuilder(n.Kind(P.K_NODE), json.dumps({"name": name[:40], "v": 1})).tags(tags).finalize(keys)


class Verifier:
    """Reto firmado a la dirección anunciada, en segundo plano, con las reglas de netsec y TLS."""

    def __init__(self, keys: n.Keys, tls: ssl.SSLContext, resolver=None, lab_public_ips=frozenset(), timeout=6.0,
                 max_pending: int = 20):
        self.keys, self.tls, self.timeout = keys, tls, timeout
        self.resolver, self.lab = resolver, lab_public_ips
        self.ok: dict[tuple[str, str], float] = {}       # (url, pk) -> hora de la comprobación buena
        self.bad: dict[tuple[str, str], float] = {}
        self.pending: set[tuple[str, str]] = set()
        self.max_pending = max_pending

    def verified(self, url: str, pk: str) -> bool:
        t = self.ok.get((url, pk))
        return bool(t and time.time() - t < VERIFY_TTL)

    def schedule(self, url: str, pk: str, pin: str | None, on_ok) -> None:
        key = (url, pk)
        if key in self.pending or len(self.pending) >= self.max_pending:
            return
        if time.time() - self.bad.get(key, 0) < 600:     # no reintentar un fallo en 10 min
            return
        self.pending.add(key)
        asyncio.get_running_loop().create_task(self._run(url, pk, pin, on_ok))

    async def _run(self, url, pk, pin, on_ok):
        try:
            ok = await asyncio.wait_for(self._probe(url, pk, pin), self.timeout)
        except Exception as e:  # noqa: BLE001
            log.info("reto a %s fallido: %r", url, e)
            ok = False
        finally:
            self.pending.discard((url, pk))
        if ok:
            self.ok[(url, pk)] = time.time()
            await on_ok()
        else:
            self.bad[(url, pk)] = time.time()

    async def _probe(self, url, pk, pin) -> bool:
        tr = SecureTransport(lambda u: {"origin": "discovered", "pin": pin}, tls=self.tls, resolver=self.resolver,
                             lab_public_ips=self.lab, timeout=self.timeout)
        ws = await tr._open(url)
        me = self.keys.public_key().to_hex()
        nonce = secrets.token_hex(16)
        ch = n.EventBuilder(n.Kind(P.K_CHALLENGE), nonce).tags([P.tag("p", pk)]).finalize(self.keys)
        try:
            await ws.send(json.dumps(["REQ", "ch", {"kinds": [P.K_CHALLENGE_OK], "authors": [pk], "#p": [me]}]))
            await ws.send(json.dumps(["EVENT", json.loads(ch.as_json())]))
            while True:
                m = json.loads(await ws.recv())
                if m[0] == "EVENT" and m[1] == "ch":
                    ev = n.Event.from_json(json.dumps(m[2]))
                    if ev.verify() and ev.author().to_hex() == pk and ev.content() == nonce:
                        return True
        finally:
            await ws.close()


class Policy(n.WritePolicy):
    def __init__(self, node: "Node"):
        self.node = node
        self.rate: dict[str, collections.deque] = collections.defaultdict(collections.deque)
        self.stats = collections.Counter()

    def _no(self, why):
        self.stats["rechazo:" + why] += 1
        return n.WritePolicyResult.REJECT(why)

    async def admit_event(self, event, socket_addr):
        try:
            return self._admit(event)
        except Exception as e:  # noqa: BLE001  (una excepción aquí tumbaría el relé)
            log.warning("política: %r", e)
            return self._no("policy-error")

    def _admit(self, ev):
        k = ev.kind().as_u16()
        if k not in ALLOWED:
            return self._no("blocked: kind-not-allowed")
        if len(ev.content().encode()) > (MAX_GIFTWRAP if k == P.K_GIFTWRAP else MAX_CONTENT):
            return self._no("invalid: too-large")
        ts, t = ev.created_at().as_secs(), time.time()
        if not (t - (3 * 86400 if k == P.K_GIFTWRAP else 600) <= ts <= t + 600):
            return self._no("invalid: bad-time")
        if k == P.K_ROOM and P.tag_value(ev, "h") not in P.ROOMS:
            return self._no("blocked: unknown-room")
        author = ev.author().to_hex()
        if k != P.K_GIFTWRAP and author != self.node.pk:   # los sobres llevan autor aleatorio: su ritmo va por IP (front)
            q = self.rate[author]
            while q and t - q[0] > 60:
                q.popleft()
            if len(q) >= RATE_PER_MIN:
                return self._no("rate-limited: demasiados mensajes")
            q.append(t)
        if k == P.K_NODE and author != self.node.pk:
            url, pin = P.tag_value(ev, "u") or "", P.tag_value(ev, "x")
            try:
                url = netsec.parse(url).url
            except netsec.NodeUrlError:
                return self._no("invalid: bad-node-url")
            if not self.node.verifier.verified(url, author):
                self.node.verifier.schedule(url, author, pin, lambda: self.node.accept_announcement(ev, url))
                return self._no("restricted: verificando el nodo, se aceptará si responde")
        self.stats["ok:%d" % k] += 1
        return n.WritePolicyResult.ACCEPT()


class Node:
    def __init__(self, data_dir: str, keys: n.Keys, public_url: str, tls_server: ssl.SSLContext | None,
                 pin: str | None = None, bind: str = "0.0.0.0", port: int = 7777, backend_port: int = 0,
                 seeds: list[str] = (), tls_client: ssl.SSLContext | None = None, resolver=None,
                 lab_public_ips=frozenset(), name: str = ""):
        self.dir, self.keys, self.pk = data_dir, keys, keys.public_key().to_hex()
        self.public_url = netsec.parse(public_url).url
        self.tls_server, self.pin, self.bind, self.port = tls_server, pin, bind, port
        self.backend_port = backend_port or _free_port()
        self.backend_url = f"ws://127.0.0.1:{self.backend_port}"
        self.seeds, self.name = list(seeds), name
        self.tls_client = tls_client or default_tls_context()
        self.resolver, self.lab = resolver, lab_public_ips
        self.verifier = Verifier(keys, self.tls_client, resolver, lab_public_ips)
        self.policy = Policy(self)
        self.peers: dict[str, str | None] = {}       # url -> pin
        self.node_pks: set[str] = set()
        self.seen: collections.OrderedDict = collections.OrderedDict()
        self.tasks: list[asyncio.Task] = []
        self.forwarded = 0

    def is_node(self, pk: str) -> bool:
        return pk in self.node_pks

    async def start(self) -> None:
        n.uniffi_set_event_loop(asyncio.get_running_loop())
        os.makedirs(self.dir, exist_ok=True)
        db = await n.NostrLmdb.open(os.path.join(self.dir, "node-db"))
        self.relay = (n.LocalRelayBuilder().addr("127.0.0.1").port(self.backend_port).database(db)
                      .write_policy(self.policy).max_connections(500)
                      .rate_limit(n.RateLimit(max_reqs=64, notes_per_minute=1_000_000)).build())
        await self.relay.run()
        self.front = NodeFront(self.backend_url, self.public_url, self.is_node)
        self.port = await self.front.start(self.bind, self.port, self.tls_server)
        tr = SecureTransport(self._peer_rule, tls=self.tls_client, resolver=self.resolver, lab_public_ips=self.lab)
        self.bridge = (n.ClientBuilder().websocket_transport(_Both(tr, self.backend_url))
                       .authenticator(n.SignerAuthenticator(self.keys)).build())
        await self.bridge.add_relay(n.RelayUrl.parse(self.backend_url))
        await self.bridge.connect()
        await asyncio.sleep(0.3)
        local = await self.bridge.relay(n.RelayUrl.parse(self.backend_url))
        await self._subscribe_fed(local)
        await local.subscribe(n.Filter().kind(n.Kind(P.K_CHALLENGE)).pubkey(self.keys.public_key()), "challenge")
        self.tasks.append(asyncio.create_task(self._pump()))
        self.tasks.append(asyncio.create_task(self._maintain()))
        await local.send_event(announcement(self.keys, self.public_url, self.pin, self.name))
        for s in self.seeds:
            await self.add_peer(s, None)

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        try:
            await self.bridge.shutdown()
        except Exception:  # noqa: BLE001
            pass
        await self.front.stop()
        self.relay.shutdown()

    def _peer_rule(self, url: str):
        if url in self.peers:
            return {"origin": "discovered", "pin": self.peers[url]}
        return None

    async def _subscribe_fed(self, relay, since_now=True) -> None:
        now = int(time.time())
        await relay.subscribe(n.Filter().kinds([n.Kind(k) for k in FEDERATED]).since(n.Timestamp.from_secs(now)), "fed")
        await relay.subscribe(n.Filter().kind(n.Kind(P.K_GIFTWRAP)).since(n.Timestamp.from_secs(now - 3 * 86400)), "fedgw")

    async def add_peer(self, url: str, pin: str | None) -> bool:
        url = netsec.parse(url).url
        if url == self.public_url or url in self.peers or len(self.peers) >= MAX_PEERS:
            return False
        self.peers[url] = pin
        ru = n.RelayUrl.parse(url)
        await self.bridge.add_relay(ru)
        await self.bridge.connect_relay(ru)
        self.tasks.append(asyncio.create_task(self._setup_peer(url)))
        return True

    async def _setup_peer(self, url: str) -> None:
        ru = n.RelayUrl.parse(url)
        for _ in range(40):
            r = await self.bridge.relay(ru)
            if r.status() == n.RelayStatus.CONNECTED:
                break
            await asyncio.sleep(0.25)
        else:
            return
        await r.send_event(announcement(self.keys, self.public_url, self.pin, self.name))
        await self._subscribe_fed(r)
        since = n.Timestamp.from_secs(int(time.time()) - CATCHUP)
        try:
            evs = await r.fetch_events(n.Filter().kinds([n.Kind(k) for k in (P.K_ROOM, P.K_NODE, P.K_DM_RELAYS)])
                                       .since(since).limit(2000), timedelta(seconds=8), n.ReqExitPolicy.EXIT_ON_EOSE)
            for ev in (evs.to_vec() if hasattr(evs, "to_vec") else evs):
                await self._handle(url, ev, "fed")
        except Exception as e:  # noqa: BLE001
            log.info("%s: puesta al día con %s fallida: %r", self.public_url, url, e)

    async def _maintain(self) -> None:
        """Cada minuto vuelve a pedir los sobres a los vecinos: al principio pueden negarse hasta verificarnos."""
        while True:
            await asyncio.sleep(60)
            for url in list(self.peers):
                try:
                    r = await self.bridge.relay(n.RelayUrl.parse(url))
                    await r.unsubscribe("fedgw")
                    await r.subscribe(n.Filter().kind(n.Kind(P.K_GIFTWRAP))
                                      .since(n.Timestamp.from_secs(int(time.time()) - 3 * 86400)), "fedgw")
                except Exception:  # noqa: BLE001
                    pass

    async def accept_announcement(self, ev: n.Event, url: str) -> None:
        self.node_pks.add(ev.author().to_hex())
        await (await self.bridge.relay(n.RelayUrl.parse(self.backend_url))).send_event(ev)
        await self.add_peer(url, P.tag_value(ev, "x"))

    def _mark(self, eid: str) -> bool:
        if eid in self.seen:
            return False
        self.seen[eid] = None
        if len(self.seen) > 50000:
            self.seen.popitem(last=False)
        return True

    async def _pump(self) -> None:
        stream = self.bridge.notifications()
        while True:
            note = await stream.next()
            if note is None or note.is_shutdown():
                return
            if note.is_new_event():
                try:
                    await self._handle(str(note.relay_url), note.event, note.subscription_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("%s: reenvío fallido: %r", self.public_url, e)

    async def _handle(self, src: str, ev: n.Event, sub: str) -> None:
        k = ev.kind().as_u16()
        if sub == "challenge":
            if k == P.K_CHALLENGE and self._mark(ev.id().to_hex()):
                ans = (n.EventBuilder(n.Kind(P.K_CHALLENGE_OK), ev.content())
                       .tags([P.tag("p", ev.author().to_hex())]).finalize(self.keys))
                await (await self.bridge.relay(n.RelayUrl.parse(self.backend_url))).send_event(ans)
            return
        if not self._mark(ev.id().to_hex()):
            return
        for u in [self.backend_url, *self.peers]:
            if u == src:
                continue
            try:
                r = await self.bridge.relay(n.RelayUrl.parse(u))
                if r.status() == n.RelayStatus.CONNECTED:
                    await r.send_event(ev)
                    self.forwarded += 1
            except Exception:  # noqa: BLE001
                pass


class _Both(n.CustomWebSocketTransport):
    """El puente habla con su propio relé por 127.0.0.1 (sin TLS) y con los vecinos por SecureTransport."""

    def __init__(self, secure: SecureTransport, backend_url: str):
        self.secure, self.backend = secure, backend_url

    def support_ping(self):
        return False

    async def connect(self, url, proxy):
        if url.rstrip("/") == self.backend:
            import websockets
            from .transport import _Adapter
            ws = await websockets.connect(self.backend, proxy=None, max_size=2 ** 20, compression=None)
            return n.WebSocketAdapterWrapper(_Adapter(ws))
        return await self.secure.connect(url, proxy)


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p
