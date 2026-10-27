"""Parse an sbatch script, explain it in plain language, and flag mistakes.

This is the "error catalog" from the project: each rule is a small function
that looks at the parsed request and returns Findings. Add a rule by writing
a function and appending it to RULES. Every rule should have a test.


RULES = [
    rule_ignored_directives, rule_repeated_flags, rule_conflicting_memory, rule_conflicting_gpus,
    rule_task_count_mismatch, rule_partition_limits, rule_possible_idle_hardware, rule_time,
]


"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field

from .slurm import parse_duration_min, parse_mem_mb

SHORT_FLAGS = {
    "-n": "ntasks", "-N": "nodes", "-c": "cpus-per-task", "-t": "time",
    "-p": "partition", "-G": "gpus", "-J": "job-name", "-o": "output",
    "-e": "error", "-A": "account", "-C": "constraint", "-q": "qos",
    "-a": "array", "-w": "nodelist", "-D": "chdir",
}
NO_VALUE_FLAGS = {"exclusive", "requeue", "no-requeue", "overcommit", "contiguous",
                  "hold", "parsable", "wait", "test-only", "use-min-nodes"}


@dataclass
class Directive:
    line: int
    flag: str        # normalized long name, e.g. "mem"
    value: str
    raw: str


@dataclass
class Finding:
    severity: str    # "error" (will fail or is contradictory) | "warning" (likely waste) | "info"
    code: str        # stable ID, handy for tests and survey/feedback tracking
    message: str
    line: int | None = None
    suggestion: str | None = None


@dataclass
class Request:
    """The effective request after Slurm's 'last value wins' rule."""
    # last value listed among many #SBATCH option lines
    nodes: int = 1
    ntasks: int = 1
    cpus_per_task: int = 1
    total_cpus: int = 1
    mem_mb_per_node: float | None = None
    mem_mb_total: float | None = None
    gpus: int = 0
    gpu_model: str | None = None
    time_min: float | None = None
    partition: str | None = None
    array_tasks: int = 1             # --array: Slurm runs this many copies, each with the request above
    directives: list[Directive] = field(default_factory=list)
    ignored: list[Directive] = field(default_factory=list)   # #SBATCH after the first command
    body: list[str] = field(default_factory=list)


# ----------------------------------------------------------------- parsing

def _tokens_to_directives(tokens: list[str], line: int, raw: str) -> list[Directive]:
    out, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("#"):                       # trailing comment
            break
        if tok.startswith("--"):
            name, sep, value = tok[2:].partition("=")
            if not sep and name not in NO_VALUE_FLAGS and i + 1 < len(tokens):
                value, i = tokens[i + 1], i + 1
            out.append(Directive(line, name, value, raw))
        elif tok.startswith("-") and tok[:2] in SHORT_FLAGS:
            name = SHORT_FLAGS[tok[:2]]
            value = tok[2:].lstrip("=")
            if not value and i + 1 < len(tokens):
                value, i = tokens[i + 1], i + 1
            out.append(Directive(line, name, value, raw))
        i += 1
    return out


