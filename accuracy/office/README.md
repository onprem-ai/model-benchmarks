# Office bundle

Four benchmarks of document work, every grade computed by code, none by a judge model: a judge would
have to be the same model for every profile ever compared, kept and recorded with the results.

| Benchmark id | Tasks | What it measures | Grading | State |
|---|---|---|---|---|
| `spreadsheetbench-verified150/1.0.0` | 150 of SpreadsheetBench Verified (400) | editing real `.xlsx` files: formulas, restructuring, cleanup | result cells against the answer file, after LibreOffice recalculates | Harbor task set pinned, list fixed |
| `officeqa-pro133/1.0.0` | 133: OfficeQA Pro, the `hard` tasks of OfficeQA Full | finding and combining figures in 697 U.S. Treasury Bulletins (89,000 pages) with shell and file tools | OfficeQA's `reward.py`, exact match after normalization (0.0 %); 0.1, 1 and 5 % in `details.json` | list fixed; corpus image built per operator (Licenses and access); reference solutions pass 133 of 133 |
| `legalbench-rag100/1.0.0` | 100 of 6,889, 25 per corpus | finding and citing the passages of a contract corpus that answer a question | F1 of precision and recall of the cited characters; both in `details.json` | adapter `adapters/legalbench_rag.py`; reference solutions pass 100 of 100 |
| `officebench100/1.0.0` | 100 of 300: 34, 33, 33 with one, two, three apps | multi-step work across Word, Excel, PDF, email and calendar with the benchmark's app tools | the benchmark's own checks, all must pass (1 or 0) | adapter `adapters/officebench.py`; no reference solutions exist (Check without reference solutions) |

The method, and why these and not GDP.pdf or MMLongBench-Doc: `../docs/agentic-accuracy-benchmarks.md`
(Office).

## Task lists

`tasks/*.txt` hold the fixed task ids, never questions or answers. The scripts that wrote them write
the same lists again:

- SpreadsheetBench (`scripts/select_tasks.py spreadsheetbench`): per instruction type (cell level, sheet
  level) ordered by `sha256("spreadsheetbench-verified150/1.0.0:<task id>")`, one from each in turn: 75
  and 75 (the 400 have 275 and 125).
- OfficeQA Pro (`scripts/select_tasks.py officeqa-pro`): all 133 tasks with `difficulty = "hard"`. The
  113 `easy` ones of OfficeQA Full are never graded here: work that needs office traffic (the routing
  statistics of an expert-pruned profile) takes them, so a profile is never measured on the tasks it
  was built from.
- LegalBench-RAG (`adapters/legalbench_rag.py select`): per corpus (CUAD, MAUD, ContractNLI, PrivacyQA)
  ordered by `sha256("legalbench-rag100/1.0.0:<task id>")`, 25 each, taken in turn. A task id is
  `<corpus>-<index of the test in benchmarks/<corpus>.json>`.
- OfficeBench (`adapters/officebench.py select`): per number of apps ordered by
  `sha256("officebench100/1.0.0:<task id>")`, taken in turn until 100, skipping the 3 subtasks that
  pass untouched (Check without reference solutions). A task id is
  `<task>/<subtask>` (`2-5/0`); its Harbor directory is `2-5_0`.

## Prepare a harness host

```sh
ACB_WORK_DIR=~/agentic-benchmarks-work HF_TOKEN_FILE=~/.config/huggingface/token \
  accuracy/office/scripts/prepare.sh            # or name some: officebench legalbench-rag
```

Everything comes from the pins of `pins.env`; nothing is pushed anywhere:

- SpreadsheetBench and OfficeQA: the listed tasks of the pinned harbor-datasets commit (18 MB and 7 MB;
  the git cache is about 360 MB). Every OfficeQA task changes in four settings: `allow_internet =
  false` (the agent works from the corpus only; about 22 % of the questions need an outside figure and
  fail without it, the same for every profile), the local corpus image, the exact grade (tolerance 0.0,
  the dataset says 0.01) and `tests/tolerances.py`, which records the 0.0, 0.1, 1 and 5 % scores.
- OfficeQA corpus image (`images/officeqa-corpus/`): the 697 parsed text files at the pinned dataset
  revision, downloaded with the operator's own Hugging Face token, as `/app/corpus/` with `index.txt`.
  An image built before is given as `OFFICEQA_CORPUS_IMAGE` instead: `<name>@sha256:<digest>` from a
  private registry, or the local `officeqa-corpus:<tag>` an earlier run built.
- LegalBench-RAG: the authors' data download (90 MB), checked file by file against
  `legalbench-rag-data.sha256` (the download has no version, the file list pins it); the corpus image
  (`images/legalbench-rag/`: the 714 documents read-only at `/corpus` and the `cite` tool); one task
  per listed id.
- OfficeBench: the pinned commit; the base image (`images/officebench/`: Ubuntu 24.04 by digest,
  LibreOffice, Tesseract, the app tools at `/apps`, Python packages pinned in `requirements.txt`); one
  task per listed id with its testbed at `/testbed`.

Then check every task set before a model runs:

```sh
harbor run -p $ACB_WORK_DIR/office/spreadsheetbench-verified150 -a oracle   # all pass
harbor run -p $ACB_WORK_DIR/office/officeqa-pro133 -a oracle                # all pass
harbor run -p $ACB_WORK_DIR/office/legalbench-rag100 -a oracle              # all score 1.0
harbor run -p $ACB_WORK_DIR/office/officebench100 -a nop                    # all build and score 0
```

