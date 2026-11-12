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
| `sherlock_energy/tools.py` | The tools (script review, job check, usage summary + comparison with other users) and `job_end_summary()`. |
| `sherlock_energy/mcp_server.py` | Wraps the tools for MCP (Python SDK v2), named after workflow steps. Also lists the planned tools and what to consider for each. |
| `sherlock_energy/cli.py` | The `sh_energy` command. |
| `sherlock_energy/pipeline.py` | sacct → CSV export → comparison stats. Run on Sherlock via `examples/sacct_pipeline.sbatch`. |
| `sherlock_energy/build_stats.py` | Builds the anonymized comparison file from a sacct CSV export. |
| `sherlock_energy/nodes.py` | Node table (cores, GPUs, GPU model) and each job's share of its node, used to pro-rate measured energy. |
| `sherlock_energy/sample_data.py` | Fake `sacct`/`sinfo` data so everything runs off-Sherlock. |
| `tests/` | 50 tests; start of your test matrix. |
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

## On a sacct export (real data, on your laptop)

The tools can read a comma-separated `sacct` export instead of running `sacct`.
**The CSV stays where it is.** Point at it by path; never copy it into this repo
(`.gitignore` blocks `*.csv` and `*_stats.json` as a safety net).

```bash
export SHERLOCK_ENERGY_CSV=~/Downloads/sacct_energy.csv     # turns on CSV mode
unset SHERLOCK_ENERGY_FAKE

# 1. Build the comparison file once per export (~25 s for 3M rows).
#    Writes ~/Downloads/sacct_energy_stats.json: percentiles only, no usernames.
python -m sherlock_energy.build_stats "$SHERLOCK_ENERGY_CSV" --days 30
export SHERLOCK_ENERGY_STATS=~/Downloads/sacct_energy_stats.json

# 2. Pick whose jobs to view: any username in the CSV's User column.
export SHERLOCK_ENERGY_USER=<username>

sh_energy recent --days 7        # "last 7 days" counts back from the newest job in the file
sh_energy <job id>               # JobID (e.g. 42628253_6) or JobIDRaw both work
sh_energy <job id> --advice
```

With Claude Code, pass the same variables to the MCP server:
```bash
claude mcp add sherlock-energy \
  -e SHERLOCK_ENERGY_CSV=$HOME/Downloads/sacct_energy.csv \
  -e SHERLOCK_ENERGY_STATS=$HOME/Downloads/sacct_energy_stats.json \
  -e SHERLOCK_ENERGY_USER=<username> \
  -- python -m sherlock_energy.mcp_server
```

Each lookup scans the file (a few seconds for 1 GB); the MCP server caches
results while it runs. Partition limits still come from the example table in
`sample_data.py`, since there's no `sinfo` off-cluster.

What the current export (`sacct -X`, March to October 2026, 490 users) can and can't show:
- **Energy: yes, but per node.** 99% of jobs have measured `ConsumedEnergy`. Sherlock measures it with
  `acct_gather_energy/ipmi` (`Node=DCMI`): the whole node's input power, given in full to every job on
  the node. 1-core jobs average ~180 W. To pro-rate it, save the node table and point at it:
  ```bash
  # on Sherlock (-a includes hidden owner partitions; %f holds GPU_SKU, the GPU model)
  sinfo -a -N -h -o "%N %c %G %f" | sort -u > ~/sherlock_nodes.txt
  export SHERLOCK_ENERGY_NODES=~/Downloads/sherlock_nodes.txt     # on your laptop, next to the CSV
  ```
  Each job then gets `share = w_gpu × GPU share + (1 − w_gpu) × core share` of the measured value
  (formula and GPU watts in `nodes.py`). Jobs on nodes missing from the table keep the whole-node value.
- **CPU and memory efficiency: no.** `TotalCPU` and `MaxRSS` live on job steps, which `-X` drops.
  Exports from `pipeline.py` (below) include them.
- **GPU model and utilization: no.** Only the GPU count is in `AllocTRES`.
- **Job names and exit codes: no** (columns not exported).

## Making a fresh sacct export (on Sherlock)

`pipeline.py` makes the CSV that CSV mode and `build_stats` read, then builds the stats file:

```bash
cd sherlock_energy                                  # repo root
sbatch examples/sacct_pipeline.sbatch               # last 30 days -> ../data/sacct_upto_<today>.csv + _stats.json
sbatch examples/sacct_pipeline.sbatch --days 90     # extra options go to pipeline.py
python -m sherlock_energy.pipeline --help
```

1. **Extract.** It runs `sacct -a` with job steps (no `-X`), one UTC day at a time.
   Each job is kept only in the day it ended, so long jobs appear once and running jobs are skipped.
2. **Transform.** Step rows are folded into the job's main row: the largest `MaxRSS`, and the
   largest `gres/gpuutil` (kept in `TRESUsageInAve`). The result is one row per job, `User` first, with UTC times.
   Without this, CSV-mode lookups miss the step rows, because steps have a blank `User`.
3. **Stats.** It runs `build_stats` on the result. Use `--no-stats` to skip this.

In a one-day test (2026-11-02, 121k jobs), `MaxRSS`/`TotalCPU` were filled for 99% of jobs and
`gres/gpuutil` for 6%, so CPU, memory and some GPU efficiency now work in CSV mode.
The CSV holds every user's usernames and job names. It's written with mode 640 and `.gitignore` blocks it.

The stats file covers the exported period unless you pass `--stats-days`, so a `--days 1` test is labeled 1 day, not 30.

To feed a server running on GCP, set `GCS_DEST` and the job copies the stats file there when it finishes
(also as `sacct_latest_stats.json`). The full CSV is copied only with `GCS_UPLOAD_CSV=1`.
See the header of `examples/sacct_pipeline.sbatch` for `GCS_KEY_FILE`.

```bash
sbatch --export=ALL,GCS_DEST=gs://BUCKET/sherlock_energy examples/sacct_pipeline.sbatch
```

## On Sherlock (real data)

Leave `SHERLOCK_ENERGY_FAKE` unset. The CLI runs `sacct` as you, so you see only your jobs.

## Connect the MCP server to an AI app

Local testing with Claude Code:
```bash
claude mcp add sherlock-energy -- python -m sherlock_energy.mcp_server
```
Then ask things like "how much energy will this script use?", "how much energy have my jobs used?",
"how do I compare to other Sherlock users?" or "why did job 4417 fail?"

MCP tools: `review_job_script`, `check_job`, `list_my_jobs`, `summarize_my_usage`, `describe_partitions`.
They're named after steps in normal Slurm work, not after energy, and every result includes energy,
so the AI reaches for them during ordinary work and energy comes up without anyone asking.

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
7. **Cluster comparison data.** Ask SRCC for an anonymized percentile file (format in `tools.py`, sample in `sample_data.CLUSTER_STATS`) and point `SHERLOCK_ENERGY_STATS` at it. Without it, the comparison says it's unavailable.
8. **Logging.** For impact measurement, log each tool call (user, tool, job ID, findings) — decide retention for pasted scripts.

## Adding a rule to the error catalog

Write a function in `checks.py` that takes `(req, partitions)` and returns a list of `Finding`s,
append it to `RULES`, and add a test in `tests/test_tools.py`. Give each finding a stable `code`
so you can count how often each mistake occurs.
