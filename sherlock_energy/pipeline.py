"""sacct -> CSV export -> comparison stats, in one command.

  python -m sherlock_energy.pipeline --out $OAK/.../sacct_energy.csv --days 30
  python -m sherlock_energy.pipeline --out export.csv --start 2026-10-01 --end 2026-11-01 --no-stats

Run it on Sherlock inside a Slurm job (examples/sacct_pipeline.sbatch), not on
a login node: a month of every user's jobs is a few million sacct rows.

Stages:
  1. extract    `sacct -a` (all users, with job steps, i.e. without -X) one UTC
                day at a time, so each call stays small for slurmdbd. A job is
                kept only in the day it ENDED, so long jobs that span several
                days appear once, and running jobs are left out.
  2. transform  Fold each job's step rows (.batch, .extern, .0 ...) into its
                main row: MaxRSS/AveRSS/MaxVMSize become the largest over steps,
                TRESUsageInAve keeps only gres/gpuutil (the largest), NSteps
                counts the steps. Output is one row per job, User first, which
                is what CSV mode (slurm._csv_user_rows) relies on. Times are UTC,
                written like the first export: "2026-09-09 10:49:16 UTC".
  3. stats      build_stats.build() on the new CSV -> <out>_stats.json.
  4. server     with --server-dir: server_data.build() -> one CSV per user,
                meta.json, stats.json and partitions.json (from sinfo), the
                folder the Cloud Run server reads (SHERLOCK_ENERGY_DATA_DIR).

The CSV holds every user's usernames and job names: keep it out of git
(.gitignore does) and readable only by your group (it's written with mode 640).
"""

from __future__ import annotations

import argparse
import csv
import itertools
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from . import build_stats, server_data, slurm

# Everything the first export had (minus its derived NGPUs column), plus the
# fields slurm.SACCT_FIELDS reads that it lacked. User must stay first.
EXPORT_FIELDS = [
    "User", "Group", "GID", "Account", "JobID", "JobIDRaw", "JobName", "Partition",
    "State", "ExitCode", "Timelimit", "NCPUS", "ReqMem", "NNodes",
    "Submit", "Eligible", "Start", "End", "Elapsed",
    "SystemCPU", "UserCPU", "TotalCPU", "NTasks", "CPUTimeRAW", "Suspended",
    "ReqTRES", "AllocTRES", "Constraints",
    "MaxRSS", "AveRSS", "AveVMSize", "MaxVMSize",
    "MaxDiskWrite", "MaxDiskRead", "AveDiskWrite", "AveDiskRead",
    "TRESUsageInAve", "NodeList", "ConsumedEnergyRaw",
]
OUTPUT_FIELDS = EXPORT_FIELDS + ["NSteps"]
_TIME_FIELDS = ("Submit", "Eligible", "Start", "End")
_MAX_OVER_STEPS = ("MaxRSS", "AveRSS", "MaxVMSize", "AveVMSize")


# ----------------------------------------------------------------- extract

def run_sacct(start: datetime, end: datetime, retries: int = 2) -> str:
    """Raw `sacct --parsable2` text for jobs active in [start, end), times in UTC."""
    cmd = ["sacct", "-a", "--parsable2", "--noheader", "--format=" + ",".join(EXPORT_FIELDS),
           "-S", start.strftime("%Y-%m-%dT%H:%M:%S"), "-E", end.strftime("%Y-%m-%dT%H:%M:%S")]
    env = {**os.environ, "TZ": "UTC", "SLURM_TIME_FORMAT": "standard"}
    for attempt in range(retries + 1):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, check=True,
                                  timeout=900, env=env).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            if attempt == retries:
                raise
            print(f"sacct failed for {start:%Y-%m-%d} ({e}); retrying in 60 s", file=sys.stderr)
            time.sleep(60)
    raise AssertionError("unreachable")


def parse_rows(text: str):
    """sacct --parsable2 lines -> dicts, one at a time. JobName may contain '|',
    so split from both ends around it."""
    name_at = EXPORT_FIELDS.index("JobName")
    tail = len(EXPORT_FIELDS) - name_at - 1
    for line in text.splitlines():
        if not line:
            continue
        values = line.split("|")
        if len(values) > len(EXPORT_FIELDS):            # '|' inside JobName
            values = values[:name_at] + ["|".join(values[name_at:len(values) - tail])] + values[-tail:]
        if len(values) == len(EXPORT_FIELDS):
            yield dict(zip(EXPORT_FIELDS, values))


