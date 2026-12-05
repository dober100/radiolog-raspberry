"""Identidad del usuario: una clave Nostr (secp256k1) generada y usada solo con nostr-sdk.

La clave se guarda en la carpeta del agente. En Windows va protegida con DPAPI (CryptProtectData, función
del propio sistema ligada a la cuenta del usuario); en otros sistemas, en un archivo con permisos 0600.
La copia de seguridad usa NIP-49 (ncryptsec, cifrada con contraseña) de nostr-sdk. No hay criptografía propia.
"""
from __future__ import annotations

import ctypes
import os
import sys

import nostr_sdk as n

KEY_FILE = "identity.key"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:  # pragma: no cover - solo Windows
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    inp, out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inp), None, None, None, None, 0x1, ctypes.byref(out)):  # 0x1 = sin interfaz
        raise OSError("DPAPI ha fallado")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _write_private(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def load_or_create(agent_dir: str) -> n.Keys:
    path = os.path.join(agent_dir, KEY_FILE)
    os.makedirs(agent_dir, exist_ok=True)
    if os.path.exists(path):
        raw = open(path, "rb").read()
        if raw.startswith(b"DPAPI1:"):
            raw = _dpapi(raw[7:], protect=False)
        return n.Keys.parse(raw.decode().strip())
    keys = n.Keys.generate()
    secret = keys.secret_key().to_hex().encode()
    _write_private(path, b"DPAPI1:" + _dpapi(secret, protect=True) if sys.platform == "win32" else secret)
    return keys


def export_backup(keys: n.Keys, password: str) -> str:
    """Copia de seguridad NIP-49 (texto 'ncryptsec1...'). Exige una contraseña no trivial."""
    if len(password) < 10:
        raise ValueError("la contraseña de la copia debe tener al menos 10 caracteres")
    enc = n.EncryptedSecretKey(keys.secret_key(), password, 16, n.KeySecurity.UNKNOWN)
    return enc.to_bech32()


def import_backup(agent_dir: str, ncryptsec: str, password: str, replace: bool = False) -> n.Keys:
    sk = n.EncryptedSecretKey.from_bech32(ncryptsec.strip()).decrypt(password)
    path = os.path.join(agent_dir, KEY_FILE)
    if os.path.exists(path) and not replace:
        raise FileExistsError("ya hay una identidad en esta carpeta; confirma que quieres sustituirla")
    os.makedirs(agent_dir, exist_ok=True)
    secret = sk.to_hex().encode()
    _write_private(path, b"DPAPI1:" + _dpapi(secret, protect=True) if sys.platform == "win32" else secret)
    return n.Keys(sk)


def fingerprint(pk_hex: str) -> str:
    """Huella corta y legible de una clave pública (identifica la CLAVE, no demuestra el indicativo)."""
    h = pk_hex.lower()
    return " ".join(h[i:i + 4] for i in range(0, 16, 4)).upper()


def fingerprint_full(pk_hex: str) -> str:
    """Clave pública completa en grupos de 4 (para la ficha del usuario y comparar en persona o por radio)."""
    h = pk_hex.lower()
    return " ".join(h[i:i + 4] for i in range(0, len(h), 4)).upper()
