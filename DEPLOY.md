# Deploying to a fresh Google Cloud project

The production deployment is live at <https://stanford-sustainable-compute.stanford.edu>. These steps set up a new one from scratch.

This puts the MCP server on **Cloud Run**. Users sign in with their Stanford Google
account, and each tool answers only for that user's SUNet ID. It also sets up:

- **Firestore** to hold sign-in state
- **Secret Manager** to hold the keys
- **Google Auth Platform** to provide the Google sign-in

Time: about 45 minutes the first time. Cost at small scale: within the free tiers or close
to it (Cloud Run scales to zero when idle).

The first deploy runs on **sample data** (`SHERLOCK_ENERGY_FAKE=1`). That lets you test
sign-in end to end before any real job data is involved. Step 10 then switches it to the
real data the nightly pipeline on Sherlock uploads. Read "Before real users" before
step 10. Step 11 adds the audit trail, dashboard and alerts. Step 12 (optional) puts
a custom domain and Cloud Armor in front of the service.

---

## 0. Before you start

- **Install the gcloud CLI:** <https://cloud.google.com/sdk/docs/install>. Then run:
  ```bash
  gcloud auth login            # with your @stanford.edu account
  ```
  If the Homebrew cask fails on a Mac (a `pyexpat` / `libexpat` error), use Google's installer
  and point it at a python.org Python with `export CLOUDSDK_PYTHON=<path to python3>`.
  Or skip the install and use <https://shell.cloud.google.com> (Cloud Shell), which has
  gcloud ready.
- **Pasting commands into zsh** (the macOS default shell): zsh doesn't treat `#` as a comment
  when you type or paste. Run `setopt interactive_comments` first (or add it to `~/.zshrc`),
  or leave out the trailing `# comments` in the commands below.
- **Get a project inside Stanford's Google Cloud organization if you can.** Ask University
  IT how Stanford projects and billing are set up. Being in the organization lets you mark the
  sign-in as **Internal**: Google itself then refuses non-Stanford accounts before the server
  even checks. A personal project works too, but must use **External** (see step 6).
- **You need the Owner role on the project**, or someone who has it.

Run everything below from the `sherlock_energy/` folder, the one with `Dockerfile` in it.
**Using Cloud Shell?** It can't see your laptop's files. Zip the folder, upload it with
Cloud Shell's **⋮ → Upload**, then run `unzip -o sherlock_energy.zip && cd sherlock_energy`.
Deploying from any other folder uploads that folder and builds whatever is in it.

## 1. Settings

Set these once per terminal session. Every later command uses them.

```bash
export PROJECT_ID=sherlock-energy-mcp        # must be globally unique; pick your own
export REGION=us-west1                       # Oregon, closest to Stanford
export SERVICE=sherlock-energy
export SA_NAME=sherlock-energy-run
```

## 2. Project and APIs

Skip `projects create` if someone already made the project for you.

```bash
gcloud projects create "$PROJECT_ID"
gcloud config set project "$PROJECT_ID"
gcloud billing projects link "$PROJECT_ID" --billing-account=<BILLING_ACCOUNT_ID>
#   find the ID with: gcloud billing accounts list

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com firestore.googleapis.com secretmanager.googleapis.com

export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
export SA="$SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"
# The service's address. Cloud Run's predictable URL format, so it's known before deploying:
export BASE_URL="https://$SERVICE-$PROJECT_NUMBER.$REGION.run.app"
echo "$BASE_URL"
```

## 3. Service account for the server

The server runs as its own account. That account can read and write Firestore and read its
two secrets, nothing else.

```bash
gcloud iam service-accounts create "$SA_NAME" --display-name="Sherlock Energy MCP server"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$SA" --role=roles/datastore.user
```

## 4. Firestore (sign-in state)

```bash
gcloud firestore databases create --location="$REGION" --type=firestore-native
# Auto-delete expired items. Expiry is also checked on every read, so this only cleans up.
gcloud firestore fields ttls update expires_at --collection-group=oauth --enable-ttl
```

