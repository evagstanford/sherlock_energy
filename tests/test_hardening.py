"""Rate limits on public sign-in endpoints, and the per-tool-call audit log."""

import io
import json
import time

import anyio
import httpx

from sherlock_energy import audit
from sherlock_energy.ratelimit import RateLimitMiddleware


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _get(app, path, xff=None):
    async def go():
        headers = {"x-forwarded-for": xff} if xff else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.post(path, headers=headers)
    return anyio.run(go)


def test_register_limited_per_ip():
    now = [0.0]
    app = RateLimitMiddleware(_ok_app, limits={"/register": (3, 60.0)}, xff_hops=1, clock=lambda: now[0])
    codes = [_get(app, "/register", "9.9.9.9, 1.1.1.1").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = _get(app, "/register", "1.1.1.1")
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert _get(app, "/register", "2.2.2.2").status_code == 200   # another address
    now[0] = 61.0
    assert _get(app, "/register", "1.1.1.1").status_code == 200   # window passed


def test_forged_leading_xff_entries_dont_help():
    app = RateLimitMiddleware(_ok_app, limits={"/token": (2, 60.0)}, xff_hops=1)
    codes = [_get(app, "/token", f"10.0.0.{i}, 1.1.1.1").status_code for i in range(3)]
    assert codes == [200, 200, 429]


def test_mcp_and_health_not_limited():
    app = RateLimitMiddleware(_ok_app, limits={"/register": (1, 60.0)}, xff_hops=1)
    assert all(_get(app, "/mcp", "1.1.1.1").status_code == 200 for _ in range(5))
    assert all(_get(app, "/health", "1.1.1.1").status_code == 200 for _ in range(5))


def test_audit_line_has_no_script_text():
    buf = io.StringIO()
    script = "#!/bin/bash\n#SBATCH --mem=500G\nsecret_project_name\n"
    result = {"findings": [{"code": "MEM_OVER_LIMIT"}], "energy_estimate": {"total_kwh": 1.5}}
    audit.tool_call("review_job_script", "jdoe", audit.script_fingerprint(script), result,
                    time.monotonic(), stream=buf)
    line = buf.getvalue()
    entry = json.loads(line)
    assert "secret_project_name" not in line
    assert entry["user"] == "jdoe" and entry["tool"] == "review_job_script"
    assert entry["finding_codes"] == ["MEM_OVER_LIMIT"] and entry["energy_kwh"] == 1.5
    assert entry["args"]["script_chars"] == len(script) and entry["ok"] is True


def test_audit_records_errors():
    buf = io.StringIO()
    audit.tool_call("check_job", "jdoe", {"job_id": "5001"}, {"error": "not your job"},
                    time.monotonic(), stream=buf)
    entry = json.loads(buf.getvalue())
    assert entry["ok"] is False and entry["severity"] == "WARNING" and "not your job" in entry["error"]


def test_tool_calls_are_audited(capsys, monkeypatch):
    monkeypatch.setenv("SHERLOCK_ENERGY_FAKE", "1")
    monkeypatch.setenv("SHERLOCK_ENERGY_USER", "jdoe")
    from sherlock_energy import mcp_server, tools
    r = mcp_server._audited("check_job", "jdoe", {"job_id": "4417"}, tools.check_job, "4417", "jdoe")
    assert "error" not in r
    entry = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert entry["event"] == "tool_call" and entry["args"] == {"job_id": "4417"}
