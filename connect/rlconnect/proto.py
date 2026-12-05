"""Clases de evento de Connect (formato Nostr NIP-01). Toda la criptografía la hace nostr-sdk."""
from __future__ import annotations

import json

import nostr_sdk as n

K_DELETE, K_ROOM, K_GIFTWRAP, K_DM_RELAYS = 5, 9, 1059, 10050
K_PRESENCE, K_CHALLENGE, K_CHALLENGE_OK, K_NODE = 20777, 20778, 20779, 30777
ROOMS = ("rl-ayuda", "rl-general")
APP_TAG = "radiolog-connect"
MAX_TEXT = 2000


def tag(*v: str) -> n.Tag:
    return n.Tag.parse(list(v))


def tag_value(ev: n.Event, name: str) -> str | None:
    tags = ev.tags()
    for t in (tags if isinstance(tags, list) else tags.to_vec()):
        v = t.to_vec()
        if len(v) > 1 and v[0] == name:
            return v[1]
    return None


def letter(c: str) -> n.SingleLetterTag:
    return n.SingleLetterTag.from_byte(ord(c))


def clean_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("mensaje vacío")
    if len(text) > MAX_TEXT:
        raise ValueError(f"mensaje demasiado largo (máx. {MAX_TEXT} caracteres)")
    return text


def presence(keys: n.Keys, call: str, help_on: bool) -> n.Event:
    body = json.dumps({"call": call.upper(), "ayuda": bool(help_on), "v": 1})
    return n.EventBuilder(n.Kind(K_PRESENCE), body).tags([tag("t", APP_TAG)]).finalize(keys)


def room(keys: n.Keys, room_id: str, text: str, call: str) -> n.Event:
    if room_id not in ROOMS:
        raise ValueError("sala desconocida")
    return n.EventBuilder(n.Kind(K_ROOM), clean_text(text)).tags(
        [tag("h", room_id), tag("t", APP_TAG), tag("call", call.upper())]).finalize(keys)


def parse_presence(ev: n.Event) -> dict | None:
    try:
        d = json.loads(ev.content())
        call = str(d["call"]).upper()[:12]
        return {"call": call, "ayuda": bool(d.get("ayuda"))}
    except Exception:  # noqa: BLE001
        return None


def tag_value_unsigned(ev, name: str) -> str | None:
    """Como tag_value, para eventos sin firmar (el 'rumor' de un privado)."""
    tags = ev.tags()
    for t in (tags if isinstance(tags, list) else tags.to_vec()):
        v = t.to_vec()
        if len(v) > 1 and v[0] == name:
            return v[1]
    return None
