"""Turn a sacct CSV export into the data folder the remote MCP server reads.

  python -m sherlock_energy.server_data export.csv --out server_data/
  python -m sherlock_energy.server_data export.csv --stats export_stats.json --out server_data/

pipeline.py runs this as its last stage, and examples/sacct_pipeline.sbatch
copies the folder to Cloud Storage, which Cloud Run mounts read-only. The
server then runs with SHERLOCK_ENERGY_DATA_DIR=<mount> (see slurm.py).

Layout:
  meta.json            data_end (newest job End, UTC), data_start, jobs, users, generated
  stats.json           the anonymized comparison file (build_stats.py), if given
  partitions.json      partition limits from `sinfo`, when run on Sherlock
  nodes.txt            node table from `sinfo` (cores, GPUs, GPU model), when run on
                       Sherlock; the server uses it to pro-rate measured energy (nodes.py)
  users/<user>.csv     one user's jobs, header first; only the columns the server
                       reads (SERVER_FIELDS), User first

Why one file per user: the server only ever opens the signed-in user's file,
so a lookup reads kilobytes instead of scanning a 1 GB export through the
bucket mount, and a bug in a query can't return someone else's rows. The
bucket still holds every user's jobs, so keep its access as tight as the CSV's.

Sherlock usernames are SUNet IDs, which is what the server's sign-in returns,
so users/<sunetid>.csv is the signed-in user's file.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import re
import shutil
import sys
from datetime import date

from . import nodes, slurm

# Usernames become file names: allow only what SUNet IDs and Unix accounts use.
USER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MAX_OPEN = 200            # file handles kept open while splitting
# Only the columns the server reads (slurm.SACCT_FIELDS) go to the bucket; the
# rest (Group, Account, disk I/O ...) stays on Sherlock. NodeList goes too: measured
# energy is per node, and the server needs it to pro-rate each job's share.
SERVER_FIELDS = ["User", "JobID", "JobIDRaw"] + [f for f in slurm.SACCT_FIELDS if f not in ("User", "JobID")]


def user_file(data_dir: str, user: str) -> str | None:
    """Path of user's file in data_dir, or None if the name isn't a safe username."""
    if not USER_RE.match(user or ""):
        return None
    return os.path.join(data_dir, "users", user + ".csv")


def _split_by_user(src: str, users_dir: str) -> tuple[int, int, int]:
    """Write each row of src to users_dir/<User>.csv. Returns (jobs, users, skipped)."""
    open_files: collections.OrderedDict[str, tuple] = collections.OrderedDict()
    seen: set[str] = set()
    jobs = skipped = 0
    with open(src, newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        col = header.index("User")
        keep = [header.index(f) for f in SERVER_FIELDS if f in header]
        out_header = [header[i] for i in keep]
        try:
            for row in reader:
                user = row[col] if len(row) > col else ""
                path = user_file(os.path.dirname(users_dir), user)
                if path is None:                        # step rows (blank User) or odd names
                    skipped += 1
                    continue
                if user not in open_files:
                    if len(open_files) >= _MAX_OPEN:
                        open_files.popitem(last=False)[1][0].close()
                    f = open(path, "a", newline="")
                    w = csv.writer(f)
                    if user not in seen:
                        w.writerow(out_header)
                        seen.add(user)
                    open_files[user] = (f, w)
                else:
                    open_files.move_to_end(user)
                open_files[user][1].writerow([row[i] if i < len(row) else "" for i in keep])
                jobs += 1
        finally:
            for f, _ in open_files.values():
                f.close()
    return jobs, len(seen), skipped


def _first_end(src: str) -> str | None:
    with open(src, newline="") as fh:
        reader = csv.DictReader(fh)
        first = min((r["End"] for r in reader if r.get("End", "")[:1].isdigit()), default=None)
    return first[:10] if first else None


def build(src: str, out: str, stats: str | None = None, partitions: bool = True) -> dict:
    """Write the server data folder for export src to out (replacing it)."""
    tmp = out.rstrip("/") + ".partial"
    shutil.rmtree(tmp, ignore_errors=True)
    old_umask = os.umask(0o027)
    try:
        os.makedirs(os.path.join(tmp, "users"))
        jobs, users, skipped = _split_by_user(src, os.path.join(tmp, "users"))
        meta = {
            "generated": date.today().isoformat(),
            "data_end": slurm.csv_data_end(src, os.path.getmtime(src)).isoformat(),
            "data_start": _first_end(src),
            "jobs": jobs,
            "users": users,
            "source": os.path.basename(src),
        }
        if stats:
            shutil.copyfile(stats, os.path.join(tmp, "stats.json"))
        if partitions:
            try:
                parts = slurm.fetch_partitions()
            except (OSError, ValueError, slurm.subprocess.SubprocessError) as e:
                print(f"note: no partitions.json ({e}); the server will use the example limits",
                      file=sys.stderr)
            else:
                if parts is not slurm.sample_data.PARTITIONS:      # don't publish example limits as real
                    with open(os.path.join(tmp, "partitions.json"), "w") as fh:
                        json.dump(parts, fh, indent=1)
            try:                    # a saved table (SHERLOCK_ENERGY_NODES) wins, else live sinfo
                saved = os.environ.get("SHERLOCK_ENERGY_NODES")
                table = open(saved).read() if saved else nodes.sinfo_text()
            except (OSError, slurm.subprocess.SubprocessError) as e:
                print(f"note: no nodes.txt ({e}); the server won't pro-rate measured energy",
                      file=sys.stderr)
            else:
                with open(os.path.join(tmp, "nodes.txt"), "w") as fh:
                    fh.write(table)
        with open(os.path.join(tmp, "meta.json"), "w") as fh:
            json.dump(meta, fh, indent=1)
    finally:
        os.umask(old_umask)
    shutil.rmtree(out, ignore_errors=True)
    os.replace(tmp, out)
    meta["skipped_rows"] = skipped
    return meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv", help="sacct export (pipeline.py output or the first export)")
    ap.add_argument("--out", required=True, help="folder to write (replaced if it exists)")
    ap.add_argument("--stats", help="comparison stats JSON to include (build_stats.py output)")
    ap.add_argument("--no-partitions", action="store_true", help="don't run sinfo")
    a = ap.parse_args(argv)
    meta = build(a.csv, a.out, a.stats, partitions=not a.no_partitions)
    print(f"wrote {a.out}: {meta['jobs']:,} jobs for {meta['users']} users, "
          f"{meta['data_start']} to {meta['data_end'][:10]}"
          + (f" ({meta['skipped_rows']:,} rows without a usable User skipped)" if meta["skipped_rows"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
