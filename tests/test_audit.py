"""The audit trail: every call and sign-in leaves one structured entry, and the
sweep (audit_report.py) turns them into active users, a call log and security findings."""

import csv
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import anyio
import pytest

from sherlock_energy import audit, audit_report, mcp_server, sample_data, server_data, slurm, tools
from test_auth import Harness, call_tool, cli_token, tool_result


def events(capsys) -> list[dict]:
    out = []
    for line in capsys.readouterr().err.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and "event" in e:
            out.append(e)
    return out


def in_app(coro_fn):
    async def main():
        h = Harness()
        async with h.app.router.lifespan_context(h.app):
            async with h.client() as c:
                await coro_fn(h, c)
    anyio.run(main)


# ---------------------------------------------------------------- tool calls

def test_outcomes_ok_denied_error(capsys):
    mcp_server._audited("check_job", "jdoe", {"job_id": "4417"}, tools.check_job, "4417", "jdoe")
    mcp_server._audited("check_job", "jdoe", {"job_id": "5001"}, tools.check_job, "5001", "jdoe")
    mcp_server._audited("check_job", "jdoe", {"job_id": "x"}, tools.check_job, "not-a-job", "jdoe")
    got = [(e["outcome"], e["severity"], e["ok"]) for e in events(capsys)]
    assert got == [("ok", "INFO", True), ("denied", "WARNING", False), ("error", "WARNING", False)]


def test_crash_is_logged_then_raised(capsys):
    def boom():
        raise RuntimeError("disk gone")
    with pytest.raises(RuntimeError):
        mcp_server._audited("list_my_jobs", "jdoe", {}, boom)
    (e,) = events(capsys)
    assert e["outcome"] == "crash" and e["severity"] == "ERROR" and "disk gone" in e["error"]


def test_signed_in_calls_carry_user_client_and_session(capsys):
    async def go(h, c):
        client, tok = await h.full_login(c)
        tool_result(await call_tool(c, tok["access_token"], "describe_partitions", {}))
        tool_result(await call_tool(c, tok["access_token"], "check_job", {"job_id": "5001"}))
        return client
    in_app(go)
    evs = events(capsys)
    (sign_in,) = [e for e in evs if e["event"] == "sign_in"]
    assert sign_in["user"] == "jdoe" and sign_in["via"] == "oauth" and sign_in["google_sub"]
    assert sign_in["message"].startswith("sign-in ok user=jdoe")       # DEPLOY.md searches for this
    calls = [e for e in evs if e["event"] == "tool_call"]
    assert [c["tool"] for c in calls] == ["describe_partitions", "check_job"]
    for c in calls:   # describe_partitions included, so it counts towards active users
        assert c["user"] == "jdoe" and c["session"] == sign_in["session"] and c["client"] == sign_in["client"]
    assert calls[1]["outcome"] == "denied"


def test_cli_token_events(capsys):
    async def go(h, c):
        tok = await cli_token(h, c)
        tool_result(await call_tool(c, tok, "list_my_jobs", {}))
        await cli_token(h, c)                                          # replaces the first
        await c.post("/cli/revoke", headers={"Authorization": f"Bearer {tok}"})
    in_app(go)
    evs = events(capsys)
    issued = [e for e in evs if e["event"] == "cli_token_issued"]
    assert [e["replaced_old"] for e in issued] == [False, True]
    (call,) = [e for e in evs if e["event"] == "tool_call"]
    assert call["via"] == "cli" and call["user"] == "jdoe"
    assert not any("shk_" in json.dumps(e) for e in evs)               # tokens never logged


def test_refused_reuse_and_sign_out_events(capsys):
    async def go(h, c):
        h.google.claims.update(email="someone@gmail.com", hd=None)
        client = await h.register(c)
        r, _ = await h.authorize(c, client["client_id"])
        r = await c.get(r.headers["location"])
        form = dict(re.findall(r'name="(login|csrf)" value="([^"]+)"', r.text))
        r = await c.post("/oauth/consent", data={**form, "action": "allow"})
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        await c.get("/oauth/google/callback", params={"code": "g", "state": state})

        h.google.claims.update(email="jdoe@stanford.edu", hd="stanford.edu")
        client2, tok2 = await h.full_login(c)
        await c.post("/revoke", data={"token": tok2["access_token"], "client_id": client2["client_id"],
                                      "client_secret": ""})
        client, tok = await h.full_login(c)
        await h.refresh(c, client["client_id"], tok["refresh_token"])
        h.offset = 60
        await h.refresh(c, client["client_id"], tok["refresh_token"])   # copied token comes back
    in_app(go)
    names = [e["event"] for e in events(capsys)]
    assert "sign_in_refused" in names and "token_reuse" in names and "sign_out" in names


# ---------------------------------------------------------------- data isolation

def test_foreign_rows_dropped_and_flagged(tmp_path, capsys):
    rows = []
    for line in sample_data.SACCT_LINES.splitlines():
        r = dict(zip(slurm.SACCT_FIELDS, line.split("|")))
        if r["JobID"].split(".")[0] in ("4417", "5001"):
            r["User"] = r["User"] or ("asmith" if r["JobID"].startswith("5001") else "jdoe")
            r["JobIDRaw"] = r["JobID"]
            rows.append(r)
    path = tmp_path / "jdoe.csv"
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=server_data.SERVER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    jobs, _ = slurm._data_user_jobs(str(path), 1.0, "jdoe")
    assert {j.user for j in jobs} == {"jdoe"}
    (e,) = events(capsys)
    assert e["event"] == "data_isolation" and e["severity"] == "CRITICAL" and e["foreign_rows"] >= 1


