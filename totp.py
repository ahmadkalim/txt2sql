"""RFC 6238 TOTP (time-based one-time passwords) with replay protection.

Implemented with the standard library only so multi-factor authentication adds no
runtime dependency. Secrets are 160-bit base32 strings compatible with Google
Authenticator, Microsoft Authenticator, 1Password and Authy.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from urllib.parse import quote, urlencode

DEFAULT_DIGITS = 6
DEFAULT_PERIOD = 30
DEFAULT_WINDOW = 1  # accept the previous/next step for clock drift


def generate_secret(nbytes: int = 20) -> str:
    """Return a new base32 TOTP secret (no padding, authenticator-app friendly)."""
    return base64.b32encode(secrets.token_bytes(nbytes)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    raw = re.sub(r"[\s-]", "", str(secret or "")).upper()
    raw += "=" * ((8 - len(raw) % 8) % 8)
    return base64.b32decode(raw, casefold=True)


def hotp(secret: str, counter: int, digits: int = DEFAULT_DIGITS) -> str:
    """HMAC-based one-time password for an explicit counter (RFC 4226)."""
    mac = hmac.new(_decode_secret(secret), struct.pack(">Q", int(counter)), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    binary = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10 ** digits):0{digits}d}"


def counter_at(timestamp: float | None = None, period: int = DEFAULT_PERIOD) -> int:
    return int((time.time() if timestamp is None else timestamp) // period)


def code_at(secret: str, timestamp: float | None = None, digits: int = DEFAULT_DIGITS, period: int = DEFAULT_PERIOD) -> str:
    return hotp(secret, counter_at(timestamp, period), digits=digits)


def verify(
    secret: str,
    code: str,
    *,
    at: float | None = None,
    window: int = DEFAULT_WINDOW,
    last_counter: int | None = None,
    digits: int = DEFAULT_DIGITS,
    period: int = DEFAULT_PERIOD,
) -> tuple[bool, int | None]:
    """Verify a submitted code.

    Returns ``(ok, counter)``. ``counter`` is the matched time step so callers can
    persist it and reject replay of the same (or an earlier) code.
    """
    submitted = re.sub(r"\D", "", str(code or ""))
    if len(submitted) != digits:
        return False, None
    now_counter = counter_at(at, period)
    for offset in range(-window, window + 1):
        candidate = now_counter + offset
        # Reject the current step and anything older that was already used.
        if last_counter is not None and candidate <= int(last_counter):
            continue
        if hmac.compare_digest(hotp(secret, candidate, digits=digits), submitted):
            return True, candidate
    return False, None


def provisioning_uri(secret: str, account: str, issuer: str, *, digits: int = DEFAULT_DIGITS, period: int = DEFAULT_PERIOD) -> str:
    """Build an ``otpauth://`` URI for QR-code enrollment."""
    label = quote(f"{issuer}:{account}", safe="")
    params = urlencode(
        {
            "secret": secret,
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": digits,
            "period": period,
        }
    )
    return f"otpauth://totp/{label}?{params}"
