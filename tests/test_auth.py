"""Sign-in tests: the real HTTP app, the full OAuth flow, with only Google faked.

Run with:  pytest -q tests/test_auth.py
"""

import base64
import hashlib
import json
import re
import secrets
import time
from html import unescape as html_unescape
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sherlock_energy.auth import AuthConfig, build_auth
from sherlock_energy.auth.store import MemoryStore
from sherlock_energy.auth.upstream import SignInRefused, user_from_id_token
from sherlock_energy.mcp_server import create_server

BASE = "http://localhost:8000"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
GOOGLE_CLIENT = "test-google-client.apps.googleusercontent.com"


def new_key() -> str:
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()


KEY = new_key()


class FakeGoogle:
    """Stands in for Google; runs the same claim checks as the real one."""

    def __init__(self):
        self.claims = {"email": "jdoe@stanford.edu", "hd": "stanford.edu", "email_verified": True}
        self.started = []

    def authorization_url(self, *, state, nonce, code_challenge):
        self.started.append(state)
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({"state": state, "nonce": nonce})

    async def finish(self, *, code, code_verifier, nonce):
        claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_CLIENT, "nonce": nonce,
                  "sub": "1234567890", **self.claims}
        return user_from_id_token(claims, client_id=GOOGLE_CLIENT, nonce=nonce, allowed_domain="stanford.edu")


def config(**kw) -> AuthConfig:
    return AuthConfig(base_url=BASE, google_client_id=GOOGLE_CLIENT, google_client_secret="x",
                      signing_key_pem=KEY, store="memory", **kw)


class Harness:
    def __init__(self, **cfg):
        self.google = FakeGoogle()
        self.store = MemoryStore()
        self.cfg = config(**cfg)
        self.offset = 0.0          # move time forward (never back: PyJWT also checks the real clock)
        self.provider, settings = build_auth(self.cfg, store=self.store, upstream=self.google,
                                             clock=lambda: time.time() + self.offset)
        self.app = create_server(auth_provider=self.provider, auth_settings=settings).streamable_http_app(
            stateless_http=True, json_response=True)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    async def register(self, c, redirect=REDIRECT, name="Claude") -> dict:
        r = await c.post("/register", json={
            "redirect_uris": [redirect], "client_name": name, "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
        assert r.status_code == 201, r.text
        return r.json()

    async def authorize(self, c, client_id, redirect=REDIRECT, **extra) -> tuple[httpx.Response, str]:
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
                  "code_challenge": challenge, "code_challenge_method": "S256",
                  "state": "client-state-1", "resource": BASE + "/mcp", **extra}
        return await c.get("/authorize", params=params), verifier

    async def sign_in(self, c, client_id) -> tuple[str, str]:
        """Through consent and Google; returns (our code, PKCE verifier)."""
        r, verifier = await self.authorize(c, client_id)
        assert r.status_code == 302, r.text
        r = await c.get(r.headers["location"])
        if r.status_code == 200:                      # consent page
            form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', r.text))
            r = await c.post("/oauth/consent", data={**form, "action": "allow"})
        assert r.status_code == 303, r.text
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = await c.get("/oauth/google/callback", params={"code": "google-code", "state": state})
        assert r.status_code == 302, r.text
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert r.headers["location"].startswith(REDIRECT)
        assert q["state"] == ["client-state-1"]
        return q["code"][0], verifier

    async def token(self, c, client_id, code, verifier, redirect=REDIRECT) -> httpx.Response:
        return await c.post("/token", data={"grant_type": "authorization_code", "code": code,
                                            "client_id": client_id, "redirect_uri": redirect,
                                            "code_verifier": verifier})

    async def refresh(self, c, client_id, rt) -> httpx.Response:
        return await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": rt,
                                            "client_id": client_id})

    async def full_login(self, c) -> tuple[dict, dict]:
        client = await self.register(c)
        code, verifier = await self.sign_in(c, client["client_id"])
        r = await self.token(c, client["client_id"], code, verifier)
        assert r.status_code == 200, r.text
        return client, r.json()


async def call_tool(c, token, name, args) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await c.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})


def tool_result(r: httpx.Response) -> dict:
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    res = body["result"]
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


