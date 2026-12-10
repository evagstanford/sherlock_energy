"""Run with:  SHERLOCK_ENERGY_FAKE=1 SHERLOCK_ENERGY_USER=jdoe pytest -q
(conftest.py sets those for you.)

These double as the start of your test matrix: add a test for every
real or synthetic sbatch case you collect.
"""

import pytest

from sherlock_energy import checks, energy, sample_data, slurm, tools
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


def test_real_mode_ignores_username_env_vars(monkeypatch):
    import os, pwd
    from sherlock_energy.slurm import current_user
    monkeypatch.delenv("SHERLOCK_ENERGY_FAKE")
    for var in ("SHERLOCK_ENERGY_USER", "USER", "LOGNAME", "LNAME", "USERNAME"):
        monkeypatch.setenv(var, "someone_else")
    assert current_user() == pwd.getpwuid(os.getuid()).pw_name != "someone_else"


def test_fake_mode_allows_username_override():
    from sherlock_energy.slurm import current_user
    assert current_user() == USER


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
    assert "https://stanford-sustainable-compute.stanford.edu/cli" in text


def test_usage_summary_counts_only_own_jobs():
    s = tools.get_usage_summary(USER)
    assert s["jobs"] == 4 and s["energy_in_failed_jobs_kwh"] > 0


def test_check_job_includes_next_run_advice():
    d = tools.check_job("4419", USER)
    assert d["state"] == "OUT_OF_MEMORY" and "#SBATCH --mem=96G" in d["next_run_advice"]["suggested_lines"]


# ---------------------------------------------------------------- energy before submitting

@pytest.mark.parametrize("spec,n", [("0-499", 500), ("0-499%20", 500), ("1,3,5-7", 5),
                                    ("0-10:2", 6), ("7", 1), ("oops", None), ("5-1", None)])
def test_array_task_count(spec, n):
    assert checks.parse_array_tasks(spec) == n


def test_review_job_script_includes_energy():
    d = tools.review_job_script(open("examples/good.sbatch").read(), expected_runtime_hours=4)
    assert d["findings"] == [] and d["energy_estimate"]["total_kwh"] > 0


def test_array_energy_is_total_over_tasks():
    one = "#SBATCH -p normal -c 4 --mem=8G -t 1:00:00\npython run.py\n"
    single = tools.review_job_script(one)["energy_estimate"]
    array = tools.review_job_script("#SBATCH --array=0-499%20\n" + one)
    assert array["request"]["array_tasks"] == 500
    assert array["energy_estimate"]["per_task_kwh"] == single["total_kwh"]
    assert array["energy_estimate"]["total_kwh"] == pytest.approx(500 * single["total_kwh"], rel=0.01)
    assert "500 tasks" in array["explanation"]


# ---------------------------------------------------------------- comparison with other users

def test_compare_with_other_users():
    c = tools.get_usage_summary(USER)["compared_to_other_users"]
    assert c["available"] and c["period_days"] == 30
    energy = c["metrics"]["energy_kwh"]
    assert 0 <= energy["higher_than_pct_of_users"] <= 99 and energy["median_user"] > 0
    assert c["metrics"]["failed_energy_pct"]["better_is"] == "lower"


def test_no_comparison_without_stats(monkeypatch):
    monkeypatch.delenv("SHERLOCK_ENERGY_FAKE")
    monkeypatch.delenv("SHERLOCK_ENERGY_STATS", raising=False)
    assert tools.compare_to_other_users(USER)["available"] is False


def test_no_comparison_against_tiny_groups(monkeypatch, tmp_path):
    import json
    from sherlock_energy import sample_data
    path = tmp_path / "stats.json"
    path.write_text(json.dumps({**sample_data.CLUSTER_STATS, "active_users": 3}))
    monkeypatch.setenv("SHERLOCK_ENERGY_STATS", str(path))
    assert tools.compare_to_other_users(USER)["available"] is False


# ---------------------------------------------------------------- MCP wrapper

def test_mcp_lists_all_tools():
    import anyio
    from sherlock_energy.mcp_server import mcp
    names = {t.name for t in anyio.run(mcp.list_tools)}
    assert names == {"review_job_script", "check_job", "list_my_jobs", "summarize_my_usage",
                     "describe_partitions"}


