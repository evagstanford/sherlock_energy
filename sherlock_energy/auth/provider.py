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

Claude Code over SSH (it returns to http://localhost:<port> on the REMOTE machine,
which the user's browser can't reach):
  * For loopback redirect URIs the consent page asks "Where is Claude Code running?"
    and links to /cli. "This computer": the usual redirect. "Another machine over
    SSH": instead of redirecting into "site can't be reached", the last page shows
    the localhost URL with a Copy button, to paste into Claude Code. That URL is
    what the address bar would have shown anyway; the code in it is one-time,
    short-lived and useless without the client's PKCE verifier.
  * Loopback logins always show the consent page (the answer can change between
    sign-ins); the last answer is preselected.

Personal tokens for Claude Code on machines without a browser (Sherlock):
  /cli          sign in with Stanford in any browser; the page shows one
                `claude mcp add ... --header "Authorization: Bearer shk_..."`
                command to paste on Sherlock. No localhost callback needed.
  /cli/revoke   POST with that token as Bearer: deletes it.
  * Opaque random tokens, stored hashed, checked against the database on every
    request (so revoking is immediate), expire after cli_token_ttl (30 days).
  * One per user: getting a new one deletes the old one.
  * Started by a POST with a CSRF cookie, so a link can't make you replace yours.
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

from .. import audit
from .config import LOOPBACK_HOSTS, AuthConfig
from .store import Store, hashed, make_store
from .tokens import TokenSigner
from .upstream import GoogleSignIn, SignInRefused

log = logging.getLogger("sherlock_energy.auth")

