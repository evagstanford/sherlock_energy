"""Auth settings, read from environment variables.

On Cloud Run, put the secrets in Secret Manager and expose them as
environment variables (or mounted files: any *_FILE variant is read too).

Required:
  SHERLOCK_AUTH_BASE_URL         public https URL of this service, no trailing slash
                                 (e.g. https://sherlock-energy-abc123-uw.a.run.app)
  SHERLOCK_AUTH_GOOGLE_CLIENT_ID     OAuth client (type "Web application") from
  SHERLOCK_AUTH_GOOGLE_CLIENT_SECRET Google Cloud console > APIs & Services > Credentials.
                                 Authorized redirect URI: <BASE_URL>/oauth/google/callback
  SHERLOCK_AUTH_SIGNING_KEY      EC P-256 private key, PEM. Signs our access tokens.
                                 openssl ecparam -name prime256v1 -genkey -noout | \
                                   openssl pkcs8 -topk8 -nocrypt

Optional:
  SHERLOCK_AUTH_OLD_SIGNING_KEYS PEM private keys still accepted for checking,
                                 concatenated (key rotation: see README)
  SHERLOCK_AUTH_ALLOWED_DOMAIN   default stanford.edu
  SHERLOCK_AUTH_REDIRECT_URIS    comma-separated EXACT redirect URIs web MCP
                                 clients may register (scheme, host, path; no
                                 wildcards). Loopback (localhost, 127.0.0.1,
                                 [::1], any port/path) is always allowed, for
                                 desktop clients like Claude Code.
                                 Default: Claude's callback on claude.ai and claude.com.
                                 To add another app, add its exact callback URL.
  SHERLOCK_AUTH_ACCESS_TTL       seconds, default 900 (15 min). Also the longest a
                                 token keeps working after sign-out.
  SHERLOCK_AUTH_SESSION_TTL      seconds until the user must sign in with Google
                                 again, default 30 days. Fixed from sign-in, not
                                 extended by refreshing, so someone who leaves
                                 Stanford loses access within this time.
  SHERLOCK_AUTH_CLI_TOKEN_TTL    seconds a personal token from /cli works, default
                                 30 days (same reasoning as SESSION_TTL). For Claude
                                 Code on machines without a browser, e.g. Sherlock.
  SHERLOCK_AUTH_STORE            "firestore" (default on Cloud Run) or "memory"
                                 (one process only: local testing)
  SHERLOCK_AUTH_FIRESTORE_COLLECTION  default "oauth"
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_REDIRECT_URIS = ("https://claude.ai/api/mcp/auth_callback",
                         "https://claude.com/api/mcp/auth_callback")
SCOPE = "sherlock.read"


def _env(name: str, default: str | None = None) -> str | None:
    """Value of NAME, or the contents of the file named by NAME_FILE."""
    value = os.environ.get(name)
    if value:
        return value
    path = os.environ.get(name + "_FILE")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read()
    return default


def _required(name: str) -> str:
    value = _env(name)
    if not value:
        raise RuntimeError(f"{name} is not set (see sherlock_energy/auth/config.py)")
    value = value.strip()
    if value.startswith("<") and not value.startswith("<?"):   # e.g. "<paste client secret>"
        raise RuntimeError(f"{name} still holds placeholder text ({value[:12]}...). Set the real value.")
    return value


@dataclass(frozen=True)
class AuthConfig:
    base_url: str
    google_client_id: str
    google_client_secret: str
    signing_key_pem: str
    old_signing_keys_pem: str = ""
    allowed_domain: str = "stanford.edu"
    redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS
    access_ttl: int = 900
    session_ttl: int = 30 * 24 * 3600
    cli_token_ttl: int = 30 * 24 * 3600
    code_ttl: int = 300          # our authorization code -> token exchange
    login_ttl: int = 600         # consent page + Google sign-in must finish in this time
    store: str = "firestore"
    firestore_collection: str = "oauth"
    scopes: tuple[str, ...] = field(default=(SCOPE,))

    def __post_init__(self) -> None:
        if self.base_url.endswith("/"):
            raise ValueError("SHERLOCK_AUTH_BASE_URL must not end with '/'")
        if not (self.base_url.startswith("https://") or _is_loopback_url(self.base_url)):
            raise ValueError("SHERLOCK_AUTH_BASE_URL must be https (http only for localhost)")

    @property
    def issuer(self) -> str:
        return self.base_url

    @property
    def resource_url(self) -> str:
        """The MCP endpoint; access tokens are issued for exactly this audience."""
        return self.base_url + "/mcp"

    @property
    def google_redirect_uri(self) -> str:
        return self.base_url + "/oauth/google/callback"

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @classmethod
    def from_env(cls) -> "AuthConfig":
        uris = _env("SHERLOCK_AUTH_REDIRECT_URIS")
        return cls(
            base_url=_required("SHERLOCK_AUTH_BASE_URL").rstrip("/"),
            google_client_id=_required("SHERLOCK_AUTH_GOOGLE_CLIENT_ID"),
            google_client_secret=_required("SHERLOCK_AUTH_GOOGLE_CLIENT_SECRET"),
            signing_key_pem=_required("SHERLOCK_AUTH_SIGNING_KEY"),
            old_signing_keys_pem=_env("SHERLOCK_AUTH_OLD_SIGNING_KEYS", "") or "",
            allowed_domain=(_env("SHERLOCK_AUTH_ALLOWED_DOMAIN") or "stanford.edu").strip().lower(),
            redirect_uris=tuple(u.strip() for u in uris.split(",") if u.strip())
            if uris else DEFAULT_REDIRECT_URIS,
            access_ttl=int(_env("SHERLOCK_AUTH_ACCESS_TTL") or 900),
            session_ttl=int(_env("SHERLOCK_AUTH_SESSION_TTL") or 30 * 24 * 3600),
            cli_token_ttl=int(_env("SHERLOCK_AUTH_CLI_TOKEN_TTL") or 30 * 24 * 3600),
            store=(_env("SHERLOCK_AUTH_STORE") or "firestore").strip().lower(),
            firestore_collection=(_env("SHERLOCK_AUTH_FIRESTORE_COLLECTION") or "oauth").strip(),
        )


def auth_configured() -> bool:
    """True when the environment asks for sign-in (base URL is set)."""
    return bool(_env("SHERLOCK_AUTH_BASE_URL"))


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def _is_loopback_url(url: str) -> bool:
    from urllib.parse import urlparse
    return (urlparse(url).hostname or "") in LOOPBACK_HOSTS
