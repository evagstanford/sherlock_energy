"""Build the anonymized comparison file (SHERLOCK_ENERGY_STATS) from a sacct CSV export.

  python -m sherlock_energy.build_stats ~/Downloads/sacct_energy.csv
  python -m sherlock_energy.build_stats export.csv --days 30 --out stats.json

The output holds only percentiles across users (format in tools.py), never
usernames or job details. Each user's numbers come from tools.UsageTotals,
the same code that makes a user's own summary, so the two always match.

The period is the last --days before the newest job in the export (not before
today), matching how CSV mode counts "the last N days". SRCC could run this
nightly on a fresh export to keep the comparison current.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
from datetime import date, timedelta

from . import nodes, slurm, tools


def _base_id(row: dict[str, str]) -> str:
    return row["JobID"].split(".")[0]


def _jobs(path: str, cutoff: str):
    """Jobs that ended after cutoff (slurm.in_period, same rule as CSV mode), one at
    a time. Step rows (4417.batch ...), if the export has them, follow their job's
    main row, so they're grouped as they arrive."""
    def ready(group):
        return [j for j in slurm.csv_jobs(group) if slurm.in_period(j, cutoff)]

    with open(path, newline="") as fh:
        group: list[dict[str, str]] = []
        for row in csv.DictReader(fh):
            if group and _base_id(row) != _base_id(group[0]):
                yield from ready(group)
                group = []
            group.append(row)
        yield from ready(group)


def build(path: str, days: int = 30) -> dict:
    end = slurm.csv_data_end(path, os.path.getmtime(path))
    cutoff = (end - timedelta(days=days)).isoformat()
    per_user: dict[str, tools.UsageTotals] = {}
    single_core_watts: list[float] = []
    measured = total = prorated = 0
    for job in _jobs(path, cutoff):
        per_user.setdefault(job.user, tools.UsageTotals()).add(job)
        total += 1
        if job.measured_energy_j:
            measured += 1
            if nodes.job_share(job.node_list, job.ncpus, job.ngpus) is not None:
                prorated += 1
            if job.ncpus == 1 and job.elapsed_min and job.elapsed_min >= 10:
                single_core_watts.append(job.measured_energy_j / (job.elapsed_min * 60))

    results = [t.result(days) for t in per_user.values()]
    percentiles = {}
    for metric in tools.COMPARED_METRICS:
        values = [r[metric] for r in results if r[metric] is not None]
        if len(values) >= tools.MIN_USERS_FOR_COMPARISON:
            percentiles[metric] = [round(v, 2) for v in statistics.quantiles(values, n=100, method="inclusive")]

    caveats = []
    for metric, why in (("cpu_efficiency_pct", "TotalCPU"), ("memory_efficiency_pct", "MaxRSS")):
        if metric not in percentiles:
            caveats.append(f"No {metric.replace('_pct', '').replace('_', ' ')} comparison: the export has no "
                           f"{why} (it needs job steps, i.e. sacct without -X).")
    if total and measured / total < 0.9:
        caveats.append(f"Only {measured / total:.0%} of jobs have measured energy; the rest are model estimates.")
    if measured and prorated / measured >= 0.9:
        caveats.append(f"Measured energy is node-level (IPMI), so it was pro-rated to each job's share of its "
                       f"node(s) ({prorated / measured:.0%} of measured jobs; the rest keep the whole-node value). "
                       "Energy of unreserved parts of a node isn't counted for anyone.")
    elif len(single_core_watts) >= 100 and statistics.median(single_core_watts) > 50:
        caveats.append(f"Measured energy looks node-level: 1-core jobs average "
                       f"{statistics.median(single_core_watts):.0f} W, more than one core draws. Users who run "
                       "many small jobs on shared nodes will look higher than their real share. Set "
                       "SHERLOCK_ENERGY_NODES to pro-rate it.")

    return {
        "generated": date.today().isoformat(),
        "data_end": end.date().isoformat(),
        "period_days": days,
        "active_users": len(per_user),
        "jobs": total,
        "energy_pro_rated_pct": round(100 * prorated / measured) if measured else 0,
        "population": f"users in {os.path.basename(path)}",
        "percentiles": percentiles,
        "caveats": caveats,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv", help="sacct export, comma-separated with a header row")
    ap.add_argument("--days", type=int, default=30, help="period to summarize (default 30)")
    ap.add_argument("--out", help="output JSON (default: <csv name>_stats.json next to the CSV)")
    a = ap.parse_args(argv)
    out = a.out or os.path.splitext(a.csv)[0] + "_stats.json"
    stats = build(a.csv, a.days)
    with open(out, "w") as fh:
        json.dump(stats, fh, indent=1)
    print(f"{stats['active_users']} users, {stats['jobs']:,} jobs in the {a.days} days to {stats['data_end']}")
    print(f"metrics: {', '.join(stats['percentiles']) or 'none'}")
    for c in stats["caveats"]:
        print("note: " + c)
    print(f"wrote {out}\nuse it with:  export SHERLOCK_ENERGY_STATS={out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