def run(coro_fn):
    """Run an async test inside the app's lifespan (the MCP session manager)."""
    def wrapper(*a, **kw):
        async def main():
            h = Harness()
            async with h.app.router.lifespan_context(h.app):
                async with h.client() as c:
                    await coro_fn(h, c, *a, **kw)
        anyio.run(main)
    wrapper.__name__ = coro_fn.__name__
    return wrapper


# ---------------------------------------------------------------- the happy path

@run
async def test_full_flow_tool_sees_signed_in_user(h, c):
    _, tok = await h.full_login(c)
    assert tok["token_type"].lower() == "bearer" and tok["refresh_token"]
    claims = jwt.decode(tok["access_token"], options={"verify_signature": False})
    assert claims["sub"] == "jdoe" and claims["aud"] == BASE + "/mcp" and claims["iss"] == BASE

    d = tool_result(await call_tool(c, tok["access_token"], "check_job", {"job_id": "4417"}))
    assert "error" not in d, d                         # jdoe's own job
    d = tool_result(await call_tool(c, tok["access_token"], "check_job", {"job_id": "5001"}))
    assert "error" in d                                # another user's job


@run
async def test_signed_in_user_not_env_user(h, c, monkeypatch=None):
    """The token decides, not SHERLOCK_ENERGY_USER / the server's account."""
    h.google.claims["email"] = "asmith@stanford.edu"
    _, tok = await h.full_login(c)
    d = tool_result(await call_tool(c, tok["access_token"], "check_job", {"job_id": "4417"}))
    assert "error" in d                                # 4417 belongs to jdoe, not asmith


@run
async def test_discovery_metadata(h, c):
    r = await call_tool(c, None, "describe_partitions", {})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    prm = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert prm["resource"] == BASE + "/mcp" and prm["authorization_servers"] == [BASE]
    asm = (await c.get("/.well-known/oauth-authorization-server")).json()
    assert asm["registration_endpoint"] == BASE + "/register"
    assert "S256" in asm["code_challenge_methods_supported"]
    assert (await c.get("/health")).text == "ok"


@run
async def test_consent_remembered_in_same_browser(h, c):
    client = await h.register(c)
    await h.sign_in(c, client["client_id"])            # shows the consent page
    r, _ = await h.authorize(c, client["client_id"])
    r = await c.get(r.headers["location"])
    assert r.status_code == 303                        # straight to Google this time


# ---------------------------------------------------------------- who may sign in

@pytest.mark.parametrize("claims,msg", [
    ({"email": "someone@gmail.com", "hd": None}, "stanford.edu account"),
    ({"email": "jdoe@stanford.edu", "hd": None}, "stanford.edu account"),          # hd missing
    ({"email": "jdoe@stanford.edu", "hd": "stanford.edu", "email_verified": False}, "not verified"),
    ({"email": "jane.doe@stanford.edu", "hd": "stanford.edu"}, "SUNet ID"),
    ({"email": "jdoe@evil.com", "hd": "stanford.edu"}, "stanford.edu account"),
])
def test_identity_rules(claims, msg):
    base = {"iss": "https://accounts.google.com", "aud": GOOGLE_CLIENT, "nonce": "n",
            "sub": "1", "email_verified": True}
    with pytest.raises(SignInRefused, match=msg):
        user_from_id_token({**base, **claims}, client_id=GOOGLE_CLIENT, nonce="n", allowed_domain="stanford.edu")


def test_identity_rules_nonce_and_audience():
    good = {"iss": "accounts.google.com", "aud": GOOGLE_CLIENT, "nonce": "n", "sub": "1",
            "email": "JDoe@Stanford.edu", "hd": "stanford.edu", "email_verified": True}
    assert user_from_id_token(good, client_id=GOOGLE_CLIENT, nonce="n", allowed_domain="stanford.edu").sunet_id == "jdoe"
    with pytest.raises(SignInRefused):
        user_from_id_token(good, client_id=GOOGLE_CLIENT, nonce="other", allowed_domain="stanford.edu")
    with pytest.raises(SignInRefused):
        user_from_id_token(good, client_id="someone-else", nonce="n", allowed_domain="stanford.edu")


@run
async def test_gmail_user_refused_end_to_end(h, c):
    h.google.claims = {"email": "x@gmail.com", "email_verified": True}
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"])
    r = await c.get(r.headers["location"])
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', r.text))
    r = await c.post("/oauth/consent", data={**form, "action": "allow"})
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = await c.get("/oauth/google/callback", params={"code": "c", "state": state})
    assert r.status_code == 403 and "stanford.edu" in r.text


