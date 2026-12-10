"""Energy estimates, for what Slurm hasn't measured.

Finished jobs use measured energy: Slurm's ConsumedEnergy, pro-rated to the
job's share of its node (tools.job_energy_kwh(), nodes.py) and multiplied by
the same PUE as below, so measured and estimated figures are both facility
energy. This model covers
the rest: a script's energy before it runs, the saving from right-sizing a
job, and the few finished jobs with no measurement.

How it works: energy is attributed to what the job ALLOCATED, because
allocated-but-idle hardware still draws power and can't run anyone else's
work. Busy hardware draws full power; idle allocated hardware draws an
"idle fraction" of it.

The PUE is Sherlock's data center figure (1.287, obtained 2025-10-21). The other figures in POWER are
approximate until Sherlock's real CPU/GPU power figures are in. Everything else in the
package calls only estimate_kwh(), so updating POWER here updates every
channel at once.
"""

from __future__ import annotations

POWER = {
    # Per CPU core at full load, watts. Placeholder; depends on CPU model.
    "cpu_watts_per_core": 10.0,
    # Memory, watts per GB allocated. 0.3725 is the Green Algorithms default.
    "mem_watts_per_gb": 0.3725,
    # GPU board power at full load (manufacturer TDP), watts. Add Sherlock's
    # actual models; keys must match the gres name in AllocTRES (e.g. gres/gpu:a100).
    "gpu_watts": {
        "h100": 700, "a100": 400, "l40s": 350, "a40": 300, "v100": 300,
        "rtx_3090": 350, "rtx_2080ti": 250, "default": 350,
    },
    # Share of full power drawn while allocated but idle. Placeholders.
    "cpu_idle_fraction": 0.3,
    "gpu_idle_fraction": 0.2,
    # Data-center overhead (cooling etc.): Sherlock's data center PUE, obtained
    # 2025-10-21. 1.0 = ignore.
    "pue": 1.287,
    # kg CO2 per kWh. Placeholder for the California grid; could vary by hour.
    "carbon_kg_per_kwh": 0.2,
}


def _power_at(util: float, full_watts: float, idle_fraction: float) -> float:
    util = max(0.0, min(1.0, util))
    return full_watts * (idle_fraction + (1 - idle_fraction) * util)


def estimate_kwh(
    hours: float,
    ncpus: int,
    mem_gb: float,
    ngpus: int = 0,
    gpu_model: str | None = None,
    cpu_util: float = 1.0,
    gpu_util: float = 1.0,
) -> dict:
    """Estimated energy for an allocation. Returns kWh broken down by part."""
    p = POWER
    gpu_w = p["gpu_watts"].get((gpu_model or "").lower(), p["gpu_watts"]["default"])

    cpu_w = ncpus * _power_at(cpu_util, p["cpu_watts_per_core"], p["cpu_idle_fraction"])
    gpu_total_w = ngpus * _power_at(gpu_util, gpu_w, p["gpu_idle_fraction"])
    mem_w = mem_gb * p["mem_watts_per_gb"]

    def kwh(watts: float) -> float:
        return round(watts * hours * p["pue"] / 1000, 3)

    total = kwh(cpu_w + gpu_total_w + mem_w)
    return {
        "total_kwh": total,
        "cpu_kwh": kwh(cpu_w),
        "gpu_kwh": kwh(gpu_total_w),
        "memory_kwh": kwh(mem_w),
        "co2_kg": round(total * p["carbon_kg_per_kwh"], 3),
        "pue": p["pue"],
        "method": "estimate from requested hardware (approximate power figures) × data center PUE",
    }
