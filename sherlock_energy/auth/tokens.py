"""Our access tokens: short-lived ES256 JWTs, checked by signature alone.

Claims: iss (this server), aud (this server's /mcp URL), sub (SUNet ID),
client_id, scope, sid (the Google sign-in session), iat, exp, jti.

Key rotation without logging anyone out:
  1. Generate a new key. Set it as SHERLOCK_AUTH_SIGNING_KEY and move the old
     one to SHERLOCK_AUTH_OLD_SIGNING_KEYS. Deploy.
  2. After one access-token lifetime (default 15 min), remove the old key.
Each token's header names its key (kid), so both keys work during the overlap.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ALG = "ES256"
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.+?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def _load_private(pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("signing key must be an EC P-256 (prime256v1) private key")
    return key


def _kid(key: ec.EllipticCurvePrivateKey) -> str:
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


class TokenSigner:
    def __init__(self, signing_key_pem: str, old_keys_pem: str = "", *,
                 issuer: str, audience: str, clock=time.time) -> None:
        self._key = _load_private(signing_key_pem)
        self._kid = _kid(self._key)
        self._public = {self._kid: self._key.public_key()}
        for block in _PEM_BLOCK.findall(old_keys_pem or ""):
            old = _load_private(block)
            self._public[_kid(old)] = old.public_key()
        self.issuer = issuer
        self.audience = audience
        self._clock = clock
        der = self._key.private_bytes(serialization.Encoding.DER,
                                      serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption())
        # Separate key for signing browser cookies, derived so there's one less secret.
        self.cookie_key = hashlib.sha256(b"sherlock-energy cookie v1\0" + der).digest()

    def issue(self, *, subject: str, client_id: str, scopes: list[str],
              session_id: str, ttl: int) -> tuple[str, int]:
        now = int(self._clock())
        exp = now + ttl
        claims = {
            "iss": self.issuer, "aud": self.audience, "sub": subject,
            "client_id": client_id, "scope": " ".join(scopes), "sid": session_id,
            "iat": now, "exp": exp, "jti": secrets.token_urlsafe(16),
        }
        token = jwt.encode(claims, self._key, algorithm=ALG,
                           headers={"kid": self._kid, "typ": "at+jwt"})
        return token, exp

    def verify(self, token: str) -> dict[str, Any] | None:
        """Claims if the token is ours, unexpired and for this server; else None."""
        try:
            header = jwt.get_unverified_header(token)
            key = self._public.get(header.get("kid", ""))
            if key is None or header.get("alg") != ALG or header.get("typ") != "at+jwt":
                return None
            claims = jwt.decode(
                token, key, algorithms=[ALG], audience=self.audience, issuer=self.issuer,
                options={"require": ["exp", "iat", "sub", "aud", "iss", "client_id"]},
                leeway=0,
            )
        except jwt.PyJWTError:
            return None
        # PyJWT checks exp against the real clock; also check ours (tests use a fake clock).
        if claims["exp"] <= self._clock():
            return None
        return claims