# ---------------------------------------------------------------- attacks on the flow

@run
async def test_register_rejects_foreign_redirect(h, c):
    for bad in ("https://evil.example/cb", "http://claude.ai/api/mcp/auth_callback",
                "https://claude.ai.evil.example/api/mcp/auth_callback",
                "https://claude.ai/some/other/page",                       # exact path only
                "https://claude.ai:8443/api/mcp/auth_callback",
                "https://claude.ai/api/mcp/auth_callback?x=1"):
        r = await c.post("/register", json={"redirect_uris": [bad], "token_endpoint_auth_method": "none"})
        assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", bad
    r = await c.post("/register", json={"redirect_uris": ["http://127.0.0.1:33418/callback"],
                                         "token_endpoint_auth_method": "none"})
    assert r.status_code == 201                         # desktop clients (Claude Code, Inspector)


@run
async def test_consent_csrf_needs_matching_browser_cookie(h, c):
    """A stranger's page can't auto-submit the Allow button in your browser."""
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"])
    page = await c.get(r.headers["location"])
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
    async with h.client() as victim:                   # a different browser: no csrf cookie
        r = await victim.post("/oauth/consent", data={**form, "action": "allow"})
        assert r.status_code == 403
    r = await c.post("/oauth/consent", data={**form, "csrf": "guess", "action": "allow"})
    assert r.status_code == 403


@run
async def test_callback_needs_the_browser_that_started(h, c):
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"])
    page = await c.get(r.headers["location"])
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
    r = await c.post("/oauth/consent", data={**form, "action": "allow"})
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    async with h.client() as other:
        r = await other.get("/oauth/google/callback", params={"code": "c", "state": state})
        assert r.status_code == 400
    r = await c.get("/oauth/google/callback", params={"code": "c", "state": state})
    assert r.status_code == 302                        # the right browser still works


@run
async def test_two_tabs_at_once(h, c):
    client = await h.register(c)
    r1, _ = await h.authorize(c, client["client_id"])
    r2, _ = await h.authorize(c, client["client_id"])
    p1 = await c.get(r1.headers["location"])
    p2 = await c.get(r2.headers["location"])
    for page in (p1, p2):
        form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
        assert (await c.post("/oauth/consent", data={**form, "action": "allow"})).status_code == 303


def test_cookie_deletes_carry_secure_on_https():
    from starlette.responses import Response
    p, _ = build_auth(AuthConfig(base_url="https://sherlock.example.org", google_client_id="a",
                                 google_client_secret="b", signing_key_pem=KEY, store="memory"),
                      upstream=FakeGoogle())
    resp = Response()
    p._clear(resp, p._bind_name("s"), "lax")
    header = resp.headers["set-cookie"]
    assert header.startswith("__Host-") and "Secure" in header and "Path=/" in header


@run
async def test_deny_returns_access_denied(h, c):
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"])
    page = await c.get(r.headers["location"])
    assert "https://claude.ai" in page.headers["content-security-policy"]   # else Chrome blocks Deny's redirect
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
    r = await c.post("/oauth/consent", data={**form, "action": "deny"})
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT) and q["error"] == ["access_denied"]
    assert not h.google.started


@run
async def test_consent_page_escapes_client_name(h, c):
    client = await h.register(c, name="<script>alert(1)</script>")
    r, _ = await h.authorize(c, client["client_id"])
    page = await c.get(r.headers["location"])
    assert "<script>alert" not in page.text and "&lt;script&gt;" in page.text
    assert page.headers["x-frame-options"] == "DENY"


@run
async def test_wrong_resource_refused(h, c):
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"], resource="https://other.example/mcp")
    assert "invalid_target" in r.headers.get("location", r.text)


@run
async def test_code_works_once_and_needs_pkce(h, c):
    client = await h.register(c)
    code, verifier = await h.sign_in(c, client["client_id"])
    assert (await h.token(c, client["client_id"], code, "wrong-verifier")).json()["error"] == "invalid_grant"
    assert (await h.token(c, client["client_id"], code, verifier)).status_code == 200
    assert (await h.token(c, client["client_id"], code, verifier)).json()["error"] == "invalid_grant"


