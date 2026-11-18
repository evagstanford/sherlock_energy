"""Sign-in for the remote MCP server: an OAuth proxy in front of Google.

MCP clients (Claude, ...) speak OAuth 2.1 with dynamic client registration.
Google does not support that, so this server acts as the authorization server
for MCP clients and hands the actual sign-in to Google:

  MCP client --OAuth--> this server --OpenID Connect--> Google (stanford.edu)

  1. Client registers itself (POST /register) and starts /authorize with PKCE.
  2. We show a consent page naming the client and where it will send the
     token (required by the MCP spec for proxies; stops a stranger's client
     from getting a token for you through a link).
  3. Browser goes to Google; we check the ID token: verified email, hosted
     domain stanford.edu, a SUNet-ID-shaped address.
  4. We issue our own short-lived access token (ES256 JWT, sub = SUNet ID)
     and a rotating refresh token. Google's tokens are thrown away.
  5. Every MCP request: check our JWT's signature, issuer, audience, expiry.
     No database read, so any number of Cloud Run instances can serve it.

Files:
  config.py    settings from environment variables
  store.py     where clients, logins in progress, codes and refresh tokens live
  tokens.py    signing and checking our access tokens
  upstream.py  Google sign-in (swap for Stanford's own OIDC later)
  provider.py  the OAuth provider the MCP SDK calls, plus consent/callback pages
"""

from .config import AuthConfig
from .provider import StanfordOAuthProvider, build_auth

__all__ = ["AuthConfig", "StanfordOAuthProvider", "build_auth"]
