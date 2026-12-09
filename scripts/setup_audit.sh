#!/usr/bin/env bash
# Audit trail, metrics, dashboard and alerts for the Sherlock Energy server (DEPLOY.md step 11).
# Safe to re-run: each step creates what's missing and updates what's there.
#
#   PROJECT_ID=my-project bash scripts/setup_audit.sh
#   PROJECT_ID=my-project ALERT_EMAIL=me@stanford.edu bash scripts/setup_audit.sh
#
# Settings (all optional except PROJECT_ID):
#   SERVICE=sherlock-energy     Cloud Run service name
#   RETENTION_DAYS=365          how long audit entries are kept (Cloud Run's default bucket: 30)
#   ALERT_EMAIL=                email for security alerts; no alerts are set up without it
#   DATA_ACCESS_LOGS=0          1: also log every read of the job-data bucket by anyone
#                               other than the server (edits the project's IAM audit config)
#   BUCKET=$PROJECT_ID-sherlock-data   the job-data bucket, for DATA_ACCESS_LOGS
#   LINK_BIGQUERY=0             1: link the audit bucket to a BigQuery dataset (for Looker Studio)

set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
SERVICE=${SERVICE:-sherlock-energy}
RETENTION_DAYS=${RETENTION_DAYS:-365}
ALERT_EMAIL=${ALERT_EMAIL:-}
DATA_ACCESS_LOGS=${DATA_ACCESS_LOGS:-0}
BUCKET=${BUCKET:-$PROJECT_ID-sherlock-data}
LINK_BIGQUERY=${LINK_BIGQUERY:-0}
SA="${SA_NAME:-sherlock-energy-run}@$PROJECT_ID.iam.gserviceaccount.com"
LOG_BUCKET=sherlock-audit
HERE="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
G="gcloud --project=$PROJECT_ID --quiet"

say() { printf '\n== %s\n' "$*"; }
RUN="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$SERVICE\""

say "APIs"
$G services enable logging.googleapis.com monitoring.googleapis.com

# --------------------------------------------------------------------------- 1. keep the trail
say "Audit log bucket '$LOG_BUCKET' ($RETENTION_DAYS days, Log Analytics on)"
if $G logging buckets describe "$LOG_BUCKET" --location=global >/dev/null 2>&1; then
  $G logging buckets update "$LOG_BUCKET" --location=global --retention-days="$RETENTION_DAYS"
else
  $G logging buckets create "$LOG_BUCKET" --location=global --retention-days="$RETENTION_DAYS" \
    --enable-analytics --description="Sherlock Energy audit trail: tool calls, sign-ins, admin changes"
fi