## 5. Signing key (signs the server's access tokens)

```bash
openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt \
  | gcloud secrets create sherlock-auth-signing-key --data-file=-
gcloud secrets add-iam-policy-binding sherlock-auth-signing-key \
  --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
```

The key goes straight into Secret Manager and never touches your disk.

## 6. Google sign-in (Cloud Console; there's no gcloud command for this)

Open <https://console.cloud.google.com/auth/overview?project=$PROJECT_ID>. Use your real
project ID in the URL. If it asks, click **Get started**. Then:

1. **Branding**:
   - App name: `Sherlock Energy`. Users see this on Google's sign-in screen.
   - Support email: yours, or a group's.
2. **Audience**:
   - Choose **Internal** if the project is in Stanford's organization.
   - Otherwise choose **External**, and click **Publish app** to move it from "Testing" to
     "In production". Testing allows only 100 listed users, and their sign-ins expire after
     7 days. With only basic sign-in scopes, publishing needs no Google review.
3. **Data access**: add nothing. The server asks only for `openid` and `email`.
4. **Clients** → **Create client**:
   - Application type: **Web application**
   - Name: `sherlock-energy-cloud-run`
   - **Authorized redirect URIs**: the output of `echo "$BASE_URL/oauth/google/callback"`
   - Click **Create**. Copy the **Client ID** and **Client secret**.

Store them:

Each `read` prompts you to paste a value, so you don't edit any command. The secret isn't
shown on screen.

```bash
read -rp  "Google client ID: " GOOGLE_CLIENT_ID; export GOOGLE_CLIENT_ID
read -rsp "Google client secret: " GSECRET; echo
printf '%s' "$GSECRET" | gcloud secrets create sherlock-auth-google-secret --data-file=-
unset GSECRET
# Check: the ID ends in .apps.googleusercontent.com and the secret starts with GOCSPX-
echo "$GOOGLE_CLIENT_ID"
gcloud secrets versions access latest --secret=sherlock-auth-google-secret | head -c 7; echo
gcloud secrets add-iam-policy-binding sherlock-auth-google-secret \
  --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
```

## 7. Deploy

```bash
ls Dockerfile || echo "STOP: cd into the sherlock_energy folder first"
gcloud run deploy "$SERVICE" --source . --region "$REGION" \
  --service-account "$SA" \
  --allow-unauthenticated \
  --min-instances 0 --max-instances 10 --memory 512Mi \
  --set-env-vars "SHERLOCK_AUTH_BASE_URL=$BASE_URL,SHERLOCK_AUTH_GOOGLE_CLIENT_ID=$GOOGLE_CLIENT_ID,SHERLOCK_ENERGY_FAKE=1" \
  --set-secrets "SHERLOCK_AUTH_SIGNING_KEY=sherlock-auth-signing-key:latest,SHERLOCK_AUTH_GOOGLE_CLIENT_SECRET=sherlock-auth-google-secret:latest"
```

- **`--allow-unauthenticated`** is correct here. Cloud Run's own access check would need a
  Google Cloud identity, which Claude doesn't have, so the sign-in happens inside the server.
  If this flag fails with a "domain restricted sharing" or "permitted customer" error, see
  Troubleshooting.
- **The first build** takes a few minutes. Answer **Y** if asked to create an Artifact
  Registry repository.

Check that the address Cloud Run reports matches `$BASE_URL`:

```bash
echo "$BASE_URL"
gcloud run services describe "$SERVICE" --region "$REGION" --format='yaml(metadata.annotations,status.url)' \
  | grep run.app
```

If `$BASE_URL` isn't one of the listed `run.app` addresses, set `BASE_URL` to one that is.
Then redo step 6's redirect URI with it, and re-run step 7.

## 8. Check it

```bash
curl -s "$BASE_URL/health"                                     # ok
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BASE_URL/mcp"  # 401: sign-in required
curl -s "$BASE_URL/.well-known/oauth-protected-resource/mcp"   # names $BASE_URL as the sign-in server
```

## 9. Connect Claude and sign in

