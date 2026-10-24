"""The tools. Plain Python functions that return JSON-friendly dicts.

The MCP server, the sh_energy command, a web tool and the job-end summary
all call these, so every channel gives the same answer.

Security rules built in:
  * read-only: nothing here submits, changes or cancels jobs
  * a user can only see their own jobs (the `user` argument must come from
    a trusted source: the Unix login or a verified SSO token, never from
    text typed by the user or chosen by the AI)
"""

from __future__ import annotations

import math

from . import checks, energy, slurm

# When is something worth mentioning? Tune these with real data.
LOW_EFFICIENCY = 0.5          # below 50% of what was requested
FAILED_STATES = {"FAILED", "OUT_OF_MEMORY", "TIMEOUT", "NODE_FAIL", "PREEMPTED"}
ADVICE_URL = "https://sherlock-assist.stanford.edu/job/{job_id}"   # placeholder


class NotYourJob(PermissionError):
    pass


# ----------------------------------------------------------------- helpers

def _pct(x: float | None) -> int | None:
    return None if x is None else round(100 * x)


def _sbatch_time(minutes: float) -> str:
    """Minutes -> a valid --time value: HH:MM:SS or D-HH:MM:SS."""
    d, rem = divmod(int(math.ceil(minutes)), 1440)
    h, m = divmod(rem, 60)
    return f"{d}-{h:02d}:{m:02d}:00" if d else f"{h:02d}:{m:02d}:00"


def job_energy_kwh(job: slurm.Job) -> dict:
    """Measured energy if Sherlock records it, otherwise an estimate."""
    if job.measured_energy_j:
        kwh = round(job.measured_energy_j / 3.6e6, 3)
        return {"total_kwh": kwh, "co2_kg": round(kwh * energy.POWER["carbon_kg_per_kwh"], 3),
                "method": "measured by Slurm (ConsumedEnergy)"}
    return energy.estimate_kwh(
        hours=(job.elapsed_min or 0) / 60,
        ncpus=job.ncpus,
        mem_gb=(job.req_mem_mb or 0) / 1024,
        ngpus=job.ngpus,
        gpu_model=job.gpu_model,
        cpu_util=job.cpu_efficiency if job.cpu_efficiency is not None else 1.0,
        gpu_util=(job.gpu_util_pct / 100) if job.gpu_util_pct is not None else 1.0,
    )


def _job_summary(job: slurm.Job) -> dict:
    return {
        "job_id": job.job_id,
        "name": job.name,
        "partition": job.partition,
        "state": job.state,
        "exit_code": job.exit_code,
        "submitted": job.submit,
        "started": job.start,
        "ended": job.end,
        "runtime_hours": round((job.elapsed_min or 0) / 60, 2),
        "time_limit_hours": round(job.timelimit_min / 60, 2) if job.timelimit_min else None,
        "requested": {
            "nodes": job.nnodes,
            "cpus": job.ncpus,
            "memory_gb": round(job.req_mem_mb / 1024, 1) if job.req_mem_mb else None,
            "gpus": job.ngpus,
            "gpu_model": job.gpu_model,
        },
        "used": {
            "peak_memory_gb": round(job.max_rss_mb / 1024, 1) if job.max_rss_mb else None,
            "cpu_hours": round((job.total_cpu_min or 0) / 60, 2),
            "avg_gpu_utilization_pct": job.gpu_util_pct,   # None = not recorded on Sherlock
        },
        "efficiency_pct": {
            "cpu": _pct(job.cpu_efficiency),
            "memory": _pct(job.mem_efficiency),
            "time_limit_used": _pct(job.time_efficiency),
            "gpu": job.gpu_util_pct,
        },
        "energy": job_energy_kwh(job),
    }


def _load_own_job(job_id: str, user: str) -> slurm.Job:
    job = slurm.fetch_job(str(job_id))
    # Same message whether the job doesn't exist or belongs to someone else,
    # so nobody can probe for other people's job IDs.
    if job is None or job.user != user:
        raise NotYourJob(f"No job {job_id} found for user {user}.")
    return job


