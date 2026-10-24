"""Run with:  SHERLOCK_ENERGY_FAKE=1 SHERLOCK_ENERGY_USER=jdoe pytest -q
(conftest.py sets those for you.)

These double as the start of your test matrix: add a test for every
real or synthetic sbatch case you collect.
"""

import pytest

from sherlock_energy import checks, tools
from sherlock_energy.slurm import parse_duration_min, parse_mem_mb

USER = "jdoe"


def codes(script: str) -> set[str]:
    return {f["code"] for f in tools.check_sbatch(script)["findings"]}


# ---------------------------------------------------------------- parsing

@pytest.mark.parametrize("text,minutes", [
    ("05:52:10", 352 + 10 / 60), ("1-00:00:00", 1440), ("2-12", 3600),
    ("1-06:30", 1830), ("12:34.5", 12 + 34.5 / 60), ("30", 30), ("UNLIMITED", None),
])
def test_durations(text, minutes):
    assert parse_duration_min(text) == pytest.approx(minutes) if minutes else parse_duration_min(text) is None


@pytest.mark.parametrize("text,ncpus,mb", [
    ("128G", 1, 131072), ("15728640K", 1, 15360), ("4000Mc", 32, 128000), ("2000M", 1, 2000),
])
def test_memory(text, ncpus, mb):
    assert parse_mem_mb(text, ncpus) == pytest.approx(mb)


def test_short_and_long_flags_and_last_wins():
    req = checks.parse_sbatch("#!/bin/bash\n#SBATCH -n4 -c 2\n#SBATCH --time 1:00:00\n#SBATCH -t 30\necho hi\n")
    assert (req.ntasks, req.cpus_per_task, req.total_cpus, req.time_min) == (4, 2, 8, 30)


def test_gres_with_model():
    req = checks.parse_sbatch("#SBATCH --nodes=2\n#SBATCH --gres=gpu:a100:4\n")
    assert (req.gpus, req.gpu_model) == (8, "a100")


# ---------------------------------------------------------------- sbatch rules

def test_messy_script_catches_everything():
    found = codes(open("examples/messy.sbatch").read())
    assert {"conflicting_memory", "conflicting_gpus", "repeated_flag",
            "ignored_directive", "maybe_idle_gpus"} <= found


def test_good_script_is_clean():
    result = tools.check_sbatch(open("examples/good.sbatch").read())
    assert result["counts"]["error"] == 0 and result["counts"]["warning"] == 0


def test_partition_limits():
    assert "time_over_limit" in codes("#SBATCH -p dev\n#SBATCH -t 05:00:00\n")
    assert "gpu_on_cpu_partition" in codes("#SBATCH -p normal\n#SBATCH --gpus=1\n")
    assert "gpu_partition_no_gpu" in codes("#SBATCH -p gpu\n#SBATCH -t 1:00:00\n")
    assert "preemptible" in codes("#SBATCH -p owners\n#SBATCH -t 1:00:00\n")
    assert "unknown_partition" in codes("#SBATCH -p nosuch\n")


def test_duplicate_same_value_is_info_only():
    result = tools.check_sbatch("#SBATCH --mem=4G\n#SBATCH --mem=4G\n#SBATCH -t 10\n")
    dup = [f for f in result["findings"] if f["code"] == "duplicate_flag"]
    assert dup and dup[0]["severity"] == "info"


def test_task_mismatch():
    assert "task_count_mismatch" in codes("#SBATCH -N 2\n#SBATCH --ntasks-per-node=4\n#SBATCH -n 6\n")


def test_explanation_is_plain_language():
    text = tools.check_sbatch(open("examples/good.sbatch").read())["explanation"]
    assert "16 CPU cores each" in text and "32 GB" in text and "6 h" in text


# ---------------------------------------------------------------- jobs

def test_get_job_numbers():
    d = tools.get_job("4417", USER)
    assert d["requested"]["gpus"] == 4 and d["requested"]["gpu_model"] == "a100"
    assert d["efficiency_pct"]["memory"] == 12
    assert d["energy"]["method"].startswith("measured")


def test_cannot_see_other_users_jobs():
    with pytest.raises(tools.NotYourJob):
        tools.get_job("5001", USER)


def test_rejects_bad_job_id():
    with pytest.raises(ValueError):
        tools.get_job("4417; rm -rf /", USER)


def test_advice_for_idle_gpus_and_memory():
    d = tools.suggest_alternatives("4417", USER)
    assert "#SBATCH --gpus=1" in d["suggested_lines"]
    assert any(l.startswith("#SBATCH --mem=") for l in d["suggested_lines"])
    assert d["estimated_saving_kwh"] > 0


def test_advice_for_oom_raises_memory():
    d = tools.suggest_alternatives("4419", USER)
    assert "#SBATCH --mem=96G" in d["suggested_lines"]


def test_advice_for_timeout():
    d = tools.suggest_alternatives("4420", USER)
    assert "#SBATCH --time=04:00:00" in d["suggested_lines"]


def test_efficient_job_needs_nothing():
    assert tools.suggest_alternatives("4418", USER)["no_changes_needed"]
    assert tools.job_end_summary("4418", USER) is None


def test_job_end_summary_only_when_wasteful():
    text = tools.job_end_summary("4417", USER)
    assert "Memory:" in text and "GPUs:" in text and "sh_energy 4417 --advice" in text


def test_usage_summary_counts_only_own_jobs():
    s = tools.get_usage_summary(USER)
    assert s["jobs"] == 4 and s["energy_in_failed_jobs_kwh"] > 0


# ---------------------------------------------------------------- MCP wrapper

def test_mcp_lists_all_tools():
    import anyio
    from sherlock_energy.mcp_server import mcp
    names = {t.name for t in anyio.run(mcp.list_tools)}
    assert names == {"get_job", "list_my_jobs", "get_usage_summary", "check_sbatch",
                     "estimate_energy", "suggest_alternatives", "get_partitions"}