1. **claude.ai or Claude Desktop**: Settings → **Connectors** → **Add custom connector**.
   - URL: `$BASE_URL/mcp`
   - Leave the OAuth fields empty: Claude registers itself automatically.
   - On Team and Enterprise plans, an owner may need to add the connector.
2. Click **Connect**. You should see:
   - this server's page "An app calling itself Claude wants to read your Sherlock jobs",
     showing `https://claude.ai/api/mcp/auth_callback`. Click **Allow**.
   - Google's account picker. Choose your @stanford.edu account.
   - then a return to Claude, connected.
3. Test that it knows who you are:
   - Ask *"What partitions does Sherlock have?"*. You should get the sample partition list.
   - Ask *"Check Sherlock job 4417"*. You should get **"No job 4417 found for user
     <your SUNet ID>"**. That job belongs to the sample user `jdoe`, so this answer proves the
     server used your signed-in identity.
4. **Claude Code on Sherlock** (or any SSH session). This is the link to give Sherlock users:
   `$BASE_URL/cli`.
   - In any browser, open `$BASE_URL/cli` and sign in with Stanford.
   - Paste the one command it shows into the Sherlock terminal. Done.
   - The token lasts 30 days (`SHERLOCK_AUTH_CLI_TOKEN_TTL`); getting a new one cancels the
     old one. The page also shows a `curl .../cli/revoke` command to cancel it.
5. **Claude Code on your own computer** (optional):
   ```bash
   claude mcp add --transport http sherlock-energy "$BASE_URL/mcp"
   ```
   Then run `/mcp` inside Claude Code and choose **Authenticate**. The sign-in page asks
   **Where is Claude Code running?** Keep **On this computer** and it finishes on its own.

   If Claude Code is actually on another machine (someone ran `/mcp` on Sherlock), choosing
   **On another machine over SSH** makes the last page show the URL to paste back into
   Claude Code, with a Copy button, instead of a "site can't be reached" error. That page
   also links to `/cli` for next time.

Watch it happen:

```bash
gcloud run services logs read "$SERVICE" --region "$REGION" --limit 50
# look for: "sign-in ok user=<sunetid> client=..."
```

Firestore → `oauth` collection in the console should now hold a `client:…`, a
`session:…` and an `rt:…` document.

## 10. Real data (nightly from Sherlock)

Cloud Run can't run `sacct`, so a job on Sherlock exports the data each night and
copies it to a private Cloud Storage bucket. Cloud Run mounts the bucket read-only.

```
Sherlock (scrontab, nightly)                    Google Cloud
 sacct -a ─► pipeline.py ─► data/server/  ──►  gs://BUCKET/sherlock_energy/current/ ──► /data on Cloud Run
                             users/<sunetid>.csv     (rsync)                               SHERLOCK_ENERGY_DATA_DIR=/data
                             stats.json, partitions.json, meta.json
```

The server opens only `users/<signed-in SUNet ID>.csv`. Sherlock usernames are SUNet IDs,
the same ID sign-in returns. The bucket still holds every user's jobs: keep it private.

**a. Bucket, readable by the server:**

```bash
export BUCKET=$PROJECT_ID-sherlock-data
gcloud storage buckets create "gs://$BUCKET" --location="$REGION" \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$SA" --role=roles/storage.objectViewer
```

**b. Upload account for Sherlock.** It can write to this bucket only.

```bash
gcloud iam service-accounts create sherlock-uploader --display-name="Sherlock nightly upload"
export UPLOADER="sherlock-uploader@$PROJECT_ID.iam.gserviceaccount.com"
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$UPLOADER" --role=roles/storage.objectAdmin   # rsync needs list + delete
gcloud iam service-accounts keys create sherlock-uploader.json --iam-account="$UPLOADER"
```

Copy `sherlock-uploader.json` to Sherlock, then delete your local copy:

```bash
scp sherlock-uploader.json <sunetid>@login.sherlock.stanford.edu:~/.config/sherlock-uploader.json
ssh <sunetid>@login.sherlock.stanford.edu chmod 600 ~/.config/sherlock-uploader.json
rm sherlock-uploader.json
```

