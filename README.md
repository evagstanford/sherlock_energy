# sherlock-energy (starter code)

Job efficiency and energy assistant for Stanford's Sherlock cluster.
One core library, several ways to reach people:

```
                    ┌── sh_energy command (Sherlock login nodes)
 tools.py (core) ───┼── job-end summary (Slurm epilog → job output)
   checks.py        ├── MCP server (Claude, ChatGPT, Claude Code, ...)
   energy.py        └── (later) web tool the summary links to
   slurm.py
```

Every channel calls the same functions in `tools.py`, so they all give the same answer.

## Files

| File | What it does |
|---|---|
| `sherlock_energy/slurm.py` | Reads job data (`sacct`) and partitions (`sinfo`). Read-only. |
| `sherlock_energy/checks.py` | Parses sbatch scripts, explains them in plain language, and runs the **error-catalog rules**. |
| `sherlock_energy/energy.py` | Energy model. **Placeholder numbers: replace with the previous intern's model.** |
| `sherlock_energy/tools.py` | The 7 tools + `job_end_summary()`. |
| `sherlock_energy/mcp_server.py` | Wraps the tools for MCP (Python SDK v2). |
| `sherlock_energy/cli.py` | The `sh_energy` command. |
| `sherlock_energy/sample_data.py` | Fake `sacct`/`sinfo` data so everything runs off-Sherlock. |
| `tests/` | 29 tests; start of your test matrix. |
| `examples/` | A messy and a clean sbatch script. |

## Try it (anywhere, with sample data)

```bash
pip install -e ".[mcp,test]"
export SHERLOCK_ENERGY_FAKE=1 SHERLOCK_ENERGY_USER=jdoe

sh_energy 4417                       # efficiency + energy of a job
sh_energy 4417 --advice              # right-sized #SBATCH lines
sh_energy check examples/messy.sbatch
sh_energy recent
sh_energy summary 4417               # job-end message (silent for efficient jobs)
python -m pytest -q
```

Sample jobs: 4417 (idle GPUs, over-requested memory), 4418 (efficient),
4419 (out of memory), 4420 (timeout, idle cores), 5001 (another user's; access denied).

## On Sherlock (real data)

Leave `SHERLOCK_ENERGY_FAKE` unset. The CLI runs `sacct` as you, so you see only your jobs.

## Connect the MCP server to an AI app

Local testing with Claude Code:
```bash
claude mcp add sherlock-energy -- python -m sherlock_energy.mcp_server
```
Then ask things like "check this sbatch script" or "why did job 4417 use so much energy?"

Remote (HTTP): `python -m sherlock_energy.mcp_server --http --port 8000`.
**Do not expose this publicly until Stanford SSO is wired in** (see TODO 1).

## Job-end summary (Slurm epilog)

SRCC would call something like this when each job ends, appending to the job's output:
```bash
sh_energy summary "$SLURM_JOB_ID" >> "$JOB_OUTPUT_FILE"
```
How the output file is found and which user runs it depends on Sherlock's setup; discuss with SRCC.

## TODO before real use

1. **Identity for remote use.** `slurm.current_user()` must take the SUNet ID from the verified SSO token. Never from text the AI or user provides.
2. **Energy model.** Replace `energy.POWER` (and the formula if needed) with the previous intern's method and Sherlock's real CPU/GPU power figures and PUE.
3. **Ask SRCC:** Is `ConsumedEnergy` recorded (which plugin: RAPL or IPMI)? Is GPU utilization (`gres/gpuutil`) recorded? Can the epilog append to job output?
4. **Partitions.** Check `fetch_partitions()` against real `sinfo` output; the sample limits are examples only.
5. **Thresholds.** `LOW_EFFICIENCY = 0.5` and the 25% / 50% safety margins are guesses. Tune them with real job data.
6. **Multi-node jobs.** `MaxRSS` is per task, so memory use is underestimated for multi-node jobs.
7. **Logging.** For impact measurement, log each tool call (user, tool, job ID, findings) — decide retention for pasted scripts.

## Adding a rule to the error catalog

Write a function in `checks.py` that takes `(req, partitions)` and returns a list of `Finding`s,
append it to `RULES`, and add a test in `tests/test_tools.py`. Give each finding a stable `code`
so you can count how often each mistake occurs.
