"""MCP server: exposes the tools in tools.py to AI apps (Claude, ChatGPT, ...).

Written for the official Python MCP SDK v2 (`pip install "mcp>=2"`), where
the class is MCPServer (v1 called it FastMCP).

Run it:
  Local test (stdio):   SHERLOCK_ENERGY_FAKE=1 python -m sherlock_energy.mcp_server
  Remote (HTTP):        python -m sherlock_energy.mcp_server --http --port 8000

Each function below is a thin wrapper: the docstring is the description the
AI reads to decide when to call it, so wording matters. Test it with many
phrasings of real user questions.

BEFORE DEPLOYING REMOTELY: add Stanford SSO (OAuth) and set the user from
the verified token in slurm.current_user(). Without that, the HTTP server
would answer as whatever Unix user runs it. Keep it on localhost until then.
"""

from __future__ import annotations

import argparse

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import tools
from .slurm import current_user

INSTRUCTIONS = """\
This server provides data about the user's jobs on Sherlock, Stanford's shared
Slurm HPC cluster. Use it for questions about Slurm jobs, job IDs, sbatch
scripts, partitions, resource requests, job efficiency and HPC energy use.
All tools are read-only. Users can only see their own jobs.
When suggesting smaller requests, keep a safety margin and explain the trade-off:
a job that fails from too little memory wastes more energy than it saves.
"""

mcp = MCPServer(name="sherlock-energy", title="Sherlock Job & Energy Assistant",
                instructions=INSTRUCTIONS, version="0.1.0")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)


def _safe(fn, *args, **kwargs) -> dict:
    """Turn expected errors into a clear message for the AI instead of a crash."""
    try:
        return fn(*args, **kwargs)
    except (tools.NotYourJob, ValueError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=READ_ONLY)
def get_job(job_id: str) -> dict:
    """Look up one of the user's Slurm jobs on Stanford's Sherlock cluster.
    Returns requested vs. used CPUs, memory, GPUs and time, the final state
    (e.g. COMPLETED, OUT_OF_MEMORY, TIMEOUT), efficiency percentages and energy use.
    Use when the user mentions a job ID or asks why a job failed, was slow, or was efficient."""
    return _safe(tools.get_job, job_id, current_user())


@mcp.tool(annotations=READ_ONLY)
def list_my_jobs(days: int = 7, state: str | None = None) -> dict:
    """List the user's recent Sherlock jobs (newest first) with state, runtime,
    CPU/memory efficiency and energy. Optional state filter, e.g. FAILED, TIMEOUT,
    OUT_OF_MEMORY. Use when the user refers to 'my last job', 'yesterday's runs', etc."""
    return _safe(tools.list_my_jobs, current_user(), days, state)


@mcp.tool(annotations=READ_ONLY)
def get_usage_summary(days: int = 30) -> dict:
    """Summarize the user's Sherlock usage over a period: job counts by state,
    CPU and GPU hours, average efficiency, total energy and energy spent on failed jobs.
    Use for questions like 'am I over-requesting?' or 'how much energy did I use this month?'"""
    return _safe(tools.get_usage_summary, current_user(), days)


@mcp.tool(annotations=READ_ONLY)
def check_sbatch(script: str) -> dict:
    """Check a Slurm sbatch script before submission. Returns a plain-language
    explanation of what it requests, plus errors (conflicting or repeated flags,
    requests over partition limits, ignored #SBATCH lines) and likely waste
    (possibly idle GPUs or cores). Pass the full script text."""
    return _safe(tools.check_sbatch, script)


@mcp.tool(annotations=READ_ONLY)
def estimate_energy(script: str, expected_runtime_hours: float | None = None) -> dict:
    """Estimate the energy (kWh) and CO2 of an sbatch script before it runs.
    Give expected_runtime_hours if the user knows roughly how long it takes;
    otherwise the full time limit is used as an upper bound."""
    return _safe(tools.estimate_energy, script, expected_runtime_hours)


@mcp.tool(annotations=READ_ONLY)
def suggest_alternatives(job_id: str) -> dict:
    """For a finished Sherlock job, suggest right-sized #SBATCH lines for the next
    run (memory, GPUs, cores, time limit), with reasons and estimated energy saving,
    based on what the job actually used."""
    return _safe(tools.suggest_alternatives, job_id, current_user())


@mcp.tool(annotations=READ_ONLY)
def get_partitions() -> dict:
    """List Sherlock partitions and their limits (max time, memory per node,
    cores per node, whether they have GPUs, whether jobs can be preempted)."""
    return tools.get_partitions()


def main() -> None:
    ap = argparse.ArgumentParser(description="Sherlock energy MCP server")
    ap.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    if a.http:
        mcp.run("streamable-http", host=a.host, port=a.port)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