UNUSED_CLIENT_TTL = 24 * 3600      # a registration nobody signs in with is dropped after a day
REUSE_GRACE = 30                   # seconds: a used code/refresh token retried this soon is a retry, not theft
CLI_TOKEN_PREFIX = "shk_"          # personal tokens from /cli; our JWTs never start with this
CLI_CLIENT_ID = "sherlock-cli"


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
        self._where_cookie = prefix + "sherlock_where"   # "local" / "remote": last answer, not secret

    # ---------------------------------------------------------- clients

    def _redirect_allowed(self, uri: str) -> bool:
        """Exact match for web apps; loopback (the user's own machine) any port/path.
        Exact, because anyone can register a client and knows its PKCE verifier:
        a code leaking from ANY page on an allowed host would be a stolen account."""
        p = urlparse(uri)
        if p.fragment or p.username or p.password:
            return False
        if _is_loopback(uri):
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
        loopback = _is_loopback(login["redirect_uri"])
        if client.client_id in self._approved_clients(request) and not loopback:
            return await self._start_google(login_id, login, client, request)

        csrf = secrets.token_urlsafe(32)
        name = html.escape(client.client_name or "An unnamed app")
        dest = html.escape(login["redirect_uri"])
        where = ""
        if loopback:
            remote = request.cookies.get(self._where_cookie) == "remote"
            where = f"""
  <fieldset><legend>Where is {name} running?</legend>
    <label><input type="radio" name="where" value="local"{"" if remote else " checked"}>
      On this computer</label>
    <label><input type="radio" name="where" value="remote"{" checked" if remote else ""}>
      On another machine over SSH (e.g. Sherlock)</label>
  </fieldset>
  <p class="small">On Sherlock? <a href="/cli">Get a one-line setup command instead</a>:
  no copying URLs, and it lasts {self.config.cli_token_ttl // 86400} days.</p>"""
        body = f"""
<p>An app calling itself <b>{name}</b> wants to read your Sherlock job history
and energy use through this server.</p>
<p>After you sign in, your access will be sent to:<br><code>{dest}</code></p>
<p>If you didn't just connect an app at that address, choose Deny.</p>
<p class="small">It can only read your own jobs. It can't submit, change or cancel jobs.</p>
<form method="post" action="/oauth/consent">
  <input type="hidden" name="login" value="{html.escape(login_id)}">
  <input type="hidden" name="csrf" value="{csrf}">{where}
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
            audit.emit("consent_denied", message=f"consent denied client={client.client_id}",
                       client=client.client_id, client_name=client.client_name)
            return _no_store(RedirectResponse(construct_redirect_uri(
                login["redirect_uri"], error="access_denied", state=login["state"]), 303))
        where = "remote" if form.get("where") == "remote" else "local"
        if _is_loopback(login["redirect_uri"]):
            login = {**login, "show_code": where == "remote"}
        resp = await self._start_google(login_id, login, client, request)
        if _is_loopback(login["redirect_uri"]):
            resp.set_cookie(self._where_cookie, where, max_age=365 * 24 * 3600, path="/",
                            secure=self.config.secure_cookies, httponly=True, samesite="lax")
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
        if pending.get("kind") == "cli":
            return await self._cli_callback(request, state, pending)

        def back_to_client(**params) -> Response:
            url = construct_redirect_uri(pending["redirect_uri"], state=pending["state"], **params)
            if pending.get("show_code"):      # Claude Code over SSH: its localhost isn't this browser's
                resp = _paste_page(url, error="error" in params)
            else:
                resp = _no_store(RedirectResponse(url, 302))
            self._clear(resp, self._bind_name(state), "lax")
            return resp

        if q.get("error"):            # user cancelled at Google
            return back_to_client(error="access_denied")
        try:
            user = await self.upstream.finish(code=q.get("code", ""), code_verifier=pending["verifier"],
                                              nonce=pending["nonce"])
        except SignInRefused as e:
            audit.emit("sign_in_refused", "NOTICE", f"sign-in refused client={pending['client_id']} reason={e}",
                       client=pending["client_id"], reason=str(e))
            return _page("Can't sign you in", f"<p>{html.escape(str(e))}</p>", 403)
        except Exception:
            log.exception("Google sign-in failed client=%s", pending["client_id"])
            audit.emit("sign_in_failed", "ERROR", f"Google sign-in failed client={pending['client_id']}",
                       client=pending["client_id"])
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
        audit.emit("sign_in", message=f"sign-in ok user={user.sunet_id} client={pending['client_id']} session={session_id}",
                   user=user.sunet_id, google_sub=user.google_sub, client=pending["client_id"],
                   client_name=client.client_name if client else None, via="oauth", session=session_id)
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
        audit.emit("token_reuse", "ALERT", f"{kind} reuse; ended session={used['session_id']} user={used.get('sub')}",
                   user=used.get("sub"), session=used["session_id"], kind=kind)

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
        if token.startswith(CLI_TOKEN_PREFIX):
            return await self._load_cli_token(token)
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
            audit.emit("sign_out", message=f"revoked session={sid}", session=sid,
                       user=getattr(token, "subject", None), client=getattr(token, "client_id", None))

    # ---------------------------------------------------------- /cli: personal tokens

    @property
    def _cli_csrf_cookie(self) -> str:
        return self._csrf_cookie + "_cli"

    async def cli_page(self, request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            sent = str(form.get("csrf", ""))
            cookie = request.cookies.get(self._cli_csrf_cookie, "")
            if not sent or not cookie or not hmac.compare_digest(sent, cookie):
                return _page("Please try again", '<p>This page expired. <a href="/cli">Start again</a>.</p>', 403)
            login_id = secrets.token_urlsafe(32)
            await self.store.put(f"login:{login_id}", {"kind": "cli"}, self.config.login_ttl)
            resp = await self._start_google(login_id, {"kind": "cli"}, None, request)
            self._clear(resp, self._cli_csrf_cookie, "strict")
            return resp
        csrf = secrets.token_urlsafe(32)
        days = self.config.cli_token_ttl // 86400
        body = f"""
<p>Use this to connect <b>Claude Code on Sherlock</b> (or any machine without a web browser).</p>
<p>Sign in with your Stanford account here. You'll get one command to paste into your
Sherlock terminal.</p>
<p class="small">The token works for {days} days and can only read your own jobs.
Getting a new one cancels your old one.</p>
<form method="post" action="/cli">
  <input type="hidden" name="csrf" value="{csrf}">
  <button class="primary">Sign in with Stanford</button>
