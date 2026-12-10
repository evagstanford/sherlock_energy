# sherlock-energy

Job efficiency and energy assistant for Stanford's Sherlock cluster.

**Status: beta.** The remote server runs at <https://stanford-sustainable-compute.stanford.edu>
with Stanford sign-in. Some approvals are still pending before wider rollout: see
[Known limitations and pending approvals](#known-limitations-and-pending-approvals).

- [What it does](#what-it-does)
- [How users connect](#how-users-connect)
- [Data, identity and logging](#data-identity-and-logging)
- [Documentation](#documentation)
- [Known limitations and pending approvals](#known-limitations-and-pending-approvals)
- [Development](#development)
- [License](#license)

---

## What it does

Sherlock users ask an AI assistant (Claude, or any app that supports MCP) about their own Slurm
work, and every answer includes the energy involved:

| Tool | What it answers |
|---|---|
| `review_job_script` | Explains an sbatch script, flags common mistakes, estimates its energy before it runs |
| `check_job` | Efficiency, energy and right-sized `#SBATCH` lines for one finished job |
| `list_my_jobs` | Recent jobs with CPU, memory and GPU use and energy |
| `summarize_my_usage` | Usage over a period, compared anonymously with other Sherlock users |
| `describe_partitions` | Sherlock partitions and their limits |

The tools are named after steps in normal Slurm work, not after energy, so the AI reaches for
them during ordinary work and energy comes up without anyone asking.

**All tools are read-only.** The server never submits, changes or cancels jobs. When a script is
ready, the user runs `sbatch` themselves.

One core library serves every channel, so they all give the same answer:

```
                    ┌── sh_energy command (Sherlock login nodes)
 tools.py (core) ───┼── job-end summary (Slurm epilog → job output)
   checks.py        ├── local MCP server (Claude Code, Claude Desktop, ...)
   energy.py        └── remote MCP server with Stanford sign-in (Google Cloud Run)
   slurm.py
```

---

## How users connect

Users add the server in their AI app and sign in with their Stanford Google account.

| Where | How |
|---|---|
| **claude.ai / Claude Desktop** | Settings → Connectors → Add custom connector → `https://stanford-sustainable-compute.stanford.edu/mcp` |
| **Claude Code on Sherlock** (or any SSH session) | Open <https://stanford-sustainable-compute.stanford.edu/cli> in any browser, sign in, and paste the one command it shows into the terminal. Lasts 30 days. |
| **Claude Code on your own computer** | `claude mcp add --transport http sherlock-energy https://stanford-sustainable-compute.stanford.edu/mcp`, then `/mcp` → Authenticate |

If someone on Sherlock uses `/mcp` → Authenticate anyway, the sign-in page asks where Claude Code
is running. Choosing "another machine over SSH" shows the URL to paste back into Claude Code.

---

## Data, identity and logging

A short summary for reviewers. Details are in [AUDIT.md](AUDIT.md) and [DEPLOY.md](DEPLOY.md).

- **Identity.** Users sign in with Google, restricted to `@stanford.edu` accounts. The server
  takes the SUNet ID from the verified token. No tool takes a username, so neither the AI nor
  the user can ask for someone else's jobs. Design: `sherlock_energy/auth/__init__.py` and the
  top of `auth/provider.py`.
- **Job data.** A nightly job on Sherlock exports finished jobs (`sacct`) and copies them to a
  private Cloud Storage bucket, split into one file per user. The server mounts the bucket
  read-only and opens only the signed-in user's file. Exports contain job names but no job paths
  or node lists. See DEPLOY.md step 10.
- **Comparison with other users** uses percentiles only, with no usernames.
- **Secrets** (token signing key, Google client secret) live in Secret Manager. Sign-in state
  lives in Firestore and expires on its own.
- **Audit trail.** Every tool call and sign-in event is logged as one structured entry, with a
  dashboard and email alerts. Pasted scripts and tokens are never logged. See [AUDIT.md](AUDIT.md).
- **Public endpoints** are rate-limited per IP (`ratelimit.py`). DEPLOY.md step 12 adds a load
  balancer with Cloud Armor for a shared limit.

---

## Documentation

| Document | For |
|---|---|
| [DEPLOY.md](DEPLOY.md) | Setting up the server in a Google Cloud project, step by step, plus day-to-day operations and troubleshooting |
| [AUDIT.md](AUDIT.md) | What the server records, how users are kept out of each other's data, the dashboard and alerts, and the current approval status |
| `sherlock_energy/auth/config.py` | Every server setting (`SHERLOCK_AUTH_*`) with its default |
| `scripts/check_deployment.sh` | Read-only check of which DEPLOY.md steps are done in a project |

---

## Known limitations and pending approvals

**Approvals**

1. **Data leaving Sherlock.** Confirm with SRCC that the nightly cluster-wide `sacct` export may
   be copied to Google Cloud. Status is tracked in [AUDIT.md](AUDIT.md#status-and-open-approvals).
2. **Identity rule.** Confirm with University IT that every stanford.edu Google account's primary
   address is `<SUNetID>@stanford.edu`. A functional or sponsored account whose address equalled
   someone's SUNet ID would see that person's jobs. Longer term, Stanford's own OIDC login (which
   returns the SUNet ID directly; swap `auth/upstream.py`) or a directory lookup would remove this
   assumption.
3. **Audit log retention.** Confirm how long per-user activity logs may be kept (default 1 year).
4. **Job-end summary.** Ask SRCC whether the Slurm epilog can append it to job output
   (see [Job-end summary](#job-end-summary-slurm-epilog)).

**Known limitations**

- **Sign-out delay.** Access tokens are checked by signature only, so they keep working for up to
  15 minutes after sign-out. Someone who leaves Stanford keeps access until their 30-day sign-in
  expires. Shorten `SHERLOCK_AUTH_SESSION_TTL`, or add a revoked-session check, if that's too long.
- **Energy estimates.** Finished jobs use Slurm's measured `ConsumedEnergy`, pro-rated to the job's
  share of its node. The model in `energy.py` covers what can't be measured (script estimates,
  savings from right-sizing, jobs with no measurement). Its power figures are placeholders until
  Sherlock's real CPU/GPU power figures and PUE are added.
- **Partition limits** come from `sinfo` on Sherlock. `fetch_partitions()` still needs checking
  against real `sinfo` output; off-cluster, example limits are used.
- **Thresholds.** `LOW_EFFICIENCY = 0.5` and the 25% / 50% safety margins are first guesses, to be
  tuned with real job data.
- **Multi-node jobs.** `MaxRSS` is per task, so memory use is underestimated for multi-node jobs.

---

## Development

### Files

| File | What it does |
|---|---|
| `sherlock_energy/slurm.py` | Reads job data (`sacct`) and partitions (`sinfo`). Read-only. |
| `sherlock_energy/checks.py` | Parses sbatch scripts, explains them in plain language, and runs the **error-catalog rules**. |
| `sherlock_energy/energy.py` | Energy estimate model (see Known limitations). |
| `sherlock_energy/nodes.py` | Node table (cores, GPUs, GPU model) and each job's share of its node, used to pro-rate measured energy. |
| `sherlock_energy/tools.py` | The tools and `job_end_summary()`. |
| `sherlock_energy/mcp_server.py` | Wraps the tools for MCP (Python SDK v2). |
| `sherlock_energy/cli.py` | The `sh_energy` command. |
| `sherlock_energy/auth/` | Stanford sign-in for the remote server: an OAuth proxy in front of Google. See its `__init__.py`. |
| `sherlock_energy/ratelimit.py` | Per-IP limits on the public sign-in endpoints. |
| `sherlock_energy/audit.py` | One structured log line per tool call and sign-in event. |
| `sherlock_energy/audit_report.py` | Audit sweep: active users, every call, sign-ins, security findings. |
| `sherlock_energy/pipeline.py` | sacct → CSV export → comparison stats. Run on Sherlock via `examples/sacct_pipeline.sbatch`. |
| `sherlock_energy/build_stats.py` | Builds the anonymized comparison file from a sacct CSV export. |
| `sherlock_energy/server_data.py` | Splits an export into one CSV per user + `meta.json`: the folder the server reads. |
| `sherlock_energy/sample_data.py` | Sample `sacct`/`sinfo` data so everything runs off-Sherlock. |
| `scripts/` | Google Cloud setup and checks: `check_deployment.sh`, `setup_audit.sh`, `setup_load_balancer.sh`. |
| `monitoring/audit_dashboard.json` | Cloud Monitoring dashboard, installed by `setup_audit.sh`. |
| `examples/` | A messy and a clean sbatch script, plus the nightly export job (`sacct_pipeline.sbatch`, `.scrontab`). |
| `tests/` | 122 tests (42 for sign-in). |
| `Dockerfile` | The container Cloud Run builds. |

### Try it with sample data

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

### On Sherlock

Leave `SHERLOCK_ENERGY_FAKE` unset. The CLI runs `sacct` as you, so you see only your jobs.

### Local MCP server

```bash
claude mcp add sherlock-energy -- python -m sherlock_energy.mcp_server
```

Then ask things like "how much energy will this script use?", "how do I compare to other
Sherlock users?" or "why did job 4417 fail?"

Local HTTP, no sign-in: `python -m sherlock_energy.mcp_server --http --port 8000`. It listens on
localhost only and refuses any other `--host` unless sign-in is configured.

### On a sacct export (on your laptop)

The tools can read a comma-separated `sacct` export instead of running `sacct`.
**The CSV holds other users' data. Leave it where it is** and point at it by path; never copy
it into this repo (`.gitignore` blocks `*.csv` and `*_stats.json` as a safety net).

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
```

With Claude Code, pass the same variables to the MCP server:

```bash
claude mcp add sherlock-energy \
  -e SHERLOCK_ENERGY_CSV=$HOME/Downloads/sacct_energy.csv \
  -e SHERLOCK_ENERGY_STATS=$HOME/Downloads/sacct_energy_stats.json \
  -e SHERLOCK_ENERGY_USER=<username> \
  -- python -m sherlock_energy.mcp_server
```

Each lookup scans the file (a few seconds for 1 GB); the MCP server caches results while it runs.

**Measured energy is per node.** Sherlock measures `ConsumedEnergy` with `acct_gather_energy/ipmi`
(`Node=DCMI`): the whole node's input power, given in full to every job on the node. To pro-rate
it, save the node table and point at it:

```bash
# on Sherlock (-a includes hidden owner partitions; %f holds GPU_SKU, the GPU model)
sinfo -a -N -h -o "%N %c %G %f" | sort -u > ~/sherlock_nodes.txt
export SHERLOCK_ENERGY_NODES=~/Downloads/sherlock_nodes.txt     # on your laptop, next to the CSV
```

Each job then gets `share = w_gpu × GPU share + (1 − w_gpu) × core share` of the measured value
(formula and GPU watts in `nodes.py`). Jobs on nodes missing from the table keep the whole-node value.

### Making a sacct export (on Sherlock)

`pipeline.py` makes the CSV that CSV mode and `build_stats` read, then builds the stats file:

```bash
cd sherlock_energy                                  # repo root
sbatch examples/sacct_pipeline.sbatch               # last 30 days -> ../data/sacct_upto_<today>.csv + _stats.json
sbatch examples/sacct_pipeline.sbatch --days 90     # extra options go to pipeline.py
python -m sherlock_energy.pipeline --help
```

1. **Extract.** It runs `sacct -a` with job steps, one UTC day at a time. Each job is kept only
   in the day it ended, so long jobs appear once and running jobs are skipped.
2. **Transform.** Step rows are folded into the job's main row (largest `MaxRSS`, largest
   `gres/gpuutil`). The result is one row per job, `User` first, with UTC times.
3. **Stats.** It runs `build_stats` on the result. Use `--no-stats` to skip this. The stats file
   covers the exported period unless you pass `--stats-days`.
4. **Server data.** `--server-dir` (the sbatch passes `$DATA_DIR/server`) splits the export into
   `users/<user>.csv` (only the columns the server reads), plus `stats.json`, `partitions.json`
   (from `sinfo`) and `meta.json`. See `sherlock_energy/server_data.py`.

The CSV holds every user's usernames and job names. It's written with mode 640, its folder with
mode 750, and the sbatch keeps only the 7 newest dated CSVs.

To feed the remote server, set `GCS_DEST`: the job mirrors the server folder to
`$GCS_DEST/current/`, which Cloud Run mounts. Setup and the nightly schedule
(`examples/sacct_pipeline.scrontab`) are in DEPLOY.md step 10. The full CSV is uploaded only
with `GCS_UPLOAD_CSV=1`.

Try data-dir mode locally on an existing export:

```bash
python -m sherlock_energy.server_data ~/Downloads/sacct_energy.csv --stats ~/Downloads/sacct_energy_stats.json \
  --out ~/Downloads/server_data --no-partitions
SHERLOCK_ENERGY_DATA_DIR=~/Downloads/server_data SHERLOCK_ENERGY_USER=<username> sh_energy recent --days 7
```

### Job-end summary (Slurm epilog)

SRCC would call something like this when each job ends, appending to the job's output:

```bash
sh_energy summary "$SLURM_JOB_ID" >> "$JOB_OUTPUT_FILE"
```

How the output file is found and which user runs it depends on Sherlock's setup.

### Adding a rule to the error catalog

Write a function in `checks.py` that takes `(req, partitions)` and returns a list of `Finding`s,
append it to `RULES`, and add a test in `tests/test_tools.py`. Give each finding a stable `code`
so you can count how often each mistake occurs.

---

## License

BSD 3-Clause. See [LICENSE](LICENSE).
