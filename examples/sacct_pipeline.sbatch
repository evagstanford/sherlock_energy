#!/bin/bash
# Export every user's finished jobs from sacct and rebuild the comparison stats.
#   sbatch examples/sacct_pipeline.sbatch                 # last 30 days
#   sbatch examples/sacct_pipeline.sbatch --days 90       # any pipeline.py options
# Writes $DATA_DIR/sacct_upto_<today>.csv and its _stats.json (default DATA_DIR: ../data).
# Submit from the repo root.
#
# Optional upload to Google Cloud Storage for the GCP-hosted server:
#   sbatch --export=ALL,GCS_DEST=gs://BUCKET/sherlock_energy examples/sacct_pipeline.sbatch
#   GCS_DEST        where to copy; unset = no upload
#   GCS_KEY_FILE    service-account key (chmod 600) that can only write to that bucket;
#                   unset = whatever account `gcloud auth list` shows as active
#   GCS_UPLOAD_CSV  1 = also copy the full CSV. Off by default: it holds every user's
#                   usernames and job names; the stats file is anonymized.
# The stats file is also copied as sacct_latest_stats.json so the server has a fixed path.
#SBATCH --job-name=sacct_pipeline
#SBATCH --time=02:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem=8G
#SBATCH --output=sacct_pipeline_%j.log

set -euo pipefail
REPO=${SLURM_SUBMIT_DIR:-$PWD}
DATA_DIR=${DATA_DIR:-$REPO/../data}   # override: sbatch --export=ALL,DATA_DIR=...
END=$(date -u +%Y-%m-%d)
CSV="$DATA_DIR/sacct_upto_${END}.csv"
STATS="$DATA_DIR/sacct_upto_${END}_stats.json"
cd "$REPO"
python3 -m sherlock_energy.pipeline --out "$CSV" --end "$END" "$@"

if [[ -n "${GCS_DEST:-}" ]]; then
    ml system google-cloud-sdk/448.0.0
    # Don't inherit the submitter's gcloud project/quota project (e.g. sdss-it-ops):
    # the service account has no rights there. LEGACY = bill the bucket's own project.
    export CLOUDSDK_CORE_PROJECT=${GCS_PROJECT:-sdss-energy-mcp}
    export CLOUDSDK_BILLING_QUOTA_PROJECT=LEGACY
    if [[ -n "${GCS_KEY_FILE:-}" ]]; then
        export CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE=$GCS_KEY_FILE
    fi
    if [[ -f "$STATS" ]]; then   # absent with --no-stats
        gcloud storage cp "$STATS" "${GCS_DEST%/}/"
        gcloud storage cp "$STATS" "${GCS_DEST%/}/sacct_latest_stats.json"
    fi
    if [[ "${GCS_UPLOAD_CSV:-0}" == 1 ]]; then
        gcloud storage cp "$CSV" "${GCS_DEST%/}/"
    fi
    echo "uploaded to $GCS_DEST"
fi