def test_mcp_descriptions_say_when_to_call():
    import anyio
    from sherlock_energy.mcp_server import mcp
    for t in anyio.run(mcp.list_tools):
        assert "Call " in t.description, t.name


# ---------------------------------------------------------------- CSV mode (sacct export)
# Synthetic rows in the export's format. Never put real exports in the repo.

CSV_HEADER = ("User,Group,GID,Account,JobID,JobIDRaw,Partition,State,Timelimit,NCPUS,ReqMem,NNodes,"
              "Submit,Eligible,Start,End,Elapsed,SystemCPU,UserCPU,TotalCPU,NTasks,CPUTimeRAW,Suspended,"
              "ReqTRES,AllocTRES,Constraints,MaxRSS,AveRSS,AveVMSize,MaxVMSize,MaxDiskWrite,MaxDiskRead,"
              "AveDiskWrite,AveDiskRead,NGPUs,NodeList,ConsumedEnergyRaw")


def _csv_row(user, job_id, raw_id, state, day, energy_j, gpus=0, partition="normal"):
    gres = f",gres/gpu={gpus}" if gpus else ""
    return (f'{user},grp,1,acct,{job_id},{raw_id},{partition},{state},1-00:00:00,8,32G,1,'
            f'2026-09-{day:02d} 10:00:00 UTC,2026-09-{day:02d} 10:00:01 UTC,2026-09-{day:02d} 10:05:00 UTC,'
            f'2026-09-{day:02d} 12:05:00 UTC,02:00:00,00:00:00,00:00:00,00:00:00,,57600,00:00:00,'
            f'"billing=8,cpu=8,mem=32G,node=1{gres}","billing=8,cpu=8,energy={energy_j},mem=32G,node=1{gres}",'
            f',,,,,,,,,{gpus},sh03-01n01,{energy_j}')


@pytest.fixture
def export_csv(tmp_path, monkeypatch):
    rows = [_csv_row("jdoe", "100_1", "101", "COMPLETED", 25, 7_200_000, gpus=1, partition="gpu"),
            _csv_row("jdoe", "102", "102", "CANCELLED by 123", 28, 3_600_000, partition='"serc,owners"'),
            _csv_row("jdoe", "103", "103", "OUT_OF_MEMORY", 2, 360_000)]          # outside "last 7 days"
    rows += [_csv_row(f"user{i:02d}", str(200 + i), str(200 + i), "FAILED" if i % 4 == 0 else "COMPLETED",
                      20 + i % 10, 360_000 * (i + 1)) for i in range(25)]
    path = tmp_path / "export.csv"
    path.write_text(CSV_HEADER + "\n" + "\n".join(rows) + "\n")
    monkeypatch.setenv("SHERLOCK_ENERGY_CSV", str(path))
    monkeypatch.delenv("SHERLOCK_ENERGY_FAKE")
    return path


def test_csv_jobs_parse(export_csv):
    from sherlock_energy import slurm
    jobs = {j.job_id: j for j in slurm.fetch_user_jobs("jdoe", 365)}
    assert set(jobs) == {"100_1", "102", "103"}
    assert jobs["102"].state == "CANCELLED" and jobs["102"].partition == "serc,owners"
    assert jobs["100_1"].submit == "2026-09-25T10:00:00" and jobs["100_1"].ngpus == 1
    assert tools.get_job("100_1", "jdoe")["energy"]["total_kwh"] == pytest.approx(2.0 * energy.POWER["pue"], abs=0.001)  # 7.2 MJ measured × PUE


def test_csv_lookup_by_raw_id_and_owner_check(export_csv):
    assert tools.get_job("101", "jdoe")["job_id"] == "100_1"
    with pytest.raises(tools.NotYourJob):
        tools.get_job("201", "jdoe")


def test_csv_days_count_back_from_newest_job(export_csv):
    from sherlock_energy import slurm
    assert slurm.csv_data_end(str(export_csv)).isoformat() == "2026-09-29T12:05:00"
    assert {j.job_id for j in slurm.fetch_user_jobs("jdoe", 7)} == {"100_1", "102"}


def test_csv_period_names_export_dates(export_csv):
    p = tools.get_usage_summary("jdoe", 7)["period"]
    assert (p["from"], p["to"], p["days"]) == ("2026-09-22", "2026-09-29", 7)
    assert "not today" in p["counts_back_from"]
    assert tools.list_my_jobs("jdoe", 1000)["period"]["days"] == 365     # clamped like the fetch


