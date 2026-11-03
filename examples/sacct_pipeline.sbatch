#!/bin/bash
# Export every user's finished jobs from sacct and rebuild the comparison stats.
#   sbatch examples/sacct_pipeline.sbatch                 # last 30 days
#   sbatch examples/sacct_pipeline.sbatch --days 90       # any pipeline.py options
# Writes $DATA_DIR/sacct_upto_<today>.csv and its _stats.json (default DATA_DIR: ../data).
# Submit from the repo root.
#SBATCH --job-name=sacct_pipeline
#SBATCH --time=02:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem=8G
#SBATCH --output=sacct_pipeline_%j.log

set -euo pipefail
REPO=${SLURM_SUBMIT_DIR:-$PWD}
DATA_DIR=${DATA_DIR:-$REPO/../data}   # override: sbatch --export=ALL,DATA_DIR=...
END=$(date -u +%Y-%m-%d)
cd "$REPO"
python3 -m sherlock_energy.pipeline --out "$DATA_DIR/sacct_upto_${END}.csv" --end "$END" "$@"
