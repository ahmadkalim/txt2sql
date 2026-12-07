"""Generic OpenID Connect single sign-on (Authorization Code + PKCE).

Works with any standard IdP — Microsoft Entra ID, Okta, Keycloak, Auth0, Google
Workspace — configured entirely through environment variables:

    SSO_ISSUER=https://login.microsoftonline.com/<tenant>/v2.0
    SSO_CLIENT_ID=...
    SSO_CLIENT_SECRET=...            # optional for public clients
    SSO_REDIRECT_URI=https://console.example.com/api/auth/sso/callback
    SSO_SCOPES=openid profile email
    SSO_ROLE_CLAIM=groups             # or roles / app_role / custom
    SSO_ADMIN_GROUP=<group id/name>
    SSO_ANALYST_GROUP=<group id/name>
    SSO_DEFAULT_ROLE=viewer

ID-token signatures are verified against the IdP JWKS (RS256/ES256) with PyJWT;
issuer, audience, expiry and nonce are all required.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from jwt import PyJWKClient

_DISCOVERY_TTL = 3600.0
_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_jwks_clients: dict[str, PyJWKClient] = {}


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: str
    role_claim: str
    admin_group: str
    analyst_group: str
    default_role: str

    @classmethod
    def from_env(cls) -> "OidcSettings":
        env = os.environ.get
        return cls(
            issuer=env("SSO_ISSUER", "").strip().rstrip("/"),
            client_id=env("SSO_CLIENT_ID", "").strip(),
            client_secret=env("SSO_CLIENT_SECRET", "").strip(),
            redirect_uri=env("SSO_REDIRECT_URI", "").strip(),
            scopes=env("SSO_SCOPES", "openid profile email").strip() or "openid profile email",
            role_claim=env("SSO_ROLE_CLAIM", "groups").strip() or "groups",
            admin_group=env("SSO_ADMIN_GROUP", "").strip(),
            analyst_group=env("SSO_ANALYST_GROUP", "").strip(),
            default_role=env("SSO_DEFAULT_ROLE", "viewer").strip() or "viewer",
        )

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id and self.redirect_uri)


class SsoError(RuntimeError):
    """Raised when an SSO handshake fails; the message is safe to log."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def new_pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def new_state() -> str:
    return secrets.token_urlsafe(24)


async def discovery(settings: OidcSettings) -> dict[str, Any]:
    cached = _discovery_cache.get(settings.issuer)
    if cached and cached[0] > time.time():
        return cached[1]
    url = f"{settings.issuer}/.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(url)
    if response.status_code != 200:
        raise SsoError(f"OIDC discovery failed ({response.status_code}) at {url}")
    doc = response.json()
    for required in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not doc.get(required):
            raise SsoError(f"OIDC discovery document missing '{required}'")
    _discovery_cache[settings.issuer] = (time.time() + _DISCOVERY_TTL, doc)
    return doc


def build_authorize_url(settings: OidcSettings, doc: dict[str, Any], state: str, nonce: str, challenge: str) -> str:
    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": settings.scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{doc['authorization_endpoint']}?{urlencode(params)}"


async def exchange_code(settings: OidcSettings, doc: dict[str, Any], code: str, verifier: str) -> dict[str, Any]:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.redirect_uri,
        "client_id": settings.client_id,
        "code_verifier": verifier,
    }
    if settings.client_secret:
        data["client_secret"] = settings.client_secret
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(doc["token_endpoint"], data=data, headers={"Accept": "application/json"})
    if response.status_code != 200:
        raise SsoError(f"OIDC token exchange failed ({response.status_code})")
    payload = response.json()
    if not payload.get("id_token"):
        raise SsoError("OIDC token response did not include an id_token")
    return payload


def verify_id_token(settings: OidcSettings, doc: dict[str, Any], id_token: str, nonce: str) -> dict[str, Any]:
    jwks_uri = doc["jwks_uri"]
    client = _jwks_clients.get(jwks_uri)
    if client is None:
        client = PyJWKClient(jwks_uri)
        _jwks_clients[jwks_uri] = client
    try:
        signing_key = client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256", "RS384", "RS512", "ES256", "ES384"],
            audience=settings.client_id,
            issuer=settings.issuer,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except jwt.PyJWTError as exc:
        raise SsoError(f"ID token validation failed: {exc}") from exc
    if nonce and not secrets.compare_digest(str(claims.get("nonce", "")), str(nonce)):
        raise SsoError("ID token nonce mismatch")
    return claims


def claims_to_user(claims: dict[str, Any], settings: OidcSettings) -> dict[str, str]:
    """Map verified claims to a local username, display name and role."""
    raw_groups = claims.get(settings.role_claim) or []
    if isinstance(raw_groups, str):
        groups = [raw_groups]
    elif isinstance(raw_groups, (list, tuple)):
        groups = [str(g) for g in raw_groups]
    else:
        groups = []
    if settings.admin_group and settings.admin_group in groups:
        role = "admin"
    elif settings.analyst_group and settings.analyst_group in groups:
        role = "analyst"
    else:
        role = settings.default_role if settings.default_role in ("admin", "analyst", "viewer") else "viewer"

    email = str(claims.get("email") or claims.get("preferred_username") or claims.get("upn") or "").strip().lower()
    subject = str(claims.get("sub") or "").strip()
    username = email or (f"sso_{hashlib.sha256(subject.encode()).hexdigest()[:16]}" if subject else "")
    if not username:
        raise SsoError("ID token carried no usable subject or email claim")
    display = str(claims.get("name") or username)[:80]
    return {"username": username, "display_name": display, "role": role}


def state_payload(state: str, nonce: str, verifier: str) -> str:
    return json.dumps({"state": state, "nonce": nonce, "verifier": verifier}, separators=(",", ":"))


def parse_state_payload(raw: str | None) -> dict[str, str] | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return {k: str(payload.get(k) or "") for k in ("state", "nonce", "verifier")}
