"""Nodo comunitario de RadioLog Connect sin interfaz (Raspberry Pi u otro Linux), para systemd.

Solo nodo: no participa en la charla ni usa indicativo. Ajustes en /etc/rlconnect-nodo.conf:
  RLC_NODE_URL    dirección pública wss://... (vacío: IP de la red local, wss://<ip>:<puerto>)
  RLC_NODE_PORT   puerto (7777)
  RLC_NODE_NAME   nombre visible del nodo (opcional)
  RLC_NODE_SEEDS  nodos vecinos wss://..., separados por comas (opcional)
No abre puertos en el router (sin UPnP).
Responde en la red de casa (UDP 7778) a «Buscar nodo en mi red» de RadioLog con su código de nodo.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rlconnect import certs, identity, netsec
from rlconnect.nodemode import local_ip
from rlconnect.node import Node

log = logging.getLogger("rlconnect.nodo")
PUERTO_BUSQUEDA = 7778
PREGUNTA = b"RLCONNECT-BUSCAR-NODO/1"


def codigo_nodo(url: str, pin: str, nombre: str = "") -> str:
    """Mismo formato que ui/connect/codigo_nodo.py de RadioLog: dirección + huella en un solo texto."""
    import base64
    import json
    d = {"u": url, "x": pin}
    if nombre:
        d["n"] = nombre[:40]
    return "rlconnect-nodo:" + base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":")).encode()).decode().rstrip("=")


def _es_red_local(url: str) -> bool:
    from urllib.parse import urlsplit
    try:
        return netsec.classify(urlsplit(url).hostname or "") == "private"
    except ValueError:
        return False


class Respuesta(asyncio.DatagramProtocol):
    """Contesta solo a equipos de la red de casa (IP privada) y solo con el código de este nodo."""
    def __init__(self, codigo: str):
        import json
        self.datos = json.dumps({"codigo": codigo}).encode()

    def connection_made(self, transport):
        self.t = transport

    def datagram_received(self, data, addr):
        try:
            privada = netsec.classify(addr[0]) == "private"
        except ValueError:
            privada = False
        if data.strip() == PREGUNTA and privada:
            self.t.sendto(self.datos, addr)


async def main() -> int:
    d = os.environ.get("STATE_DIRECTORY") or os.environ.get("RLC_NODE_DIR") or "/var/lib/rlconnect-nodo"
    port = int(os.environ.get("RLC_NODE_PORT") or 7777)
    url = (os.environ.get("RLC_NODE_URL") or "").strip()
    if not url:
        ip = local_ip()
        if netsec.classify(ip) not in ("private", "public"):
            log.error("sin red (IP %s); se reintentará", ip)
            return 1
        url = f"wss://{ip}:{port}"
    seeds = [s.strip() for s in (os.environ.get("RLC_NODE_SEEDS") or "").split(",") if s.strip()]
    keys = identity.load_or_create(d)
    cert, key, pin = certs.ensure_self_signed(d)
    node = Node(d, keys, url, certs.server_context(cert, key), pin=pin, port=port, seeds=seeds,
                name=(os.environ.get("RLC_NODE_NAME") or "")[:40])
    await node.start()
    codigo = codigo_nodo(url, pin, os.environ.get("RLC_NODE_NAME") or "")
    udp = None
    if _es_red_local(url):                         # un nodo público no necesita anunciarse en la red de casa
        try:
            udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: Respuesta(codigo), local_addr=("0.0.0.0", PUERTO_BUSQUEDA))
        except OSError as e:
            log.warning("sin respuesta a «Buscar nodo en mi red»: %s", e)
    info = f"Nodo activo\nDirección: {url}\nHuella: {pin}\n"
    with open(os.path.join(d, "nodo.txt"), "w", encoding="utf-8") as f:
        f.write(info)
    log.info(info.replace("\n", "  "))
    if os.environ.get("RLC_NODE_INFO"):              # para la página de la Raspberry (no es secreto)
        import json
        with open(os.environ["RLC_NODE_INFO"], "w", encoding="utf-8") as f:
            json.dump({"url": url, "huella": pin, "codigo": codigo}, f)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sg in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sg, stop.set)
    await stop.wait()
    log.info("deteniendo el nodo")
    if udp:
        udp.close()
    await node.stop()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(name)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(main()))