If your organization blocks key creation (`iam.disableServiceAccountKeyCreation`), ask the
cloud admins for an exception for this one account, or for Workload Identity Federation.

**c. First run, by hand** (on a Sherlock login node, from the repo root):

```bash
sbatch --export=ALL,GCS_DEST=gs://$BUCKET/sherlock_energy,GCS_KEY_FILE=$HOME/.config/sherlock-uploader.json,GCS_PROJECT=$PROJECT_ID \
  examples/sacct_pipeline.sbatch
# when it's done:
tail sacct_pipeline_<jobid>.log        # "wrote .../server: N jobs for M users" and "uploaded to ..."
```

Check from your laptop: `gcloud storage ls gs://$BUCKET/sherlock_energy/current/` lists
`meta.json`, `stats.json`, `partitions.json` and `users/`.

**d. Every night:** follow `examples/sacct_pipeline.scrontab` (fill in the repo path,
bucket, project ID and key path, then `scrontab -e`).

**e. Point the server at it** and turn off sample data:

```bash
gcloud run services update "$SERVICE" --region "$REGION" \
  --execution-environment gen2 --memory 1Gi \
  --add-volume name=data,type=cloud-storage,bucket="$BUCKET",readonly=true,mount-options="only-dir=sherlock_energy/current" \
  --add-volume-mount volume=data,mount-path=/data \
  --update-env-vars SHERLOCK_ENERGY_DATA_DIR=/data \
  --remove-env-vars SHERLOCK_ENERGY_FAKE
```

- `--memory 1Gi`: the heaviest users have 100k+ jobs a month, parsed in memory.
- From now on, a redeploy with the step 7 command would put `SHERLOCK_ENERGY_FAKE=1` back.
  Use `gcloud run deploy "$SERVICE" --source . --region "$REGION"` alone for code changes:
  it keeps the settings, volume and secrets.

**f. Check it:** in Claude, ask *"Summarize my Sherlock usage for the last 30 days"*.
The answer should name the export's dates and compare you with the other users. If you
have no jobs in the period, it says none were found. Each user's first question after
a restart or a new upload takes a few seconds; later ones are cached.

Data is as fresh as the last export: it covers jobs that **finished** by midnight UTC.
Running and pending jobs aren't in it.

| Symptom | Fix |
|---|---|
| Answers still use sample data (jobs 4417 ...) | `SHERLOCK_ENERGY_FAKE` is still set. Run step e's `--remove-env-vars` again. |
| "No such file ... /data/meta.json" in the logs | The mount is empty: check `gcloud storage ls gs://$BUCKET/sherlock_energy/current/`, and that `only-dir` matches it. |
| 403 in the pipeline log on upload | The uploader key or `GCS_PROJECT` is wrong. `gcloud storage ls gs://$BUCKET` with the key active should work. |
| The comparison says "unavailable" | No `stats.json` in `current/`: the job ran with `--no-stats`. |

---

## Check where a deployment stands

`scripts/check_deployment.sh` checks each step above without changing anything:

```bash
PROJECT_ID=<project> bash scripts/check_deployment.sh      # REGION, SERVICE, BUCKET optional
```

---

## 11. Audit trail, dashboard and alerts

The server writes one JSON log entry per tool call and per sign-in event
(`sherlock_energy/audit.py` lists them all). Pasted scripts and tokens are never logged.
By default Cloud Run keeps these for 30 days. This step does four things:

- keeps them for a year
- counts them as metrics
- builds a dashboard
- emails you when something looks wrong

```bash
PROJECT_ID=$PROJECT_ID ALERT_EMAIL=<you>@stanford.edu bash scripts/setup_audit.sh
```

It's safe to re-run. Options are at the top of the script:

- `RETENTION_DAYS` (default 365)
- `DATA_ACCESS_LOGS=1`: also log anyone other than the server reading the job-data bucket. It
  changes the project's IAM audit settings.
- `LINK_BIGQUERY=1`: a BigQuery view for Looker Studio