# ----------------------------------------------------------------- transform

def _base_id(row: dict[str, str]) -> str:
    return row["JobID"].split(".")[0]


def _csv_time(text: str) -> str:
    """'2026-09-09T10:49:16' (UTC) -> '2026-09-09 10:49:16 UTC'; 'Unknown' etc. -> ''."""
    if len(text) < 19 or text[4] != "-":
        return ""
    return text.replace("T", " ") + " UTC"


def collapse(group: list[dict[str, str]]) -> dict[str, str] | None:
    """One job's main row + step rows -> one row. None if the main row is missing."""
    main = next((r for r in group if r["JobID"] == _base_id(group[0])), None)
    if main is None:
        return None
    steps = [r for r in group if r is not main]
    out = dict(main)
    for f in _MAX_OVER_STEPS:
        sized = [(slurm.parse_mem_mb(r[f]) or 0, r[f]) for r in [main, *steps] if r[f]]
        out[f] = max(sized)[1] if sized else ""
    util = [float(u) for r in [main, *steps]
            if (u := slurm.parse_tres(r["TRESUsageInAve"]).get("gres/gpuutil"))]
    out["TRESUsageInAve"] = f"gres/gpuutil={max(util):g}" if util else ""
    for f in _TIME_FIELDS:
        out[f] = _csv_time(out[f])
    out["NSteps"] = str(len(steps))
    return out


def jobs_ended_in(rows, start: datetime, end: datetime):
    """Collapsed rows for jobs whose End falls in [start, end). sacct prints each
    job's steps right after it, so consecutive rows are grouped."""
    lo, hi = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    group: list[dict[str, str]] = []
    for row in itertools.chain(rows, [None]):
        if group and (row is None or _base_id(row) != _base_id(group[0])):
            job = collapse(group)
            if job and job["End"] and lo <= job["End"].removesuffix(" UTC").replace(" ", "T") < hi:
                yield job
            group = []
        if row is not None:
            group.append(row)


# ----------------------------------------------------------------- pipeline

def export(out: str, start: datetime, end: datetime) -> tuple[int, int]:
    """Write one row per job that ended in [start, end) to out. Returns (jobs, users)."""
    tmp = out + ".partial"
    jobs, users = 0, set()
    old_umask = os.umask(0o027)
    try:
        with open(tmp, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=OUTPUT_FIELDS)
            w.writeheader()
            day = start
            while day < end:
                nxt = min(day + timedelta(days=1), end)
                n = 0
                for job in jobs_ended_in(parse_rows(run_sacct(day, nxt)), day, nxt):
                    w.writerow(job)
                    users.add(job["User"])
                    n += 1
                jobs += n
                print(f"{day:%Y-%m-%d}: {n:,} jobs", flush=True)
                day = nxt
    finally:
        os.umask(old_umask)
    os.replace(tmp, out)
    return jobs, len(users)


def _utc_date(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="CSV to write (stats go to <out>_stats.json)")
    ap.add_argument("--end", help="UTC date to stop before, YYYY-MM-DD (default: today)")
    ap.add_argument("--start", help="UTC date to start at, YYYY-MM-DD (default: --end minus --days)")
    ap.add_argument("--days", type=int, default=30, help="period length when --start is omitted (default 30)")
    ap.add_argument("--stats-days", type=int, help="period the comparison stats cover (default: the exported period)")
    ap.add_argument("--no-stats", action="store_true", help="only export the CSV")
    ap.add_argument("--server-dir", help="also write the server data folder here (see server_data.py)")
    a = ap.parse_args(argv)

    end = _utc_date(a.end) if a.end else datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = _utc_date(a.start) if a.start else end - timedelta(days=a.days)
    if start >= end:
        ap.error("--start must be before --end")
    # Default to what was exported: a 1-day test labeled "30 days" would make every
    # user's 30-day totals look 30x heavier than the rest of the cluster.
    stats_days = a.stats_days or (end - start).days

    jobs, users = export(a.out, start.replace(tzinfo=None), end.replace(tzinfo=None))
    print(f"wrote {a.out}: {jobs:,} jobs from {users} users, {start:%Y-%m-%d} to {end:%Y-%m-%d} (UTC)")
    stats = None
    if not a.no_stats:
        if rc := build_stats.main([a.out, "--days", str(stats_days)]):
            return rc
        stats = os.path.splitext(a.out)[0] + "_stats.json"
    if a.server_dir:
        server_data.main([a.out, "--out", a.server_dir] + (["--stats", stats] if stats else []))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
