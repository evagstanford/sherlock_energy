"""Fake Slurm output so the code runs and tests anywhere, not just on Sherlock.

Turn it on with:  export SHERLOCK_ENERGY_FAKE=1

The lines below imitate `sacct --parsable2 --noheader --format=<SACCT_FIELDS>`.
Each job has a main line (e.g. 4417) plus step lines (4417.batch, 4417.extern).
Replace or extend these with real (anonymized) Sherlock output for testing.

The partition table imitates `sinfo`. Values are EXAMPLES, not Sherlock's
real limits. Check with `sh_part` / `sinfo` and update.
"""

# Field order must match slurm.SACCT_FIELDS
SACCT_LINES = """\
4417|train_resnet|jdoe|gpu|COMPLETED|0:0|2026-10-10T08:00:00|2026-10-10T08:41:00|2026-10-10T14:33:10|05:52:10|1-00:00:00|1|8|128G||05:10:12.000|billing=8,cpu=8,gres/gpu:a100=4,gres/gpu=4,mem=128G,node=1|29500000||sh03-12n01
4417.batch|batch|||COMPLETED|0:0|2026-10-10T08:41:00|2026-10-10T08:41:00|2026-10-10T14:33:10|05:52:10||1|8||15728640K|05:10:12.000|cpu=8,gres/gpu=4,mem=128G,node=1|29500000|cpu=05:10:12,gres/gpuutil=24,mem=15728640K|sh03-12n01
4417.extern|extern|||COMPLETED|0:0|2026-10-10T08:41:00|2026-10-10T08:41:00|2026-10-10T14:33:10|05:52:10||1|8||1024K|00:00:00.010|cpu=8,gres/gpu=4,mem=128G,node=1|0||sh03-12n01
4418|md_sim|jdoe|normal|COMPLETED|0:0|2026-10-11T09:00:00|2026-10-11T09:02:00|2026-10-11T13:02:00|04:00:00|06:00:00|1|16|32G||2-15:12:00.000|billing=16,cpu=16,mem=32G,node=1|0||sh03-01n05
4418.batch|batch|||COMPLETED|0:0|2026-10-11T09:02:00|2026-10-11T09:02:00|2026-10-11T13:02:00|04:00:00||1|16||27262976K|2-15:12:00.000|cpu=16,mem=32G,node=1|0||sh03-01n05
4419|assemble|jdoe|bigmem|OUT_OF_MEMORY|0:125|2026-10-11T10:00:00|2026-10-11T10:30:00|2026-10-11T11:15:00|00:45:00|2-00:00:00|1|4|64G||00:44:10.000|billing=4,cpu=4,mem=64G,node=1|0||sh04-01n13
4419.batch|batch|||OUT_OF_MEMORY|0:125|2026-10-11T10:30:00|2026-10-11T10:30:00|2026-10-11T11:15:00|00:45:00||1|4||67108864K|00:44:10.000|cpu=4,mem=64G,node=1|0||sh04-01n13
4420|sweep_07|jdoe|normal|TIMEOUT|0:0|2026-10-12T07:00:00|2026-10-12T07:05:00|2026-10-12T09:05:00|02:00:00|02:00:00|1|32|4000Mc||08:01:00.000|billing=32,cpu=32,mem=125G,node=1|0||sh03-01n06
4420.batch|batch|||CANCELLED|0:15|2026-10-12T07:05:00|2026-10-12T07:05:00|2026-10-12T09:05:00|02:00:00||1|32||2097152K|08:01:00.000|cpu=32,mem=125G,node=1|0||sh03-01n06
5001|other_lab_job|asmith|gpu|COMPLETED|0:0|2026-10-12T07:00:00|2026-10-12T07:05:00|2026-10-12T08:05:00|01:00:00|02:00:00|1|4|16G||03:50:00.000|billing=4,cpu=4,gres/gpu=1,mem=16G,node=1|0||sh03-12n02
"""

# Node table, like `sinfo -a -N -h -o "%N %c %G %f"` (see nodes.py). EXAMPLE nodes.
NODES = """\
sh03-01n05 32 (null) CPU_MNF:AMD,CLASS:SH3_CBASE,NO_GPU
sh03-01n06 32 (null) CPU_MNF:AMD,CLASS:SH3_CBASE,NO_GPU
sh03-12n01 32 gpu:4(S:0-1) CPU_MNF:AMD,GPU_SKU:A100_SXM4,GPU_MEM:40GB
sh03-12n02 32 gpu:4(S:0-1) CPU_MNF:AMD,GPU_SKU:A100_SXM4,GPU_MEM:40GB
sh04-01n13 256 (null) CPU_MNF:AMD,NO_GPU
"""

# name -> limits. EXAMPLE values only.
PARTITIONS = {
    "normal": {"max_time_min": 7 * 24 * 60, "max_mem_mb_per_node": 256_000, "max_cpus_per_node": 32, "gpus": False},
    "bigmem": {"max_time_min": 7 * 24 * 60, "max_mem_mb_per_node": 4_000_000, "max_cpus_per_node": 64, "gpus": False},
    "dev":    {"max_time_min": 2 * 60,      "max_mem_mb_per_node": 128_000, "max_cpus_per_node": 16, "gpus": True},
    "gpu":    {"max_time_min": 2 * 24 * 60, "max_mem_mb_per_node": 512_000, "max_cpus_per_node": 64, "gpus": True},
    "owners": {"max_time_min": 2 * 24 * 60, "max_mem_mb_per_node": 1_000_000, "max_cpus_per_node": 128, "gpus": True,
               "preemptible": True},
}

# Cluster-wide percentiles for "how do I compare?". MADE-UP shapes, not
# Sherlock data; the real file would come from SRCC (format in tools.py).
CLUSTER_STATS = {
    "generated": "2026-10-26",
    "period_days": 30,
    "active_users": 1800,
    "percentiles": {
        "energy_kwh":            [round(0.4 * 1.075 ** i, 2) for i in range(1, 100)],
        "cpu_efficiency_pct":    [round(8 + 0.85 * i) for i in range(1, 100)],
        "memory_efficiency_pct": [round(5 + 0.8 * i) for i in range(1, 100)],
        "failed_energy_pct":     [max(0, round((i - 40) * 0.8)) for i in range(1, 100)],
    },
}
