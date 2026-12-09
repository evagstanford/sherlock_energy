"""Read job and partition data from Slurm (or from sample data in fake mode).

Only READ commands are used (sacct, sinfo). Nothing here submits,
cancels or changes jobs.



two subprocess.run calls, run Slurm's own CLI tools, same you'd type in a terminal on Sherlock
"""

from __future__ import annotations

import csv
import functools
import getpass
import os
import pwd
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import sample_data

SACCT_FIELDS = [
    "JobID", "JobName", "User", "Partition", "State", "ExitCode",
    "Submit", "Start", "End", "Elapsed", "Timelimit",
    "NNodes", "NCPUS", "ReqMem", "MaxRSS", "TotalCPU",
    "AllocTRES", "ConsumedEnergyRaw", "TRESUsageInAve", "NodeList",
]

JOB_ID_RE = re.compile(r"^\d+(_\d+)?$")  # plain job or array task, e.g. 4417 or 4417_3


def fake_mode() -> bool:
    return os.environ.get("SHERLOCK_ENERGY_FAKE") == "1"


def csv_path() -> str | None:
    """Path of an exported sacct CSV to read instead of running sacct (CSV mode)."""
    return os.environ.get("SHERLOCK_ENERGY_CSV") or None


def data_dir() -> str | None:
    """Folder made by server_data.py (one CSV per user + meta.json): data-dir mode.
    This is what the Cloud Run server uses, from a mounted Cloud Storage bucket."""
    return os.environ.get("SHERLOCK_ENERGY_DATA_DIR") or None


def current_user() -> str:
    """Who is asking.

    CLI on Sherlock: the Unix account this process runs as, from the OS.
    Not from environment variables: anyone can set SHERLOCK_ENERGY_USER or
    USER (which getpass.getuser() reads first) to pass the own-jobs check.
    Fake mode and CSV mode may override it: fake mode only shows sample data,
    and whoever has the CSV file can already read every row in it (same for
    a local data dir).
    Remote MCP server: NOT used. With sign-in on, mcp_server.signed_in_user()
    takes the SUNet ID from the verified access token instead (see auth/).
    Never trust a username the AI or user types.
    """
    if fake_mode() or csv_path() or data_dir():
        return os.environ.get("SHERLOCK_ENERGY_USER") or getpass.getuser()
    return pwd.getpwuid(os.getuid()).pw_name


# ----------------------------------------------------------------- parsing

def parse_duration_min(text: str | None) -> float | None:
    """Slurm time strings -> minutes. Covers sacct output and sbatch --time:
    '1-02:03:04', '2-12' (days-hours), '1-06:30', '05:52:10', '12:34.567' (MM:SS), '30' (minutes).
    """
    if not text or text in ("UNLIMITED", "Partition_Limit", "INVALID"):
        return None
    text = text.strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
        parts = [float(p) for p in text.split(":")] + [0, 0]
        h, m, s = parts[:3]                      # D-H, D-H:M, D-H:M:S
    else:
        parts = [float(p) for p in text.split(":")]
        if len(parts) == 3:
            h, m, s = parts                      # H:M:S
        elif len(parts) == 2:
            h, (m, s) = 0, parts                 # M:S
        else:
            h, m, s = 0, parts[0], 0             # M
    return days * 1440 + h * 60 + m + s / 60


_MEM_UNITS = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}


def parse_mem_mb(text: str | None, ncpus: int = 1, nnodes: int = 1) -> float | None:
    """'128G', '15728640K', '4000Mc' (per CPU), '4000Mn' (per node) -> total MB."""
    if not text:
        return None
    m = re.fullmatch(r"([\d.]+)([KMGT]?)([cn]?)", text.strip())
    if not m:
        return None
    value = float(m.group(1)) * _MEM_UNITS.get(m.group(2) or "M", 1)
    if m.group(3) == "c":
        value *= ncpus
    elif m.group(3) == "n":
        value *= nnodes
    return value


