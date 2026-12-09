# sherlock-energy

Job efficiency and energy assistant for Stanford's Sherlock cluster.
One core library, several ways to reach people:

```
                    ┌── sh_energy command (Sherlock login nodes)
 tools.py (core) ───┼── job-end summary (Slurm epilog → job output)
   checks.py        ├── MCP server (Claude, ChatGPT, Claude Code, ...)
   energy.py        └── remote MCP server with Stanford sign-in (https://stanford-sustainable-compute.stanford.edu)
   slurm.py
```

Every channel calls the same functions in `tools.py`, so they all give the same answer.

## Files

| File | What it does |
|---|---|
| `sherlock_energy/slurm.py` | Reads job data (`sacct`) and partitions (`sinfo`). Read-only. |
| `sherlock_energy/checks.py` | Parses sbatch scripts, explains them in plain language, and runs the **error-catalog rules**. |
| `sherlock_energy/energy.py` | Estimate model. Finished jobs use Slurm's measured `ConsumedEnergy`, pro-rated to the job's share of its node (`nodes.py`); this model covers what can't be measured: script estimates before a job runs, savings from right-sizing, and jobs with no measurement. Its power figures are still placeholders (see Open items 2). |
| `sherlock_energy/tools.py` | The tools (script review, job check, usage summary + comparison with other users) and `job_end_summary()`. |
| `sherlock_energy/mcp_server.py` | Wraps the tools for MCP (Python SDK v2), named after workflow steps. Also lists the planned tools and what to consider for each. |
| `sherlock_energy/cli.py` | The `sh_energy` command. |
| `sherlock_energy/pipeline.py` | sacct → CSV export → comparison stats. Run on Sherlock via `examples/sacct_pipeline.sbatch`. |
| `sherlock_energy/build_stats.py` | Builds the anonymized comparison file from a sacct CSV export. |
| `sherlock_energy/nodes.py` | Node table (cores, GPUs, GPU model) and each job's share of its node, used to pro-rate measured energy. |
| `sherlock_energy/server_data.py` | Splits an export into one CSV per user + `meta.json`: the folder the Cloud Run server reads. |
| `sherlock_energy/sample_data.py` | Fake `sacct`/`sinfo` data so everything runs off-Sherlock. |
| `sherlock_energy/ratelimit.py` | Per-IP limits on the public sign-in endpoints of the remote server. |
| `sherlock_energy/audit.py` | One structured log line per tool call and sign-in event (no script text, no tokens). |
| `sherlock_energy/audit_report.py` | Audit sweep: active users, every call, sign-ins, security findings. |
| `AUDIT.md` | How the audit trail, dashboard, alerts and Cloud deployment fit together. |
| `scripts/check_deployment.sh` | Read-only check of which DEPLOY.md steps are done in a project. |
| `sherlock_energy/auth/` | Stanford sign-in for the remote server: an OAuth proxy in front of Google. See its `__init__.py`. |
| `tests/` | 122 tests (42 for sign-in, in `test_auth.py`). Run with `python -m pytest -q`. |
| `examples/` | A messy and a clean sbatch script, plus the nightly sacct pipeline job (`sacct_pipeline.sbatch`, `.scrontab`). |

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

4. **Server data.** `--server-dir` (the sbatch passes `$DATA_DIR/server`) splits the export into
   `users/<user>.csv` (only the columns the server reads), plus `stats.json`, `partitions.json`
   (from `sinfo`) and `meta.json`. See `sherlock_energy/server_data.py`.

To feed the server on GCP, set `GCS_DEST`: the job mirrors the server folder to `$GCS_DEST/current/`,
which Cloud Run mounts (`SHERLOCK_ENERGY_DATA_DIR`). Setup, and running it nightly with
`examples/sacct_pipeline.scrontab`: DEPLOY.md step 10. The full CSV is copied only with `GCS_UPLOAD_CSV=1`.
The sbatch keeps the 7 newest dated CSVs in `$DATA_DIR` and deletes older ones.

Try data-dir mode locally on an existing export:
```bash
python -m sherlock_energy.server_data ~/Downloads/sacct_energy.csv --stats ~/Downloads/sacct_energy_stats.json \
  --out ~/Downloads/server_data --no-partitions
SHERLOCK_ENERGY_DATA_DIR=~/Downloads/server_data SHERLOCK_ENERGY_USER=<username> sh_energy recent --days 7
```