def parse_sbatch(text: str) -> Request:
    req = Request()
    seen_command = False
    for n, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if n == 1 and line.startswith("#!"):
            continue
        if line.startswith("#SBATCH"):
            try:
                tokens = shlex.split(line[len("#SBATCH"):], comments=False)
            except ValueError:
                tokens = line[len("#SBATCH"):].split()
            ds = _tokens_to_directives(tokens, n, raw_line)
            (req.ignored if seen_command else req.directives).extend(ds)
        elif line and not line.startswith("#"):
            seen_command = True
            req.body.append(line)

    eff = {d.flag: d.value for d in req.directives}   # last one wins

    def as_int(key: str, default: int) -> int:
        try:
            return int(eff[key])
        except (KeyError, ValueError):
            return default

    req.nodes = as_int("nodes", 1)
    req.cpus_per_task = as_int("cpus-per-task", 1)
    if "ntasks" in eff:
        req.ntasks = as_int("ntasks", 1)
    elif "ntasks-per-node" in eff:
        req.ntasks = req.nodes * as_int("ntasks-per-node", 1)
    req.total_cpus = req.ntasks * req.cpus_per_task

    # GPUs: --gpus/-G, --gres=gpu[:model]:N, --gpus-per-node, --gpus-per-task
    try:
        _parse_gpus(req, eff, as_int)
    except ValueError:
        pass                                      # odd GPU syntax: leave gpus=0, rules still run

    if "mem" in eff:
        req.mem_mb_per_node = parse_mem_mb(eff["mem"].upper().rstrip("B"))
    elif "mem-per-cpu" in eff:
        per = parse_mem_mb(eff["mem-per-cpu"].upper().rstrip("B")) or 0
        req.mem_mb_per_node = per * req.total_cpus / req.nodes
    elif "mem-per-gpu" in eff and req.gpus:
        per = parse_mem_mb(eff["mem-per-gpu"].upper().rstrip("B")) or 0
        req.mem_mb_per_node = per * req.gpus / req.nodes
    if req.mem_mb_per_node is not None:
        req.mem_mb_total = req.mem_mb_per_node * req.nodes

    if "time" in eff:
        try:
            req.time_min = parse_duration_min(eff["time"])
        except ValueError:
            req.time_min = None
    req.partition = eff.get("partition")
    if "array" in eff:
        req.array_tasks = parse_array_tasks(eff["array"]) or 1
    return req


def parse_array_tasks(spec: str) -> int | None:
    """Number of tasks in an --array spec, e.g. '0-499%20' -> 500, '1,3,5-7' -> 5,
    '0-10:2' -> 6. None if the spec can't be read."""
    spec = spec.split("%")[0]                     # %N only limits how many run at once
    total = 0
    try:
        for part in spec.split(","):
            rng, _, step = part.partition(":")
            first, _, last = rng.partition("-")
            first, last = int(first), int(last or first)
            if last < first:
                return None
            total += (last - first) // int(step or 1) + 1
    except ValueError:
        return None
    return total or None


def _parse_gpus(req: Request, eff: dict, as_int) -> None:
    if "gpus" in eff:
        model, _, count = eff["gpus"].rpartition(":")
        req.gpus, req.gpu_model = int(count or 1), (model or None)
    elif "gres" in eff and eff["gres"].startswith("gpu"):
        parts = eff["gres"].split(":")
        req.gpus = int(parts[-1]) if parts[-1].isdigit() else 1
        req.gpu_model = parts[1] if len(parts) == 3 else None
        req.gpus *= req.nodes                      # --gres is per node
    elif "gpus-per-node" in eff:
        req.gpus = req.nodes * as_int("gpus-per-node", 1)
    elif "gpus-per-task" in eff:
        req.gpus = req.ntasks * as_int("gpus-per-task", 1)


# ----------------------------------------------------------------- explanation

def _fmt_time(minutes: float) -> str:
    d, rem = divmod(int(round(minutes)), 1440)
    h, m = divmod(rem, 60)
    parts = [f"{d} day{'s' * (d != 1)}"] * bool(d) + [f"{h} h"] * bool(h) + [f"{m} min"] * bool(m)
    return " ".join(parts) or "0 min"


def explain(req: Request) -> str:
    """One plain-language paragraph describing what the script asks for."""
    bits = [f"This job asks for {req.nodes} node{'s' * (req.nodes != 1)}"]
    bits.append(f"{req.ntasks} task{'s' * (req.ntasks != 1)} with {req.cpus_per_task} CPU core"
                f"{'s' * (req.cpus_per_task != 1)} each ({req.total_cpus} cores total)")
    if req.gpus:
        bits.append(f"{req.gpus} GPU{'s' * (req.gpus != 1)}" + (f" of type {req.gpu_model}" if req.gpu_model else ""))
    if req.mem_mb_total:
        bits.append(f"{req.mem_mb_total / 1024:.0f} GB of memory in total")
    text = ", ".join(bits)
    text += f", for up to {_fmt_time(req.time_min)}" if req.time_min else " (no time limit set, so the partition default applies)"
    text += f", on the '{req.partition}' partition." if req.partition else " on the default partition."
    if req.array_tasks > 1:
        text += f" It's an array job: Slurm runs {req.array_tasks} tasks, each with these resources."
    return text