# ---------------------------------------------------------------- the sweep

def _entry(ts, **p):
    return {"timestamp": ts, "jsonPayload": p}


def test_sweep_counts_active_users_and_flags_security():
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    raw = [
        _entry("2026-11-01T10:00:00Z", event="sign_in", user="old", session="s0"),
        _entry("2026-11-01T10:01:00Z", event="tool_call", tool="check_job", user="old", outcome="ok", session="s0"),
        _entry("2026-11-25T10:00:00Z", event="sign_in", user="jdoe", session="s1"),
        _entry("2026-11-25T10:01:00Z", event="tool_call", tool="list_my_jobs", user="jdoe", outcome="ok", session="s1"),
        _entry("2026-11-28T09:00:00Z", event="tool_call", tool="check_job", user="amy", outcome="ok", session="s2"),
        _entry("2026-11-28T09:05:00Z", event="tool_call", tool="check_job", user="jdoe", outcome="ok", session="s2"),
        _entry("2026-11-28T09:06:00Z", event="sign_in_refused", reason="Please sign in with your @stanford.edu account"),
        _entry("2026-11-28T09:07:00Z", event="token_reuse", user="jdoe", kind="refresh token", session="s1"),
        {"timestamp": "2026-11-28T09:08:00Z", "textPayload": "INFO uvicorn started"},
    ] + [_entry(f"2026-11-28T10:{i:02d}:00Z", event="tool_call", tool="check_job", user="eve",
                outcome="denied") for i in range(12)]
    s = audit_report.summarise(audit_report.normalise(raw), now=now)
    assert s["active_users"] == {"1d": 3, "7d": 3, "30d": 4, "all": 4}
    assert s["calls"] == 16 and s["calls_by_outcome"]["denied"] == 12
    assert s["sign_ins"]["oauth"] == 2 and s["sign_ins"]["refused"][0][1] == 1
    sec = s["security"]
    assert sec["heavy_denied"] == {"eve": 12}
    assert sec["session_with_many_users"] == {"s2": ["amy", "jdoe"]}
    assert len(sec["token_reuse"]) == 1
    text = audit_report.render(s)
    assert "ACTIVE USERS" in text and "<-- review" in text


def test_sweep_reads_file_and_writes_call_csv(tmp_path, capsys):
    lines = tmp_path / "audit.jsonl"
    with open(lines, "w") as fh:
        audit.tool_call("check_job", "jdoe", {"job_id": "4417"}, {"energy": {"total_kwh": 2.5}}, 0.0, stream=fh)
        audit.emit("sign_in", user="jdoe", stream=fh)
    out = tmp_path / "calls.csv"
    assert audit_report.main(["--file", str(lines), "--calls-csv", str(out)]) == 0
    (row,) = list(csv.DictReader(open(out)))
    assert row["user"] == "jdoe" and row["tool"] == "check_job" and row["energy_kwh"] == "2.5"
    assert json.loads(row["args"]) == {"job_id": "4417"}


def test_sweep_counts_rejected_mcp_requests():
    """/mcp requests Cloud Run answered with an error (bad or expired token) are
    reported, but aren't security findings: 401s are routine token refreshes."""
    raw = [_entry("2026-11-28T09:00:00Z", event="tool_call", tool="check_job", user="jdoe", outcome="ok")] + [
        {"timestamp": f"2026-11-28T09:0{i}:00Z",
         "httpRequest": {"status": 401 if i < 3 else 403, "remoteIp": "203.0.113.7",
                         "requestUrl": "https://example.org/mcp"}} for i in range(4)]
    s = audit_report.summarise(audit_report.normalise(raw))
    assert s["calls"] == 1
    assert s["rejected_requests"] == {"total": 4, "by_status": {401: 3, 403: 1}, "by_ip": [("203.0.113.7", 4)]}
    assert s["security_findings"] == 0
    assert "REJECTED /mcp REQUESTS   4" in audit_report.render(s)


def test_sweep_explains_gcloud_failure(monkeypatch, capsys):
    """A failed gcloud read prints gcloud's own message and a hint, not a traceback."""
    import subprocess

    def fail(cmd, **kw):
        raise subprocess.CalledProcessError(
            1, cmd, stderr="ERROR: There was a problem refreshing your current auth tokens. "
                           "Please run:\n\n  $ gcloud auth login")
    monkeypatch.setattr(audit_report.subprocess, "run", fail)
    assert audit_report.main(["--project", "my-project"]) == 1
    err = capsys.readouterr().err
    assert "refreshing your current auth tokens" in err and "Sign in again: gcloud auth login" in err

    def missing(cmd, **kw):
        raise FileNotFoundError("gcloud")
    monkeypatch.setattr(audit_report.subprocess, "run", missing)
    assert audit_report.main(["--project", "my-project"]) == 1
    assert "gcloud isn't installed" in capsys.readouterr().err
