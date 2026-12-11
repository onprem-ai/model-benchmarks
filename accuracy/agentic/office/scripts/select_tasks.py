"""select_tasks.py: the fixed task list of an office benchmark, from a Harbor dataset directory.

    python3 -I select_tasks.py spreadsheetbench DATASET_DIR > tasks/spreadsheetbench-verified150.txt
    python3 -I select_tasks.py officeqa-pro DATASET_DIR > tasks/officeqa-pro133.txt

The rule is the one of the coding bundle's SWE-bench polyglot (docs/proposals/agentic-accuracy-benchmarks.md
in the platform repository): within each group the tasks are ordered by sha256("<benchmark id>:<task id>"),
and one task is taken from each group in turn until the benchmark has its number. The benchmark id is part
of the hash, so a new version of a benchmark draws a new list and an old list never changes.

spreadsheetbench: SpreadsheetBench Verified (400 tasks), grouped by tests/config.json "instruction_type"
  (cell level, sheet level); 150 tasks.
officeqa-pro: OfficeQA Full corpus (246 tasks); the 133 whose task.toml says difficulty = "hard" are
  OfficeQA Pro, all of them, no draw.

Reads only text files; it runs nothing from the dataset.
"""

import hashlib
import json
import re
import sys
from pathlib import Path

SPREADSHEETBENCH_ID = "spreadsheetbench-verified150/1.0.0"
SPREADSHEETBENCH_COUNT = 150


def order_key(benchmark_id: str, task_id: str) -> str:
    return hashlib.sha256(f"{benchmark_id}:{task_id}".encode()).hexdigest()


def spreadsheetbench(dataset: Path) -> list[str]:
    groups: dict[str, list[str]] = {}
    for config in sorted(dataset.glob("*/tests/config.json")):
        task_id = config.parent.parent.name
        kind = json.loads(config.read_text(encoding="utf-8"))["instruction_type"]
        groups.setdefault(kind, []).append(task_id)
    if not groups:
        raise SystemExit(f"no */tests/config.json under {dataset}")
    queues = {k: sorted(v, key=lambda t: order_key(SPREADSHEETBENCH_ID, t)) for k, v in sorted(groups.items())}
    chosen: list[str] = []
    while len(chosen) < SPREADSHEETBENCH_COUNT:
        progressed = False
        for queue in queues.values():
            if queue and len(chosen) < SPREADSHEETBENCH_COUNT:
                chosen.append(queue.pop(0))
                progressed = True
        if not progressed:
            raise SystemExit(f"only {len(chosen)} tasks in {dataset}, {SPREADSHEETBENCH_COUNT} needed")
    return chosen


def officeqa_pro(dataset: Path) -> list[str]:
    hard = []
    for toml in sorted(dataset.glob("*/task.toml")):
        match = re.search(r'^difficulty\s*=\s*"([a-z]+)"', toml.read_text(encoding="utf-8"), re.M)
        if match is None:
            raise SystemExit(f"{toml}: no difficulty")
        if match.group(1) == "hard":
            hard.append(toml.parent.name)
    if len(hard) != 133:
        raise SystemExit(f"{len(hard)} hard tasks in {dataset}, OfficeQA Pro has 133")
    return hard


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("spreadsheetbench", "officeqa-pro"):
        raise SystemExit(__doc__)
    pick = spreadsheetbench if sys.argv[1] == "spreadsheetbench" else officeqa_pro
    print("\n".join(pick(Path(sys.argv[2]))))
