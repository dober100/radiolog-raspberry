"""Certificado TLS propio para un agente-nodo sin dominio (biblioteca `cryptography`, sin criptografía propia).

Los clientes no lo validan contra una CA: lo validan contra la huella SHA-256 que el nodo publica en su
anuncio firmado (etiqueta "x"). Ver transport.py.
"""
from __future__ import annotations

import datetime
import hashlib
import os
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def ensure_self_signed(d: str, days: int = 825) -> tuple[str, str, str]:
    """Devuelve (cert.pem, key.pem, huella sha256 hex). Lo crea si no existe o caduca en < 30 días."""
    cert_p, key_p = os.path.join(d, "node-cert.pem"), os.path.join(d, "node-key.pem")
    if os.path.exists(cert_p):
        c = x509.load_pem_x509_certificate(open(cert_p, "rb").read())
        if c.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc) > datetime.timedelta(days=30):
            return cert_p, key_p, fingerprint(cert_p)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "radiolog-connect-node")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=days)).sign(key, hashes.SHA256()))
    os.makedirs(d, exist_ok=True)
    fd = os.open(key_p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    open(cert_p, "wb").write(cert.public_bytes(serialization.Encoding.PEM))
    return cert_p, key_p, fingerprint(cert_p)


def fingerprint(cert_pem_path: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(open(cert_pem_path).read())).hexdigest()


def server_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
