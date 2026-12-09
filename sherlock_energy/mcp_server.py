"""MCP server: exposes the tools in tools.py to AI apps (Claude, ChatGPT, ...).

Written for the official Python MCP SDK v2 (`pip install "mcp>=2"`), where
the class is MCPServer (v1 called it FastMCP).

Run it:
  Local test (stdio):   SHERLOCK_ENERGY_FAKE=1 python -m sherlock_energy.mcp_server
  Local HTTP, no login: python -m sherlock_energy.mcp_server --http        (localhost only)
  Remote, with Stanford sign-in (Cloud Run):
      set SHERLOCK_AUTH_* (see auth/config.py), then
      python -m sherlock_energy.mcp_server --http --host 0.0.0.0

Each function below is a thin wrapper: the docstring is the description the
AI reads to decide when to call it, so wording matters. Test it with many
phrasings of real user questions.

Tools are named after steps in normal Slurm work (reviewing a script,
checking a job, summarizing usage), not after energy, and every result
carries energy numbers. A tool called "get_energy" would only be used when
someone asks about energy; these get used during ordinary work, so energy
comes up without anyone asking. Each description says WHEN to call it.

Who is asking: with sign-in on, the SUNet ID comes ONLY from the verified
access token (see auth/). There is no fallback to the server's Unix account
and no tool takes a username argument, so neither the AI nor the user can
ask for someone else's jobs. Without sign-in (stdio, localhost) it is
slurm.current_user(). The server refuses to listen beyond localhost without
sign-in.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Callable

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import audit, tools
from .slurm import current_user

INSTRUCTIONS = """\
This server knows about the user's jobs on Sherlock, Stanford's shared Slurm
high performance computing cluster. Use it during normal Slurm work, not only when energy comes up:
whenever you write, edit or are shown an sbatch script, call review_job_script
before suggesting the user submit it; whenever a job ID comes up, call check_job.
When a result includes energy, mention it briefly (kWh, an equivalence example, and what would lower it)
even if the user didn't ask about energy. Use these as equivalence examples:
1 kWh: Watch an LED TV for 20 hours
5 kWh: Watch an LED TV for 100 hours
10 kWh: Charge a smartphone 800 times
50 kWh:	Charge a laptop 1000 times
100 kWh:	Power a typical US home for 3 days
500 kWh:	Power a typical US home for 16 days
1000 kWh: Power a typical US home for 1 whole month
1500 kWh: Run a home electric water heater for 5 entire months
2000 kWh: Drive an Electric Vehicle for 8000 miles (drive from SF to Boston 2.5 times)
2500 kWh: 1 Year of average EV driving (~10k miles)
3000 kWh: Power a whole modern apartment for an entire year
3500 kWh: Watch TV 8 hours every day for 25 entire years
4000 kWh: Power a typical US home for over 4 entire months
4500 kWh: The entire lifetime energy of a home's lighting setup

When reporting an equivalent example, use these as units. For example, if a user totaled 156,400 kWh, you 
could say "What you have used in total is roughly the same as powering a household for 13 full years." 
All tools are read-only: this server can't submit, change or cancel jobs. When a
script is ready, show the user the sbatch command to run themselves.
Users can only see their own jobs.
When suggesting smaller requests, keep a safety margin and explain the trade-off:
a job that fails from too little memory wastes more energy than it saves.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)


class NotSignedIn(Exception):
    pass


def signed_in_user() -> str:
    """SUNet ID from the verified access token of the current request.

    Relies on stateless HTTP mode (main() sets it): each request then runs in
    its own task carrying that request's token. In stateful mode the session
    task would keep the FIRST request's token. tests/test_auth.py runs stateless.
    """
    token = get_access_token()
    if token is None or not token.subject:
        raise NotSignedIn("not signed in")   # can't happen behind the SDK's auth check; fail closed anyway
    return token.subject


def _auth_context() -> dict:
    """Which client app and session the current request came through, for the audit line.
    Lets a sweep tie each call to its sign-in, and spot one session used from many apps."""
    token = get_access_token()
    if token is None:
        return {}
    claims = token.claims or {}
    return {"client": token.client_id, "via": "cli" if claims.get("cli") else "oauth",
            "session": claims.get("sid")}


def _audited(tool: str, user: str | None, log_args: dict, fn, *args) -> dict:
    """Run a tool and write exactly one audit line (see audit.py), whatever happens.
    Expected errors become a clear message for the AI instead of a crash.
    Never logs script text."""
    started = time.monotonic()
    auth = _auth_context()
    try:
        result = fn(*args)
        outcome = "ok"
    except tools.NotYourJob as e:      # someone else's job, or no such job: same answer
        result, outcome = {"error": str(e)}, "denied"
    except ValueError as e:
        result, outcome = {"error": str(e)}, "error"
    except Exception as e:
        audit.tool_call(tool, user, log_args, {"error": f"{type(e).__name__}: {e}"}, started,
                        outcome="crash", auth=auth)
        raise
    audit.tool_call(tool, user, log_args, result, started, outcome=outcome, auth=auth)
    return result