def parse_tres(text: str | None) -> dict[str, str]:
    """'cpu=8,gres/gpu:a100=4,mem=128G' -> {'cpu': '8', 'gres/gpu:a100': '4', ...}"""
    out: dict[str, str] = {}
    for item in (text or "").split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
    return out


# ----------------------------------------------------------------- job model

@dataclass
class Job:
    job_id: str
    name: str
    user: str
    partition: str
    state: str
    exit_code: str
    submit: str
    start: str
    end: str
    elapsed_min: float | None
    timelimit_min: float | None
    nnodes: int
    ncpus: int
    req_mem_mb: float | None
    max_rss_mb: float | None
    total_cpu_min: float | None
    ngpus: int
    gpu_model: str | None
    gpu_util_pct: float | None        # None = Sherlock doesn't record it (ask SRCC)
    measured_energy_j: float | None   # None/0 = energy accounting not enabled
    node_list: str = ""               # e.g. "sh03-01n[01-04]"; for pro-rating measured energy
    steps: list[str] = field(default_factory=list)

    # Derived numbers -------------------------------------------------
    @property
    def cpu_efficiency(self) -> float | None:
        if not (self.total_cpu_min and self.elapsed_min and self.ncpus):
            return None
        return min(1.0, self.total_cpu_min / (self.elapsed_min * self.ncpus))

    @property
    def mem_efficiency(self) -> float | None:
        if not (self.max_rss_mb and self.req_mem_mb):
            return None
        return min(1.0, self.max_rss_mb / self.req_mem_mb)

    @property
    def time_efficiency(self) -> float | None:
        if not (self.elapsed_min and self.timelimit_min):
            return None
        return min(1.0, self.elapsed_min / self.timelimit_min)


def _rows(text: str) -> list[dict[str, str]]:
    rows = []
    for line in text.strip().splitlines():
        values = line.split("|")
        if len(values) >= len(SACCT_FIELDS):
            rows.append(dict(zip(SACCT_FIELDS, values)))
    return rows


def _build_jobs(rows: list[dict[str, str]]) -> list[Job]:
    """Combine each job's main line with its step lines (.batch, .extern, .0 ...)."""
    groups: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        groups.setdefault(r["JobID"].split(".")[0], []).append(r)

    jobs = []
    for job_id, group in groups.items():
        main = next((r for r in group if r["JobID"] == job_id), None)
        if main is None:
            continue
        steps = [r for r in group if r is not main]
        ncpus = int(main["NCPUS"] or 0)
        nnodes = int(main["NNodes"] or 1)
        tres = parse_tres(main["AllocTRES"])

        gpu_model = None
        for k in tres:
            if k.startswith("gres/gpu:"):
                gpu_model = k.split(":", 1)[1]
        ngpus = int(tres.get("gres/gpu", 0) or 0)

        # Peak memory: the largest MaxRSS over all steps (MaxRSS is per task;
        # for multi-node jobs this underestimates total use. Good enough to start.)
        # The main row counts too: pipeline.py exports fold the steps into it.
        rss = [parse_mem_mb(s["MaxRSS"]) for s in [main, *steps]]
        rss = [x for x in rss if x]
        max_rss = max(rss) if rss else None

        gpu_util = None
        for s in [main, *steps]:
            u = parse_tres(s["TRESUsageInAve"]).get("gres/gpuutil")
            if u:
                gpu_util = max(gpu_util or 0, float(u))

        energy = float(main["ConsumedEnergyRaw"]) if main["ConsumedEnergyRaw"] not in ("", "0") else None

        jobs.append(Job(
            job_id=job_id, name=main["JobName"], user=main["User"], partition=main["Partition"],
            state=main["State"].split()[0],  # "CANCELLED by 123" -> "CANCELLED"
            exit_code=main["ExitCode"], submit=main["Submit"], start=main["Start"], end=main["End"],
            elapsed_min=parse_duration_min(main["Elapsed"]),
            timelimit_min=parse_duration_min(main["Timelimit"]),
            nnodes=nnodes, ncpus=ncpus,
            req_mem_mb=parse_mem_mb(main["ReqMem"], ncpus, nnodes),
            max_rss_mb=max_rss,
            total_cpu_min=parse_duration_min(main["TotalCPU"]),
            ngpus=ngpus, gpu_model=gpu_model, gpu_util_pct=gpu_util,
            measured_energy_j=energy,
            node_list=main.get("NodeList", ""),
            steps=[s["JobID"] for s in steps],
        ))
    return jobs