@run
async def test_code_bound_to_client(h, c):
    a = await h.register(c)
    b = await h.register(c)
    code, verifier = await h.sign_in(c, a["client_id"])
    assert (await h.token(c, b["client_id"], code, verifier)).json()["error"] == "invalid_grant"


# ---------------------------------------------------------------- refresh tokens and sign-out

@run
async def test_refresh_rotates_and_reuse_ends_session(h, c):
    client, tok = await h.full_login(c)
    cid = client["client_id"]
    r1 = await h.refresh(c, cid, tok["refresh_token"])
    assert r1.status_code == 200, r1.text
    new = r1.json()
    assert new["refresh_token"] != tok["refresh_token"]
    # Seconds later (a retry): refused, but the user stays signed in.
    assert (await h.refresh(c, cid, tok["refresh_token"])).json()["error"] == "invalid_grant"
    h.offset = 60
    # A minute later the old token comes back: someone copied it. Everything from this sign-in stops.
    assert (await h.refresh(c, cid, tok["refresh_token"])).json()["error"] == "invalid_grant"
    assert (await h.refresh(c, cid, new["refresh_token"])).json()["error"] == "invalid_grant"


@run
async def test_quick_retry_keeps_session(h, c):
    client, tok = await h.full_login(c)
    cid = client["client_id"]
    new = (await h.refresh(c, cid, tok["refresh_token"])).json()
    assert (await h.refresh(c, cid, tok["refresh_token"])).status_code == 400   # retry within grace
    assert (await h.refresh(c, cid, new["refresh_token"])).status_code == 200   # still signed in


@run
async def test_code_replay_ends_session(h, c):
    client = await h.register(c)
    code, verifier = await h.sign_in(c, client["client_id"])
    tok = (await h.token(c, client["client_id"], code, verifier)).json()
    h.offset = 60
    assert (await h.token(c, client["client_id"], code, verifier)).json()["error"] == "invalid_grant"
    assert (await h.refresh(c, client["client_id"], tok["refresh_token"])).json()["error"] == "invalid_grant"


@run
async def test_revoke_ends_session(h, c):
    client, tok = await h.full_login(c)
    # client_secret="": the SDK (2.3) requires the field even for public clients
    r = await c.post("/revoke", data={"token": tok["access_token"], "client_id": client["client_id"],
                                      "client_secret": ""})
    assert r.status_code == 200
    assert (await h.refresh(c, client["client_id"], tok["refresh_token"])).json()["error"] == "invalid_grant"


@run
async def test_session_has_fixed_lifetime(h, c):
    client, tok = await h.full_login(c)
    sid = jwt.decode(tok["access_token"], options={"verify_signature": False})["sid"]
    sess = await h.store.get(f"session:{sid}")
    sess["expires_at"] = time.time() - 1                # pretend 30 days passed
    await h.store.put(f"session:{sid}", sess, 60)
    assert (await h.refresh(c, client["client_id"], tok["refresh_token"])).json()["error"] == "invalid_grant"


# ---------------------------------------------------------------- forged and stale access tokens

@run
async def test_forged_tokens_rejected(h, c):
    _, tok = await h.full_login(c)
    good = tok["access_token"]
    claims = jwt.decode(good, options={"verify_signature": False})
    header = {k: v for k, v in jwt.get_unverified_header(good).items() if k != "alg"}
    other_key = serialization.load_pem_private_key(new_key().encode(), None)
    our_key = serialization.load_pem_private_key(KEY.encode(), None)
    forged = [
        jwt.encode({**claims, "sub": "asmith"}, other_key, "ES256", headers=header),     # wrong key
        jwt.encode({**claims, "aud": "https://other/mcp"}, our_key, "ES256", headers=header),
        jwt.encode({**claims, "iss": "https://other"}, our_key, "ES256", headers=header),
        jwt.encode({**claims, "exp": int(time.time()) - 5}, our_key, "ES256", headers=header),
        jwt.encode({**claims}, our_key, "ES256", headers={**header, "typ": "JWT"}),       # not an access token
        jwt.encode({**claims, "sub": "asmith"}, "secret", "HS256", headers=header),       # alg confusion
        good[:-4] + ("AAAA" if not good.endswith("AAAA") else "BBBB"),                    # tampered
    ]
    for t in forged:
        r = await call_tool(c, t, "describe_partitions", {})
        assert r.status_code == 401, t
    assert (await call_tool(c, good, "describe_partitions", {})).status_code == 200