```bash
sbatch --export=ALL,GCS_DEST=gs://BUCKET/sherlock_energy,GCS_PROJECT=PROJECT_ID examples/sacct_pipeline.sbatch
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

Local HTTP, no sign-in: `python -m sherlock_energy.mcp_server --http --port 8000` (localhost only;
it refuses any other `--host` unless sign-in is configured).

## Remote server with Stanford sign-in (Google Cloud Run)

Live at **<https://stanford-sustainable-compute.stanford.edu>**.

Users add the server's URL in their AI app, sign in with their Stanford Google account, and
every tool answers only for their SUNet ID (taken from the verified token, never from the AI).
How it works and why: `sherlock_energy/auth/__init__.py` and the top of `auth/provider.py`.

How users connect:
- **Claude Code on Sherlock (or any SSH session):** open <https://stanford-sustainable-compute.stanford.edu/cli> in any browser, sign
  in with Stanford, and paste the one command it shows into the terminal. Lasts 30 days.
- **Claude Code on your own computer:** `claude mcp add --transport http sherlock-energy https://stanford-sustainable-compute.stanford.edu/mcp`,
  then `/mcp` → Authenticate.
- **claude.ai / Claude Desktop, personal plan (Pro, Max):** Settings → Connectors → Add custom connector →
  `https://stanford-sustainable-compute.stanford.edu/mcp`, then Connect and sign in with Stanford.
- **claude.ai / Claude Desktop, organization plan (Team, Enterprise):** members can't add custom connectors
  (claude.ai says to ask your organization). An Owner adds it once for everyone:
  Organization settings → Connectors → Add → Custom → Web, URL `https://stanford-sustainable-compute.stanford.edu/mcp`,
  sign-in method **OAuth**. Each member then goes to Customize → Connectors, finds it, and clicks Connect to
  sign in with their own Stanford account.
  **Don't use Auto-connect or an API key for this connector.** Both give everyone one shared sign-in, so every
  member would see the jobs of whoever authorized it. With OAuth, each person signs in and sees only their own jobs.

If someone on Sherlock uses `/mcp` → Authenticate anyway, the sign-in page asks where Claude Code
is running. If they pick "another machine over SSH", the last page shows the URL to paste back
into Claude Code (with a Copy button), so they never hit "site can't be reached".

**Deploying:** step-by-step instructions for a fresh Google Cloud project are in [`DEPLOY.md`](DEPLOY.md)
(the `Dockerfile` here is what Cloud Run builds). All settings: `sherlock_energy/auth/config.py`.

## Job-end summary (Slurm epilog)

SRCC would call something like this when each job ends, appending to the job's output:
```bash
sh_energy summary "$SLURM_JOB_ID" >> "$JOB_OUTPUT_FILE"
```
How the output file is found and which user runs it depends on Sherlock's setup; discuss with SRCC.

## Open items before wider rollout

1. **Identity for remote use.** Built (`auth/`). Open items:
   - **Confirm with University IT** that every stanford.edu Google account's primary address is `<SUNetID>@stanford.edu`. The SUNet ID is taken from the email; a functional or sponsored account whose address happened to equal someone's SUNet ID would see their jobs. Safer long-term: Stanford's own OIDC login (which returns the SUNet ID directly; swap `auth/upstream.py`) or a directory lookup on the Google account ID.
   - **Rate limits**: built for the public sign-in endpoints (`ratelimit.py`, per IP, per instance). Cloud Armor in front is still the stronger, shared limit; keep `--max-instances` set.
   - **Sign-out delay**: access tokens are checked by signature only, so they work for up to 15 min after sign-out or a detected stolen token, and someone who leaves Stanford keeps access until their 30-day sign-in expires. Shorten `SHERLOCK_AUTH_SESSION_TTL`, or add a revoked-session check, if that's too long.
   - **Data source**: built (nightly export → Cloud Storage → `SHERLOCK_ENERGY_DATA_DIR`, DEPLOY.md step 10). Confirm with SRCC that the export may leave Sherlock.
2. **Energy model.** Replace `energy.POWER` (and the formula if needed) with the previous intern's method and Sherlock's real CPU/GPU power figures and PUE.
3. **Job-end summary.** Ask SRCC whether the Slurm epilog can append it to job output (see "Job-end summary" above).
4. **Partitions.** Check `fetch_partitions()` against real `sinfo` output; the sample limits are examples only.
5. **Thresholds.** `LOW_EFFICIENCY = 0.5` and the 25% / 50% safety margins are guesses. Tune them with real job data.
6. **Multi-node jobs.** `MaxRSS` is per task, so memory use is underestimated for multi-node jobs.

## Adding a rule to the error catalog

Write a function in `checks.py` that takes `(req, partitions)` and returns a list of `Finding`s,
append it to `RULES`, and add a test in `tests/test_tools.py`. Give each finding a stable `code`
so you can count how often each mistake occurs.
