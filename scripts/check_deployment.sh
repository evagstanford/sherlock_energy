#!/usr/bin/env bash
# Read-only check of how far DEPLOY.md has got in a Google Cloud project.
# Changes nothing. Run from a laptop or Cloud Shell where `gcloud auth login` is done:
#
#   PROJECT_ID=my-project bash scripts/check_deployment.sh
#   PROJECT_ID=my-project REGION=us-west1 SERVICE=sherlock-energy BUCKET=my-bucket bash scripts/check_deployment.sh
#   PROJECT_ID=my-project DOMAIN=sherlock-energy.stanford.edu bash scripts/check_deployment.sh   # + step 12
#
# Each line is PASS, FAIL or WARN with the DEPLOY.md step it belongs to.
# Paste the output into the approval request if the reviewers want evidence.

set -uo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
REGION=${REGION:-us-west1}
SERVICE=${SERVICE:-sherlock-energy}
SA_NAME=${SA_NAME:-sherlock-energy-run}
BUCKET=${BUCKET:-$PROJECT_ID-sherlock-data}
SA="$SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"
UPLOADER="sherlock-uploader@$PROJECT_ID.iam.gserviceaccount.com"
G="gcloud --project=$PROJECT_ID --quiet"

pass() { printf 'PASS  %-8s %s\n' "$1" "$2"; }
fail() { printf 'FAIL  %-8s %s\n' "$1" "$2"; }
warn() { printf 'WARN  %-8s %s\n' "$1" "$2"; }

echo "Project $PROJECT_ID, region $REGION, service $SERVICE, bucket $BUCKET"
echo

# Step 2: project, billing, APIs
if $G projects describe "$PROJECT_ID" --format='value(projectId)' >/dev/null 2>&1; then
  pass "step 2" "project exists"
  parent=$($G projects describe "$PROJECT_ID" --format='value(parent.type,parent.id)' 2>/dev/null)
  if [[ -n "$parent" ]]; then pass "step 0" "project is inside an organization/folder ($parent)"
  else warn "step 0" "project has no organization: sign-in must be External"; fi
else
  fail "step 2" "can't see project (wrong ID, or no access)"; exit 1
fi
billing=$($G billing projects describe "$PROJECT_ID" --format='value(billingEnabled)' 2>/dev/null)
[[ "$billing" == "True" ]] && pass "step 2" "billing enabled" || fail "step 2" "billing not enabled"
enabled=$($G services list --enabled --format='value(config.name)' 2>/dev/null)
for api in run cloudbuild artifactregistry firestore secretmanager; do
  grep -q "^$api.googleapis.com$" <<<"$enabled" && pass "step 2" "API $api" || fail "step 2" "API $api not enabled"
done
# Cloud Storage shows up under any of three names depending on project age.
grep -qE '^storage(-api|-component)?\.googleapis\.com$' <<<"$enabled" && pass "step 2" "API storage" \
  || fail "step 2" "API storage not enabled"

# Step 3: service account and its roles
if $G iam service-accounts describe "$SA" >/dev/null 2>&1; then
  pass "step 3" "server service account $SA"
  roles=$($G projects get-iam-policy "$PROJECT_ID" --flatten='bindings[].members' \
          --filter="bindings.members:serviceAccount:$SA" --format='value(bindings.role)' 2>/dev/null)
  grep -q '^roles/datastore.user$' <<<"$roles" && pass "step 3" "server SA has datastore.user" \
    || fail "step 3" "server SA lacks roles/datastore.user"
  extra=$(grep -v '^roles/datastore.user$' <<<"$roles" | tr '\n' ' ')
  [[ -z "${extra// }" ]] && pass "step 3" "server SA has no other project roles" \
    || warn "step 3" "server SA has extra project roles: $extra"
else
  fail "step 3" "server service account missing"
fi

# Step 4: Firestore
if $G firestore databases describe --database='(default)' >/dev/null 2>&1; then
  pass "step 4" "Firestore database exists"
else
  fail "step 4" "no Firestore database"
fi

# Step 5/6: secrets
for s in sherlock-auth-signing-key sherlock-auth-google-secret; do
  if $G secrets describe "$s" >/dev/null 2>&1; then
    pass "step 5/6" "secret $s"
    $G secrets get-iam-policy "$s" --format=json 2>/dev/null | grep -q "serviceAccount:$SA" \
      && pass "step 5/6" "server SA can read $s" || fail "step 5/6" "server SA can't read $s"
  else
    fail "step 5/6" "secret $s missing"
  fi
done

# Step 7: Cloud Run service
svc=$($G run services describe "$SERVICE" --region "$REGION" --format=json 2>/dev/null)
if [[ -z "$svc" ]]; then
  fail "step 7" "Cloud Run service not deployed"