def create_server(*, auth_provider=None, auth_settings=None) -> MCPServer:
    """The MCP server. With auth_provider/auth_settings (see auth.build_auth),
    every request needs a Stanford sign-in and tools answer for that user only."""
    server = MCPServer(name="sherlock-energy", title="Sherlock Job & Energy Assistant",
                       instructions=INSTRUCTIONS, version="0.3.0",
                       auth_server_provider=auth_provider, auth=auth_settings)
    user: Callable[[], str] = signed_in_user if auth_provider is not None else current_user

    @server.tool(annotations=READ_ONLY)
    def review_job_script(script: str, expected_runtime_hours: float | None = None) -> dict:
        """Call after writing or editing any Slurm sbatch script, and before suggesting
        the user submit one, or when the user asks what a script will do or how much
        energy it will use. Returns a plain-language explanation of what it requests,
        mistakes (conflicting or repeated flags, requests over partition limits,
        ignored #SBATCH lines), likely waste (possibly idle GPUs or cores), and the
        estimated energy (kWh) and CO2, totalled over all tasks for array jobs.
        Pass the full script text. Give expected_runtime_hours if the user knows
        roughly how long it runs; otherwise the time limit is used as an upper bound."""
        who = user() if auth_provider is not None else None   # script review needs no identity
        return _audited("review_job_script", who,
                        {**audit.script_fingerprint(script), "expected_runtime_hours": expected_runtime_hours},
                        tools.review_job_script, script, expected_runtime_hours)

    @server.tool(annotations=READ_ONLY)
    def check_job(job_id: str) -> dict:
        """Call whenever the user mentions a Sherlock job ID, or asks why a job failed
        (out of memory, timeout), was slow, or how it went. Returns requested vs. used
        CPUs, memory, GPUs and time, the final state, efficiency, energy used, and
        right-sized #SBATCH lines for the next run with reasons and estimated saving."""
        u = user()
        return _audited("check_job", u, {"job_id": str(job_id)[:40]}, tools.check_job, job_id, u)

    @server.tool(annotations=READ_ONLY)
    def list_my_jobs(days: int = 7, state: str | None = None) -> dict:
        """Call when the user refers to jobs without an ID ('my last job', 'yesterday's
        runs', 'the ones that failed'). Lists their recent Sherlock jobs, newest first,
        with state, runtime, CPU/memory efficiency and energy per job. Optional state
        filter, e.g. FAILED, TIMEOUT, OUT_OF_MEMORY. 'period' gives the dates covered;
        name them in the answer, since with a data export they may end before today."""
        u = user()
        return _audited("list_my_jobs", u, {"days": days, "state": str(state)[:40] if state else None}, tools.list_my_jobs, u, days, state)

    @server.tool(annotations=READ_ONLY)
    def summarize_my_usage(days: int = 30) -> dict:
        """Call when the user wants an overview of their Sherlock work: a weekly or
        monthly recap (e.g. for a lab meeting), how much energy or compute their jobs
        used, whether they over-request, or how they compare with other Sherlock users.
        Returns job counts by state, CPU and GPU hours, average efficiency, total
        energy, energy spent on failed jobs, and percentiles against other users.
        'period' gives the dates covered; name them in the answer, since with a data
        export they may end before today (e.g. 'this month' may have no data yet)."""
        u = user()
        return _audited("summarize_my_usage", u, {"days": days}, tools.get_usage_summary, u, days)

    @server.tool(annotations=READ_ONLY)
    def describe_partitions() -> dict:
        """Call when choosing or checking a partition for a job. Lists Sherlock
        partitions and their limits (max time, memory per node, cores per node,
        whether they have GPUs, whether jobs can be preempted)."""
        who = user() if auth_provider is not None else None   # logged so active-user counts include it
        return _audited("describe_partitions", who, {}, tools.get_partitions)

    if auth_provider is not None:
        server.custom_route("/oauth/consent", methods=["GET", "POST"])(auth_provider.consent_page)
        server.custom_route("/oauth/google/callback", methods=["GET"])(auth_provider.google_callback)
        server.custom_route("/cli", methods=["GET", "POST"])(auth_provider.cli_page)
        server.custom_route("/cli/revoke", methods=["POST"])(auth_provider.cli_revoke)

    # Not /healthz: Cloud Run reserves some paths ending in "z" and answers them with its own 404.
    async def health(request):
        from starlette.responses import PlainTextResponse
        return PlainTextResponse("ok")
    server.custom_route("/health", methods=["GET"])(health)
    return server


# Local server (stdio, tests): no sign-in, user from the OS.
mcp = create_server()


