# Audit trail, dashboard and Cloud deployment

How the Sherlock Energy MCP server records who uses it, how to review that
(dashboard, alerts, terminal sweep), and how this code gets onto Google Cloud.
The step-by-step setup is in [DEPLOY.md](DEPLOY.md). This page explains how the
pieces fit together.

- [What the server records](#what-the-server-records)
- [How users are kept out of each other's data](#how-users-are-kept-out-of-each-others-data)
- [Reviewing usage](#reviewing-usage): dashboard, alerts, terminal sweep, SQL
- [How the code reaches Google Cloud](#how-the-code-reaches-google-cloud)
- [Running it long-term](#running-it-long-term): alert address, who can read the log, retention lock
- [Status and open approvals](#status-and-open-approvals)
- [Files](#files)

---

## What the server records

Every tool call and every sign-in event writes **one JSON line** to stderr
(`sherlock_energy/audit.py`). Cloud Run sends stderr to Cloud Logging, which
turns each line into a structured entry you can filter on, e.g.
`jsonPayload.event="tool_call" AND jsonPayload.user="jdoe"`.

### Events

| `event` | When | Severity |
|---|---|---|
| `tool_call` | Every tool call, including failed and crashed ones | INFO / WARNING / ERROR |
| `sign_in` | Google sign-in finished, session started (Claude app) | INFO |
| `cli_token_issued` | Personal token made at `/cli` (Claude Code on Sherlock) | INFO |
| `sign_in_refused` | Not a Stanford account, or not a SUNet ID address | NOTICE |
| `sign_in_failed` | Google unreachable, or it refused the server's client secret | ERROR |
| `consent_denied` | User clicked Deny on the consent page | INFO |
| `sign_out` | A session was revoked by its app | INFO |
| `cli_token_revoked` | Personal token cancelled | INFO |
| `token_reuse` | A used code or refresh token came back after 30 s, so it was probably copied. The session is ended. | ALERT |
| `rate_limited` | Too many requests from one IP to a public sign-in endpoint | WARNING |
| `data_isolation` | A user's data file held another user's rows. They were dropped, never returned. | CRITICAL |

Each `tool_call` has an **`outcome`**:

| outcome | Meaning |
|---|---|
| `ok` | Answered |
| `denied` | Asked for a job that isn't theirs. Someone else's job and a non-existent one get the same answer, so nothing leaks. |
| `error` | Bad input, e.g. an invalid job ID |
| `crash` | Unexpected exception: logged, then raised |

### Fields on a tool call

```json
{"severity": "INFO", "event": "tool_call", "tool": "check_job", "user": "jdoe",
 "client": "14c1ca42-…", "via": "oauth", "session": "mMHyWa4D…",
 "args": {"job_id": "4417"}, "outcome": "ok", "ok": true, "ms": 41,
 "finding_codes": ["MEM_OVER_REQUEST"], "energy_kwh": 2.5,
 "message": "check_job user=jdoe ok"}
```

- `user`: the SUNet ID from the verified sign-in token, never from the AI or the user.
- `client` and `session`: tie the call back to its `sign_in` entry. `via` is
  `oauth` (Claude app) or `cli` (personal token).

**Never logged:**
- pasted sbatch scripts (only their length and a 12-character hash, so repeats can be counted)
- tokens
- job names
- any other user's data

---

## How users are kept out of each other's data

Four layers, and each can be checked in the logs:

1. **No tool takes a username.** Identity comes only from the signed access token
   (`mcp_server.signed_in_user`), so neither the AI nor the user can ask for someone
   else.
2. **Each lookup opens only `users/<that SUNet ID>.csv`** from the data bucket.
3. **Row filter.** Any row in that file whose `User` isn't the signed-in user is dropped.
   If that ever happens, a `data_isolation` CRITICAL event is logged. It means the nightly
   export split the data wrongly. Nothing is shown to the user.
4. **Job ownership check.** `check_job` confirms the job belongs to the user. If it doesn't,
   the user gets "No job N found" and the call is logged as `outcome: denied`.

The terminal sweep also flags two things that should always be 0:
- a session seen with more than one user
- a per-user tool call with no user

---

## Reviewing usage

All of this is created by one script, `scripts/setup_audit.sh`. It's safe to re-run:

```
 Cloud Run (server)
   │ stderr JSON lines
   ▼
 Cloud Logging ──► _Default bucket (30 days, Cloud Run's own)
   │
   ├─ sink "sherlock-audit" ──► log bucket "sherlock-audit"  (RETENTION_DAYS, Log Analytics / SQL)
   │                             also gets: sign-in page request logs (IP addresses),
   │                             /mcp requests refused with an error (bad or expired token),
   │                             Google Cloud admin audit logs (IAM, secrets, deploys)
   │
   └─ log-based metrics ──► Cloud Monitoring ──► dashboard "Sherlock Energy audit"
        sherlock_tool_calls        (tool, user, outcome, via)          └► alert policies → email
        sherlock_auth_events       (event, user)
        sherlock_security_events   (event)
```

### The dashboard

Cloud Console → **Monitoring → Dashboards → Sherlock Energy audit**.
`setup_audit.sh` also prints a direct link.

| Tile | What it shows |
|---|---|
| Active users, last 24 h | SUNet IDs with at least one tool call |
| Tool calls, last 24 h | All calls |
| Sign-ins, last 24 h | OAuth sign-ins + CLI tokens issued |
| Security events, last 24 h | `data_isolation` + `token_reuse` + crashes. Red if above 0. |
| Daily active users | One bar per day |
| Tool calls per hour, by tool | Which tools are used, and when |
| Tool call outcomes per hour | ok / denied / error / crash |
| Sign-in events per day | Sign-ins, refusals, sign-outs, … stacked |
| Sign-ins, sign-outs and refusals | Live log panel of every non-tool event |
| Denied, failed and crashed tool calls | Live log panel |
| Every tool call | Live log panel: the full call log |

How it works:

- The charts come from the three **log-based metrics**. Cloud Logging counts each matching
  entry as it arrives.
- "Active users" groups calls by the `user` label and counts the groups. Expect it to be
  approximate, especially on quiet days. For exact numbers, use the terminal sweep or the SQL below.
- The log panels read the logs directly, so they are exact and clickable.
- Charts only fill from the moment the metrics exist. There's no backfill. The log panels
  can still show the last 30 days.

### Alerts

Created only when `ALERT_EMAIL` is set:

- **Sherlock Energy: security event** (CRITICAL). Fires at once on any `data_isolation`,
  `token_reuse` or crashed call, at most one email per 5 minutes. The email explains what
  each one means.
- **Sherlock Energy: many denied job lookups** (WARNING). Fires when one user makes more than
  20 denied lookups in an hour. That's someone guessing job IDs, or an AI looping on a typo.

### Terminal sweep

`sherlock_energy/audit_report.py` needs only `gcloud auth login`. Run it from the repo folder,
with your real project ID in `$PROJECT_ID`:

```bash
PROJECT_ID=$(gcloud config get-value project)     # or set it by hand
python3 -m sherlock_energy.audit_report --project $PROJECT_ID --days 30
python3 -m sherlock_energy.audit_report --project $PROJECT_ID --days 90 --calls-csv calls.csv
python3 -m sherlock_energy.audit_report --project $PROJECT_ID --bucket _Default   # before setup_audit.sh
python3 -m sherlock_energy.audit_report --file saved-logs.json                    # offline
```

It prints:

- active users (24 h, 7 d, 30 d)
- calls by tool, outcome and user, with each user's first-seen time
- sign-ins, refusals with reasons, sign-outs, rate-limited IPs
- denied lookups per user
- **rejected /mcp requests**, by status and IP address. These are requests Cloud Run turned away
  (bad, expired or forged sign-in token) before any tool ran, so the server itself never logs
  them. 401s are routine: an app's 15-minute token expires and it gets a new one. Hundreds from
  one address, or many 403s, are worth a look.
- a **Security** section

It exits with **code 2** if the Security section found anything, so a scheduled run can alert
on it, and **code 1** if it can't read the logs. In that case it prints gcloud's own message
and a hint. The most common one is an expired gcloud sign-in, fixed with `gcloud auth login`. `--calls-csv` writes every tool call to a spreadsheet, for a records request or a review.

### SQL

Use Cloud Console → Logging → **Log Analytics**, on the `sherlock-audit` bucket. DEPLOY.md
step 11 has ready-made queries:

- daily active users
- every sign-in and sign-out
- one user's full history

---

## How the code reaches Google Cloud

### The pieces

```
 your laptop (this folder)                       Google Cloud project
 ────────────────────────                        ───────────────────────────────────────────
 gcloud run deploy --source .  ── upload ──►  Cloud Build: builds Dockerfile
                                               └► Artifact Registry: stores the image
                                                  └► Cloud Run "sherlock-energy": new revision
                                                       ├ runs as sherlock-energy-run (service account)
                                                       ├ secrets from Secret Manager (signing key, Google secret)
                                                       ├ sign-in state in Firestore ("oauth" collection)
                                                       └ /data = Cloud Storage bucket, read-only

 Sherlock (scrontab, nightly) ── sacct export ──► gs://$PROJECT_ID-sherlock-data/sherlock_energy/current/
```

Users connect Claude to `<service URL>/mcp` and sign in with Stanford Google. The service
URL is printed by `gcloud run deploy` and by `scripts/check_deployment.sh`.

### Deploying a code change

From this folder (the one with `Dockerfile`):

```bash
gcloud run deploy sherlock-energy --source . --region us-west1
```

- **Keeps the service's settings.** Environment variables, secrets and the data volume carry
  over. Only the code changes.
- **Uploads the folder as it is on disk,** including uncommitted edits. Commit first, so you
  know what's live.
- **Don't re-run DEPLOY.md's step 7 command** once real data is on. Its `--set-env-vars`
  replaces every setting and puts the server back on sample data.

Check afterwards:

```bash
bash scripts/check_deployment.sh       # PASS/FAIL/WARN for each DEPLOY.md step, changes nothing
```

### First-time setup of the audit pieces

```bash
gcloud components install alpha beta                     # used for alerts
RETENTION_DAYS=30 ALERT_EMAIL=<you>@stanford.edu bash scripts/setup_audit.sh
```

Options, at the top of the script:

| Option | Default | Effect |
|---|---|---|
| `RETENTION_DAYS` | 365 | How long the audit bucket keeps entries |
| `ALERT_EMAIL` | (none) | Where alerts go. No alerts without it. |
| `DATA_ACCESS_LOGS=1` | off | Log every read of the job-data bucket by anyone except the server. It edits the project's IAM audit settings. |
| `LINK_BIGQUERY=1` | off | BigQuery view of the audit bucket, for Looker Studio |

### Installing gcloud on a Mac

On the Mac used here, Homebrew's `brew install --cask gcloud-cli` failed: its Python 3.15 was
broken (a `pyexpat` / `libexpat` error). What worked was Google's installer, pointed at the
python.org Python 3.12:

```bash
export CLOUDSDK_PYTHON=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3
echo 'export CLOUDSDK_PYTHON=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3' >> ~/.zshrc
curl https://sdk.cloud.google.com | bash
exec -l $SHELL
gcloud auth login                     # your @stanford.edu account
gcloud config set project <project ID>
```

Two tips:

- **Pasting into zsh:** don't paste lines with `# comments`. zsh doesn't treat `#` as a
  comment, so an apostrophe in a comment leaves the shell waiting at `quote>`. Press Ctrl+C
  to get out.
- **No local install at all:** <https://shell.cloud.google.com> (Cloud Shell) has gcloud ready.
  Clone the repo there, or upload a zip.

---

## Running it long-term

The code and setup script record everything. Three decisions about running it are left to
whoever owns the Google Cloud project, with SRCC and University IT. Make them before wider rollout.

1. **Send alerts to a group, not a person.** `ALERT_EMAIL` takes one address. Use a team or SRCC
   mailing list, so alerts still reach someone when people move on. Re-run
   `RETENTION_DAYS=30 ALERT_EMAIL=<list>@stanford.edu PROJECT_ID=$PROJECT_ID bash scripts/setup_audit.sh`
   to add it (keep `RETENTION_DAYS` at the agreed value: the script's default is 365), then remove the old channel under Monitoring → Alerting → Edit notification channels.
2. **Decide who can read the audit log, and limit access to them.** It records which researchers
   used the tool, when, and from which IP address. Anyone with a project-wide role that can read
   logs (Owner, Editor, Viewer, Logs Viewer and similar) may be able to read it. Check IAM &
   Admin → IAM, list the people who should have access, ask SRCC/IT to approve the list along
   with the retention period, and remove those roles from everyone else.
3. **Lock the retention period once it's decided.** Until then, any project Owner can shorten
   it or delete the `sherlock-audit` bucket. Those changes are themselves logged, but a locked
   bucket can't be shortened or deleted at all:
   ```bash
   gcloud logging buckets update sherlock-audit --location=global --retention-days=<agreed> --project=$PROJECT_ID
   gcloud logging buckets update sherlock-audit --location=global --locked --project=$PROJECT_ID   # can't be undone
   ```
   Lock only after SRCC/IT agree the number: a locked bucket can't be shortened, even by mistake.

---

## Status and open approvals

Checked 2026-12-08 with `scripts/check_deployment.sh` (every step PASS, one WARN below) and an
audit sweep. Re-run both to refresh this table; they only read.

| Item | State |
|---|---|
| Server on Cloud Run, Stanford sign-in, real data mounted | **Live** at `https://stanford-sustainable-compute.stanford.edu` (DEPLOY.md steps 1–10 pass) |
| Audit logging code (this page) | **Live** (124 tests). Entries since 2026-11-30. |
| Audit bucket, sink, metrics, dashboard, alerts | **Set up**: bucket keeps 30 days |
| Rejected `/mcp` requests kept in the audit bucket | **To do**: re-run `RETENTION_DAYS=30 PROJECT_ID=$PROJECT_ID ALERT_EMAIL=<current address> bash scripts/setup_audit.sh` to add them to the sink. Always pass `RETENTION_DAYS`: the script's default is 365. |
| Nightly export from Sherlock | **Running**: last export 2026-12-08, jobs up to 2026-12-07 |
| SRCC approval of the cluster-wide `sacct` export to Google Cloud | **Pending**: see DEPLOY.md "Before real users" |
| Keeping audit logs a year (`RETENTION_DAYS=365`) | **Pending**: confirm with SRCC / University IT |
| `DATA_ACCESS_LOGS=1` | Off until the above are settled |
| Uploader service account roles | **WARN**: it has project-wide `storage.admin`. It only needs to write to the data bucket. Grant `roles/storage.objectAdmin` on that bucket alone, then remove the project-wide role. |
| `token_reuse` alerts for one user | **Known false positive**: see below |

**Known issue: false `token_reuse` alarms (one user, checked 2026-12-09).** All 10 `token_reuse`
entries so far belong to one user, in three bursts of 3–4 within a second (Dec 3, Dec 4, Dec 9).
Each burst was checked in the request logs:

- every request came from Claude Code (user agent `node` / `undici`), the app that user signs in with;
- the old refresh token came back from the same network address as the last good refresh
  (Dec 3, Dec 9), or from another address that user signs in from normally (Dec 4);
- the token came back 93 s, 22 min and 17.5 h after it was replaced, so it was held by a
  Claude Code process, not retried over the network;
- on Dec 4 the user signed in again 5 s later and carried on.

This matches several Claude Code processes sharing one sign-in. One swaps the refresh token,
and the others later send the old one. It doesn't match theft. The server still does what it
should with a reused token (`REUSE_GRACE` = 30 s, `auth/provider.py`): it ends the session,
which signs the user out, and the security alert fires. Confirm with the user that they run
several Claude Code windows.

**Current choice: leave the behaviour as it is.** The cost is an occasional re-sign-in and an
alert worth a quick check against the pattern above. The alternative, if alarms become frequent:
when the *previous* refresh token comes back, refuse it but don't end the session. The stale
process signs in again, and the active one keeps working. The trade-off: if an attacker used a
stolen token *first*, the real user's later request would no longer end the attacker's session.
A longer grace period doesn't help, because tokens came back up to 17.5 hours later.

Until SRCC approves, the server can go back to sample data without losing any setup:

```bash
gcloud run services update sherlock-energy --region us-west1 --update-env-vars SHERLOCK_ENERGY_FAKE=1
# undo later:   --remove-env-vars SHERLOCK_ENERGY_FAKE
```

---

## Files

| File | What it does |
|---|---|
| `sherlock_energy/audit.py` | Writes the audit events: `emit()` and `tool_call()` |
| `sherlock_energy/audit_report.py` | Terminal sweep and call-log CSV |
| `sherlock_energy/mcp_server.py` | `_audited()`: one entry per call, whatever happens; adds client and session |
| `sherlock_energy/auth/provider.py` | Sign-in, sign-out, refusal, token-reuse and CLI-token events |
| `sherlock_energy/ratelimit.py` | `rate_limited` event |
| `sherlock_energy/slurm.py` | Row filter and `data_isolation` event |
| `scripts/setup_audit.sh` | Audit bucket, sink, metrics, dashboard, alerts |
| `monitoring/audit_dashboard.json` | Dashboard definition. `${PROJECT_ID}` and `${SERVICE}` are filled in by the script. |
| `scripts/check_deployment.sh` | Read-only check of every DEPLOY.md step, including step 11 |
| `tests/test_audit.py` | Tests for the events, outcomes, isolation check and sweep |
| `DEPLOY.md` | Step-by-step setup. Step 11 is the audit trail. |
