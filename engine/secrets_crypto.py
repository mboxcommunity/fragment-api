"""Encryption at rest for stored webhook secrets (audit fix #7).

Secrets are encrypted with a master key held OUTSIDE the database, in
the FRAGMENT_SECRET_KEY environment variable (base64, 32 bytes). If
the variable is unset (local dev), values pass through unchanged.

Construction (stdlib only): HMAC-SHA256 counter-mode stream cipher
with a random 16-byte nonce per value, encrypt-then-MAC with a
truncated HMAC tag. Stored format: enc:v1:<b64(nonce|tag|ciphertext)>.
"""

import base64
import hashlib
import hmac
import os
import secrets as _secrets

_PREFIX = "enc:v1:"


def _key():
    raw = os.environ.get("FRAGMENT_SECRET_KEY", "")
    if not raw:
        return None
    try:
        return base64.b64decode(raw)
    except Exception:
        return raw.encode()


def enabled():
    return _key() is not None


def is_encrypted(value):
    return bool(value) and value.startswith(_PREFIX)


def _stream(key, nonce, n):
    out = b""
    ctr = 0
    while len(out) < n:
        out += hmac.new(key, nonce + ctr.to_bytes(4, "big"),
                        hashlib.sha256).digest()
        ctr += 1
    return out[:n]


def encrypt(plain):
    if not plain or is_encrypted(plain):
        return plain
    key = _key()
    if key is None:
        return plain
    nonce = _secrets.token_bytes(16)
    data = plain.encode()
    ct = bytes(a ^ b for a, b in zip(data, _stream(key, nonce, len(data))))
    tag = hmac.new(key, b"tag" + nonce + ct, hashlib.sha256).digest()[:16]
    return _PREFIX + base64.b64encode(nonce + tag + ct).decode()


def decrypt(value):
    if not is_encrypted(value):
        return value
    key = _key()
    if key is None:
        return value  # cannot decrypt without the key; leave as-is
    raw = base64.b64decode(value[len(_PREFIX):])
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    expect = hmac.new(key, b"tag" + nonce + ct,
                      hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expect):
        raise ValueError("stored secret failed its integrity check")
    data = bytes(a ^ b for a, b in zip(ct, _stream(key, nonce, len(ct))))
    return data.decode()