SDSS Center for Computation manages audit logging and its retention for the production
deployment. Set `RETENTION_DAYS` to match its policy.

**What it sets up**

| Piece | Where |
|---|---|
| Log bucket `sherlock-audit`. It holds the audit events, the request lines for the sign-in pages (with browser IP addresses), and Google Cloud's own admin audit logs (IAM, secrets, deploys). | Logging → Log storage |
| Metrics `sherlock_tool_calls` (by tool, user, outcome), `sherlock_auth_events`, `sherlock_security_events` | Logging → Log-based metrics |
| Dashboard **Sherlock Energy audit**: active users, calls by tool and outcome, sign-ins, security events, live log panels | Monitoring → Dashboards |
| Alert **security event**: fires at once on `data_isolation`, `token_reuse` or a crashed call | Monitoring → Alerting |
| Alert **many denied job lookups**: one user asks for 20+ jobs that aren't theirs in an hour | Monitoring → Alerting |

**Sweep from a terminal** (needs only `gcloud auth login`):

```bash
python -m sherlock_energy.audit_report --project $PROJECT_ID --days 30
python -m sherlock_energy.audit_report --project $PROJECT_ID --days 90 --calls-csv calls.csv  # every call
python -m sherlock_energy.audit_report --project $PROJECT_ID --bucket _Default     # before step 11
```

It prints:

- active users (24 h / 7 d / 30 d)
- calls by tool, outcome and user
- sign-ins, refusals and sign-outs
- denied lookups per user
- a **Security** section

It exits with code 2 if the Security section found anything.

**How users are kept out of each other's data, and how to check it**

- No tool takes a username. The SUNet ID comes only from the verified token.
- Each lookup opens only `users/<that ID>.csv`, and drops any row whose `User` isn't them.
  A dropped row is logged as `data_isolation` (CRITICAL). That would mean the nightly export
  is wrong. Nothing would leak.
- Someone else's job ID gets the same "No job found" answer as a made-up one. It's logged
  with `outcome: "denied"`, so attempts at probing show up.
- The sweep also flags any session seen with two users, and any per-user tool call
  without a user. Both should always be 0.

