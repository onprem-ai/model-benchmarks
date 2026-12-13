"""officebench.py: OfficeBench as Harbor tasks.

    python3 -I officebench.py select OFFICEBENCH_DIR > tasks/officebench100.txt
    python3 -I officebench.py generate OFFICEBENCH_DIR TASK_LIST OUT_DIR BASE_IMAGE

OFFICEBENCH_DIR is a checkout of zlwang-cs/OfficeBench at the commit of pins.env. A task id is
<task>/<subtask>, for example 2-5/0 (two apps, task 5, subtask 0); its Harbor directory is 2-5_0.

select: 100 of the 300 subtasks, grouped by the number of apps (1, 2, 3), each group ordered by
sha256("officebench100/1.0.0:<task id>"), taken in turn: the rule of the other office benchmarks.
A subtask whose checks its untouched testbed already passes is never selected (UNTOUCHED_PASSES).
generate: one Harbor task directory per listed task. The environment is BASE_IMAGE (images/officebench/)
with the task's testbed at /testbed; the instruction carries OfficeBench's own context (date, time,
user, files in /testbed/data) and the app tools as commands; the grader runs the benchmark's own checks.
OfficeBench ships no reference solutions, so the tasks have none.

The `llm` app is left out: it calls OpenAI, and the model under test is the agent itself. The shell and
system apps are left out: the agent works in a shell.

Reads only text files and copies the testbed files; runs nothing from the checkout.
"""
import ast, hashlib, json, re, shutil, sys
from pathlib import Path

BENCHMARK_ID = "officebench100/1.0.0"
COUNT = 100
TOOL_APPS = ("word_app", "excel_app", "pdf_app", "ocr_app", "email_app", "calendar_app")
HERE = Path(__file__).resolve().parent

# The subtasks whose checks pass on the untouched testbed (`harbor run -a nop` on all 300, 2026-12-13):
# they would score an agent that does nothing. Each is replaced by the next subtask of its group.
UNTOUCHED_PASSES = {
    "1-2_1": "both calendars already hold an event with 'dinner'",
    "2-16_0": "Alice's calendar already holds the three names the check looks for",
    "2-25_0": "the only check is that the input .docx exists",
}

def all_ids(ob: Path) -> list:
    return sorted(f"{p.parent.parent.name}/{p.stem}" for p in ob.glob("tasks/*/subtasks/*.json"))

def select(ob: Path) -> list:
    groups = {}
    for t in all_ids(ob):
        if t.replace("/", "_") in UNTOUCHED_PASSES:
            continue
        groups.setdefault(t[0], []).append(t)
    queues = [sorted(v, key=lambda t: hashlib.sha256(f"{BENCHMARK_ID}:{t}".encode()).hexdigest())
              for _, v in sorted(groups.items())]
    chosen = []
    while len(chosen) < COUNT:
        for q in queues:
            if q and len(chosen) < COUNT:
                chosen.append(q.pop(0))
    return chosen

def tool_lines(ob: Path) -> str:
    lines = []
    for app in TOOL_APPS:
        for f in sorted((ob / "apps" / app).glob("*.py")):
            if f.name == "__init__.py":
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"))
            demo = next((ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                         and any(getattr(t, "id", "") == "DEMO" for t in n.targets)), "")
            main = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"), None)
            if main is None:
                continue
            args = main.args.args
            defaults = [None] * (len(args) - len(main.args.defaults)) + main.args.defaults
            params = " ".join(f"--{a.arg} <{a.arg}>" if d is None else f"[--{a.arg} <{a.arg}>]"
                              for a, d in zip(args, defaults))
            what = re.split(r":\s*\{", demo)[0].strip() if demo else f.stem.replace("_", " ")
            lines.append(f"- {what}:\n  `python3 /apps/{app}/{f.name} {params}`")
    return "\n".join(lines)

INSTRUCTION = """Today is {date} ({weekday}). The current time is {time}. You are an AI assistant for user {username}.

Task: {task}

You work in a shell. The files for the task are in /testbed/data; emails are under /testbed/emails, calendars
under /testbed/calendar. Leave your results where the task asks for them, below /testbed. You have no internet access.

Besides the shell, these office tools are installed; call them as commands (paths are absolute or relative to
your working directory /testbed):

{tools}
"""

TASK_TOML = """version = "1.0"

[metadata]
author_name = "OfficeBench authors; adapted by onprem.ai"
difficulty = "medium"
category = "office-automation"
tags = ["office", "apps-{apps}"]

[verifier]
timeout_sec = 300.0

[agent]
timeout_sec = 900.0

[environment]
build_timeout_sec = 900.0
cpus = 1
memory_mb = 2048
storage_mb = 4096
allow_internet = false
"""

def generate(ob: Path, task_list: Path, out: Path, base_image: str) -> int:
    tools = tool_lines(ob)
    n = 0
    for task_id in task_list.read_text(encoding="utf-8").split():
        task, sub = task_id.split("/")
        config = json.loads((ob / "tasks" / task / "subtasks" / f"{sub}.json").read_text(encoding="utf-8"))
        d = out / f"{task}_{sub}"
        shutil.rmtree(d, ignore_errors=True)
        for part in ("environment", "tests"):
            (d / part).mkdir(parents=True)
        testbed = d / "environment" / "testbed"
        src = ob / "tasks" / task / "testbed"
        if src.is_dir():
            shutil.copytree(src, testbed)
        for sub_dir in ("data", "emails", "calendar"):
            (testbed / sub_dir).mkdir(parents=True, exist_ok=True)
        (d / "environment" / "Dockerfile").write_text(
            f"FROM {base_image}\nCOPY testbed/ /testbed/\nWORKDIR /testbed\n", encoding="utf-8")
        (d / "task.toml").write_text(TASK_TOML.format(apps=task[0]), encoding="utf-8")
        (d / "instruction.md").write_text(INSTRUCTION.format(tools=tools, **{k: config[k] for k in
                                          ("date", "weekday", "time", "username", "task")}), encoding="utf-8")
        (d / "tests" / "config.json").write_text(json.dumps({"evaluation": config["evaluation"]}, indent=1), encoding="utf-8")
        shutil.copy(ob / "utils" / "evaluate.py", d / "tests" / "evaluate.py")
        shutil.copy(HERE / "officebench_grade.py", d / "tests" / "grade.py")
        (d / "tests" / "test.sh").write_text("#!/bin/bash\nset -euo pipefail\npython3 /tests/grade.py\n", encoding="utf-8")
        (d / "tests" / "test.sh").chmod(0o755)
        n += 1
    return n

if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    if cmd == "select" and len(args) == 1:
        print("\n".join(select(Path(args[0]))))
    elif cmd == "generate" and len(args) == 4:
        print(f"officebench100: {generate(Path(args[0]), Path(args[1]), Path(args[2]), args[3])} tasks")
    else:
        raise SystemExit(__doc__)
