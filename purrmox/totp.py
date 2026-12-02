"""Time-based one-time codes (RFC 6238, SHA-1, 6 digits, 30 seconds), as used by authenticator apps."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP = 30


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def _key(secret):
    text = str(secret).replace(" ", "").upper()
    return base64.b32decode(text + "=" * (-len(text) % 8))


def code(secret, counter):
    digest = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def match(secret, given, now=None):
    """The time counter the code belongs to (one step of clock drift either way), or None."""
    given = str(given or "").replace(" ", "")
    if len(given) != 6 or not given.isdigit():
        return None
    current = int((time.time() if now is None else now) // STEP)
    for counter in (current - 1, current, current + 1):
        if hmac.compare_digest(code(secret, counter), given):
            return counter
    return None


def uri(secret, account, issuer="Purrmox"):
    return f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"