# ----------------------------------------------------------------- tools

def get_job(job_id: str, user: str) -> dict:
    """Requested vs. used resources, outcome and energy for one of the user's jobs."""
    return _job_summary(_load_own_job(job_id, user))


def list_my_jobs(user: str, days: int = 7, state: str | None = None) -> dict:
    """The user's recent jobs, newest first, with key numbers."""
    jobs = slurm.fetch_user_jobs(user, days)
    if state:
        jobs = [j for j in jobs if j.state.upper() == state.upper()]
    jobs.sort(key=lambda j: j.submit, reverse=True)
    return {
        "days": days,
        "count": len(jobs),
        "jobs": [{
            "job_id": j.job_id, "name": j.name, "state": j.state, "partition": j.partition,
            "runtime_hours": round((j.elapsed_min or 0) / 60, 2),
            "cpu_eff_pct": _pct(j.cpu_efficiency), "mem_eff_pct": _pct(j.mem_efficiency),
            "gpus": j.ngpus, "energy_kwh": job_energy_kwh(j)["total_kwh"],
        } for j in jobs[:50]],
    }


def get_usage_summary(user: str, days: int = 30) -> dict:
    """Totals and averages over a period: how efficient the user's jobs have been."""
    jobs = slurm.fetch_user_jobs(user, days)
    states: dict[str, int] = {}
    cpu_alloc = cpu_used = gpu_hours = mem_req = mem_used = kwh = failed_kwh = 0.0
    for j in jobs:
        states[j.state] = states.get(j.state, 0) + 1
        h = (j.elapsed_min or 0) / 60
        cpu_alloc += j.ncpus * h
        cpu_used += (j.total_cpu_min or 0) / 60
        gpu_hours += j.ngpus * h
        if j.req_mem_mb and j.max_rss_mb:
            mem_req += j.req_mem_mb * h
            mem_used += min(j.max_rss_mb, j.req_mem_mb) * h
        e = job_energy_kwh(j)["total_kwh"]
        kwh += e
        if j.state in FAILED_STATES:
            failed_kwh += e
    return {
        "days": days,
        "jobs": len(jobs),
        "jobs_by_state": states,
        "cpu_hours_allocated": round(cpu_alloc, 1),
        "cpu_hours_used": round(cpu_used, 1),
        "cpu_efficiency_pct": round(100 * cpu_used / cpu_alloc) if cpu_alloc else None,
        "memory_efficiency_pct": round(100 * mem_used / mem_req) if mem_req else None,
        "gpu_hours_allocated": round(gpu_hours, 1),
        "energy_kwh": round(kwh, 2),
        "energy_in_failed_jobs_kwh": round(failed_kwh, 2),
    }


def check_sbatch(script: str) -> dict:
    """Explain an sbatch script in plain language and list mistakes and likely waste."""
    req, findings = checks.check(script, slurm.fetch_partitions())
    return {
        "explanation": checks.explain(req),
        "request": {
            "nodes": req.nodes, "tasks": req.ntasks, "cpus_per_task": req.cpus_per_task,
            "total_cpus": req.total_cpus,
            "memory_gb_total": round(req.mem_mb_total / 1024, 1) if req.mem_mb_total else None,
            "gpus": req.gpus, "gpu_model": req.gpu_model,
            "time_limit_hours": round(req.time_min / 60, 2) if req.time_min else None,
            "partition": req.partition,
        },
        "findings": checks.findings_to_dicts(findings),
        "counts": {s: sum(f.severity == s for f in findings) for s in ("error", "warning", "info")},
    }


