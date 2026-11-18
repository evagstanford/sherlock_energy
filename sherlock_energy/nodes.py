"""Node table and each job's share of its node(s), for pro-rating measured energy.

Why: Sherlock measures energy with acct_gather_energy/ipmi (Node=DCMI), which
reads the WHOLE node's power. Slurm gives every job the node's full energy for
the time it ran, so when 20 jobs share a node, the node's energy is counted 20
times. We fix that by charging each job its share of the node:

    w_gpu = GPU watts / (GPU watts + rest-of-node watts)          per node, from specs
    share = w_gpu * (job GPUs / node GPUs) + (1 - w_gpu) * (job cores / node cores)
    job kWh = ConsumedEnergyRaw / 3.6e6 * share

A job that has the whole node gets share 1 (its measured value is unchanged).
Shares of all jobs on a node add up to at most 1. CPU-only nodes have w_gpu = 0,
so the share is just the core share. Multi-node jobs: Slurm sums energy over the
nodes, so the job's nodes are treated as one big node (GPU and other watts added up).

Shares are based on what the job ALLOCATED, not what it used, like energy.py:
reserved hardware can't run anyone else's work.

Where the node table comes from (first match wins):
  1. SHERLOCK_ENERGY_NODES=/path/to/file : saved output of
         sinfo -a -N -h -o "%N %c %G %f" | sort -u
     (-a includes hidden owner partitions; %f is the node features, which hold
     GPU_SKU:..., the GPU model)
  2. fake mode: sample_data.NODES
  3. data-dir mode (Cloud Run): nodes.txt in the data folder, which
     server_data.py saves from that sinfo command on Sherlock
  4. on Sherlock: runs that sinfo command (read-only)
In CSV or data-dir mode without a file there's no table, and measured energy
isn't pro-rated (each result says so).
"""

from __future__ import annotations

import functools
import os
import re
import subprocess
from dataclasses import dataclass

from . import energy, sample_data, slurm

# GPU board power (manufacturer TDP), watts, keyed by Sherlock's GPU_SKU feature
# (upper case). Unknown SKUs use energy.POWER["gpu_watts"]["default"].
GPU_SKU_WATTS = {
    "P100_PCIE": 250, "P40": 250, "TITAN_XP": 250, "TITAN_V": 250, "TITAN_BLACK": 250,
    "V100_PCIE": 250, "V100S_PCIE": 250, "V100_SXM2": 300,
    "RTX_2080TI": 250, "RTX_3090": 350, "RTX_A6000": 300, "A30": 165, "A40": 300,
    "A30_MIG-1G.6GB": 41,        # one of 4 MIG slices of an A30; Slurm counts each slice as a GPU
    "A100_PCIE": 300, "A100_SXM4": 400, "L40S": 350,
    "H100_PCIE": 350, "H100_SXM5": 700, "H200_SXM5": 700,
}

# Everything that isn't a GPU (CPUs, memory, fans, disks, NIC, power-supply
# losses), since DCMI reads the node's input power. Placeholder estimate:
# a fixed base plus energy.POWER["cpu_watts_per_core"] per core.
NODE_BASE_WATTS = 100.0


@dataclass(frozen=True)
class Node:
    name: str
    cores: int
    gpus: int
    gpu_sku: str | None

    @property
    def gpu_watts(self) -> float:
        g = energy.POWER["gpu_watts"]
        return self.gpus * GPU_SKU_WATTS.get((self.gpu_sku or "").upper(), g["default"])

    @property
    def other_watts(self) -> float:
        return NODE_BASE_WATTS + self.cores * energy.POWER["cpu_watts_per_core"]

    @property
    def w_gpu(self) -> float:
        return self.gpu_watts / (self.gpu_watts + self.other_watts)


# ----------------------------------------------------------------- parsing

def _gpu_count(gres: str) -> int:
    """'gpu:4(S:0-1)', 'gpu:a100:4(S:0-3)', 'gpu:4,gpumem:...' -> 4. '(null)' -> 0."""
    total = 0
    for item in re.sub(r"\([^)]*\)", "", gres).split(","):
        parts = item.split(":")
        if parts[0] == "gpu" and parts[-1].isdigit():
            total += int(parts[-1])
    return total