</form>"""
        resp = _page("Connect Claude Code on Sherlock", body)
        resp.set_cookie(self._cli_csrf_cookie, csrf, max_age=self.config.login_ttl, path="/",
                        secure=self.config.secure_cookies, httponly=True, samesite="strict")
        return resp

    async def _cli_callback(self, request: Request, state: str, pending: dict) -> Response:
        def page(title: str, body: str, status: int = 200) -> Response:
            resp = _page(title, body, status)
            self._clear(resp, self._bind_name(state), "lax")
            return resp

        again = '<p><a href="/cli">Start again</a>.</p>'
        if request.query_params.get("error"):
            return page("Sign-in cancelled", again, 400)
        try:
            user = await self.upstream.finish(code=request.query_params.get("code", ""),
                                              code_verifier=pending["verifier"], nonce=pending["nonce"])
        except SignInRefused as e:
            audit.emit("sign_in_refused", "NOTICE", f"sign-in refused client={CLI_CLIENT_ID} reason={e}",
                       client=CLI_CLIENT_ID, reason=str(e))
            return page("Can't sign you in", f"<p>{html.escape(str(e))}</p>", 403)
        except Exception:
            log.exception("Google sign-in failed client=%s", CLI_CLIENT_ID)
            audit.emit("sign_in_failed", "ERROR", f"Google sign-in failed client={CLI_CLIENT_ID}",
                       client=CLI_CLIENT_ID)
            return page("Sign-in failed", "<p>Couldn't reach Google. Please try again in a minute.</p>"
                        + again, 502)

        now = self._clock()
        ttl = self.config.cli_token_ttl
        old = await self.store.get(f"cli_user:{user.sunet_id}")
        if old:
            await self.store.delete(f"cli:{old['hash']}")
        token = CLI_TOKEN_PREFIX + secrets.token_urlsafe(32)
        await self.store.put(f"cli:{hashed(token)}", {
            "sub": user.sunet_id, "email": user.email, "created_at": now, "expires_at": now + ttl}, ttl)
        await self.store.put(f"cli_user:{user.sunet_id}", {"hash": hashed(token)}, ttl)
        audit.emit("cli_token_issued", message=f"cli token issued user={user.sunet_id} replaced_old={bool(old)}",
                   user=user.sunet_id, google_sub=user.google_sub, client=CLI_CLIENT_ID, via="cli",
                   replaced_old=bool(old))

        url = self.config.resource_url
        cmd = (f"claude mcp remove --scope user sherlock-energy 2>/dev/null; "
               f"claude mcp add --transport http --scope user sherlock-energy {url} "
               f'--header "Authorization: Bearer {token}"')
        revoke = f'curl -X POST {self.config.base_url}/cli/revoke -H "Authorization: Bearer {token}"'
        expires = time.strftime("%B %d, %Y", time.gmtime(now + ttl))
        body = f"""