def test_csv_missing_cpu_and_memory_show_as_not_recorded(export_csv):
    s = tools.get_usage_summary("jdoe", 365)
    assert s["cpu_efficiency_pct"] is None and s["memory_efficiency_pct"] is None and s["energy_kwh"] > 0


def test_build_stats_from_csv(export_csv, tmp_path, monkeypatch):
    import json
    from sherlock_energy import build_stats
    out = tmp_path / "stats.json"
    build_stats.main([str(export_csv), "--days", "30", "--out", str(out)])
    stats = json.loads(out.read_text())
    assert stats["active_users"] == 26 and set(stats["percentiles"]) == {"energy_kwh", "failed_energy_pct"}
    assert "jdoe" not in out.read_text() and "user01" not in out.read_text()
    monkeypatch.setenv("SHERLOCK_ENERGY_STATS", str(out))
    c = tools.compare_to_other_users("jdoe")
    assert c["available"] and "energy_kwh" in c["metrics"] and c["data_caveats"]


# ---------------------------------------------------------------- sacct pipeline

def _sacct_line(**values) -> str:
    from sherlock_energy.pipeline import EXPORT_FIELDS
    return "|".join(values.get(f, "") for f in EXPORT_FIELDS)


SACCT_DAY = "\n".join([
    _sacct_line(User="jdoe", JobID="900", JobIDRaw="900", JobName="a|b", State="COMPLETED", NCPUS="4",
                ReqMem="16G", NNodes="1", Submit="2026-10-01T09:00:00", Start="2026-10-01T10:00:00",
                End="2026-10-01T12:00:00", Elapsed="02:00:00", TotalCPU="04:00:00", ConsumedEnergyRaw="3600000"),
    _sacct_line(JobID="900.batch", JobIDRaw="900.batch", MaxRSS="2097152K", TRESUsageInAve="gres/gpuutil=40"),
    _sacct_line(JobID="900.0", JobIDRaw="900.0", MaxRSS="8G", TRESUsageInAve="cpu=01:00:00,gres/gpuutil=75"),
    _sacct_line(User="jdoe", JobID="901", JobIDRaw="901", State="COMPLETED", End="2026-10-02T00:00:05"),
    _sacct_line(User="jdoe", JobID="902", JobIDRaw="902", State="RUNNING", End="Unknown"),
    _sacct_line(JobID="903.batch", JobIDRaw="903.batch", MaxRSS="1G"),      # step without its job
])


def test_pipeline_folds_steps_into_one_row_per_job():
    from datetime import datetime
    from sherlock_energy import pipeline
    rows = list(pipeline.jobs_ended_in(pipeline.parse_rows(SACCT_DAY),
                                       datetime(2026, 10, 1), datetime(2026, 10, 2)))
    assert [r["JobID"] for r in rows] == ["900"]          # 901 ends next day, 902 running, 903 orphan
    job = rows[0]
    assert job["JobName"] == "a|b" and job["MaxRSS"] == "8G" and job["NSteps"] == "2"
    assert job["TRESUsageInAve"] == "gres/gpuutil=75" and job["End"] == "2026-10-01 12:00:00 UTC"


def test_pipeline_csv_works_in_csv_mode(tmp_path, monkeypatch):
    import csv
    from datetime import datetime
    from sherlock_energy import pipeline
    path = tmp_path / "export.csv"
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=pipeline.OUTPUT_FIELDS)
        w.writeheader()
        w.writerows(pipeline.jobs_ended_in(pipeline.parse_rows(SACCT_DAY),
                                           datetime(2026, 10, 1), datetime(2026, 10, 2)))
    monkeypatch.delenv("SHERLOCK_ENERGY_FAKE")
    monkeypatch.setenv("SHERLOCK_ENERGY_CSV", str(path))
    d = tools.get_job("900", USER)
    assert d["efficiency_pct"]["memory"] == 50 and d["efficiency_pct"]["cpu"] == 50
    assert [j["job_id"] for j in tools.list_my_jobs(USER, days=7)["jobs"]] == ["900"]