def estimate_energy(script: str, expected_runtime_hours: float | None = None) -> dict:
    """Estimated energy for an sbatch script, before it runs.

    Uses expected_runtime_hours if given, otherwise the full time limit
    (an upper bound, since most jobs end before their limit).
    """
    req = checks.parse_sbatch(script)
    hours = expected_runtime_hours or ((req.time_min or 120) / 60)
    est = energy.estimate_kwh(hours=hours, ncpus=req.total_cpus, mem_gb=(req.mem_mb_total or 0) / 1024,
                              ngpus=req.gpus, gpu_model=req.gpu_model)
    est["hours_assumed"] = round(hours, 2)
    est["assumption"] = ("expected runtime you gave" if expected_runtime_hours
                         else "the full time limit with all requested hardware busy (an upper bound)")
    return est


def suggest_alternatives(job_id: str, user: str) -> dict:
    """Right-sized #SBATCH lines for re-running a finished job, with reasons and estimated savings."""
    job = _load_own_job(job_id, user)
    lines, reasons, caveats = [], [], []
    new_cpus, new_mem_gb, new_gpus = job.ncpus, (job.req_mem_mb or 0) / 1024, job.ngpus

    # Memory
    if job.state == "OUT_OF_MEMORY" and job.req_mem_mb:
        new_mem_gb = math.ceil(job.req_mem_mb / 1024 * 1.5)
        lines.append(f"#SBATCH --mem={new_mem_gb}G")
        reasons.append(f"The job ran out of memory at {job.req_mem_mb / 1024:.0f} GB, so all its work was lost. "
                       f"Try {new_mem_gb} GB.")
    elif job.mem_efficiency is not None and job.mem_efficiency < LOW_EFFICIENCY:
        new_mem_gb = max(2, math.ceil(job.max_rss_mb / 1024 * 1.25))
        lines.append(f"#SBATCH --mem={new_mem_gb}G")
        reasons.append(f"Peak memory was {job.max_rss_mb / 1024:.1f} GB of {job.req_mem_mb / 1024:.0f} GB requested. "
                       f"{new_mem_gb} GB leaves a 25% safety margin.")

    # GPUs
    if job.ngpus > 1 and job.gpu_util_pct is not None:
        busy = job.ngpus * job.gpu_util_pct / 100
        if busy < job.ngpus * LOW_EFFICIENCY:
            new_gpus = max(1, math.ceil(busy - 0.05))
            lines.append(f"#SBATCH --gpus={new_gpus}")
            reasons.append(f"Average GPU use was {job.gpu_util_pct:.0f}% across {job.ngpus} GPUs, about "
                           f"{busy:.1f} GPU's worth of work. Check that your code really uses multiple GPUs.")
    elif job.ngpus > 1:
        caveats.append("GPU utilization isn't recorded for this job, so idle GPUs can't be detected.")

    # CPUs (only for CPU jobs; GPU jobs often keep spare cores for data loading)
    if not job.ngpus and job.ncpus > 1 and job.cpu_efficiency is not None and job.cpu_efficiency < LOW_EFFICIENCY:
        new_cpus = max(1, math.ceil(job.ncpus * job.cpu_efficiency * 1.25))
        lines.append(f"#SBATCH --cpus-per-task={new_cpus}   # adjust if you also use --ntasks")
        reasons.append(f"CPU efficiency was {job.cpu_efficiency:.0%}: on average only about "
                       f"{job.ncpus * job.cpu_efficiency:.1f} of {job.ncpus} cores were busy.")

    # Time limit
    if job.state == "TIMEOUT" and job.timelimit_min:
        lines.append(f"#SBATCH --time={_sbatch_time(job.timelimit_min * 2)}")
        reasons.append("The job hit its time limit and was stopped. Raise the limit, or save checkpoints "
                       "so a rerun can continue instead of starting over.")
    elif job.state == "COMPLETED" and job.time_efficiency is not None and job.time_efficiency < LOW_EFFICIENCY:
        new_min = math.ceil(job.elapsed_min * 1.5 / 30) * 30
        lines.append(f"#SBATCH --time={_sbatch_time(new_min)}")
        reasons.append(f"The job finished in {job.elapsed_min / 60:.1f} h of a {job.timelimit_min / 60:.0f} h limit. "
                       "A tighter limit usually starts sooner (it doesn't change energy use by itself).")

    # Energy: same work, smaller allocation. Only the idle part goes away.
    # The saving compares model vs. model so it's apples to apples, even when
    # the "before" number shown to the user is measured.
    before = job_energy_kwh(job)
    hours = (job.elapsed_min or 0) / 60
    cpu_eff = job.cpu_efficiency if job.cpu_efficiency is not None else 1.0
    gpu_eff = (job.gpu_util_pct / 100) if job.gpu_util_pct is not None else 1.0
    before_model = energy.estimate_kwh(
        hours=hours, ncpus=job.ncpus, mem_gb=(job.req_mem_mb or 0) / 1024, ngpus=job.ngpus,
        gpu_model=job.gpu_model, cpu_util=cpu_eff, gpu_util=gpu_eff)
    after = energy.estimate_kwh(
        hours=hours, ncpus=new_cpus, mem_gb=new_mem_gb, ngpus=new_gpus, gpu_model=job.gpu_model,
        cpu_util=min(1.0, cpu_eff * job.ncpus / max(new_cpus, 1)),
        gpu_util=min(1.0, gpu_eff * job.ngpus / max(new_gpus, 1)) if new_gpus else 0,
    )
    if job.state in FAILED_STATES:
        caveats.append(f"This run failed, so its {before['total_kwh']} kWh produced no result. "
                       "Avoiding a repeat failure is the biggest saving here.")
    saving = round(max(0.0, before_model["total_kwh"] - after["total_kwh"]), 3) if lines else 0
    if before_model["total_kwh"]:
        saving_pct = round(100 * saving / before_model["total_kwh"])
    else:
        saving_pct = 0

    return {
        "job_id": job.job_id,
        "suggested_lines": lines,
        "reasons": reasons,
        "energy_this_run_kwh": before["total_kwh"],
        "energy_this_run_method": before["method"],
        "estimated_saving_kwh": saving,
        "estimated_saving_pct": saving_pct,
        "caveats": caveats,
        "no_changes_needed": not lines,
    }