def parse_node_table(text: str) -> dict[str, Node]:
    """Lines of 'NAME CPUS GRES [FEATURES]' (sinfo -N -o "%N %c %G %f"). A header
    line and duplicates (a node listed once per partition) are fine."""
    nodes: dict[str, Node] = {}
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 3 or not cols[1].isdigit():
            continue                                      # header or blank
        features = cols[3] if len(cols) > 3 else ""
        sku = next((f.split(":", 1)[1] for f in features.split(",") if f.startswith("GPU_SKU:")), None)
        nodes[cols[0]] = Node(cols[0], int(cols[1]), _gpu_count(cols[2]), sku)
    return nodes


def expand_hostlist(text: str) -> list[str]:
    """'sh03-01n[01-03,07],sh04-02n05' -> ['sh03-01n01', 'sh03-01n02', 'sh03-01n03',
    'sh03-01n07', 'sh04-02n05']. Handles one bracket group per name, as Sherlock uses."""
    names = []
    for prefix, ranges, plain in re.findall(r"([^,\[]+)\[([^\]]+)\]|([^,\[\]]+)", text or ""):
        if plain:
            if plain not in ("None", "None assigned"):
                names.append(plain)
            continue
        for part in ranges.split(","):
            lo, _, hi = part.partition("-")
            for i in range(int(lo), int(hi or lo) + 1):
                names.append(f"{prefix}{i:0{len(lo)}d}")
    return names


# ----------------------------------------------------------------- loading

@functools.lru_cache(maxsize=4)
def _load_file(path: str, mtime: float) -> dict[str, Node]:
    with open(path) as fh:
        return parse_node_table(fh.read())


SINFO_CMD = ["sinfo", "-a", "-N", "-h", "-o", "%N %c %G %f"]


def sinfo_text() -> str:
    """Raw node table from sinfo (read-only). server_data.py saves it as nodes.txt."""
    return subprocess.run(SINFO_CMD, capture_output=True, text=True, check=True, timeout=60).stdout


@functools.lru_cache(maxsize=1)
def _load_sinfo() -> dict[str, Node]:
    try:
        return parse_node_table(sinfo_text())
    except (OSError, subprocess.SubprocessError):
        return {}                     # cached too, so a missing sinfo isn't retried for every job


def node_table() -> dict[str, Node]:
    path = os.environ.get("SHERLOCK_ENERGY_NODES")
    if path:
        return _load_file(path, os.path.getmtime(path))
    if slurm.fake_mode():
        return parse_node_table(sample_data.NODES)
    if slurm.data_dir():
        path = os.path.join(slurm.data_dir(), "nodes.txt")
        return _load_file(path, os.path.getmtime(path)) if os.path.exists(path) else {}
    if slurm.csv_path():
        return {}
    return _load_sinfo()


# ----------------------------------------------------------------- share

def job_share(node_list: str, cores: int, gpus: int) -> dict | None:
    """The job's share of the node(s) it ran on, or None if any node is unknown
    (then the caller keeps the unscaled measured value and says so)."""
    names = expand_hostlist(node_list)
    table = node_table()
    if not names or any(n not in table for n in names):
        return None
    nodes = [table[n] for n in names]
    node_cores = sum(n.cores for n in nodes)
    node_gpus = sum(n.gpus for n in nodes)
    gpu_w = sum(n.gpu_watts for n in nodes)
    w_gpu = gpu_w / (gpu_w + sum(n.other_watts for n in nodes))
    core_frac = min(1.0, cores / node_cores) if node_cores else 1.0
    gpu_frac = min(1.0, gpus / node_gpus) if node_gpus else 0.0
    share = w_gpu * gpu_frac + (1 - w_gpu) * core_frac
    return {"share": round(share, 4), "w_gpu": round(w_gpu, 3),
            "node_cores": node_cores, "node_gpus": node_gpus, "nodes": len(nodes)}