# ----------------------------------------------------------------- rules

def rule_repeated_flags(req: Request, partitions: dict) -> list[Finding]:
    out, seen = [], {}
    for d in req.directives:
        if d.flag in seen:
            prev = seen[d.flag]
            if prev.value == d.value:
                out.append(Finding("info", "duplicate_flag",
                                   f"--{d.flag} is set twice to the same value (lines {prev.line} and {d.line}).",
                                   d.line, "Delete one of them."))
            else:
                out.append(Finding("warning", "repeated_flag",
                                   f"--{d.flag} is set to '{prev.value}' on line {prev.line} and to '{d.value}' "
                                   f"on line {d.line}. Slurm silently uses the last one ('{d.value}').",
                                   d.line, "Keep only the value you intend."))
        seen[d.flag] = d
    return out


def rule_conflicting_memory(req: Request, partitions: dict) -> list[Finding]:
    mem_flags = sorted({d.flag for d in req.directives} & {"mem", "mem-per-cpu", "mem-per-gpu"})
    if len(mem_flags) > 1:
        return [Finding("error", "conflicting_memory",
                        f"Memory is requested in more than one way ({', '.join('--' + f for f in mem_flags)}). "
                        "These options are mutually exclusive.",
                        suggestion="Use just one, usually --mem (per node) or --mem-per-cpu.")]
    return []


def rule_conflicting_gpus(req: Request, partitions: dict) -> list[Finding]:
    flags = {d.flag for d in req.directives}
    has_gres_gpu = any(d.flag == "gres" and d.value.startswith("gpu") for d in req.directives)
    gpu_flags = flags & {"gpus", "gpus-per-node", "gpus-per-task"}
    if gpu_flags and has_gres_gpu:
        return [Finding("warning", "conflicting_gpus",
                        "GPUs are requested with both --gres=gpu and " + ", ".join("--" + f for f in sorted(gpu_flags))
                        + ". It's unclear how many GPUs you'll get.",
                        suggestion="Pick one way of requesting GPUs.")]
    return []


def rule_task_count_mismatch(req: Request, partitions: dict) -> list[Finding]:
    eff = {d.flag: d.value for d in req.directives}
    if {"ntasks", "ntasks-per-node"} <= eff.keys():
        try:
            expected = int(eff.get("nodes", 1)) * int(eff["ntasks-per-node"])
            if int(eff["ntasks"]) != expected:
                return [Finding("warning", "task_count_mismatch",
                                f"--ntasks={eff['ntasks']} doesn't match --nodes × --ntasks-per-node = {expected}.",
                                suggestion="Make them agree, or drop --ntasks.")]
        except ValueError:
            pass
    return []


def rule_partition_limits(req: Request, partitions: dict) -> list[Finding]:
    out = []
    p = partitions.get(req.partition or "")
    if not p:
        if req.partition:
            out.append(Finding("warning", "unknown_partition",
                               f"Partition '{req.partition}' isn't in the known partition list.",
                               suggestion="Run sh_part to see the partitions you can use."))
        return out
    if req.time_min and p.get("max_time_min") and req.time_min > p["max_time_min"]:
        out.append(Finding("error", "time_over_limit",
                           f"Requested time ({_fmt_time(req.time_min)}) is over the '{req.partition}' "
                           f"limit ({_fmt_time(p['max_time_min'])}). The job won't run.",
                           suggestion="Lower --time, or split the work into checkpointed chunks."))
    if req.mem_mb_per_node and p.get("max_mem_mb_per_node") and req.mem_mb_per_node > p["max_mem_mb_per_node"]:
        out.append(Finding("error", "mem_over_node",
                           f"Requested memory per node ({req.mem_mb_per_node / 1024:.0f} GB) is more than any "
                           f"'{req.partition}' node has.",
                           suggestion="Lower --mem, or use the bigmem partition if you really need it."))
    if req.gpus and not p.get("gpus"):
        out.append(Finding("error", "gpu_on_cpu_partition",
                           f"GPUs requested, but '{req.partition}' has no GPUs.",
                           suggestion="Use the gpu partition, or remove the GPU request."))
    if req.partition == "gpu" and not req.gpus:
        out.append(Finding("warning", "gpu_partition_no_gpu",
                           "The gpu partition is selected but no GPU is requested.",
                           suggestion="Add --gpus=1, or use a CPU partition so GPU nodes stay free."))
    if p.get("preemptible"):
        out.append(Finding("info", "preemptible",
                           f"Jobs on '{req.partition}' can be stopped when the node's owners need it. "
                           "Without checkpointing, that work (and its energy) is lost.",
                           suggestion="Save checkpoints regularly and add --requeue."))
    return out