## How the adapters present the benchmarks

**LegalBench-RAG.** The benchmark measures retrieval systems: a system returns character ranges of
corpus files, scored by precision and recall against the gold ranges. Here the agent is the retrieval
system. It searches `/corpus` with the shell and cites each passage with `cite <file> "<exact
quote>"`, which finds the quote in the file (whitespace runs may differ) and appends its range to
`/app/answer.json`; a quote found twice is refused, so a range is never guessed. The grader
(`adapters/legalbench_rag_grade.py`) computes the benchmark's precision and recall, merging the
agent's overlapping ranges first so a character cited twice counts once, and writes F1 as the reward.

**OfficeBench.** The instruction carries OfficeBench's own context (date, weekday, time, user, files
in `/testbed/data`) and its app tools as commands, generated from the tools' own signatures and
descriptions. The agent works in a shell, so OfficeBench's `shell` and `system` apps are not listed.
Its `llm` app is left out: it calls OpenAI, and the model it would stand in for is the agent itself.
The grader (`adapters/officebench_grade.py`) runs the benchmark's `utils/evaluate.py`, unchanged, for
every check of the subtask against `/testbed`: all checks pass or the task scores 0.

## Check without reference solutions

OfficeBench publishes no solutions, so `-a oracle` cannot prove its tasks solvable. Three checks
replace it: every task builds and scores 0 untouched (`-a nop` on all 300 on 2026-12-13: 297 scored 0,
3 passed untouched because their checks are already true of the starting files, and the selection skips
those, `UNTOUCHED_PASSES` in the adapter, so the 100 all score 0); a task
solved by hand with the benchmark's own tool scores 1 (`1-1_3`: `calendar_create_event.py` for Bob,
then the grader passes); and the first model run is read for tasks that fail for every profile, which
point at a broken task rather than a weak model.

## Licenses and access

| Benchmark | Data license | What follows here |
|---|---|---|
| SpreadsheetBench Verified | CC-BY-SA 4.0 | tasks taken from the pinned harbor-datasets commit, unchanged except the settings above |
| OfficeQA | CC-BY-SA 4.0 (code Apache 2.0); gated on Hugging Face, "intended for benchmarking, not for model pretraining" | see below |
| LegalBench-RAG | code MIT; corpus from CUAD, MAUD, ContractNLI (CC-BY 4.0) and PrivacyQA (MIT) | the operator downloads it; this repository holds only task ids and file hashes |
| OfficeBench | Apache 2.0 | its app tools and checks run unchanged from the pinned commit; nothing copied here |

OfficeQA's gate exists "so that agents browsing the web cannot reach the answer keys". The bundle
keeps that intent while staying runnable:

- **Access per operator.** Each operator requests access on Hugging Face with their own account
  (granted at once) and builds the corpus image with their own token. The image and the prepared tasks
  stay on the harness host or in a private registry; they are never pushed to a public one.
- **No answer keys in this repository.** `tasks/officeqa-pro133.txt` lists ids only. The answers
  arrive with the pinned harbor-datasets tasks on the harness host and reach the task only in
  `tests/`, which the agent never sees.
- **No web for the agent.** `allow_internet = false` on every OfficeQA task, so a run cannot look an
  answer up.
- **Benchmarking only.** The bundle grades; it trains nothing. Work that ranks a pruned profile by
  routing statistics takes its traffic from the 113 easy questions, never the 133 graded ones, and
  never trains weights on either.
- **Attribution.** Results that name OfficeQA Pro cite the dataset (Databricks, CC-BY-SA 4.0); a
  changed task (the tolerance, the network setting) is described as changed, as here.

## What a host needs

Per task, from the task sets: SpreadsheetBench 1 CPU, 4 GB, 10 minutes for the agent; OfficeQA 1 CPU,
8 GB, 30 minutes; LegalBench-RAG and OfficeBench 1 CPU, 2 GB, 15 minutes. With 8 agents at once (the
rule of the coding bundle) OfficeQA alone may take 64 GB: the memory is a limit, not the use, which the
first run measures. Images: OfficeBench base about 1.5 GB, LegalBench-RAG corpus about 0.4 GB.

## Open

- The run itself (agent terminus-2, the card's sampling, the usage proxy) and the result file writer
  for `suite: office`, from the coding bundle's `run_job.sh` and `write_agentbench.py`.
- LegalBench-RAG's reward: F1 now; the method's open question (a score field or a bar for `passed`)
  decides what the result file records.
- SpreadsheetBench: 75 and 75 by turns, or in the proportion of the 400 (103 and 47).

## Pitfalls

- **Docker runs out of network address pools.** Harbor gives every task a compose network of its own
  (`<task>__<id>__env_default`). A run that is stopped leaves its networks behind, and Docker's default
  pools hold about 30 such networks: the next run's tasks then fail before the agent starts ("all
  predefined address pools have been fully subnetted"), every one as a harness error. After stopping a
  run, remove its task containers and networks (names `<task>__<id>__env-main-1` and
  `<task>__<id>__env_default`); on a harness host that runs many agents, give the Docker daemon larger
  `default-address-pools`. Seen on 2026-12-08 with 18 agents after two stopped runs.
- **Task memory is a limit, not the use.** SpreadsheetBench tasks are allowed 4 GB and used 15 to 110 MB
  (up to about 700 MB while LibreOffice recalculates) in the first runs: CPU, not memory, bounds how many
  run at once.