def get_partitions() -> dict:
    """Sherlock partitions and their limits."""
    return {"partitions": slurm.fetch_partitions()}


# ----------------------------------------------------------------- job-end message

def job_end_summary(job_id: str, user: str) -> str | None:
    """Short text for a Slurm epilog to append to job output.

    Returns None when the job was efficient, so people only see a message
    when there's something worth fixing (otherwise they learn to ignore it).
    """
    job = _load_own_job(job_id, user)
    lines = []
    if job.state in FAILED_STATES:
        lines.append(f"Outcome: {job.state}. The resources this run used produced no result.")
    if job.mem_efficiency is not None and job.mem_efficiency < LOW_EFFICIENCY:
        lines.append(f"Memory:  used {job.max_rss_mb / 1024:.0f} GB of {job.req_mem_mb / 1024:.0f} GB requested "
                     f"({job.mem_efficiency:.0%})")
    if not job.ngpus and job.cpu_efficiency is not None and job.cpu_efficiency < LOW_EFFICIENCY and job.ncpus > 1:
        lines.append(f"CPUs:    {job.cpu_efficiency:.0%} busy on average ({job.ncpus} cores requested)")
    if job.ngpus > 1 and job.gpu_util_pct is not None and job.gpu_util_pct < 100 * LOW_EFFICIENCY:
        lines.append(f"GPUs:    {job.gpu_util_pct:.0f}% average use across {job.ngpus} GPUs")
    if not lines:
        return None
    e = job_energy_kwh(job)
    saving = suggest_alternatives(job_id, user)["estimated_saving_kwh"]
    head = f"──── Sherlock job efficiency (job {job.job_id}) ────"
    tail = [f"Energy:  ~{e['total_kwh']} kWh" + (f" (about {saving} kWh could be saved)" if saving else ""),
            f"Advice:  {ADVICE_URL.format(job_id=job.job_id)}",
            f"   or run:  sh_energy {job.job_id} --advice"]
    return "\n".join([head, *lines, *tail])
