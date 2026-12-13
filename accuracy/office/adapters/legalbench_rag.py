"""legalbench_rag.py: LegalBench-RAG as Harbor tasks.

    python3 -I legalbench_rag.py manifest DATA_DIR > legalbench-rag-data.sha256
    python3 -I legalbench_rag.py select DATA_DIR > tasks/legalbench-rag100.txt
    python3 -I legalbench_rag.py generate DATA_DIR TASK_LIST OUT_DIR BASE_IMAGE

DATA_DIR is the unpacked LegalBench-RAG download (corpus/, benchmarks/). A task id is
<corpus>-<index of the test in benchmarks/<corpus>.json, 4 digits>, for example cuad-0123.

select: 25 tasks of each corpus (CUAD, MAUD, ContractNLI, PrivacyQA), each corpus ordered by
sha256("legalbench-rag100/1.0.0:<task id>"), taken in turn: the rule of the other office benchmarks.
generate: one Harbor task directory per listed task; the environment is BASE_IMAGE (the corpus and the
`cite` tool, images/legalbench-rag/), the grader legalbench_rag_grade.py, the reference solution the gold
passages themselves.

Reads only text files; runs nothing from the download.
"""
import hashlib, json, shutil, sys
from pathlib import Path

BENCHMARK_ID = "legalbench-rag100/1.0.0"
CORPORA = ("cuad", "maud", "contractnli", "privacy_qa")
PER_CORPUS = 25
HERE = Path(__file__).resolve().parent

def tests_of(data: Path, corpus: str) -> list:
    return json.loads((data / "benchmarks" / f"{corpus}.json").read_text(encoding="utf-8"))["tests"]

def manifest(data: Path) -> str:
    files = sorted(p for p in data.rglob("*") if p.is_file() and p.relative_to(data).parts[0] in ("corpus", "benchmarks"))
    return "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(data).as_posix()}\n" for p in files)

def select(data: Path) -> list:
    queues = []
    for corpus in CORPORA:
        ids = [f"{corpus}-{i:04d}" for i in range(len(tests_of(data, corpus)))]
        queues.append(sorted(ids, key=lambda t: hashlib.sha256(f"{BENCHMARK_ID}:{t}".encode()).hexdigest())[:PER_CORPUS])
    return [q[i] for i in range(PER_CORPUS) for q in queues]

INSTRUCTION = """You answer a question about a legal corpus by citing the passages that answer it.

Question: {query}

The corpus is under /corpus, read-only: {corpus_note}. Every file is plain text. The question names the document
it is about; find that document first, then the passages. Search with the shell (grep, python3).

Cite each passage that answers the question with the `cite` tool, quoting it exactly as it stands in the file:

    cite cuad/<file name>.txt "the exact text of the passage"

`cite` adds the passage's character range to /app/answer.json (`cite --list` shows them, `cite --clear` starts over).
Your answer is only the cited ranges, graded by characters: what you cite outside the answering passages lowers
your precision, what you leave out lowers your recall. Cite whole clauses that answer the question, nothing else.
You have no internet access.
"""

TASK_TOML = """version = "1.0"

[metadata]
author_name = "LegalBench-RAG authors (ZeroEntropy); adapted by onprem.ai"
difficulty = "medium"
category = "legal-retrieval"
tags = ["legal", "retrieval", "{corpus}"]

[verifier]
timeout_sec = 120.0

[agent]
timeout_sec = 900.0

[environment]
build_timeout_sec = 600.0
cpus = 1
memory_mb = 2048
storage_mb = 4096
allow_internet = false
"""

def generate(data: Path, task_list: Path, out: Path, base_image: str) -> int:
    if "@sha256:" not in base_image and ":" not in base_image.rsplit("/", 1)[-1]:
        raise SystemExit(f"base image must carry a tag or digest: {base_image}")
    tests = {c: tests_of(data, c) for c in CORPORA}
    note = ", ".join(f"{c}/ ({len(list((data / 'corpus' / c).glob('*')))} files)" for c in CORPORA)
    n = 0
    for task_id in task_list.read_text(encoding="utf-8").split():
        corpus, index = task_id.rsplit("-", 1)
        test = tests[corpus][int(index)]
        d = out / task_id
        shutil.rmtree(d, ignore_errors=True)
        for sub in ("environment", "tests", "solution"):
            (d / sub).mkdir(parents=True)
        (d / "task.toml").write_text(TASK_TOML.format(corpus=corpus), encoding="utf-8")
        (d / "instruction.md").write_text(INSTRUCTION.format(query=test["query"], corpus_note=note), encoding="utf-8")
        (d / "environment" / "Dockerfile").write_text(f"FROM {base_image}\nWORKDIR /app\n", encoding="utf-8")
        gold = [{"file_path": s["file_path"], "span": s["span"]} for s in test["snippets"]]
        (d / "tests" / "gold.json").write_text(json.dumps(gold, indent=1), encoding="utf-8")
        shutil.copy(HERE / "legalbench_rag_grade.py", d / "tests" / "grade.py")
        (d / "tests" / "test.sh").write_text("#!/bin/bash\nset -euo pipefail\npython3 /tests/grade.py\n", encoding="utf-8")
        answer = [{"file_path": g["file_path"], "start": g["span"][0], "end": g["span"][1]} for g in gold]
        (d / "solution" / "solve.sh").write_text(
            "#!/bin/bash\nset -euo pipefail\ncat > /app/answer.json <<'JSON'\n" + json.dumps(answer, indent=1) + "\nJSON\n",
            encoding="utf-8")
        for sh in (d / "tests" / "test.sh", d / "solution" / "solve.sh"):
            sh.chmod(0o755)
        n += 1
    return n

if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    if cmd == "manifest" and len(args) == 1:
        sys.stdout.write(manifest(Path(args[0])))
    elif cmd == "select" and len(args) == 1:
        print("\n".join(select(Path(args[0]))))
    elif cmd == "generate" and len(args) == 4:
        print(f"legalbench-rag100: {generate(Path(args[0]), Path(args[1]), Path(args[2]), args[3])} tasks")
    else:
        raise SystemExit(__doc__)
