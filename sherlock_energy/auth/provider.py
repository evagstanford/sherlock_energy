"""The OAuth authorization server the MCP SDK calls, delegating sign-in to Google.

The SDK serves the standard endpoints and does the protocol checks (PKCE,
code expiry, redirect URI matching, client secrets):
  /.well-known/oauth-protected-resource/mcp   which authorization server to use
  /.well-known/oauth-authorization-server     endpoints and capabilities
  /register  /authorize  /token  /revoke
This module supplies storage and policy, plus two pages of our own:
  /oauth/consent           "<client> wants to read your Sherlock jobs" (Allow/Deny)
  /oauth/google/callback   where Google sends the browser back

Security choices, each against a specific attack:
  * Exact redirect URI allow-list at registration (Claude's callback, loopback):
    a stranger's client can't receive codes at their own site, or at any
    other page of an allowed site that might leak them.
  * Consent page before Google, with a CSRF token bound to a browser cookie:
    a link from a stranger can't silently approve their client for you
    (MCP spec, "confused deputy" for proxies with a static Google client).
  * Google `state` bound to a browser cookie: nobody can finish a sign-in
    they didn't start in that browser.
  * One-time codes and rotating refresh tokens, stored hashed; one presented
    again (after a 30 s retry grace) ends the whole session: it was copied.
  * Sessions expire a fixed time after Google sign-in (default 30 days), so
    leaving Stanford ends access within that time; access tokens live 15 min
    and are not checked against the database, so sign-out takes up to 15 min.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken,
    RegistrationError, TokenError, construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import LOOPBACK_HOSTS, AuthConfig
from .store import Store, hashed, make_store
from .tokens import TokenSigner
from .upstream import GoogleSignIn, SignInRefused

log = logging.getLogger("sherlock_energy.auth")

UNUSED_CLIENT_TTL = 24 * 3600      # a registration nobody signs in with is dropped after a day
REUSE_GRACE = 30                   # seconds: a used code/refresh token retried this soon is a retry, not theft


class SherlockAuthCode(AuthorizationCode):
    session_id: str


class SherlockRefreshToken(RefreshToken):
    session_id: str


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


class StanfordOAuthProvider:
    def __init__(self, config: AuthConfig, store: Store, upstream: Any, signer: TokenSigner,
                 clock=time.time) -> None:
        self.config = config
        self.store = store
        self.upstream = upstream
        self.signer = signer
        self._clock = clock
        prefix = "__Host-" if config.secure_cookies else ""
        self._csrf_cookie = prefix + "sherlock_csrf"
        self._bind_cookie = prefix + "sherlock_login"
        self._consent_cookie = prefix + "sherlock_consent"

    # ---------------------------------------------------------- clients

    def _redirect_allowed(self, uri: str) -> bool:
        """Exact match for web apps; loopback (the user's own machine) any port/path.
        Exact, because anyone can register a client and knows its PKCE verifier:
        a code leaking from ANY page on an allowed host would be a stolen account."""
        p = urlparse(uri)
        if p.fragment or p.username or p.password:
            return False
        if (p.hostname or "").lower() in LOOPBACK_HOSTS:
            return p.scheme in ("http", "https")
        return uri in self.config.redirect_uris

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris:
            raise RegistrationError("invalid_redirect_uri", "redirect_uris is required")
        if len(uris) > 5 or len(client_info.client_name or "") > 100:
            raise RegistrationError("invalid_client_metadata", "too many redirect_uris or name too long")
        bad = [u for u in uris if not self._redirect_allowed(u)]
        if bad:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"redirect URI not allowed: {bad[0]}. Allowed: "
                f"{', '.join(self.config.redirect_uris)}, or localhost.")
        await self.store.put(f"client:{client_info.client_id}",
                             client_info.model_dump(mode="json"), UNUSED_CLIENT_TTL)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = await self.store.get(f"client:{client_id}")
        return OAuthClientInformationFull.model_validate(data) if data else None

    # ---------------------------------------------------------- /authorize -> consent page

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and params.resource.rstrip("/") not in (
                self.config.resource_url, self.config.base_url):
            raise AuthorizeError("invalid_target", "tokens from this server are only for its own /mcp")
        login_id = secrets.token_urlsafe(32)
        await self.store.put(f"login:{login_id}", {
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or list(self.config.scopes),
            "resource": self.config.resource_url,
        }, self.config.login_ttl)
        return f"{self.config.base_url}/oauth/consent?login={login_id}"

    async def consent_page(self, request: Request) -> Response:
        if request.method == "POST":
            return await self._consent_submit(request)
        login_id = request.query_params.get("login", "")
        login = await self.store.get(f"login:{login_id}")
        if not login:
            return _page("Sign-in link expired",
                         "<p>Please start again from your AI app.</p>", 400)
        client = await self.get_client(login["client_id"])
        if client is None:
            return _page("Unknown app", "<p>Please reconnect from your AI app.</p>", 400)
        if client.client_id in self._approved_clients(request):
            return await self._start_google(login_id, login, client, request)

        csrf = secrets.token_urlsafe(32)
        name = html.escape(client.client_name or "An unnamed app")
        dest = html.escape(login["redirect_uri"])
        body = f"""
<p>An app calling itself <b>{name}</b> wants to read your Sherlock job history
and energy use through this server.</p>
<p>After you sign in, your access will be sent to:<br><code>{dest}</code></p>
<p>If you didn't just connect an app at that address, choose Deny.</p>
<p class="small">It can only read your own jobs. It can't submit, change or cancel jobs.</p>
<form method="post" action="/oauth/consent">
  <input type="hidden" name="login" value="{html.escape(login_id)}">
  <input type="hidden" name="csrf" value="{csrf}">
  <button name="action" value="allow" class="primary">Allow and sign in with Stanford</button>
  <button name="action" value="deny">Deny</button>
</form>"""
        resp = _page("Connect to Sherlock Energy", body, form_action=_origin(login["redirect_uri"]))
        resp.set_cookie(self._csrf_name(login_id), csrf, max_age=self.config.login_ttl, path="/",
                        secure=self.config.secure_cookies, httponly=True, samesite="strict")
        return resp

    async def _consent_submit(self, request: Request) -> Response:
        form = await request.form()
        login_id = str(form.get("login", ""))
        sent = str(form.get("csrf", ""))
        cookie = request.cookies.get(self._csrf_name(login_id), "")
        if not sent or not cookie or not hmac.compare_digest(sent, cookie):
            return _page("Please try again", "<p>This page expired or was opened from "
                         "somewhere else. Start again from your AI app.</p>", 403)
        login = await self.store.get(f"login:{login_id}")
        client = await self.get_client(login["client_id"]) if login else None
        if not login or client is None:
            return _page("Sign-in link expired", "<p>Please start again from your AI app.</p>", 400)
        if form.get("action") != "allow":
            await self.store.delete(f"login:{login_id}")
            log.info("consent denied client=%s", client.client_id)
            return _no_store(RedirectResponse(construct_redirect_uri(
                login["redirect_uri"], error="access_denied", state=login["state"]), 303))
        resp = await self._start_google(login_id, login, client, request)
        approved = [c for c in self._approved_list(request) if c != client.client_id] + [client.client_id]
        resp.set_cookie(self._consent_cookie, self._sign_consent(approved),
                        max_age=365 * 24 * 3600, path="/", secure=self.config.secure_cookies,
                        httponly=True, samesite="lax")
        self._clear(resp, self._csrf_name(login_id), "strict")
        return resp

    # One cookie per sign-in, so two tabs signing in at once don't clash.
    def _csrf_name(self, login_id: str) -> str:
        return f"{self._csrf_cookie}_{hashed(login_id)[:16]}"

    def _bind_name(self, state: str) -> str:
        return f"{self._bind_cookie}_{hashed(state)[:16]}"

    def _clear(self, resp: Response, name: str, samesite: str) -> None:
        # Same attributes as when set: browsers ignore a __Host- deletion without Secure.
        resp.delete_cookie(name, path="/", secure=self.config.secure_cookies,
                           httponly=True, samesite=samesite)  # type: ignore[arg-type]

    async def _start_google(self, login_id: str, login: dict, client, request: Request) -> Response:
        # A fresh state (not the login id, which was in a URL the client chose to open).
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(16)
        verifier, challenge = _pkce_pair()
        if await self.store.take(f"login:{login_id}") is None:
            return _page("Sign-in link expired", "<p>Please start again from your AI app.</p>", 400)
        await self.store.put(f"pending:{hashed(state)}",
                             {**login, "nonce": nonce, "verifier": verifier}, self.config.login_ttl)
        resp = _no_store(RedirectResponse(
            self.upstream.authorization_url(state=state, nonce=nonce, code_challenge=challenge), 303))
        # Lax: sent on Google's top-level redirect back to us, not on cross-site POSTs.
        resp.set_cookie(self._bind_name(state), hashed(state), max_age=self.config.login_ttl, path="/",
                        secure=self.config.secure_cookies, httponly=True, samesite="lax")
        return resp

    # consent cookie: the client IDs this browser already approved
    def _sign_consent(self, client_ids: list[str]) -> str:
        payload = base64.urlsafe_b64encode(json.dumps(client_ids[-30:]).encode()).decode()  # newest 30
        mac = hmac.new(self.signer.cookie_key, payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{mac}"

    def _approved_clients(self, request: Request) -> set[str]:
        return set(self._approved_list(request))

    def _approved_list(self, request: Request) -> list[str]:
        raw = request.cookies.get(self._consent_cookie, "")
        payload, _, mac = raw.rpartition(".")
        good = hmac.new(self.signer.cookie_key, payload.encode(), hashlib.sha256).hexdigest()
        if not payload or not hmac.compare_digest(mac, good):
            return []
        try:
            ids = json.loads(base64.urlsafe_b64decode(payload))
        except ValueError:
            return []
        return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []

    # ---------------------------------------------------------- Google -> back to the client

    async def google_callback(self, request: Request) -> Response:
        q = request.query_params
        state = q.get("state", "")
        bound = request.cookies.get(self._bind_name(state), "")
        if not state or not bound or not hmac.compare_digest(bound, hashed(state)):
            return _page("Please try again", "<p>This sign-in was started in a different "
                         "browser or has expired. Start again from your AI app.</p>", 400)
        pending = await self.store.take(f"pending:{hashed(state)}")
        if pending is None:
            return _page("Sign-in link expired", "<p>Please start again from your AI app.</p>", 400)

        def back_to_client(**params) -> Response:
            resp = _no_store(RedirectResponse(
                construct_redirect_uri(pending["redirect_uri"], state=pending["state"], **params), 302))
            self._clear(resp, self._bind_name(state), "lax")
            return resp

        if q.get("error"):            # user cancelled at Google
            return back_to_client(error="access_denied")
        try:
            user = await self.upstream.finish(code=q.get("code", ""), code_verifier=pending["verifier"],
                                              nonce=pending["nonce"])
        except SignInRefused as e:
            log.info("sign-in refused client=%s reason=%s", pending["client_id"], e)
            return _page("Can't sign you in", f"<p>{html.escape(str(e))}</p>", 403)
        except Exception:
            log.exception("Google sign-in failed client=%s", pending["client_id"])
            return _page("Sign-in failed", "<p>Couldn't reach Google. Please try again "
                         "from your AI app in a minute.</p>", 502)

        now = self._clock()
        session_id = secrets.token_urlsafe(16)
        await self.store.put(f"session:{session_id}", {
            "sub": user.sunet_id, "email": user.email, "google_sub": user.google_sub,
            "client_id": pending["client_id"], "created_at": now,
            "expires_at": now + self.config.session_ttl,
        }, self.config.session_ttl)
        client = await self.get_client(pending["client_id"])
        if client is not None:   # the client is in use: keep its registration
            await self.store.put(f"client:{client.client_id}", client.model_dump(mode="json"), None)

        code = secrets.token_urlsafe(32)
        await self.store.put(f"code:{hashed(code)}", {
            "client_id": pending["client_id"], "redirect_uri": pending["redirect_uri"],
            "redirect_uri_provided_explicitly": pending["redirect_uri_provided_explicitly"],
            "code_challenge": pending["code_challenge"], "scopes": pending["scopes"],
            "resource": pending["resource"], "subject": user.sunet_id, "session_id": session_id,
            "expires_at": now + self.config.code_ttl,
        }, self.config.code_ttl)
        log.info("sign-in ok user=%s client=%s session=%s", user.sunet_id, pending["client_id"], session_id)
        return back_to_client(code=code)

    # ---------------------------------------------------------- /token: codes

    # Used codes and refresh tokens are replaced (atomically) by a marker, so a
    # copy coming back is recognised. Within REUSE_GRACE seconds it's treated
    # as an honest retry (network drop, two instances) and just refused; after
    # that, the whole session ends.

    async def _reused(self, kind: str, used: dict) -> None:
        if self._clock() - used.get("used_at", 0) <= REUSE_GRACE:
            return
        await self.store.delete(f"session:{used['session_id']}")
        log.warning("%s reuse; ended session=%s user=%s", kind, used["session_id"], used.get("sub"))

    async def load_authorization_code(self, client, authorization_code: str) -> SherlockAuthCode | None:
        data = await self.store.get(f"code:{hashed(authorization_code)}")
        if not data:
            return None
        if data.get("used"):
            await self._reused("authorization code", data)
            return None
        if data["client_id"] != client.client_id:
            return None
        return SherlockAuthCode(code=authorization_code, **{**data, "redirect_uri": AnyUrl(data["redirect_uri"])})

    async def exchange_authorization_code(self, client, authorization_code: SherlockAuthCode) -> OAuthToken:
        old = await self.store.swap(f"code:{hashed(authorization_code.code)}", {
            "used": True, "session_id": authorization_code.session_id,
            "sub": authorization_code.subject, "used_at": self._clock()}, self.config.login_ttl)
        if old is None or old.get("used"):
            raise TokenError("invalid_grant", "authorization code already used")
        return await self._issue(client.client_id, authorization_code.scopes, authorization_code.session_id)

    # ---------------------------------------------------------- /token: refresh

    async def load_refresh_token(self, client, refresh_token: str) -> SherlockRefreshToken | None:
        data = await self.store.get(f"rt:{hashed(refresh_token)}")
        if data is None:
            return None
        if data.get("used"):
            await self._reused("refresh token", data)
            return None
        if data["client_id"] != client.client_id:
            return None
        return SherlockRefreshToken(token=refresh_token, **data)

    async def exchange_refresh_token(self, client, refresh_token: SherlockRefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        if scopes and not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "cannot add scopes on refresh")
        remaining = max(1.0, (refresh_token.expires_at or 0) - self._clock())
        old = await self.store.swap(f"rt:{hashed(refresh_token.token)}", {
            "used": True, "session_id": refresh_token.session_id,
            "sub": refresh_token.subject, "used_at": self._clock()}, remaining)
        if old is None or old.get("used"):
            raise TokenError("invalid_grant", "refresh token already used")
        return await self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.session_id)

    async def _issue(self, client_id: str, scopes: list[str], session_id: str) -> OAuthToken:
        session = await self.store.get(f"session:{session_id}")
        now = self._clock()
        if session is None or session["expires_at"] <= now:
            raise TokenError("invalid_grant", "sign-in expired; please sign in again")
        remaining = int(session["expires_at"] - now)
        ttl = min(self.config.access_ttl, remaining)
        access, _exp = self.signer.issue(subject=session["sub"], client_id=client_id, scopes=scopes,
                                         session_id=session_id, ttl=ttl)
        refresh = secrets.token_urlsafe(32)
        await self.store.put(f"rt:{hashed(refresh)}", {
            "client_id": client_id, "scopes": scopes, "subject": session["sub"],
            "session_id": session_id, "resource": self.config.resource_url,
            "expires_at": int(session["expires_at"]),
        }, remaining)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ttl,
                          refresh_token=refresh, scope=" ".join(scopes))

    # ---------------------------------------------------------- every MCP request

    async def load_access_token(self, token: str) -> AccessToken | None:
        claims = self.signer.verify(token)
        if claims is None:
            return None
        return AccessToken(token=token, client_id=claims["client_id"],
                           scopes=claims.get("scope", "").split(), expires_at=claims["exp"],
                           resource=claims["aud"], subject=claims["sub"],
                           claims={"iss": claims["iss"], "sid": claims.get("sid")})

    async def revoke_token(self, token) -> None:
        """Sign out: end the session, so no refresh token from it works again.
        Access tokens already issued keep working until they expire (default 15 min)."""
        sid = getattr(token, "session_id", None) or (getattr(token, "claims", None) or {}).get("sid")
        if sid:
            await self.store.delete(f"session:{sid}")
            log.info("revoked session=%s", sid)


# -------------------------------------------------------------- pages

def _origin(uri: str) -> str:
    p = urlparse(uri)
    return f"{p.scheme}://{p.netloc}"


def _no_store(resp: Response, form_action: str = "") -> Response:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    # form-action also covers where the form's redirect goes (Google on Allow, the app on Deny).
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        f"form-action 'self' https://accounts.google.com {form_action}".rstrip())
    return resp


def _page(title: str, body: str, status: int = 200, form_action: str = "") -> HTMLResponse:
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem;color:#222}}
h1{{font-size:1.4rem;color:#8c1515}} .small{{color:#555;font-size:.9rem}}
button{{font:inherit;padding:.55rem 1rem;margin:.5rem .5rem 0 0;border-radius:6px;border:1px solid #999;background:#fff;cursor:pointer}}
button.primary{{background:#8c1515;color:#fff;border-color:#8c1515}}
@media (prefers-color-scheme:dark){{body{{background:#181818;color:#eee}} .small{{color:#aaa}} h1{{color:#e06666}} button{{background:#2a2a2a;color:#eee}}}}</style>
</head><body><h1>{html.escape(title)}</h1>{body}</body></html>"""
    return _no_store(HTMLResponse(doc, status), form_action)  # type: ignore[return-value]


# -------------------------------------------------------------- assembly

def build_auth(config: AuthConfig, *, store: Store | None = None, upstream: Any = None,
               clock=time.time) -> tuple[StanfordOAuthProvider, AuthSettings]:
    signer = TokenSigner(config.signing_key_pem, config.old_signing_keys_pem,
                         issuer=config.issuer, audience=config.resource_url, clock=clock)
    if upstream is None:
        upstream = GoogleSignIn(config.google_client_id, config.google_client_secret,
                                config.google_redirect_uri, config.allowed_domain)
    provider = StanfordOAuthProvider(config, store or make_store(config.store, config.firestore_collection),
                                     upstream, signer, clock=clock)
    settings = AuthSettings(
        issuer_url=config.issuer,
        resource_server_url=config.resource_url,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=list(config.scopes), default_scopes=list(config.scopes)),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=list(config.scopes),
        validate_token_resource=True,
    )
    return provider, settings