else
  url=$($G run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')
  pass "step 7" "Cloud Run service deployed: $url"
  grep -q "\"serviceAccountName\": \"$SA\"" <<<"$svc" && pass "step 7" "runs as $SA" \
    || fail "step 7" "doesn't run as $SA"
  grep -q '"SHERLOCK_AUTH_BASE_URL"' <<<"$svc" && pass "step 7" "sign-in configured" \
    || fail "step 7" "SHERLOCK_AUTH_BASE_URL not set: server would refuse to start"
  maxs=$($G run services describe "$SERVICE" --region "$REGION" \
         --format='value(spec.template.metadata.annotations."autoscaling.knative.dev/maxScale")')
  [[ -n "$maxs" ]] && pass "step 7" "max instances = $maxs" || warn "step 7" "no max instances set"

  # Step 8: live checks
  health=$(curl -s -m 20 -w ' HTTP %{http_code}' "$url/health")
  if [[ "$health" == "ok HTTP 200" ]]; then pass "step 8" "/health ok"
  else fail "step 8" "/health -> ${health: -8} (a 404 usually means the deployed code predates /health: redeploy)"; fi
  code=$(curl -s -m 20 -o /dev/null -w '%{http_code}' -X POST "$url/mcp")
  [[ "$code" == 401 ]] && pass "step 8" "/mcp without sign-in -> 401" || fail "step 8" "/mcp without sign-in -> $code (expected 401)"
  curl -s -m 20 "$url/.well-known/oauth-protected-resource/mcp" | grep -q "authorization_servers" \
    && pass "step 8" "OAuth discovery metadata served" || fail "step 8" "no OAuth discovery metadata"

  # Step 10e: real data
  if grep -q '"SHERLOCK_ENERGY_FAKE"' <<<"$svc"; then
    warn "step 10e" "still on SAMPLE data (SHERLOCK_ENERGY_FAKE set)"
  else
    pass "step 10e" "sample data off"
  fi
  grep -q '"SHERLOCK_ENERGY_DATA_DIR"' <<<"$svc" && pass "step 10e" "SHERLOCK_ENERGY_DATA_DIR set" \
    || warn "step 10e" "SHERLOCK_ENERGY_DATA_DIR not set (no real data)"
  grep -q '"readOnly": true' <<<"$svc" && pass "step 10e" "bucket volume mounted read-only" \
    || warn "step 10e" "no read-only volume mount found"
fi

# Step 10a/b: bucket and uploader
if $G storage buckets describe "gs://$BUCKET" >/dev/null 2>&1; then
  pass "step 10a" "bucket gs://$BUCKET"
  b=$($G storage buckets describe "gs://$BUCKET" --format=json)
  grep -q '"public_access_prevention": "enforced"' <<<"$b" && pass "step 10a" "public access prevention enforced" \
    || fail "step 10a" "public access prevention NOT enforced"
  grep -q '"uniform_bucket_level_access": true' <<<"$b" && pass "step 10a" "uniform bucket-level access" \
    || fail "step 10a" "uniform bucket-level access off"
  pol=$($G storage buckets get-iam-policy "gs://$BUCKET" --format=json)
  grep -q 'allUsers\|allAuthenticatedUsers' <<<"$pol" && fail "step 10a" "bucket is shared publicly!" \
    || pass "step 10a" "bucket not public"
  grep -q "serviceAccount:$SA" <<<"$pol" && pass "step 10a" "server SA can read bucket" \
    || fail "step 10a" "server SA has no bucket access"
  grep -q "serviceAccount:$UPLOADER" <<<"$pol" && pass "step 10b" "uploader SA can write bucket" \
    || warn "step 10b" "uploader SA has no bucket access"
  # Step 10c/d: has the Sherlock job uploaded, and recently?
  meta=$($G storage cat "gs://$BUCKET/sherlock_energy/current/meta.json" 2>/dev/null)
  if [[ -n "$meta" ]]; then
    gen=$(sed -n 's/.*"generated": *"\([0-9-]*\)".*/\1/p' <<<"$meta")
    end=$(sed -n 's/.*"data_end": *"\([0-9-]*\).*/\1/p' <<<"$meta")
    pass "step 10c" "data uploaded: generated $gen, jobs up to $end"
    age=$(( ( $(date -u +%s) - $(date -u -d "$gen" +%s 2>/dev/null || date -u -j -f %Y-%m-%d "$gen" +%s) ) / 86400 ))
    (( age <= 2 )) && pass "step 10d" "export is $age day(s) old (nightly run working)" \
      || warn "step 10d" "export is $age days old: is the scrontab running on Sherlock?"
  else
    fail "step 10c" "no sherlock_energy/current/meta.json in the bucket yet"
  fi
else
  warn "step 10a" "bucket gs://$BUCKET not found (set BUCKET= if it has another name)"
fi
if $G iam service-accounts describe "$UPLOADER" >/dev/null 2>&1; then
  pass "step 10b" "uploader service account exists"
  roles=$($G projects get-iam-policy "$PROJECT_ID" --flatten='bindings[].members' \
          --filter="bindings.members:serviceAccount:$UPLOADER" --format='value(bindings.role)' 2>/dev/null)
  [[ -z "${roles// }" ]] && pass "step 10b" "uploader has no project-wide roles (bucket only)" \
    || warn "step 10b" "uploader has project-wide roles: $(tr '\n' ' ' <<<"$roles")"
  nkeys=$($G iam service-accounts keys list --iam-account="$UPLOADER" --managed-by=user --format='value(name)' | wc -l | tr -d ' ')
  [[ "$nkeys" == 1 ]] && pass "step 10b" "uploader has exactly 1 key" \
    || warn "step 10b" "uploader has $nkeys user-managed keys (expected 1)"
else
  warn "step 10b" "uploader service account missing"
fi

# Step 11: audit trail (scripts/setup_audit.sh)
if $G logging buckets describe sherlock-audit --location=global >/dev/null 2>&1; then
  days=$($G logging buckets describe sherlock-audit --location=global --format='value(retentionDays)')
  pass "step 11" "audit log bucket exists, keeps $days days"
  $G logging sinks describe sherlock-audit >/dev/null 2>&1 && pass "step 11" "audit sink routes entries to it" \
    || fail "step 11" "audit bucket exists but no sherlock-audit sink feeds it"
  n=$($G logging metrics list --filter='name~^sherlock_' --format='value(name)' | wc -l | tr -d ' ')
  [[ "$n" == 3 ]] && pass "step 11" "3 audit metrics" || warn "step 11" "$n of 3 audit metrics (re-run setup_audit.sh)"
  [[ -n "$($G monitoring dashboards list --filter='displayName="Sherlock Energy audit"' --format='value(name)')" ]] \
    && pass "step 11" "audit dashboard exists" || warn "step 11" "no audit dashboard"
  [[ -n "$($G alpha monitoring policies list --filter='displayName~"^Sherlock Energy"' --format='value(name)' 2>/dev/null)" ]] \
    && pass "step 11" "security alerts set up" || warn "step 11" "no security alerts (setup_audit.sh with ALERT_EMAIL)"
else
  warn "step 11" "no audit trail yet: tool calls and sign-ins are kept 30 days only (run scripts/setup_audit.sh)"
fi

# Step 12: custom domain via load balancer (only if DOMAIN is given)
if [[ -n "${DOMAIN:-}" ]]; then
  LB=${LB:-sherlock-energy-lb}
  ip=$($G compute addresses describe "$LB-ip" --global --format='value(address)' 2>/dev/null)
  if [[ -z "$ip" ]]; then
    fail "step 12" "no static IP $LB-ip (run scripts/setup_load_balancer.sh)"
  else
    pass "step 12" "load balancer IP $ip"
    resolved=$(dig +short "$DOMAIN" A 2>/dev/null | tail -1)
    [[ "$resolved" == "$ip" ]] && pass "step 12" "$DOMAIN resolves to the LB" \
      || fail "step 12" "$DOMAIN resolves to '${resolved:-nothing}', expected $ip (A record)"
    cs=$($G compute ssl-certificates describe "$LB-cert" --global --format='value(managed.status)' 2>/dev/null)
    [[ "$cs" == ACTIVE ]] && pass "step 12" "certificate ACTIVE" || warn "step 12" "certificate ${cs:-missing}"
    $G compute backend-services describe "$LB-backend" --global --format='value(securityPolicy)' 2>/dev/null \
      | grep -q . && pass "step 12" "Cloud Armor attached" || warn "step 12" "no Cloud Armor policy on $LB-backend"
    h=$(curl -s -m 20 "https://$DOMAIN/health")
    [[ "$h" == ok ]] && pass "step 12" "https://$DOMAIN/health ok" || fail "step 12" "https://$DOMAIN/health -> '${h:0:40}'"
    if [[ -n "${svc:-}" ]]; then
      grep -q "https://$DOMAIN\"" <<<"$svc" && pass "step 12" "SHERLOCK_AUTH_BASE_URL is https://$DOMAIN" \
        || warn "step 12" "SHERLOCK_AUTH_BASE_URL not switched to https://$DOMAIN yet"
      grep -q '"SHERLOCK_RATE_LIMIT_XFF_HOPS"' <<<"$svc" && pass "step 12" "XFF_HOPS set" \
        || warn "step 12" "SHERLOCK_RATE_LIMIT_XFF_HOPS not set (should be 2 behind the LB)"
      ing=$($G run services describe "$SERVICE" --region "$REGION" \
            --format='value(metadata.annotations."run.googleapis.com/ingress")')
      [[ "$ing" == internal-and-cloud-load-balancing ]] && pass "step 12" "run.app address closed (LB only)" \
        || warn "step 12" "ingress is '${ing:-all}': run.app still bypasses Cloud Armor"
    fi
  fi
fi

echo
echo "Not checkable from here: Google Auth Platform audience (step 6, Console: Internal vs External),"
echo "the scrontab entry on Sherlock (run 'scrontab -l' there), and a real sign-in (step 9)."
