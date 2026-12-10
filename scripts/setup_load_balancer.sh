#!/usr/bin/env bash
# External HTTPS load balancer in front of the Cloud Run service, for a custom
# domain (DEPLOY.md step 12). Safe to re-run: anything that already exists is skipped.
#
#   PROJECT_ID=my-project DOMAIN=sherlock-energy.stanford.edu bash scripts/setup_load_balancer.sh
#
# Optional: REGION (us-west1), SERVICE (sherlock-energy), LB (sherlock-energy-lb, name prefix),
#           ARMOR=0 to skip the Cloud Armor rate-limit policy.
#
# Creates:
#   static IP  ->  :443 forwarding rule -> HTTPS proxy (Google-managed cert, TLS 1.2+)
#                                          -> URL map -> backend service (+ Cloud Armor)
#                                          -> serverless NEG -> Cloud Run $SERVICE
#              ->  :80  forwarding rule -> HTTP proxy -> redirect to https
#
# It does NOT change the Cloud Run service or the Google sign-in client. The script
# prints those cutover commands at the end (also in DEPLOY.md step 12).

set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
: "${DOMAIN:?set DOMAIN, e.g. sherlock-energy.stanford.edu}"
REGION=${REGION:-us-west1}
SERVICE=${SERVICE:-sherlock-energy}
LB=${LB:-sherlock-energy-lb}
ARMOR=${ARMOR:-1}
DOMAIN=${DOMAIN%/}; DOMAIN=${DOMAIN#https://}

G="gcloud --project=$PROJECT_ID --quiet"
have() { "$@" >/dev/null 2>&1; }                     # true if the describe succeeds
step() { printf '\n== %s\n' "$*"; }
skip() { printf '   exists: %s\n' "$*"; }

step "APIs"
$G services enable compute.googleapis.com

$G run services describe "$SERVICE" --region "$REGION" --format='value(status.url)' >/dev/null \
  || { echo "Cloud Run service $SERVICE not found in $REGION: finish DEPLOY.md step 7 first"; exit 1; }

step "Static IP"
if have $G compute addresses describe "$LB-ip" --global; then skip "$LB-ip"
else $G compute addresses create "$LB-ip" --global --ip-version=IPV4 --network-tier=PREMIUM; fi
IP=$($G compute addresses describe "$LB-ip" --global --format='value(address)')

step "Serverless NEG -> Cloud Run $SERVICE"
if have $G compute network-endpoint-groups describe "$LB-neg" --region "$REGION"; then skip "$LB-neg"
else $G compute network-endpoint-groups create "$LB-neg" --region "$REGION" \
       --network-endpoint-type=serverless --cloud-run-service="$SERVICE"; fi

step "Backend service"
if have $G compute backend-services describe "$LB-backend" --global; then skip "$LB-backend"
else
  $G compute backend-services create "$LB-backend" --global \
    --load-balancing-scheme=EXTERNAL_MANAGED --enable-logging --logging-sample-rate=1.0
  $G compute backend-services add-backend "$LB-backend" --global \
    --network-endpoint-group="$LB-neg" --network-endpoint-group-region="$REGION"
fi

if [[ "$ARMOR" == 1 ]]; then
  step "Cloud Armor rate limits (shared across all instances, unlike ratelimit.py)"
  if have $G compute security-policies describe "$LB-armor"; then skip "$LB-armor"
  else $G compute security-policies create "$LB-armor" \
         --description="Sherlock Energy MCP: per-IP rate limits"; fi
  # Each rule is checked on its own, so a re-run finishes a half-built policy.
  # Public sign-in endpoints. A full sign-in is ~6 requests; 60/min/IP is generous
  # for people and shared NAT, but stops scripted floods.
  # Cloud Armor regexes can't contain groups (...), and a rule allows at most 5
  # sub-expressions, so this is one matches() with each alternative anchored.
  signin="request.path.matches('^/register|^/authorize|^/token|^/revoke|^/cli|^/oauth/')"
  if have $G compute security-policies rules describe 1000 --security-policy="$LB-armor"; then skip "rule 1000"
  else $G compute security-policies rules create 1000 --security-policy="$LB-armor" \
         --description="sign-in endpoints" --expression="$signin" \
         --action=throttle --rate-limit-threshold-count=60 --rate-limit-threshold-interval-sec=60 \
         --conform-action=allow --exceed-action=deny-429 --enforce-on-key=IP; fi
  # Everything else (/mcp, /health, discovery): high ceiling, just stops abuse.
  if have $G compute security-policies rules describe 2000 --security-policy="$LB-armor"; then skip "rule 2000"
  else $G compute security-policies rules create 2000 --security-policy="$LB-armor" \
         --description="all other paths" --src-ip-ranges='*' \
         --action=throttle --rate-limit-threshold-count=600 --rate-limit-threshold-interval-sec=60 \
         --conform-action=allow --exceed-action=deny-429 --enforce-on-key=IP; fi
  $G compute backend-services update "$LB-backend" --global --security-policy="$LB-armor"
fi

step "URL map"
if have $G compute url-maps describe "$LB-urlmap" --global; then skip "$LB-urlmap"
else $G compute url-maps create "$LB-urlmap" --global --default-service="$LB-backend"; fi

step "Google-managed certificate for $DOMAIN"
if have $G compute ssl-certificates describe "$LB-cert" --global; then
  have_domain=$($G compute ssl-certificates describe "$LB-cert" --global --format='value(managed.domains)')
  [[ "$have_domain" == "$DOMAIN" ]] && skip "$LB-cert ($DOMAIN)" \
    || { echo "   $LB-cert is for '$have_domain', not $DOMAIN. Use another LB= prefix, or delete it first."; exit 1; }
else $G compute ssl-certificates create "$LB-cert" --global --domains="$DOMAIN"; fi

step "TLS policy (TLS 1.2+, modern ciphers)"
if have $G compute ssl-policies describe "$LB-tls" --global; then skip "$LB-tls"
else $G compute ssl-policies create "$LB-tls" --global --profile=MODERN --min-tls-version=1.2; fi

step "HTTPS proxy + :443 forwarding rule"
if have $G compute target-https-proxies describe "$LB-https-proxy" --global; then skip "$LB-https-proxy"
else $G compute target-https-proxies create "$LB-https-proxy" --global \
       --url-map="$LB-urlmap" --ssl-certificates="$LB-cert" --ssl-policy="$LB-tls"; fi
if have $G compute forwarding-rules describe "$LB-https" --global; then skip "$LB-https"
else $G compute forwarding-rules create "$LB-https" --global \
       --load-balancing-scheme=EXTERNAL_MANAGED --network-tier=PREMIUM \
       --address="$LB-ip" --target-https-proxy="$LB-https-proxy" --ports=443; fi

step "http:// -> https:// redirect on :80"
if have $G compute url-maps describe "$LB-redirect" --global; then skip "$LB-redirect"
else
  tmp=$(mktemp)
  cat >"$tmp" <<EOF
name: $LB-redirect
defaultUrlRedirect:
  redirectResponseCode: MOVED_PERMANENTLY_DEFAULT
  httpsRedirect: true
EOF
  $G compute url-maps import "$LB-redirect" --global --source="$tmp"
  rm -f "$tmp"
fi
if have $G compute target-http-proxies describe "$LB-http-proxy" --global; then skip "$LB-http-proxy"
else $G compute target-http-proxies create "$LB-http-proxy" --global --url-map="$LB-redirect"; fi
if have $G compute forwarding-rules describe "$LB-http" --global; then skip "$LB-http"
else $G compute forwarding-rules create "$LB-http" --global \
       --load-balancing-scheme=EXTERNAL_MANAGED --network-tier=PREMIUM \
       --address="$LB-ip" --target-http-proxy="$LB-http-proxy" --ports=80; fi

cert=$($G compute ssl-certificates describe "$LB-cert" --global --format='value(managed.status)')
cat <<EOF

=====================================================================
Load balancer IP: $IP        Certificate: $cert

1. DNS (your side). The load balancer has an IP, not a hostname, so the record is:
     $DOMAIN.   A   $IP
   (A CNAME only works if it points at a name whose A record is $IP.)
   The certificate stays PROVISIONING until this resolves; then 15-60 minutes.
   Watch:  gcloud compute ssl-certificates describe $LB-cert --global --project=$PROJECT_ID \\
             --format='value(managed.status,managed.domainStatus)'

2. Google sign-in client (Console > Google Auth Platform > Clients > sherlock-energy-cloud-run):
   ADD this Authorized redirect URI (keep the run.app one until cutover is done):
     https://$DOMAIN/oauth/google/callback

3. When the certificate is ACTIVE and https://$DOMAIN/health says ok, switch the server:
     gcloud run services update $SERVICE --region $REGION --project=$PROJECT_ID \\
       --update-env-vars SHERLOCK_AUTH_BASE_URL=https://$DOMAIN,SHERLOCK_RATE_LIMIT_XFF_HOPS=2

4. Users reconnect with https://$DOMAIN/mcp (Sherlock users: https://$DOMAIN/cli).

5. Optional, once nobody uses the run.app address: force all traffic through the LB
   so Cloud Armor can't be bypassed:
     gcloud run services update $SERVICE --region $REGION --project=$PROJECT_ID \\
       --ingress internal-and-cloud-load-balancing
=====================================================================
EOF
