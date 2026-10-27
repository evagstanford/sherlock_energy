"""sh_energy: the command-line channel, for Sherlock login nodes.

  sh_energy 4417              efficiency and energy for a job
  sh_energy 4417 --advice     right-sized #SBATCH lines for the next run
  sh_energy check job.sbatch  explain a script and flag mistakes before submitting
  sh_energy recent [--days 7] your recent jobs
  sh_energy summary 4417      job-end message (prints nothing if the job was efficient)
  add --json to any command for machine-readable output

The advice here is rule-based (no AI call), so it's fast, free and predictable.
An optional AI-written explanation could be added later by sending the --json
output to a Stanford-hosted model from the server side.

THIS IS FOR IF WE DO A CLI - non AI, work with Sherlock implementation. 

There are three situations where it makes sense:

1. You're a Sherlock user at a terminal (the main case). 
You've SSH'd into Sherlock, or you're in a shell on a compute node, 
and the package is installed there. Then you can run the commands above ^

2. 2. A Slurm epilog, with no person involved. 
sh_energy summary <jobid> is designed to run automatically when a 
job ends and append the efficiency message to the job's output. 
It prints nothing if the job was efficient. 
That would be set up by Sherlock admins or in a job script, not typed by hand.

3. Development or a demo on your laptop. 
Turn on fake mode and everything runs on the sample data:
pip install -e .        # creates the sh_energy command
SHERLOCK_ENERGY_FAKE=1 SHERLOCK_ENERGY_USER=jdoe sh_energy 4417
Without installing, python3 -m sherlock_energy.cli 4417 
works the same way. On your Mac without fake mode it fails, 
because sacct doesn't exist there.

When you wouldn't use it: if someone is asking an AI assistant, 
they go through the MCP server (mcp_server.py) or the web tool instead.
 All of these share the same functions in tools.py; cli.py only formats 
 their results for a terminal. 
Add --json to any command if a script needs to read the output.

Outside fake mode, the tool gets your username from the operating system, 
so environment variables can't change who it thinks you are.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import tools
from .slurm import current_user

SYMBOL = {"error": "✗", "warning": "!", "info": "·"}


def _print_job(d: dict) -> None:
    r, u, e = d["requested"], d["used"], d["efficiency_pct"]
    name = f" ({d['name']})" if d["name"] else ""
    print(f"Job {d['job_id']}{name} · {d['state']} · {d['runtime_hours']} h on '{d['partition']}'")
    if r["memory_gb"]:
        used = (f"{u['peak_memory_gb']} GB used ({e['memory']}%)" if u["peak_memory_gb"] is not None
                else "use not recorded")
        print(f"  Memory: {r['memory_gb']} GB requested, {used}")
    busy = f"{e['cpu']}% busy on average" if e["cpu"] is not None else "use not recorded"
    print(f"  CPUs:   {r['cpus']} requested, {busy}")
    if r["gpus"]:
        gpu = f"{e['gpu']}% average use" if e["gpu"] is not None else "use not recorded"
        print(f"  GPUs:   {r['gpus']} × {r['gpu_model'] or 'GPU'}, {gpu}")
    if d["time_limit_hours"]:
        print(f"  Time:   {d['runtime_hours']} h of {d['time_limit_hours']} h limit")
    en = d["energy"]
    print(f"  Energy: {en['total_kwh']} kWh, ~{en['co2_kg']} kg CO2  [{en['method']}]")


def _print_advice(d: dict) -> None:
    if d["no_changes_needed"]:
        print("This job's request looks well sized. Nothing to change.")
    else:
        print("Suggested changes for the next run:")
        for line in d["suggested_lines"]:
            print("  " + line)
        print("\nWhy:")
        for r in d["reasons"]:
            print("  - " + r)
        print(f"\nThis run used {d['energy_this_run_kwh']} kWh ({d['energy_this_run_method']}).")
        if d["estimated_saving_kwh"]:
            print(f"These changes would save an estimated {d['estimated_saving_kwh']} kWh "
                  f"(~{d['estimated_saving_pct']}%) per run, and free hardware for other jobs.")
    for c in d["caveats"]:
        print("Note: " + c)


def _print_check(d: dict) -> None:
    print(d["explanation"])
    if not d["findings"]:
        print("\nNo problems found.")
        return
    print()
    for f in d["findings"]:
        where = f" (line {f['line']})" if "line" in f else ""
        print(f"{SYMBOL[f['severity']]} {f['severity'].upper()}{where}: {f['message']}")
        if "suggestion" in f:
            print(f"    → {f['suggestion']}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]

    ap = argparse.ArgumentParser(prog="sh_energy", description="Sherlock job efficiency and energy")
    sub = ap.add_subparsers(dest="cmd")
    p_check = sub.add_parser("check", help="check an sbatch script")
    p_check.add_argument("script")
    p_check.add_argument("--hours", type=float, help="expected runtime, for the energy estimate")
    p_recent = sub.add_parser("recent", help="your recent jobs")
    p_recent.add_argument("--days", type=int, default=7)
    p_sum = sub.add_parser("summary", help="job-end message")
    p_sum.add_argument("job_id")

    # Allow the short form `sh_energy 4417 [--advice]`
    if argv and argv[0][:1].isdigit():
        job_id, advice = argv[0], "--advice" in argv
        try:
            data = tools.suggest_alternatives(job_id, current_user()) if advice else tools.get_job(job_id, current_user())
        except (tools.NotYourJob, ValueError) as e:
            print(e, file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            (_print_advice if advice else _print_job)(data)
        return 0

    a = ap.parse_args(argv)
    try:
        if a.cmd == "check":
            with open(a.script) as fh:
                text = fh.read()
            data = tools.review_job_script(text, a.hours)
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                _print_check(data)
                e = data["energy_estimate"]
                print(f"\nEstimated energy: up to {e['total_kwh']} kWh (~{e['co2_kg']} kg CO2), "
                      f"assuming {e['assumption']}.")
            return 1 if data["counts"]["error"] else 0
        if a.cmd == "recent":
            data = tools.list_my_jobs(current_user(), a.days)
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"{'JOB':>8}  {'NAME':<14} {'STATE':<14} {'HOURS':>6} {'CPU%':>5} {'MEM%':>5} {'GPUs':>4} {'kWh':>7}")
                for j in data["jobs"]:
                    print(f"{j['job_id']:>8}  {j['name'][:14]:<14} {j['state']:<14} {j['runtime_hours']:>6} "
                          f"{j['cpu_eff_pct'] if j['cpu_eff_pct'] is not None else '-':>5} "
                          f"{j['mem_eff_pct'] if j['mem_eff_pct'] is not None else '-':>5} "
                          f"{j['gpus']:>4} {j['energy_kwh']:>7}")
            return 0
        if a.cmd == "summary":
            text = tools.job_end_summary(a.job_id, current_user())
            if text:
                print(text)
            return 0
    except (tools.NotYourJob, ValueError, FileNotFoundError) as e:
        print(e, file=sys.stderr)
        return 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
