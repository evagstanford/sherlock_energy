"""Structured audit log: one JSON line per tool call and per sign-in event.

On Cloud Run, stderr goes to Cloud Logging; a JSON line with a "severity" key
becomes a structured entry you can filter on, e.g.
  jsonPayload.event="tool_call" AND jsonPayload.user="jdoe"
scripts/setup_audit.sh keeps these entries for a year, counts them as metrics,
and builds the dashboard; audit_report.py sweeps them from a terminal.

Events (jsonPayload.event):
  tool_call          every tool call, including ones that fail or crash
  sign_in            Google sign-in finished, session started
  sign_in_refused    not a Stanford / SUNet ID account
  sign_in_failed     Google unreachable or refused our client secret
  consent_denied     the user clicked Deny on the consent page
  sign_out           a session was revoked by its client
  token_reuse        a used code or refresh token came back: session ended (possible theft)
  cli_token_issued   personal token from /cli (replaced_old: an earlier one was cancelled)
  cli_token_revoked  personal token cancelled via /cli/revoke
  rate_limited       too many requests from one IP to a public sign-in endpoint
  data_isolation     a user's data file held another user's rows (rows were dropped,
                     never returned); means the nightly export is wrong

tool_call outcome:
  ok       answered
  denied   asked for a job that isn't theirs (or doesn't exist; the user sees the same message)
  error    bad input, e.g. an invalid job ID
  crash    unexpected exception (logged, then re-raised)

What is logged: who (SUNet ID from the verified token), the client app and
session it came through, which tool, the job ID or day range asked for, the
outcome, finding codes (stable names like MEM_OVER_REQUEST) and the energy
figure returned.

What is NOT logged: pasted sbatch script text (only its length and a short
hash, so repeat submissions can be counted), job names, tokens, or any other
user's data.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time

_ENERGY_KEYS = ("energy_kwh", "total_kwh")

_SEVERITY = {"ok": "INFO", "denied": "WARNING", "error": "WARNING", "crash": "ERROR"}


def emit(event: str, severity: str = "INFO", message: str | None = None, stream=None, **fields) -> dict:
    """Write one structured audit entry. `message` is the summary Cloud Logging shows."""
    entry = {"severity": severity, "event": event, **fields}
    if message:
        entry["message"] = message
    # stderr, never stdout: in stdio mode stdout is the MCP protocol channel.
    # Cloud Run sends stderr to Cloud Logging and parses JSON lines there too.
    print(json.dumps(entry, default=str), file=stream or sys.stderr, flush=True)
    return entry


def _energy(result: dict) -> float | None:
    if not isinstance(result, dict):
        return None
    for k in _ENERGY_KEYS:
        if isinstance(result.get(k), (int, float)):
            return result[k]
    est = result.get("energy_estimate")
    if isinstance(est, dict) and isinstance(est.get("total_kwh"), (int, float)):
        return est["total_kwh"]
    energy = result.get("energy")
    if isinstance(energy, dict):
        for k in _ENERGY_KEYS:
            if isinstance(energy.get(k), (int, float)):
                return energy[k]
    return None


def _codes(result: dict) -> list[str]:
    if not isinstance(result, dict):
        return []
    out = []
    for key in ("findings", "issues"):
        for f in result.get(key) or []:
            if isinstance(f, dict) and f.get("code"):
                out.append(str(f["code"]))
    return out


def script_fingerprint(script: str) -> dict:
    return {"script_chars": len(script or ""),
            "script_sha256_12": hashlib.sha256((script or "").encode()).hexdigest()[:12]}


def tool_call(tool: str, user: str | None, args: dict, result: dict | None, started: float,
              stream=None, outcome: str | None = None, auth: dict | None = None) -> dict:
    if outcome is None:
        outcome = "error" if isinstance(result, dict) and "error" in result else "ok"
    fields = {
        "tool": tool,
        "user": user,
        **(auth or {}),
        "args": args,
        "outcome": outcome,
        "ok": outcome == "ok",
        "ms": round((time.monotonic() - started) * 1000),
    }
    if outcome != "ok" and isinstance(result, dict) and "error" in result:
        fields["error"] = str(result.get("error"))[:300]
    codes = _codes(result)
    if codes:
        fields["finding_codes"] = codes
    kwh = _energy(result)
    if kwh is not None:
        fields["energy_kwh"] = kwh
    return emit("tool_call", _SEVERITY.get(outcome, "WARNING"),
                f"{tool} user={user} {outcome}", stream=stream, **fields)
