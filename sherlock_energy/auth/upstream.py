"""Google sign-in (OpenID Connect), limited to one Google Workspace domain.

We only ask Google for `openid email`: who the user is, nothing else. Google's
tokens are discarded after sign-in; this server never calls Google APIs as
the user.

To switch to Stanford's own OIDC later, write a class with the same two
methods (authorization_url, finish) returning a SignedInUser.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import anyio
import httpx
import jwt

log = logging.getLogger("sherlock_energy.auth")

# SUNet IDs: 3-8 characters, lowercase letters and digits, starting with a letter.
SUNET_ID = re.compile(r"^[a-z][a-z0-9]{2,7}$")


@dataclass(frozen=True)
class SignedInUser:
    sunet_id: str       # becomes `sub` in our tokens; Sherlock usernames are SUNet IDs
    email: str
    google_sub: str     # Google's permanent account ID, kept for audit logs


class SignInRefused(Exception):
    """Sign-in worked at Google but this user may not use the server. Message is shown to them."""


def user_from_id_token(claims: dict[str, Any], *, client_id: str, nonce: str,
                       allowed_domain: str) -> SignedInUser:
    """All the checks on Google's ID token claims (signature already verified)."""
    if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        raise SignInRefused("Sign-in did not come from Google.")
    aud = claims.get("aud")
    if aud != client_id and not (isinstance(aud, list) and client_id in aud):
        raise SignInRefused("Sign-in was for a different application.")
    if claims.get("nonce") != nonce:
        raise SignInRefused("Sign-in could not be matched to this request. Please try again.")
    email = str(claims.get("email", "")).strip().lower()
    # `hd` is set only for Google Workspace accounts and can't be faked by a
    # personal Gmail account; the email ending alone is not enough.
    if claims.get("hd") != allowed_domain or not email.endswith("@" + allowed_domain):
        raise SignInRefused(f"Please sign in with your @{allowed_domain} account.")
    if claims.get("email_verified") is not True:
        raise SignInRefused("Your Google account's email address is not verified.")
    local = email.rsplit("@", 1)[0]
    if not SUNET_ID.match(local):
        raise SignInRefused(
            f"Signed in as {email}, which doesn't look like a SUNet ID address. "
            f"Please sign in with your SUNetID@{allowed_domain} account.")
    return SignedInUser(sunet_id=local, email=email, google_sub=str(claims.get("sub", "")))


class GoogleSignIn:
    AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str,
                 allowed_domain: str, http: httpx.AsyncClient | None = None) -> None:
        self.client_id = client_id
        self._secret = client_secret
        self.redirect_uri = redirect_uri
        self.allowed_domain = allowed_domain
        self._http = http or httpx.AsyncClient(timeout=10)
        self._jwks = jwt.PyJWKClient(self.JWKS_URL, cache_keys=True, lifespan=3600)

    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        return self.AUTH_URL + "?" + urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "hd": self.allowed_domain,          # a hint for Google's account picker only
            "prompt": "select_account",
        })

    async def finish(self, *, code: str, code_verifier: str, nonce: str) -> SignedInUser:
        resp = await self._http.post(self.TOKEN_URL, data={
            "code": code, "client_id": self.client_id, "client_secret": self._secret,
            "redirect_uri": self.redirect_uri, "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        })
        if resp.status_code != 200:
            # Google's error code, never the secret: invalid_client = wrong client ID/secret,
            # redirect_uri_mismatch = BASE_URL differs from the client's redirect URI,
            # invalid_grant = code expired or reused (retry).
            try:
                err = resp.json()
            except ValueError:
                err = {"error": resp.text[:200]}
            log.warning("Google token exchange failed: status=%s error=%s description=%s",
                        resp.status_code, err.get("error"), err.get("error_description"))
            raise SignInRefused("Google sign-in failed. Please try again.")
        id_token = resp.json().get("id_token")
        if not id_token:
            raise SignInRefused("Google did not return an identity. Please try again.")
        key = await anyio.to_thread.run_sync(self._jwks.get_signing_key_from_jwt, id_token)
        try:
            claims = jwt.decode(id_token, key.key, algorithms=["RS256"], audience=self.client_id,
                                options={"verify_iss": False})   # issuer checked below (two spellings)
        except jwt.PyJWTError:
            raise SignInRefused("Google's sign-in response could not be verified.") from None
        return user_from_id_token(claims, client_id=self.client_id, nonce=nonce,
                                  allowed_domain=self.allowed_domain)