def test_pipeline_stats_period_defaults_to_export_length(monkeypatch):
    from sherlock_energy import pipeline
    calls = []
    monkeypatch.setattr(pipeline, "export", lambda out, start, end: (0, 0))
    monkeypatch.setattr(pipeline.build_stats, "main", lambda argv: calls.append(argv) or 0)
    pipeline.main(["--out", "x.csv", "--end", "2026-11-03", "--days", "1"])
    pipeline.main(["--out", "x.csv", "--end", "2026-11-03", "--days", "1", "--stats-days", "7"])
    assert calls == [["x.csv", "--days", "1"], ["x.csv", "--days", "7"]]


def test_period_counts_jobs_by_end_not_submit(tmp_path, monkeypatch):
    """A long job submitted before the period but ending inside it is counted, in
    both the user's own summary and the cluster stats."""
    from sherlock_energy import build_stats, slurm
    long_job = _csv_row("jdoe", "300", "300", "COMPLETED", 29, 3_600_000).replace(
        "2026-09-29 10:00:00 UTC,2026-09-29 10:00:01 UTC,2026-09-29 10:05:00 UTC",
        "2026-09-20 10:00:00 UTC,2026-09-20 10:00:01 UTC,2026-09-20 10:05:00 UTC")
    path = tmp_path / "export.csv"
    short_job = _csv_row("user01", "301", "301", "COMPLETED", 29, 360_000)
    path.write_text(CSV_HEADER + "\n" + long_job + "\n" + short_job + "\n")
    monkeypatch.setenv("SHERLOCK_ENERGY_CSV", str(path))
    monkeypatch.delenv("SHERLOCK_ENERGY_FAKE")
    assert [j.job_id for j in slurm.fetch_user_jobs("jdoe", 1)] == ["300"]
    assert build_stats.build(str(path), days=1)["jobs"] == 2


# ---------------------------------------------------------------- pro-rating measured (whole-node) energy

def test_expand_hostlist():
    from sherlock_energy.nodes import expand_hostlist
    assert expand_hostlist("sh03-01n[01-03,07],sh04-02n05") == [
        "sh03-01n01", "sh03-01n02", "sh03-01n03", "sh03-01n07", "sh04-02n05"]
    assert expand_hostlist("sh02-12n04") == ["sh02-12n04"]
    assert expand_hostlist("None assigned") == []


def test_parse_node_table_reads_gpus_and_sku():
    from sherlock_energy.nodes import parse_node_table
    t = parse_node_table("NODELIST CPUS GRES\nsh02-01n01 20 (null)\nsh03-12n01 32 gpu:4(S:0-1) "
                         "CPU_MNF:AMD,GPU_SKU:A100_SXM4\nsh03-12n01 32 gpu:4(S:0-1) CPU_MNF:AMD,GPU_SKU:A100_SXM4\n")
    assert len(t) == 2 and t["sh02-01n01"].gpus == 0 and t["sh02-01n01"].w_gpu == 0
    assert t["sh03-12n01"].gpus == 4 and t["sh03-12n01"].gpu_sku == "A100_SXM4"


def test_shares_on_a_shared_gpu_node_add_up_to_at_most_one():
    from sherlock_energy import nodes
    w = nodes.parse_node_table(sample_data_nodes())["sh03-12n01"].w_gpu
    a = nodes.job_share("sh03-12n01", cores=8, gpus=1)["share"]
    b = nodes.job_share("sh03-12n01", cores=16, gpus=0)["share"]      # CPU-only job on a GPU node
    c = nodes.job_share("sh03-12n01", cores=4, gpus=3)["share"]
    assert b == pytest.approx((1 - w) * 0.5, abs=1e-3) and b > 0
    assert c > a > b and a + b + c <= 1
    assert nodes.job_share("sh03-12n01", cores=32, gpus=4)["share"] == 1      # whole node: unchanged


def test_multi_node_job_shares_all_its_nodes():
    from sherlock_energy import nodes
    assert nodes.job_share("sh03-01n[05-06]", cores=64, gpus=0)["share"] == 1
    assert nodes.job_share("sh03-01n[05-06]", cores=16, gpus=0)["share"] == 0.25


def test_measured_energy_is_pro_rated():
    d = tools.get_job("4417", "jdoe")["energy"]                       # 8 of 32 cores, all 4 GPUs
    assert d["method"].startswith("measured") and "pro-rated" in d["method"]
    assert 0 < d["share_of_node"] < 1
    assert d["total_kwh"] == pytest.approx(d["node_measured_kwh"] * d["share_of_node"] * d["pue"], abs=0.01)