_MULTI_GPU = re.compile(r"\b(srun|torchrun|mpirun|mpiexec|deepspeed|horovodrun|accelerate\s+launch|torch\.distributed)\b")
_THREADS = re.compile(r"(OMP_NUM_THREADS|SLURM_CPUS_PER_TASK|MKL_NUM_THREADS|--cpus-per-task|-c\s*\d|num_workers|nproc)")


def rule_possible_idle_hardware(req: Request, partitions: dict) -> list[Finding]:
    out = []
    body = "\n".join(req.body)
    if req.gpus > 1 and not _MULTI_GPU.search(body):
        out.append(Finding("warning", "maybe_idle_gpus",
                           f"{req.gpus} GPUs requested, but no multi-GPU launcher (torchrun, srun, mpirun, "
                           "accelerate, ...) was found. Many programs use only one GPU unless told otherwise.",
                           suggestion="If your code uses one GPU, request --gpus=1. Ignore this if it "
                                      "uses all GPUs internally (e.g. DataParallel)."))
    if req.cpus_per_task > 1 and not req.gpus and not _THREADS.search(body):
        out.append(Finding("info", "maybe_idle_cpus",
                           f"{req.cpus_per_task} cores per task requested, but nothing in the script tells the "
                           "program to use them (e.g. OMP_NUM_THREADS=$SLURM_CPUS_PER_TASK).",
                           suggestion="Pass the core count to your program, or request fewer cores."))
    return out


def rule_ignored_directives(req: Request, partitions: dict) -> list[Finding]:
    return [Finding("error", "ignored_directive",
                    f"'#SBATCH --{d.flag}' on line {d.line} comes after the first command, so Slurm ignores it.",
                    d.line, "Move all #SBATCH lines to the top, right after #!/bin/bash.")
            for d in req.ignored]


def rule_time(req: Request, partitions: dict) -> list[Finding]:
    if req.time_min is None:
        return [Finding("info", "no_time_limit",
                        "No --time given, so the partition default is used (often short).",
                        suggestion="Set --time a bit above your expected runtime.")]
    if req.time_min > 2 * 1440:
        return [Finding("info", "long_time_limit",
                        f"Time limit is {_fmt_time(req.time_min)}. Long limits usually wait longer in the queue.",
                        suggestion="If the job usually finishes sooner, lower --time; for long runs, checkpoint.")]
    return []


# FUTURE (array-job goal, see "Planned tools" in mcp_server.py): rules for
# unreadable --array specs, arrays over Sherlock's MaxArraySize, big arrays
# with no %N throttle, $SLURM_ARRAY_TASK_ID never used in the body, and
# very short tasks that would be better bundled into fewer, longer tasks.

RULES = [
    rule_ignored_directives, rule_repeated_flags, rule_conflicting_memory, rule_conflicting_gpus,
    rule_task_count_mismatch, rule_partition_limits, rule_possible_idle_hardware, rule_time,
]


def check(text: str, partitions: dict) -> tuple[Request, list[Finding]]:
    req = parse_sbatch(text)
    findings = [f for rule in RULES for f in rule(req, partitions)]
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order[f.severity])
    return req, findings


def findings_to_dicts(findings: list[Finding]) -> list[dict]:
    return [{k: v for k, v in asdict(f).items() if v is not None} for f in findings]
