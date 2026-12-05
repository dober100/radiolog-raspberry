"""Almacén propio del agente (SQLite en su carpeta de datos). Nunca abre la base de datos de RadioLog."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS outbox(
  event_id TEXT PRIMARY KEY, kind INTEGER NOT NULL, event_json TEXT NOT NULL,
  targets TEXT NOT NULL, min_acks INTEGER NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
  last_error TEXT, channel TEXT NOT NULL DEFAULT 'main');
CREATE TABLE IF NOT EXISTS acks(
  event_id TEXT NOT NULL, relay TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(event_id, relay));
CREATE TABLE IF NOT EXISTS seen(event_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox(
  event_id TEXT PRIMARY KEY, type TEXT NOT NULL, room TEXT, from_pk TEXT NOT NULL, call TEXT,
  text TEXT NOT NULL, created_at INTEGER NOT NULL, received_at REAL NOT NULL, read INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS contacts(
  pk TEXT PRIMARY KEY, call TEXT, first_seen REAL NOT NULL, trusted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS call_keys(
  call TEXT NOT NULL, pk TEXT NOT NULL, first_seen REAL NOT NULL, PRIMARY KEY(call, pk));
CREATE TABLE IF NOT EXISTS nodes(
  url TEXT PRIMARY KEY, origin TEXT NOT NULL, pk TEXT, pin TEXT, source TEXT, first_seen REAL NOT NULL,
  last_ok REAL, fails INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, ann_json TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sent(
  msg_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, kind TEXT NOT NULL, received_at REAL);
"""


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.executescript(SCHEMA)

    def x(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # --- ajustes simples ---
    def get(self, k: str, default=None):
        r = self.x("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r[0][0]) if r else default

    def put(self, k: str, v) -> None:
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    # --- duplicados de entrada ---
    def first_time(self, event_id: str) -> bool:
        """True solo la primera vez que se ve un evento (atómico)."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO seen(event_id, at) VALUES(?,?)", (event_id, time.time()))
            return cur.rowcount == 1

    def prune(self, now: float | None = None, seen_days: int = 8) -> None:
        now = now or time.time()
        self.x("DELETE FROM seen WHERE at < ?", (now - seen_days * 86400,))
        self.x("DELETE FROM acks WHERE event_id IN (SELECT event_id FROM outbox WHERE state!='pending' AND created < ?)",
               (now - seen_days * 86400,))
        self.x("DELETE FROM outbox WHERE state!='pending' AND created < ?", (now - seen_days * 86400,))

    # --- bandeja de entrada ---
    def add_inbox(self, event_id: str, type_: str, room: str | None, from_pk: str, call: str | None,
                  text: str, created_at: int) -> bool:
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO inbox VALUES(?,?,?,?,?,?,?,?,0)",
                                  (event_id, type_, room, from_pk, call, text, created_at, time.time()))
            return cur.rowcount == 1

    # --- estado de lo enviado: cola (sin nodo) → en el nodo → recibido (acuse del destinatario) ---
    def add_sent(self, msg_id: str, event_id: str, kind: str) -> None:
        self.x("INSERT OR IGNORE INTO sent(msg_id, event_id, kind) VALUES(?,?,?)", (msg_id, event_id, kind))

    def mark_received(self, msg_id: str) -> bool:
        with self.lock:
            cur = self.db.execute("UPDATE sent SET received_at=? WHERE msg_id=? AND received_at IS NULL",
                                  (time.time(), msg_id))
            return cur.rowcount == 1

    def sent_state(self, msg_id: str) -> str | None:
        """'cola' | 'nodo' | 'recibido' | 'fallido'. Aceptado por un nodo NO significa recibido."""
        r = self.x("SELECT s.received_at, o.state, (SELECT COUNT(*) FROM acks a WHERE a.event_id=s.event_id) "
                   "FROM sent s LEFT JOIN outbox o ON o.event_id=s.event_id WHERE s.msg_id=?", (msg_id,))
        if not r:
            return None
        received, state, acks = r[0]
        if received:
            return "recibido"
        if acks or state == "delivered":
            return "nodo"
        if state in ("expired", "rejected"):
            return "fallido"
        return "cola"

    def mark_read(self, type_: str, key: str | None) -> int:
        col = "room" if type_ == "room" else "from_pk"
        types = ("room",) if type_ == "room" else ("dm",)
        with self.lock:
            return self.db.execute(f"UPDATE inbox SET read=1 WHERE read=0 AND type IN ({','.join('?' * len(types))}) "
                                   f"AND {col}=?", (*types, key)).rowcount

    def unread(self) -> dict:
        out = {"rooms": {}, "dm": {}, "total": 0}
        for t, room, pk, c in self.x("SELECT type, room, from_pk, COUNT(*) FROM inbox WHERE read=0 "
                                     "AND type IN ('room','dm') GROUP BY type, room, from_pk"):
            if t == "room":
                out["rooms"][room] = out["rooms"].get(room, 0) + c
            else:
                out["dm"][pk] = c
            out["total"] += c if t == "dm" else 0
        return out

    def inbox(self, limit: int = 200) -> list[dict]:
        cols = ("event_id", "type", "room", "from_pk", "call", "text", "created_at", "received_at", "read")
        return [dict(zip(cols, r)) for r in self.x("SELECT * FROM inbox ORDER BY created_at DESC, received_at DESC LIMIT ?", (limit,))]