<p>Signed in as <b>{html.escape(user.sunet_id)}</b>. Paste this into your Sherlock terminal:</p>
<pre>{html.escape(cmd)}</pre>
<p>Then start <code>claude</code> and ask <i>"What partitions does Sherlock have?"</i></p>
<p class="small">Works until {expires}. After that, or on a new machine, come back to this page.
{'Your previous token has been cancelled. ' if old else ''}Treat this like a password:
anyone with it can read your Sherlock job history.</p>
<p class="small">To cancel it now:</p>
<pre class="small">{html.escape(revoke)}</pre>"""
        return page("Your Sherlock command", body)

    async def _load_cli_token(self, token: str) -> AccessToken | None:
        data = await self.store.get(f"cli:{hashed(token)}")
        if not data or data["expires_at"] <= self._clock():
            return None
        return AccessToken(token=token, client_id=CLI_CLIENT_ID, scopes=list(self.config.scopes),
                           expires_at=int(data["expires_at"]), resource=self.config.resource_url,
                           subject=data["sub"], claims={"iss": self.config.issuer, "cli": True})

    async def cli_revoke(self, request: Request) -> Response:
        from starlette.responses import PlainTextResponse
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        data = await self.store.take(f"cli:{hashed(token)}") if token.startswith(CLI_TOKEN_PREFIX) else None
        if data is None:
            return _no_store(PlainTextResponse("No such token (already cancelled or expired).\n", 404))
        mine = await self.store.get(f"cli_user:{data['sub']}")
        if mine and mine.get("hash") == hashed(token):
            await self.store.delete(f"cli_user:{data['sub']}")
        audit.emit("cli_token_revoked", message=f"cli token revoked user={data['sub']}",
                   user=data["sub"], client=CLI_CLIENT_ID, via="cli")
        return _no_store(PlainTextResponse("Token cancelled. Remove it from Claude Code with:\n"
                                           "  claude mcp remove --scope user sherlock-energy\n"))


# -------------------------------------------------------------- pages

def _origin(uri: str) -> str:
    p = urlparse(uri)
    return f"{p.scheme}://{p.netloc}"


def _is_loopback(uri: str) -> bool:
    return (urlparse(uri).hostname or "").lower() in LOOPBACK_HOSTS


def _no_store(resp: Response, form_action: str = "", script_nonce: str = "") -> Response:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    # form-action also covers where the form's redirect goes (Google on Allow, the app on Deny).
    script = f"script-src 'nonce-{script_nonce}'; " if script_nonce else ""
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'none'; {script}style-src 'unsafe-inline'; frame-ancestors 'none'; "
        f"form-action 'self' https://accounts.google.com {form_action}".rstrip())
    return resp


def _page(title: str, body: str, status: int = 200, form_action: str = "",
          script: str = "") -> HTMLResponse:
    nonce = secrets.token_urlsafe(16) if script else ""
    tag = f'<script nonce="{nonce}">{script}</script>' if script else ""
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem;color:#222}}
h1{{font-size:1.4rem;color:#8c1515}} .small{{color:#555;font-size:.9rem}}
button{{font:inherit;padding:.55rem 1rem;margin:.5rem .5rem 0 0;border-radius:6px;border:1px solid #999;background:#fff;cursor:pointer}}
button.primary{{background:#8c1515;color:#fff;border-color:#8c1515}}
fieldset{{border:1px solid #ccc;border-radius:6px;margin:1rem 0;padding:.5rem .9rem}} label{{display:block;margin:.25rem 0}}
pre{{white-space:pre-wrap;word-break:break-all;user-select:all;background:#f3f3f3;padding:.75rem;border-radius:6px;font-size:.85rem}}
@media (prefers-color-scheme:dark){{body{{background:#181818;color:#eee}} .small{{color:#aaa}} h1{{color:#e06666}} button{{background:#2a2a2a;color:#eee}} pre{{background:#262626}} a{{color:#8ab4f8}}}}</style>
</head><body><h1>{html.escape(title)}</h1>{body}{tag}</body></html>"""
    return _no_store(HTMLResponse(doc, status), form_action, nonce)  # type: ignore[return-value]


_COPY_JS = """document.getElementById('copy').onclick=function(){
var b=this;navigator.clipboard.writeText(document.getElementById('url').textContent).then(
function(){b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},2000)},
function(){b.textContent='Select the text above and copy it'})};"""


def _paste_page(url: str, error: bool = False) -> HTMLResponse:
    """Last page for Claude Code over SSH: the URL its localhost listener was waiting for."""
    if error:
        lead = "<p>Sign-in was cancelled. To let Claude Code know, paste this into it:</p>"
        title = "Sign-in cancelled"
    else:
        lead = "<p>You're signed in. One last step: copy this and paste it into Claude Code:</p>"
        title = "Almost done"
    body = f"""{lead}
<pre id="url">{html.escape(url)}</pre>
<button id="copy" class="primary" type="button">Copy</button>
<p class="small">Claude Code is waiting for this address on the machine it runs on.
Your browser can't reach that machine, so you carry it over. It works once, for the next
few minutes, and only for the Claude Code that started this sign-in.</p>
<p class="small">Using Sherlock regularly? <a href="/cli">Get a one-line setup command</a>
and skip this step next time.</p>"""
    return _page(title, body, script=_COPY_JS)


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