def test_unknown_node_keeps_measured_value_and_says_so(export_csv):
    d = tools.get_job("100_1", "jdoe")["energy"]                      # CSV mode, no node table
    assert d["node_measured_kwh"] == 2.0 and "not pro-rated" in d["method"]
    assert d["total_kwh"] == pytest.approx(2.0 * d["pue"], abs=0.001)


def sample_data_nodes():
    from sherlock_energy import sample_data
    return sample_data.NODES


# ---------------------------------------------------------------- data-dir mode (Cloud Run)

@pytest.fixture
def data_dir(export_csv, tmp_path, monkeypatch):
    """server_data.py folder built from the CSV-mode export, used in data-dir mode."""
    from sherlock_energy import build_stats, server_data
    stats = tmp_path / "stats_in.json"
    build_stats.main([str(export_csv), "--days", "30", "--out", str(stats)])
    out = tmp_path / "server"
    server_data.build(str(export_csv), str(out), str(stats), partitions=False)
    for var in ("SHERLOCK_ENERGY_CSV", "SHERLOCK_ENERGY_FAKE", "SHERLOCK_ENERGY_STATS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SHERLOCK_ENERGY_DATA_DIR", str(out))
    return out


def test_server_data_layout(data_dir):
    import json
    meta = json.loads((data_dir / "meta.json").read_text())
    assert meta["data_end"] == "2026-09-29T12:05:00" and meta["users"] == 26
    assert (data_dir / "users" / "jdoe.csv").read_text().count("\n") == 4      # header + 3 jobs
    assert (data_dir / "stats.json").exists() and not (data_dir / "partitions.json").exists()


def test_data_dir_matches_csv_mode(data_dir, export_csv, monkeypatch):
    from_dir = (tools.list_my_jobs("jdoe", days=7), tools.get_usage_summary("jdoe", 30),
                tools.get_job("101", "jdoe"))
    monkeypatch.delenv("SHERLOCK_ENERGY_DATA_DIR")
    monkeypatch.setenv("SHERLOCK_ENERGY_CSV", str(export_csv))
    monkeypatch.setenv("SHERLOCK_ENERGY_STATS", str(data_dir / "stats.json"))
    from_csv = (tools.list_my_jobs("jdoe", days=7), tools.get_usage_summary("jdoe", 30),
                tools.get_job("101", "jdoe"))
    for a, b in zip(from_dir, from_csv):
        a.pop("period", None), b.pop("period", None)
    assert from_dir == from_csv
    assert from_dir[1]["compared_to_other_users"]["available"]


def test_data_dir_only_reads_own_file(data_dir):
    with pytest.raises(tools.NotYourJob):
        tools.get_job("201", "jdoe")              # user01's job
    assert tools.get_job("201", "user01")["job_id"] == "201"
    assert slurm.fetch_job("201") is None         # no user: never searched
    assert tools.list_my_jobs("nobody", 30)["jobs"] == []
    assert tools.list_my_jobs("../users/jdoe", 30)["jobs"] == []   # not a username: no path


def test_data_dir_period_and_partitions(data_dir):
    import json
    w = slurm.date_window(7)
    assert w["to"] == "2026-09-29" and "nightly export" in w["counts_back_from"]
    assert slurm.fetch_partitions() is sample_data.PARTITIONS
    (data_dir / "partitions.json").write_text(json.dumps({"normal": {"max_time_min": 2880}}))
    assert slurm.fetch_partitions() == {"normal": {"max_time_min": 2880}}


def test_data_dir_pro_rates_with_saved_node_table(data_dir):
    d = tools.get_job("101", "jdoe")["energy"]                        # no nodes.txt: whole-node value
    assert "not pro-rated" in d["method"]
    (data_dir / "nodes.txt").write_text("sh03-01n01 32 gpu:4(S:0-1) GPU_SKU:A100_SXM4\n")
    d = tools.get_job("101", "jdoe")["energy"]                        # 8 of 32 cores, 1 of 4 GPUs
    assert "pro-rated" in d["method"] and "not" not in d["method"] and 0 < d["share_of_node"] < 1