# just runs it in the terminal for you
def _run_sacct(args: list[str]) -> str:
    if fake_mode():
        return sample_data.SACCT_LINES
    cmd = ["sacct", "--parsable2", "--noheader", "--format=" + ",".join(SACCT_FIELDS), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout


# ----------------------------------------------------------------- CSV mode
#
# Reads a comma-separated sacct export (one row per job, header row first,
# times like "2026-09-09 10:49:16 UTC") instead of running sacct. Turn it on
# with SHERLOCK_ENERGY_CSV=/path/to/export.csv. The file stays where it is and
# is never copied into the repo. Columns are matched by header name, so extra
# or reordered columns are fine.
#
# The first export has no job steps (made with `sacct -X`), so MaxRSS and
# TotalCPU are empty: memory and CPU efficiency show as "not recorded".
# Re-export without -X to get them.
#
# Files of ~1 GB are scanned line by line with a cheap text filter, so a
# lookup takes a second or two; results are cached for the process.

def _csv_time(text: str) -> str:
    """'2026-09-09 10:49:16 UTC' -> '2026-09-09T10:49:16', like sacct prints."""
    return text.removesuffix(" UTC").replace(" ", "T")


def _csv_to_sacct(row: dict[str, str]) -> dict[str, str]:
    """A CSV row with the keys _build_jobs expects (missing columns -> empty)."""
    out = {f: row.get(f, "") or "" for f in SACCT_FIELDS}
    for f in ("Submit", "Start", "End"):
        out[f] = _csv_time(out[f])
    return out


def csv_jobs(rows) -> list[Job]:
    """Jobs from raw CSV rows (dicts keyed by header name)."""
    return _build_jobs([_csv_to_sacct(r) for r in rows])


def _csv_scan(path: str, keep) -> list[dict[str, str]]:
    """Rows whose raw line passes keep(line), parsed with the file's header."""
    with open(path, newline="") as fh:
        header = next(csv.reader([fh.readline()]))
        return [dict(zip(header, next(csv.reader([line])))) for line in fh if keep(line)]


@functools.lru_cache(maxsize=32)
def _csv_user_rows(path: str, mtime: float, user: str) -> list[dict[str, str]]:
    prefix = user + ","                                   # User is the first column
    return [r for r in _csv_scan(path, lambda line: line.startswith(prefix)) if r["User"] == user]


@functools.lru_cache(maxsize=4)
def csv_data_end(path: str, mtime: float = 0) -> datetime:
    """Latest End time in the export. 'Last 7 days' counts back from here, not
    from today, so an export from a few weeks ago still has a 'last week'.
    End, not Submit, because pipeline.py picks jobs by when they ended."""
    with open(path, newline="") as fh:
        col = next(csv.reader([fh.readline()])).index("End")
        latest = ""
        for line in fh:
            # A plain split is fast; fall back to the csv parser when an earlier
            # column has a quoted comma (e.g. Partition "serc,owners").
            value = line.split(",", col + 1)[col] if '"' not in line else next(csv.reader([line]))[col]
            if value[:1].isdigit():                       # skip "Unknown" (still running)
                latest = max(latest, value)
    return datetime.fromisoformat(_csv_time(latest))


def in_period(job: Job, cutoff: str) -> bool:
    """Job ended at or after cutoff. Jobs with no end time yet count as current."""
    return not job.end[:1].isdigit() or job.end >= cutoff


def _csv_fetch_job(path: str, job_id: str) -> Job | None:
    needle = f",{job_id},"
    rows = [r for r in _csv_scan(path, lambda line: needle in line)
            if job_id in (r.get("JobID"), r.get("JobIDRaw"))]
    return next(iter(csv_jobs(rows)), None)


def _csv_fetch_user_jobs(path: str, user: str, days: int) -> list[Job]:
    mtime = os.path.getmtime(path)
    cutoff = (csv_data_end(path, mtime) - timedelta(days=days)).isoformat()
    return [j for j in csv_jobs(_csv_user_rows(path, mtime, user)) if in_period(j, cutoff)]


# ----------------------------------------------------------------- data-dir mode
#
# SHERLOCK_ENERGY_DATA_DIR points at the folder server_data.py writes: one CSV
# per user (users/<user>.csv) plus meta.json. On Cloud Run it's a read-only
# Cloud Storage mount refreshed by the nightly pipeline on Sherlock. Only the
# asking user's file is ever opened, so job lookups need the user.

@functools.lru_cache(maxsize=4)
def _data_meta(path: str, mtime: float) -> dict:
    import json
    with open(path) as fh:
        return json.load(fh)


def data_meta() -> dict:
    """meta.json of the data dir: data_end, data_start, generated, jobs, users."""
    path = os.path.join(data_dir(), "meta.json")
    return _data_meta(path, os.path.getmtime(path))


def _data_end() -> datetime:
    return datetime.fromisoformat(data_meta()["data_end"])


@functools.lru_cache(maxsize=16)
def _data_user_jobs(path: str, mtime: float, user: str) -> tuple[tuple[Job, ...], dict[str, str]]:
    """All jobs in one user's file, parsed once per upload, plus JobIDRaw -> JobID
    (array task 42628253_6 is also job 42628301). Rows are dropped after parsing:
    a heavy user's month can be 100k+ jobs, and Cloud Run memory is small."""
    raw_ids: dict[str, str] = {}
    foreign = 0

    def rows(fh):
        nonlocal foreign
        for r in csv.DictReader(fh):
            if r.get("User") != user:   # never returned; a non-zero count means the export is wrong
                foreign += 1
                continue
            if r.get("JobIDRaw") and r["JobIDRaw"] != r["JobID"]:
                raw_ids[r["JobIDRaw"]] = r["JobID"].split(".")[0]
            yield r

    with open(path, newline="") as fh:
        jobs = tuple(csv_jobs(rows(fh)))
    if foreign:
        from . import audit
        audit.emit("data_isolation", "CRITICAL",
                   f"{foreign} rows of other users in {os.path.basename(path)}; dropped, not returned",
                   user=user, foreign_rows=foreign, file=os.path.basename(path))
    return jobs, raw_ids


def _data_jobs(user: str) -> tuple[tuple[Job, ...], dict[str, str]]:
    from .server_data import user_file
    path = user_file(data_dir(), user)
    if path is None:
        return (), {}
    try:
        mtime = os.path.getmtime(path)
    except FileNotFoundError:          # no finished jobs in the exported period
        return (), {}
    return _data_user_jobs(path, mtime, user)


def _data_fetch_job(job_id: str, user: str | None) -> Job | None:
    if not user:                       # never search every user's files
        return None
    jobs, raw_ids = _data_jobs(user)
    job_id = raw_ids.get(job_id, job_id)
    return next((j for j in jobs if j.job_id == job_id), None)


def _data_fetch_user_jobs(user: str, days: int) -> list[Job]:
    cutoff = (_data_end() - timedelta(days=days)).isoformat()
    return [j for j in _data_jobs(user)[0] if in_period(j, cutoff)]


# ----------------------------------------------------------------- public API
# other modules call these 3 functions (tools.py)
# only this part calls sacct/sinfo
# FUTURE: fetch_queue_status (squeue) for pending jobs and fetch_live_usage
# (sstat) for running ones; see "Planned tools" in mcp_server.py.

def fetch_job(job_id: str, user: str | None = None) -> Job | None:
    """One job. Pass user (the asking user) so data-dir mode can look in their file
    only; callers must still check job.user (tools._load_own_job does)."""
    if not JOB_ID_RE.match(str(job_id)):
        raise ValueError(f"Not a valid Slurm job ID: {job_id!r}")
    if csv_path():
        return _csv_fetch_job(csv_path(), str(job_id))
    if data_dir():
        return _data_fetch_job(str(job_id), user)
    jobs = _build_jobs(_rows(_run_sacct(["-j", str(job_id)])))
    return next((j for j in jobs if j.job_id == str(job_id)), None)


def _clamp_days(days: int) -> int:
    return max(1, min(int(days), 365 if (csv_path() or data_dir()) else 90))


def date_window(days: int) -> dict:
    """The dates fetch_user_jobs(user, days) covers, so answers can name them.
    With a CSV export the window ends at the export's newest job, not today:
    'this month' asked in November may really mean the last weeks of the export."""
    days = _clamp_days(days)
    if csv_path():
        end = csv_data_end(csv_path(), os.path.getmtime(csv_path()))
        basis = "newest job in the data export (not today)"
    elif data_dir():
        end = _data_end()
        basis = (f"newest finished job in the nightly export made {data_meta().get('generated')} "
                 "(jobs still running, and today's, aren't included yet)")
    else:
        end, basis = datetime.now(), "now"
    return {"from": (end - timedelta(days=days)).date().isoformat(),
            "to": end.date().isoformat(), "days": days, "counts_back_from": basis}


def fetch_user_jobs(user: str, days: int = 7) -> list[Job]:
    days = _clamp_days(days)
    if csv_path():
        return _csv_fetch_user_jobs(csv_path(), user, days)
    if data_dir():
        return _data_fetch_user_jobs(user, days)
    jobs = _build_jobs(_rows(_run_sacct(["-u", user, "-S", f"now-{days}days"])))
    return [j for j in jobs if j.user == user]   # fake mode returns everyone; filter here too


def fetch_partitions() -> dict[str, dict]:
    """Partition limits. Live mode parses `sinfo`; check the output on Sherlock.
    CSV mode has no sinfo, so it uses the example limits too. Data-dir mode reads
    the partitions.json the pipeline saved from sinfo, if there is one."""
    if data_dir() and not fake_mode():
        path = os.path.join(data_dir(), "partitions.json")
        if os.path.exists(path):
            import json
            with open(path) as fh:
                return json.load(fh)
    if fake_mode() or csv_path() or data_dir():
        return sample_data.PARTITIONS
    out = subprocess.run(
        ["sinfo", "--noheader", "--format=%R|%l|%m|%c|%G"],
        capture_output=True, text=True, check=True, timeout=30).stdout
    parts: dict[str, dict] = {}
    for line in out.strip().splitlines():
        name, tlimit, mem, cpus, gres = line.split("|")
        p = parts.setdefault(name, {"max_time_min": parse_duration_min(tlimit),
                                    "max_mem_mb_per_node": 0, "max_cpus_per_node": 0, "gpus": False})
        p["max_mem_mb_per_node"] = max(p["max_mem_mb_per_node"], int(re.sub(r"\D", "", mem) or 0))
        p["max_cpus_per_node"] = max(p["max_cpus_per_node"], int(re.sub(r"\D", "", cpus) or 0))
        p["gpus"] = p["gpus"] or "gpu" in gres
    if "owners" in parts:
        parts["owners"]["preemptible"] = True
    return parts
