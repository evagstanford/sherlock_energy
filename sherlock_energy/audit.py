"""One structured log line per tool call, for security review and impact measurement.

On Cloud Run, stderr goes to Cloud Logging; a JSON line with a "severity" key
becomes a structured entry you can filter on, e.g.
  jsonPayload.event="tool_call" AND jsonPayload.user="jdoe"

What is logged: who (SUNet ID from the verified token), which tool, the job ID
or day range asked for, success or the error message, finding codes (stable
names like MEM_OVER_REQUEST) and the energy figure returned.

What is NOT logged: pasted sbatch script text (only its length and a short
hash, so repeat submissions can be counted), job names, or any other user's
data. Retention follows the Cloud Logging bucket (_Default: 30 days).
"""

from __future__ import annotations

import hashlib
import json
import sys
import time

_ENERGY_KEYS = ("energy_kwh", "total_kwh")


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


def tool_call(tool: str, user: str | None, args: dict, result: dict, started: float,
              stream=None) -> None:
    entry = {
        "severity": "WARNING" if isinstance(result, dict) and "error" in result else "INFO",
        "event": "tool_call",
        "tool": tool,
        "user": user,
        "args": args,
        "ok": not (isinstance(result, dict) and "error" in result),
        "ms": round((time.monotonic() - started) * 1000),
    }
    if not entry["ok"]:
        entry["error"] = str(result.get("error"))[:300]
    codes = _codes(result)
    if codes:
        entry["finding_codes"] = codes
    kwh = _energy(result)
    if kwh is not None:
        entry["energy_kwh"] = kwh
    # stderr, never stdout: in stdio mode stdout is the MCP protocol channel.
    # Cloud Run sends stderr to Cloud Logging and parses JSON lines there too.
    print(json.dumps(entry, default=str), file=stream or sys.stderr, flush=True)
