#!/bin/bash
# Export every user's finished jobs from sacct, rebuild the comparison stats and
# the folder the Cloud Run server reads, and (optionally) upload it.
#   sbatch examples/sacct_pipeline.sbatch                 # last 30 days
#   sbatch examples/sacct_pipeline.sbatch --days 90       # any pipeline.py options
# Writes, in $DATA_DIR (default ../data):
#   sacct_upto_<today>.csv, sacct_upto_<today>_stats.json, server/ (one CSV per user, see server_data.py)
# Submit from the repo root. To run it every night, see examples/sacct_pipeline.scrontab.
#
# Upload to Google Cloud Storage for the GCP-hosted server:
#   sbatch --export=ALL,GCS_DEST=gs://BUCKET/sherlock_energy,GCS_PROJECT=PROJECT_ID examples/sacct_pipeline.sbatch
#   GCS_DEST        where to copy; unset = no upload
#                   $GCS_DEST/current/  <- server/ folder, mirrored (Cloud Run mounts this)
#                   $GCS_DEST/sacct_latest_stats.json and the dated stats file
#   GCS_PROJECT     the bucket's Google Cloud project ID (required with GCS_DEST)
#   GCS_KEY_FILE    service-account key (chmod 600) that can only write to that bucket;
#                   unset = whatever account `gcloud auth list` shows as active
#   GCS_UPLOAD_CSV  1 = also copy the full CSV. Off by default; the per-user files in
#                   current/ already hold the same rows, so keep the bucket private either way.
#SBATCH --job-name=sacct_pipeline
#SBATCH --time=02:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem=8G
#SBATCH --partition serc
#SBATCH --output=sacct_pipeline_%j.log

set -euo pipefail
# The repo is the job's working directory: the submit dir for sbatch, --chdir for scrontab.
# (Not SLURM_SUBMIT_DIR: under scrontab that's wherever `scrontab -e` was run, e.g. $HOME.)
REPO=${REPO:-$PWD}
if [[ ! -f "$REPO/sherlock_energy/pipeline.py" ]]; then
    echo "$REPO is not the sherlock_energy repo root: run from there, set #SCRON --chdir, or pass REPO=/path" >&2
    exit 2
fi
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
DATA_DIR=${DATA_DIR:-$REPO/../data}   # override: sbatch --export=ALL,DATA_DIR=...
END=$(date -u +%Y-%m-%d)
CSV="$DATA_DIR/sacct_upto_${END}.csv"
STATS="$DATA_DIR/sacct_upto_${END}_stats.json"
SERVER_DIR="$DATA_DIR/server"
mkdir -p -m 750 "$DATA_DIR"   # holds other users' job data: no world access
cd "$REPO"
python3 -m sherlock_energy.pipeline --out "$CSV" --end "$END" --server-dir "$SERVER_DIR" "$@"

if [[ -n "${GCS_DEST:-}" ]]; then
    if ! type ml >/dev/null 2>&1; then   # scrontab runs have no module command yet
        set +u; source /etc/profile; set -u
    fi
    ml system google-cloud-sdk/448.0.0
    # Don't inherit the submitter's gcloud project/quota project (e.g. sdss-it-ops):
    # the service account has no rights there. LEGACY = bill the bucket's own project.
    if [[ -z "${GCS_PROJECT:-}" ]]; then
        echo "GCS_DEST is set but GCS_PROJECT isn't: set it to the bucket's Google Cloud project ID" >&2
        exit 2
    fi
    export CLOUDSDK_CORE_PROJECT=$GCS_PROJECT
    export CLOUDSDK_BILLING_QUOTA_PROJECT=LEGACY
    if [[ -n "${GCS_KEY_FILE:-}" ]]; then
        export CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE=$GCS_KEY_FILE
    fi
    DEST=${GCS_DEST%/}
    # Drop resumable-upload trackers left by an interrupted earlier run: their GCS
    # sessions expire, and resuming one fails with "bucket not found: 404" every night.
    find "${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/surface_data/storage/tracker_files" \
        -maxdepth 1 -name 'upload_TRACKER_*' -mmin +60 -delete 2>/dev/null || true
    # Mirror the server folder. Users with no jobs in the period lose their file.
    # meta.json goes last so the server's dates never run ahead of the user files.
    gcloud storage rsync --recursive --delete-unmatched-destination-objects \
        "$SERVER_DIR/users" "$DEST/current/users"
    for f in stats.json partitions.json nodes.txt; do   # optional: absent with --no-stats / no sinfo
        if [[ -f "$SERVER_DIR/$f" ]]; then gcloud storage cp "$SERVER_DIR/$f" "$DEST/current/$f"; fi
    done
    # Required: without it the server keeps showing the previous upload's dates.
    if [[ ! -f "$SERVER_DIR/meta.json" ]]; then
        echo "ERROR: $SERVER_DIR/meta.json missing; server data not refreshed" >&2
        exit 3
    fi
    gcloud storage cp "$SERVER_DIR/meta.json" "$DEST/current/meta.json"
    if [[ -f "$STATS" ]]; then   # absent with --no-stats
        gcloud storage cp "$STATS" "$DEST/"
        gcloud storage cp "$STATS" "$DEST/sacct_latest_stats.json"
    fi
    if [[ "${GCS_UPLOAD_CSV:-0}" == 1 ]]; then
        gcloud storage cp "$CSV" "$DEST/"
    fi
    echo "uploaded to $DEST"
fi

# Keep the last 7 dated exports on Sherlock; older ones only take up space.
ls -1t "$DATA_DIR"/sacct_upto_*.csv 2>/dev/null | tail -n +8 | while read -r old; do
    rm -f -- "$old" "${old%.csv}_stats.json"
done
