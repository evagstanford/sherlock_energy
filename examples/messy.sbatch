#!/bin/bash
#SBATCH --job-name=train
#SBATCH -p gpu
#SBATCH --gres=gpu:4
#SBATCH --gpus=2
#SBATCH --mem=64G
#SBATCH --mem-per-cpu=8G
#SBATCH -t 3-00:00:00
#SBATCH -c 8
#SBATCH --time=2-00:00:00

module load python/3.12
#SBATCH --output=train.log

python train.py