# What's copied there: our audit events, Cloud Run's request lines for the sign-in
# pages (they carry the browser's IP address), /mcp requests turned away with an
# error (bad, expired or forged token: refused before our code runs, so only
# Cloud Run sees them), and Google Cloud's own audit logs (who changed IAM,
# secrets, the service; data reads if DATA_ACCESS_LOGS=1).
SINK_FILTER="($RUN AND jsonPayload.event:*)
 OR ($RUN AND logName:\"run.googleapis.com%2Frequests\" AND (httpRequest.requestUrl:\"/oauth/\" OR httpRequest.requestUrl:\"/cli\" OR httpRequest.requestUrl:\"/authorize\" OR httpRequest.requestUrl:\"/token\" OR httpRequest.requestUrl:\"/register\" OR httpRequest.requestUrl:\"/revoke\"))
 OR ($RUN AND logName:\"run.googleapis.com%2Frequests\" AND httpRequest.requestUrl:\"/mcp\" AND httpRequest.status>=400)
 OR logName:\"cloudaudit.googleapis.com\""
DEST="logging.googleapis.com/projects/$PROJECT_ID/locations/global/buckets/$LOG_BUCKET"
say "Log sink '$LOG_BUCKET' -> bucket"
if $G logging sinks describe "$LOG_BUCKET" >/dev/null 2>&1; then
  $G logging sinks update "$LOG_BUCKET" "$DEST" --log-filter="$SINK_FILTER"
else
  $G logging sinks create "$LOG_BUCKET" "$DEST" --log-filter="$SINK_FILTER" \
    --description="Sherlock Energy audit trail"
fi

# --------------------------------------------------------------------------- 2. metrics
# Log-based counters. Project-level, so they count entries as they arrive,
# whichever bucket keeps them. The user label makes "active users" countable;
# fine for thousands of users (one time series per user/tool/outcome).
metric() {  # name, then YAML body on stdin
  cat > "$TMP/$1.yaml"
  if $G logging metrics describe "$1" >/dev/null 2>&1; then
    $G logging metrics update "$1" --config-from-file="$TMP/$1.yaml" >/dev/null
  else
    $G logging metrics create "$1" --config-from-file="$TMP/$1.yaml" >/dev/null
  fi
  echo "  $1"
}
say "Log-based metrics"
metric sherlock_tool_calls <<EOF
description: Sherlock Energy MCP tool calls, by tool, user and outcome
filter: '$RUN AND jsonPayload.event="tool_call"'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
  - {key: tool, description: tool name}
  - {key: user, description: SUNet ID}
  - {key: outcome, description: "ok, denied, error or crash"}
  - {key: via, description: "oauth (Claude app) or cli (personal token)"}
labelExtractors:
  tool: EXTRACT(jsonPayload.tool)
  user: EXTRACT(jsonPayload.user)
  outcome: EXTRACT(jsonPayload.outcome)
  via: EXTRACT(jsonPayload.via)
EOF
metric sherlock_auth_events <<EOF
description: Sherlock Energy sign-in events (sign_in, sign_in_refused, sign_out, cli_token_issued, ...)
filter: '$RUN AND jsonPayload.event:* AND NOT jsonPayload.event="tool_call"'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
  - {key: event, description: event name}
  - {key: user, description: SUNet ID when known}
labelExtractors:
  event: EXTRACT(jsonPayload.event)
  user: EXTRACT(jsonPayload.user)
EOF
SECURITY_FILTER="$RUN AND (jsonPayload.event=\"data_isolation\" OR jsonPayload.event=\"token_reuse\" OR (jsonPayload.event=\"tool_call\" AND jsonPayload.outcome=\"crash\"))"
metric sherlock_security_events <<EOF
description: "Should stay 0: another user's rows in a data file, reused sign-in token, crashed tool call"
filter: '$SECURITY_FILTER'
metricDescriptor:
  metricKind: DELTA
  valueType: INT64
  unit: "1"
  labels:
  - {key: event, description: event name}
labelExtractors:
  event: EXTRACT(jsonPayload.event)
EOF

# --------------------------------------------------------------------------- 3. dashboard
say "Dashboard"
sed -e "s/\${PROJECT_ID}/$PROJECT_ID/g" -e "s/\${SERVICE}/$SERVICE/g" \
  "$HERE/monitoring/audit_dashboard.json" > "$TMP/dashboard.json"
for d in $($G monitoring dashboards list --filter='displayName="Sherlock Energy audit"' --format='value(name)'); do
  $G monitoring dashboards delete "$d" >/dev/null     # replaced below; dashboards hold no history
done
DASH=$($G monitoring dashboards create --config-from-file="$TMP/dashboard.json" --format='value(name)')
echo "  https://console.cloud.google.com/monitoring/dashboards/builder/${DASH##*/}?project=$PROJECT_ID"

# --------------------------------------------------------------------------- 4. alerts
if [[ -n "$ALERT_EMAIL" ]]; then
  say "Alerts to $ALERT_EMAIL"
  CH=$($G beta monitoring channels list --filter="type=\"email\" AND labels.email_address=\"$ALERT_EMAIL\"" \
        --format='value(name)' | head -1)
  if [[ -z "$CH" ]]; then
    CH=$($G beta monitoring channels create --type=email --display-name="Sherlock Energy audit" \
          --channel-labels=email_address="$ALERT_EMAIL" --format='value(name)')
  fi
  policy() {  # display name, then JSON on stdin; created once, never replaced (keeps incident history)
    cat > "$TMP/policy.json"
    if [[ -n "$($G alpha monitoring policies list --filter="displayName=\"$1\"" --format='value(name)')" ]]; then
      echo "  exists: $1"
    else
      $G alpha monitoring policies create --policy-from-file="$TMP/policy.json" >/dev/null
      echo "  created: $1"
    fi
  }
  policy "Sherlock Energy: security event" <<EOF
{
  "displayName": "Sherlock Energy: security event",
  "severity": "CRITICAL",
  "combiner": "OR",
  "conditions": [{
    "displayName": "data_isolation, token_reuse or crashed tool call",
    "conditionMatchedLog": {
      "filter": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$SECURITY_FILTER"),
      "labelExtractors": {"event": "EXTRACT(jsonPayload.event)", "user": "EXTRACT(jsonPayload.user)"}
    }
  }],
  "alertStrategy": {"notificationRateLimit": {"period": "300s"}, "autoClose": "604800s"},
  "notificationChannels": ["$CH"],
  "documentation": {"mimeType": "text/markdown", "content": "**data_isolation**: a user's data file held other users' rows. They were dropped and never returned, but the nightly export (server_data.py) is wrong: check the last upload. **token_reuse**: a used sign-in code or refresh token came back after 30 s, so it was probably copied; the session was ended. Tell the user. **crash**: a tool raised an unexpected error; see the log entry."}
}
EOF
  policy "Sherlock Energy: many denied job lookups" <<EOF
{
  "displayName": "Sherlock Energy: many denied job lookups",
  "severity": "WARNING",
  "combiner": "OR",
  "conditions": [{
    "displayName": "20+ lookups of jobs that aren't theirs, by one user in an hour",
    "conditionThreshold": {
      "filter": "metric.type=\"logging.googleapis.com/user/sherlock_tool_calls\" AND resource.type=\"cloud_run_revision\" AND metric.label.outcome=\"denied\"",
      "aggregations": [{"alignmentPeriod": "3600s", "perSeriesAligner": "ALIGN_SUM",
                        "crossSeriesReducer": "REDUCE_SUM", "groupByFields": ["metric.label.user"]}],
      "comparison": "COMPARISON_GT", "thresholdValue": 20, "duration": "0s", "trigger": {"count": 1}
    }
  }],
  "alertStrategy": {"autoClose": "86400s"},
  "notificationChannels": ["$CH"],
  "documentation": {"mimeType": "text/markdown", "content": "One user asked for 20+ job IDs in an hour that aren't in their own data. Nothing leaks (they get the same 'No job found' answer either way), but it may be someone guessing job IDs, or an AI looping on a typo. Look at their calls: jsonPayload.event=\"tool_call\" AND jsonPayload.user=\"<user>\"."}
}
EOF
else
  say "Alerts: skipped (set ALERT_EMAIL to add them)"
fi

# --------------------------------------------------------------------------- 5. optional extras
if [[ "$DATA_ACCESS_LOGS" == 1 ]]; then
  say "Data Access audit logs for Cloud Storage (reads by anyone but $SA)"
  $G projects get-iam-policy "$PROJECT_ID" --format=json > "$TMP/iam.json"
  python3 - "$TMP/iam.json" "$SA" <<'PY'
import json, sys
path, sa = sys.argv[1], sys.argv[2]
p = json.load(open(path))
cfgs = p.setdefault("auditConfigs", [])
svc = next((c for c in cfgs if c.get("service") == "storage.googleapis.com"), None)
if svc is None:
    svc = {"service": "storage.googleapis.com", "auditLogConfigs": []}
    cfgs.append(svc)
for kind in ("DATA_READ", "DATA_WRITE"):
    c = next((c for c in svc["auditLogConfigs"] if c["logType"] == kind), None)
    if c is None:
        c = {"logType": kind}
        svc["auditLogConfigs"].append(c)
    if kind == "DATA_READ":   # the server reads constantly; everyone else is what matters
        ex = set(c.get("exemptedMembers", [])) | {f"serviceAccount:{sa}"}
        c["exemptedMembers"] = sorted(ex)
json.dump(p, open(path, "w"))
PY
  $G projects set-iam-policy "$PROJECT_ID" "$TMP/iam.json" >/dev/null
  echo "  on for every bucket in the project; reads of gs://$BUCKET by people show up as"
  echo "  protoPayload.methodName=\"storage.objects.get\" in the $LOG_BUCKET bucket"
fi

if [[ "$LINK_BIGQUERY" == 1 ]]; then
  say "BigQuery link (dataset sherlock_audit, read-only view of the audit bucket)"
  $G services enable bigquery.googleapis.com
  $G logging links describe sherlock_audit --bucket="$LOG_BUCKET" --location=global >/dev/null 2>&1 \
    || $G logging links create sherlock_audit --bucket="$LOG_BUCKET" --location=global
fi

say "Done"
cat <<EOF
  Sweep from a terminal:  python -m sherlock_energy.audit_report --project $PROJECT_ID --days 30
  SQL:                    https://console.cloud.google.com/logs/analytics?project=$PROJECT_ID
                          (queries in DEPLOY.md step 11; table \`$PROJECT_ID.global.$LOG_BUCKET._AllLogs\`)
  The bucket starts empty: it holds entries from now on. Older ones stay in _Default for 30 days.
EOF