**SQL** (Logging → Log Analytics; pick the `sherlock-audit` bucket's `_AllLogs` view):

```sql
-- daily active users and calls
SELECT DATE(timestamp) AS day,
       COUNT(DISTINCT JSON_VALUE(json_payload.user)) AS active_users, COUNT(*) AS calls
FROM `PROJECT_ID.global.sherlock-audit._AllLogs`
WHERE JSON_VALUE(json_payload.event) = 'tool_call'
GROUP BY day ORDER BY day DESC;

-- every sign-in, sign-out and refusal
SELECT timestamp, JSON_VALUE(json_payload.event) AS event, JSON_VALUE(json_payload.user) AS user,
       JSON_VALUE(json_payload.client_name) AS app, JSON_VALUE(json_payload.reason) AS reason
FROM `PROJECT_ID.global.sherlock-audit._AllLogs`
WHERE JSON_VALUE(json_payload.event) IN
      ('sign_in','cli_token_issued','sign_in_refused','sign_out','cli_token_revoked','token_reuse')
ORDER BY timestamp DESC;

-- one user's full history
SELECT timestamp, JSON_VALUE(json_payload.event) AS event, JSON_VALUE(json_payload.tool) AS tool,
       JSON_VALUE(json_payload.outcome) AS outcome, TO_JSON_STRING(json_payload.args) AS args
FROM `PROJECT_ID.global.sherlock-audit._AllLogs`
WHERE JSON_VALUE(json_payload.user) = 'jdoe'
ORDER BY timestamp;
```

Quick look without any of this:

```bash
gcloud logging read 'resource.labels.service_name="'$SERVICE'" AND jsonPayload.event="tool_call"' --limit 20
```

`scripts/check_deployment.sh` reports step 11 too.

---

## 12. Custom domain behind a load balancer (optional)

This puts an external HTTPS load balancer in front of Cloud Run, so the server answers on
your own name (e.g. `sherlock-energy.stanford.edu`) and gets Cloud Armor rate limits that
are shared across all instances (see "Before real users", item 3).

Cost: roughly $18/month for the forwarding rules, plus about $7/month for Cloud Armor
(skip it with `ARMOR=0`). Traffic at this scale adds pennies.

**a. Build it** (from the `sherlock_energy/` folder, with step 1's settings):

```bash
export DOMAIN=sherlock-energy.stanford.edu     # your name
PROJECT_ID=$PROJECT_ID REGION=$REGION SERVICE=$SERVICE DOMAIN=$DOMAIN \
  bash scripts/setup_load_balancer.sh
```

It creates a static IP, a serverless network endpoint group (NEG) pointing at the Cloud Run
service, a backend service with Cloud Armor, a Google-managed certificate, a TLS 1.2+ policy,
port 443, and a port-80 redirect to https. Re-running it skips what exists. It changes
nothing on the Cloud Run service itself.

**b. DNS.** The script prints the load balancer's IP. Create an **A record**:
`sherlock-energy.stanford.edu. A <IP>`. A load balancer has an IP, not a hostname, so a
CNAME works only if it points to a name that already resolves to that IP. The certificate
stays `PROVISIONING` until the name resolves, then takes 15 to 60 minutes:

```bash
dig +short "$DOMAIN"                           # should print the IP
gcloud compute ssl-certificates describe sherlock-energy-lb-cert --global \
  --format='value(managed.status,managed.domainStatus)'   # wait for ACTIVE
curl -s "https://$DOMAIN/health"               # ok
```

**c. Google sign-in client.** In step 6's client, **add** the redirect URI
`https://$DOMAIN/oauth/google/callback`. Keep the `run.app` one until users have moved.
For an **External** app, `stanford.edu` (or your domain) must also be listed under
**Branding → Authorized domains**.

**d. Switch the server to the new name:**

```bash
export BASE_URL="https://$DOMAIN"
gcloud run services update "$SERVICE" --region "$REGION" \
  --update-env-vars "SHERLOCK_AUTH_BASE_URL=$BASE_URL,SHERLOCK_RATE_LIMIT_XFF_HOPS=2"
```

- `XFF_HOPS=2`: the load balancer adds its own address to `X-Forwarded-For`, so the
  server's own rate limiter has to look one entry further left.
- Re-run step 8's checks with the new `$BASE_URL`. The discovery URL must now name
  `https://$DOMAIN`.
- **Everyone reconnects.** Tokens are issued for the old address, so existing connectors
  stop working. Remove the connector in Claude and add `https://$DOMAIN/mcp`; Sherlock users
  get a new command from `https://$DOMAIN/cli`.
- From now on, if you re-run the full step 7 command, set `BASE_URL` to the new name first.

**e. Close the back door** (once nobody uses the `run.app` address). Until then, anyone can
reach Cloud Run directly and skip Cloud Armor:

```bash
gcloud run services update "$SERVICE" --region "$REGION" --ingress internal-and-cloud-load-balancing
curl -s -o /dev/null -w '%{http_code}\n' "$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')/health"   # 404
curl -s "https://$DOMAIN/health"                                                                   # ok
```

Keep `--allow-unauthenticated` (or `--no-invoker-iam-check`): requests from the load balancer
still go through Cloud Run's invoker check.

| Symptom | Fix |
|---|---|
| Certificate stuck in `PROVISIONING` / `FAILED_NOT_VISIBLE` | DNS doesn't resolve to the LB IP yet, or a CNAME points elsewhere. Check `dig +short $DOMAIN`. An `AAAA` record pointing elsewhere also blocks it. |
| `https://$DOMAIN` gives an SSL error right after setup | Normal until the certificate is `ACTIVE`. |
| 502 from the load balancer | The NEG names the wrong service or region. `gcloud compute network-endpoint-groups describe sherlock-energy-lb-neg --region $REGION`. |
| 429 from Google's front end, not the server | Cloud Armor rate limit. Raise the threshold: `gcloud compute security-policies rules update 1000 --security-policy=sherlock-energy-lb-armor --rate-limit-threshold-count=120`. |
| `redirect_uri_mismatch` after switching | Step c not done, or done with a trailing slash. |
| Sign-in loops back to the `run.app` address | `SHERLOCK_AUTH_BASE_URL` wasn't updated (step d). |

**Remove it all** (back to the `run.app` address): set `SHERLOCK_AUTH_BASE_URL` back and
`--ingress all`, then delete in this order: forwarding rules `sherlock-energy-lb-https`,
`-http`; proxies `-https-proxy`, `-http-proxy`; URL maps `-urlmap`, `-redirect`;
`-cert`, `-tls`; backend `-backend`; `-armor`; `-neg`; address `-ip`.

`scripts/check_deployment.sh` reports step 12 when `DOMAIN` is set.

---

## Day-to-day operations

**Deploy a code change** (from the `sherlock_energy/` folder, on the code you want live):

```bash
gcloud run deploy "$SERVICE" --source . --region "$REGION"
```

This keeps the service's settings, secrets and data volume. Don't re-run the full step 7
command once step 10 is done: its `--set-env-vars` replaces every setting, which puts
`SHERLOCK_ENERGY_FAKE=1` back and drops `SHERLOCK_ENERGY_DATA_DIR`, so users would see
sample data. Afterwards, `curl -s "$BASE_URL/health"` should say `ok`.

**Change a setting** without rebuilding:

```bash
gcloud run services update "$SERVICE" --region "$REGION" --update-env-vars SHERLOCK_AUTH_ACCESS_TTL=600
```

All settings are listed in `sherlock_energy/auth/config.py`.

**Allow another AI app:** add its exact OAuth callback URL. The `^@^` switches the list
separator to `@`, so the commas stay inside the value:

```bash
gcloud run services update "$SERVICE" --region "$REGION" \
  --update-env-vars "^@^SHERLOCK_AUTH_REDIRECT_URIS=https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback,<new URL>"
```

**Rotate the signing key** (yearly, or if it might have leaked). Old tokens keep working
during the overlap:

```bash
gcloud secrets versions access latest --secret=sherlock-auth-signing-key \
  | gcloud secrets create sherlock-auth-old-signing-keys --data-file=- 2>/dev/null \
  || gcloud secrets versions access latest --secret=sherlock-auth-signing-key \
     | gcloud secrets versions add sherlock-auth-old-signing-keys --data-file=-
gcloud secrets add-iam-policy-binding sherlock-auth-old-signing-keys \
  --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt \
  | gcloud secrets versions add sherlock-auth-signing-key --data-file=-
gcloud run services update "$SERVICE" --region "$REGION" \
  --update-secrets SHERLOCK_AUTH_OLD_SIGNING_KEYS=sherlock-auth-old-signing-keys:latest
# 15+ minutes later, once every old access token has expired:
gcloud run services update "$SERVICE" --region "$REGION" --remove-secrets SHERLOCK_AUTH_OLD_SIGNING_KEYS
```

**Sign everyone out:**

1. Delete the `oauth` collection in the Firestore console. This removes sessions and refresh
   tokens.
2. Replace the signing key, without keeping the old one. Existing access tokens then stop
   working at once:

```bash
openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt \
  | gcloud secrets versions add sherlock-auth-signing-key --data-file=-
gcloud run services update "$SERVICE" --region "$REGION" --update-labels "rotated=$(date +%s)"  # restart on the new key
```

**Sign one person out:** delete their `session:…` document. Find it with
`sign-in ok user=<sunetid>` in the logs. Their current access token keeps working for up to
15 minutes.

**Delete everything:** `gcloud projects delete "$PROJECT_ID"`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `--allow-unauthenticated` fails: "domain restricted sharing", "users do not belong to a permitted customer" | Stanford's organization may block public `allUsers` access. Replace the flag with `--no-invoker-iam-check`, which Google recommends for this case. If that is also blocked by `run.managed.requireInvokerIam`, ask the organization's cloud admins for an exception for this service. Explain that sign-in is enforced inside the app. |
| Build log shows Go, Node or another language, or "Sorry your project couldn't be built" | You deployed from the wrong folder: no Dockerfile was found, so Google's automatic build tools tried to build whatever was there. `cd` into `sherlock_energy/` (check with `ls Dockerfile`) and redeploy. Delete the wrongly uploaded source from the `run-sources-…` bucket if it held anything sensitive. |
| Build fails with `PERMISSION_DENIED` during `--source` deploy | New projects don't give the build account roles automatically. Run `gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" --role=roles/run.builder`, wait 2 minutes, and retry. Just after enabling APIs, simply retrying can be enough. |
| Container fails to start | Run `gcloud run services logs read "$SERVICE" --region "$REGION"`. "SHERLOCK_AUTH_… is not set" means a missing variable or secret. "must be https" means a typo in `BASE_URL`. |
| 404 on `/healthz` | Cloud Run reserves some paths ending in `z`. The check is `/health`. If `/mcp` returns 401, the server is fine. |
| 404 on `/mcp` too | `$BASE_URL` isn't your service's address (or is empty in a new Cloud Shell tab). Compare it with the URL `gcloud run deploy` printed. |
| "Can't sign you in: Google sign-in failed" after choosing your account | Google refused the server's client secret. Check it with `gcloud secrets versions access latest --secret=sherlock-auth-google-secret \| head -c 7`, which should print `GOCSPX-`. If it doesn't, store the right one with `gcloud secrets versions add` (the step 6 prompt method). Then restart: `gcloud run services update "$SERVICE" --region "$REGION" --update-labels "restarted=$(date +%s)"`. Logs show Google's exact reason as "token exchange failed". |
| Google says `redirect_uri_mismatch` | The redirect URI in step 6 must be exactly `$BASE_URL/oauth/google/callback`: same host, no trailing slash. |
| Google says `org_internal` | The app is Internal and the account isn't a Stanford account. That's working as intended. |
| Server says "Please sign in with your @stanford.edu account" | A personal Gmail account was chosen in Google's picker. |
| Server says "doesn't look like a SUNet ID address" | The Google account's primary address isn't `sunetid@stanford.edu`, for example an alias or a functional account. See "Before real users". |
| Claude: `invalid_redirect_uri` when connecting | The error names Claude's callback URL. Add it with "Allow another AI app" above. |
| "Sign-in link expired" | The consent page and Google sign-in must finish within 10 minutes. Start again from Claude. |
| Users get signed out often | Check the logs for "reuse; ended session". That means a refresh token was used twice more than 30 s apart. |

---

## Before real users

1. **Job data.** Step 10 copies every user's finished jobs (no job paths or node lists,
   but job names) to a Cloud Storage bucket each night. Decide who owns the export job,
   the bucket and the upload key. In production, the export job and upload key are owned by
   Brian Chivers and the Google Cloud project by SDSS Center for Computation. Each query only
   reads the signed-in user's file.
2. **Identity rule.** The SUNet ID is taken from the email address. For most users the
   primary address is `<SUNetID>@stanford.edu`. Some have an alias instead; an alias can
   never be another person's SUNet ID, so those users see no jobs rather than someone else's.
3. **Rate limits.** `/register`, `/authorize` and `/token` are public.
   - The server limits each IP per instance (`ratelimit.py`); with `--max-instances 10`
     that bounds the total. Behind a load balancer set `SHERLOCK_RATE_LIMIT_XFF_HOPS=2`.
   - `--max-instances` caps cost.
   - For real protection, put Cloud Armor in front. That needs an external HTTPS load
     balancer with a serverless network endpoint group (NEG) for the service: step 12.
4. **Data classification.** Check the data's risk level against Stanford's rules for Google
   Cloud. Some job metadata may be more sensitive than it looks, such as job names and paths.
5. **Custom domain** (optional), e.g. `sherlock-energy.stanford.edu` through University IT.
   Step 12 sets it up with a load balancer, which also brings Cloud Armor (item 3).
