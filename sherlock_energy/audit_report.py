"""Audit sweep: who used the server, every call, every sign-in, anything suspicious.

Reads the structured audit entries (audit.py) from Cloud Logging with gcloud,
or from a file saved earlier, and prints a report.

  # last 30 days, from the audit bucket made by scripts/setup_audit.sh (kept 1 year)
  python -m sherlock_energy.audit_report --project $PROJECT_ID --days 30

  # every tool call as a CSV, for a spreadsheet or a records request
  python -m sherlock_energy.audit_report --project $PROJECT_ID --days 90 --calls-csv calls.csv

  # before setup_audit.sh has run: read Cloud Run's default bucket (30 days only)
  python -m sherlock_energy.audit_report --project $PROJECT_ID --bucket _Default

  # offline: a saved `gcloud logging read --format=json` dump
  python -m sherlock_energy.audit_report --file logs.json

Exit status is 2 when the Security section has findings, so a scheduled
sweep can alert on it.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

SIGN_IN_EVENTS = ("sign_in", "cli_token_issued")
# A user asking for this many jobs that aren't theirs in the period is worth a look.
DENIED_THRESHOLD = 10
IDENTITY_TOOLS = ("check_job", "list_my_jobs", "summarize_my_usage")


def gcloud_read(project: str, days: int, service: str, bucket: str | None, location: str) -> list[dict]:
    filt = (f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service}" '
            f'AND jsonPayload.event:*')
    cmd = ["gcloud", "logging", "read", filt, f"--project={project}", f"--freshness={days}d",
           "--format=json", "--order=asc"]
    if bucket and bucket != "_Default":
        cmd += [f"--bucket={bucket}", f"--location={location}", "--view=_AllLogs"]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return json.loads(out or "[]")


def normalise(raw) -> list[dict]:
    """gcloud entries ({timestamp, jsonPayload}) or bare audit lines -> flat dicts with 'ts'."""
    out = []
    for e in raw:
        p = e.get("jsonPayload", e)
        if not isinstance(p, dict) or "event" not in p:
            continue
        out.append({**p, "ts": e.get("timestamp") or e.get("receiveTimestamp") or p.get("ts")})
    return out


def _when(ts) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def summarise(entries: list[dict], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    calls = [e for e in entries if e["event"] == "tool_call"]
    by = collections.defaultdict(list)
    for e in entries:
        by[e["event"]].append(e)

    def active(days):
        cutoff = now - timedelta(days=days)
        return len({c["user"] for c in calls if c.get("user") and (_when(c["ts"]) or now) >= cutoff})

    per_user = collections.Counter(c["user"] for c in calls if c.get("user"))
    first_seen: dict[str, str] = {}
    for c in calls:
        if c.get("user") and c["user"] not in first_seen:
            first_seen[c["user"]] = c["ts"]

    signed_in = collections.Counter(e.get("user") for ev in SIGN_IN_EVENTS for e in by[ev])
    denied = collections.Counter(c.get("user") for c in calls if c.get("outcome") == "denied")

    # Each session belongs to one user. A session seen with two users, or calls
    # for an identity tool with no user, would mean identity isn't wired right.
    session_users = collections.defaultdict(set)
    for e in calls + by["sign_in"]:
        if e.get("session") and e.get("user"):
            session_users[e["session"]].add(e["user"])
    security = {
        "data_isolation": by["data_isolation"],
        "token_reuse": by["token_reuse"],
        "crashes": [c for c in calls if c.get("outcome") == "crash"],
        "heavy_denied": {u: n for u, n in denied.items() if n >= DENIED_THRESHOLD},
        "session_with_many_users": {s: sorted(u) for s, u in session_users.items() if len(u) > 1},
        "identity_call_without_user": [c for c in calls
                                       if c.get("tool") in IDENTITY_TOOLS and not c.get("user")],
    }
    return {
        "period": {"from": entries[0]["ts"] if entries else None,
                   "to": entries[-1]["ts"] if entries else None},
        "active_users": {"1d": active(1), "7d": active(7), "30d": active(30), "all": len(per_user)},
        "calls": len(calls),
        "calls_by_tool": dict(collections.Counter(c.get("tool") for c in calls).most_common()),
        "calls_by_outcome": dict(collections.Counter(c.get("outcome", "ok" if c.get("ok") else "error")
                                                     for c in calls).most_common()),
        "calls_by_user": dict(per_user.most_common()),
        "first_seen": first_seen,
        "sign_ins": {
            "oauth": len(by["sign_in"]), "cli_tokens": len(by["cli_token_issued"]),
            "users": len([u for u in signed_in if u]),
            "refused": collections.Counter(e.get("reason") for e in by["sign_in_refused"]).most_common(),
            "failed": len(by["sign_in_failed"]), "consent_denied": len(by["consent_denied"]),
            "sign_outs": len(by["sign_out"]), "cli_revoked": len(by["cli_token_revoked"]),
            "rate_limited": collections.Counter(e.get("ip") for e in by["rate_limited"]).most_common(10),
        },
        "denied_by_user": dict(denied.most_common()),
        "security": security,
        "security_findings": sum(len(v) for v in security.values()),
    }


def render(s: dict) -> str:
    L = []
    p = s["period"]
    L.append(f"Sherlock Energy audit sweep  {p['from'] or '-'}  to  {p['to'] or '-'}")
    L.append("")
    a = s["active_users"]
    L.append(f"ACTIVE USERS   last 24h {a['1d']}   7 days {a['7d']}   30 days {a['30d']}   "
             f"whole period {a['all']}")
    L.append("")
    L.append(f"TOOL CALLS     {s['calls']} total")
    for k, v in s["calls_by_tool"].items():
        L.append(f"  {k:<22}{v:>7}")
    L.append("  outcome: " + ", ".join(f"{k} {v}" for k, v in s["calls_by_outcome"].items()))
    L.append("  top users:")
    for u, n in list(s["calls_by_user"].items())[:15]:
        L.append(f"    {u:<20}{n:>7}   first seen {s['first_seen'].get(u, '-')}")
    L.append("")
    g = s["sign_ins"]
    L.append(f"SIGN-INS       {g['oauth']} OAuth sign-ins + {g['cli_tokens']} CLI tokens, "
             f"by {g['users']} users")
    L.append(f"  sign-outs {g['sign_outs']}, CLI tokens revoked {g['cli_revoked']}, "
             f"consent denied {g['consent_denied']}, Google failures {g['failed']}")
    for reason, n in g["refused"]:
        L.append(f"  refused x{n}: {reason}")
    for ip, n in g["rate_limited"]:
        L.append(f"  rate limited x{n}: {ip}")
    L.append("")
    L.append("ACCESS TO OTHER USERS' DATA")
    L.append("  Tools take no username; identity comes only from the verified token, and")
    L.append("  each lookup reads only that user's file. Denied lookups (job not theirs or")
    L.append("  doesn't exist) per user:")
    if s["denied_by_user"]:
        for u, n in list(s["denied_by_user"].items())[:15]:
            L.append(f"    {u:<20}{n:>5}" + ("   <-- review" if n >= DENIED_THRESHOLD else ""))
    else:
        L.append("    none")
    L.append("")
    sec = s["security"]
    L.append(f"SECURITY       {s['security_findings']} finding(s)")
    L.append(f"  other users' rows in a data file (data_isolation): {len(sec['data_isolation'])}")
    for e in sec["data_isolation"]:
        L.append(f"    {e['ts']}  {e.get('message')}")
    L.append(f"  copied token used again (token_reuse):            {len(sec['token_reuse'])}")
    for e in sec["token_reuse"]:
        L.append(f"    {e['ts']}  user={e.get('user')} {e.get('kind')}")
    L.append(f"  crashed tool calls:                               {len(sec['crashes'])}")
    for e in sec["crashes"][:10]:
        L.append(f"    {e['ts']}  {e.get('tool')} user={e.get('user')} {e.get('error')}")
    L.append(f"  users with {DENIED_THRESHOLD}+ denied lookups:                    {len(sec['heavy_denied'])}")
    L.append(f"  sessions seen with more than one user:            {len(sec['session_with_many_users'])}")
    for sid, users in sec["session_with_many_users"].items():
        L.append(f"    session {sid}: {', '.join(users)}")
    L.append(f"  per-user tool calls with no user:                 {len(sec['identity_call_without_user'])}")
    return "\n".join(L)


def write_calls_csv(entries: list[dict], path: str) -> int:
    cols = ["ts", "user", "tool", "outcome", "client", "via", "session", "args", "ms",
            "energy_kwh", "finding_codes", "error"]
    n = 0
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for e in entries:
            if e["event"] != "tool_call":
                continue
            row = dict(e)
            row["args"] = json.dumps(e.get("args") or {}, sort_keys=True)
            row["finding_codes"] = " ".join(e.get("finding_codes") or [])
            w.writerow(row)
            n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--project", help="Google Cloud project ID (reads with gcloud)")
    src.add_argument("--file", help="JSON from `gcloud logging read --format=json`, or audit lines")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--service", default="sherlock-energy")
    ap.add_argument("--bucket", default="sherlock-audit", help="log bucket (default: setup_audit.sh's)")
    ap.add_argument("--location", default="global")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    ap.add_argument("--calls-csv", help="also write every tool call to this CSV")
    a = ap.parse_args(argv)

    if a.file:
        with open(a.file) as fh:
            text = fh.read().strip()
        raw = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
    else:
        raw = gcloud_read(a.project, a.days, a.service, a.bucket, a.location)
    entries = normalise(raw)
    entries.sort(key=lambda e: str(e["ts"]))
    s = summarise(entries)
    print(json.dumps(s, indent=2, default=str) if a.json else render(s))
    if a.calls_csv:
        n = write_calls_csv(entries, a.calls_csv)
        print(f"\nwrote {n} tool calls to {a.calls_csv}", file=sys.stderr)
    return 2 if s["security_findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