# ----------------------------------------------------------------- planned tools
#
# Goals not built yet, with what to think about for each. Keep the same pattern:
# a workflow-step name, a "Call when..." description, energy in the result.
#
# "Can you please submit this job for me?"  DECIDED: no submitting.
#   The server stays read-only; review_job_script runs first and the user runs
#   sbatch themselves. Note that Claude Code can still run sbatch with its own
#   Bash tool if the user approves; these instructions only steer it. If this is
#   revisited: a write tool breaks the read-only guarantee, needs explicit user
#   confirmation, and on a remote server would submit as the server's account
#   unless SSO identity is wired through to Slurm.
#
# "I want to run this code on this SLURM cluster" /
# "Write an sbatch script to fine-tune Llama 8B on 4 GPUs for ~6 hours"
#   -> plan_job_resources(cpus, mem_gb, gpus, gpu_model, hours, array_tasks)
#   "Call when deciding what to request or which partition to use." Returns the
#   partitions it fits, suggested #SBATCH lines and energy, plus smaller options
#   (e.g. LoRA on 1 GPU vs. full fine-tuning on 4) with their energy.
#   Consider: GPU memory rules of thumb per model size and method, Sherlock
#   specifics the AI won't know (module names via `ml`, $SCRATCH vs $HOME,
#   GPU types and how to pick them with -C), and checkpointing for long runs.
#   The AI writes the script; review_job_script should still check it.
#
# "Why is my job pending so long?"
#   -> extend check_job for PENDING jobs (or add check_job_status).
#   Needs squeue (reason code, `--start` estimate) in slurm.py; maybe sprio and
#   sshare for priority and fair-share. Translate reasons into plain language
#   (Priority, Resources, QOSMaxGRESPerUser, ReqNodeNotAvail during maintenance).
#   Suggest what helps: shorter --time (backfill), fewer GPUs, another partition.
#   Consider: never reveal other users' queued jobs; squeue --start is a rough guess.
#
# "Turn this into an array job over 500 parameter sets"
#   The AI writes the array script; review_job_script already counts array
#   tasks and totals their energy. Add array rules in checks.py (see FUTURE note
#   there): MaxArraySize, a %N throttle so 500 tasks don't flood the queue,
#   $SLURM_ARRAY_TASK_ID actually used, parameter file line count = task count,
#   and very short tasks that should be bundled.
#
# "Is job 48213 still running okay?"
#   -> extend check_job for RUNNING jobs.
#   Needs sstat (live MaxRSS and CPU on the .batch step) in slurm.py. Compare
#   elapsed vs. time limit and memory vs. request, and give energy so far.
#   Consider: sstat has no GPU utilization; that needs nvidia-smi on the node
#   (e.g. srun --overlap --jobid) or whatever Sherlock's monitoring provides.
#
# "My job got OOM-killed, help me fix it"  WORKS via check_job.
#   Consider: MaxRSS is sampled, so short spikes can be missed; multi-node
#   jobs report per-task memory (README "Open items" 6).
#
# "Summarize what I ran this week for my lab meeting"  WORKS via list_my_jobs +
#   summarize_my_usage(days=7). Later: group by job name/project, and lab-level
#   totals (needs account-level stats, with the same privacy rules as the
#   cluster comparison).
#
# "Should I use the gpu or the owners partition?"
#   -> richer describe_partitions, or part of plan_job_resources.
#   Explain preemption on owners (needs checkpointing and --requeue, or the
#   lost work wastes its energy), who can use owners, GPU types per partition,
#   and current availability (sinfo idle nodes, pending queue length).




LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Sherlock energy MCP server")
    ap.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))  # Cloud Run sets PORT
    a = ap.parse_args()
    if not a.http:
        mcp.run("stdio")
        return

    import logging
    # stdout -> Cloud Logging (plain text: server and SDK messages). Audit events
    # (tool calls, sign-ins, refusals, token reuse) are JSON lines on stderr: audit.py.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    from .auth.config import auth_configured
    if auth_configured():
        from .auth import AuthConfig, build_auth
        provider, settings = build_auth(AuthConfig.from_env())
        server = create_server(auth_provider=provider, auth_settings=settings)
        # Stateless: any Cloud Run instance can answer any request, and each request
        # carries its own token to the tools (see signed_in_user). Don't change.
        app = server.streamable_http_app(stateless_http=True, host=a.host)
        from . import ratelimit
        if ratelimit.enabled():
            app = ratelimit.RateLimitMiddleware(app)     # public sign-in endpoints only
        import uvicorn
        uvicorn.run(app, host=a.host, port=a.port, log_level="info",
                    proxy_headers=False)   # ratelimit reads X-Forwarded-For itself
    elif a.host in LOOPBACK:
        mcp.run("streamable-http", host=a.host, port=a.port)
    else:
        sys.exit("Refusing to listen on %s without sign-in: anyone reaching it would see the jobs "
                 "of the account running this server. Set SHERLOCK_AUTH_* (auth/config.py)." % a.host)


if __name__ == "__main__":
    main()