def test_key_rotation_old_tokens_still_work():
    from sherlock_energy.auth.tokens import TokenSigner
    old, new = KEY, new_key()
    before = TokenSigner(old, issuer=BASE, audience=BASE + "/mcp")
    t, _ = before.issue(subject="jdoe", client_id="c", scopes=["sherlock.read"], session_id="s", ttl=60)
    during = TokenSigner(new, old, issuer=BASE, audience=BASE + "/mcp")
    after = TokenSigner(new, issuer=BASE, audience=BASE + "/mcp")
    assert during.verify(t)["sub"] == "jdoe"
    assert after.verify(t) is None


# ---------------------------------------------------------------- startup safety

def test_refuses_public_http_without_sign_in(monkeypatch):
    import sys
    from sherlock_energy import mcp_server
    monkeypatch.delenv("SHERLOCK_AUTH_BASE_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["x", "--http", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit) as e:
        mcp_server.main()
    assert "Refusing" in str(e.value)


def test_config_requires_https():
    with pytest.raises(ValueError):
        AuthConfig(base_url="http://sherlock.example.org", google_client_id="a",
                   google_client_secret="b", signing_key_pem=KEY)


# ---------------------------------------------------------------- /cli personal tokens (Sherlock)

async def cli_token(h, c) -> str:
    """Browser flow on /cli; returns the shk_ token shown on the final page."""
    r = await c.get("/cli")
    assert r.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    r = await c.post("/cli", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"].startswith("https://accounts.google.com")
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = await c.get("/oauth/google/callback", params={"code": "google-code", "state": state})
    assert r.status_code == 200, r.text
    assert "claude mcp add --transport http --scope user sherlock-energy " + BASE + "/mcp" in r.text
    return re.search(r"Bearer (shk_[\w-]+)", r.text).group(1)


@run
async def test_cli_token_works_as_bearer(h, c):
    tok = await cli_token(h, c)
    d = tool_result(await call_tool(c, tok, "check_job", {"job_id": "4417"}))
    assert "error" not in d, d                         # jdoe's own job
    d = tool_result(await call_tool(c, tok, "check_job", {"job_id": "5001"}))
    assert "error" in d
    assert not any(k.startswith("cli:") and tok in k for k in h.store._data)   # stored hashed


@run
async def test_cli_needs_csrf_cookie(h, c):
    r = await c.get("/cli")
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    c.cookies.clear()
    assert (await c.post("/cli", data={"csrf": csrf})).status_code == 403
    assert h.google.started == []


@run
async def test_cli_new_token_replaces_old(h, c):
    old = await cli_token(h, c)
    new = await cli_token(h, c)
    assert (await call_tool(c, old, "describe_partitions", {})).status_code == 401
    assert (await call_tool(c, new, "describe_partitions", {})).status_code == 200


@run
async def test_cli_token_expires(h, c):
    tok = await cli_token(h, c)
    h.offset += h.cfg.cli_token_ttl + 1
    assert (await call_tool(c, tok, "describe_partitions", {})).status_code == 401


@run
async def test_cli_revoke(h, c):
    tok = await cli_token(h, c)
    r = await c.post("/cli/revoke", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert (await call_tool(c, tok, "describe_partitions", {})).status_code == 401
    assert (await c.post("/cli/revoke", headers={"Authorization": f"Bearer {tok}"})).status_code == 404


@run
async def test_cli_rejects_gmail_and_fake_tokens(h, c):
    h.google.claims.update(email="someone@gmail.com", hd=None)
    r = await c.get("/cli")
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    r = await c.post("/cli", data={"csrf": csrf})
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = await c.get("/oauth/google/callback", params={"code": "g", "state": state})
    assert r.status_code == 403 and "shk_" not in r.text
    assert (await call_tool(c, "shk_made-up", "describe_partitions", {})).status_code == 401


# ---------------------------------------------------------------- Claude Code over SSH (loopback)

LOOPBACK = "http://localhost:53682/callback"


async def loopback_to_google(h, c, client_id, where=None) -> tuple[httpx.Response, str, str]:
    """Consent page for a loopback client, optionally answering "where"; returns
    (consent page, Google state, PKCE verifier)."""
    r, verifier = await h.authorize(c, client_id, redirect=LOOPBACK)
    page = await c.get(r.headers["location"])
    assert page.status_code == 200, page.text           # loopback: consent page every time
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
    data = {**form, "action": "allow", **({"where": where} if where else {})}
    r = await c.post("/oauth/consent", data=data)
    assert r.status_code == 303, r.text
    return page, parse_qs(urlparse(r.headers["location"]).query)["state"][0], verifier


@run
async def test_loopback_local_redirects_as_before(h, c):
    client = await h.register(c, redirect=LOOPBACK, name="Claude Code")
    page, state, verifier = await loopback_to_google(h, c, client["client_id"], where="local")
    assert 'name="where" value="remote"' in page.text and 'href="/cli"' in page.text
    r = await c.get("/oauth/google/callback", params={"code": "g", "state": state})
    assert r.status_code == 302 and r.headers["location"].startswith(LOOPBACK)
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    assert (await h.token(c, client["client_id"], code, verifier, redirect=LOOPBACK)).status_code == 200


@run
async def test_loopback_default_is_local(h, c):
    client = await h.register(c, redirect=LOOPBACK)
    _, state, _ = await loopback_to_google(h, c, client["client_id"])      # no answer sent
    r = await c.get("/oauth/google/callback", params={"code": "g", "state": state})
    assert r.status_code == 302 and r.headers["location"].startswith(LOOPBACK)


@run
async def test_loopback_remote_shows_url_to_paste(h, c):
    client = await h.register(c, redirect=LOOPBACK, name="Claude Code")
    _, state, verifier = await loopback_to_google(h, c, client["client_id"], where="remote")
    r = await c.get("/oauth/google/callback", params={"code": "g", "state": state})
    assert r.status_code == 200 and "Almost done" in r.text
    url = html_unescape(re.search(r'<pre id="url">([^<]+)</pre>', r.text).group(1))
    assert url.startswith(LOOPBACK)
    q = parse_qs(urlparse(url).query)
    assert q["state"] == ["client-state-1"]
    # the pasted URL's code works once, like a redirect's
    r2 = await h.token(c, client["client_id"], q["code"][0], verifier, redirect=LOOPBACK)
    assert r2.status_code == 200, r2.text
    assert (await h.token(c, client["client_id"], q["code"][0], verifier,
                          redirect=LOOPBACK)).status_code == 400
    # the page itself: not cached, no referrer, only its own nonce'd script runs
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    nonce = re.search(r"script-src 'nonce-([^']+)'", r.headers["content-security-policy"]).group(1)
    assert f'<script nonce="{nonce}">' in r.text and 'href="/cli"' in r.text


@run
async def test_loopback_remote_cancel_shows_error_url(h, c):
    client = await h.register(c, redirect=LOOPBACK)
    _, state, _ = await loopback_to_google(h, c, client["client_id"], where="remote")
    r = await c.get("/oauth/google/callback", params={"error": "access_denied", "state": state})
    assert r.status_code == 200 and "cancelled" in r.text
    assert "error=access_denied" in r.text and "code=" not in r.text


@run
async def test_loopback_always_asks_and_remembers_answer(h, c):
    client = await h.register(c, redirect=LOOPBACK)
    page, *_ = await loopback_to_google(h, c, client["client_id"], where="remote")
    assert 'value="local" checked' in page.text                # first time: this computer
    page, *_ = await loopback_to_google(h, c, client["client_id"], where="local")
    assert 'value="remote" checked' in page.text               # approved, still asked; last answer kept
    page, *_ = await loopback_to_google(h, c, client["client_id"])
    assert 'value="local" checked' in page.text


@run
async def test_web_clients_ignore_where(h, c):
    """claude.ai etc.: no question, and a forged where=remote changes nothing."""
    client = await h.register(c)
    r, _ = await h.authorize(c, client["client_id"])
    page = await c.get(r.headers["location"])
    assert 'name="where"' not in page.text and 'href="/cli"' not in page.text
    form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', page.text))
    r = await c.post("/oauth/consent", data={**form, "action": "allow", "where": "remote"})
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = await c.get("/oauth/google/callback", params={"code": "g", "state": state})
    assert r.status_code == 302 and r.headers["location"].startswith(REDIRECT)
