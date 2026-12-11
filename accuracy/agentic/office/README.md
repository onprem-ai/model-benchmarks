# Office bundle

Four benchmarks of document work, every grade computed by code, none by a judge model: a judge would
have to be the same model for every profile ever compared, kept and recorded with the results.

| Benchmark id | Tasks | What it measures | Grading | State |
|---|---|---|---|---|
| `spreadsheetbench-verified150/1.0.0` | 150 of SpreadsheetBench Verified (400) | editing real `.xlsx` files: formulas, restructuring, cleanup | result cells against the answer file, after LibreOffice recalculates | Harbor task set pinned, list fixed |
| `officeqa-pro133/1.0.0` | 133: OfficeQA Pro, the `hard` tasks of OfficeQA Full | finding and combining figures in 697 U.S. Treasury Bulletins (89,000 pages) with shell and file tools | OfficeQA's `reward.py`, exact match after normalization | Harbor task set pinned, list fixed; corpus image to build |
| LegalBench-RAG (100) | 100 of 6,889 | finding and citing the passages of a contract corpus that answer a question | precision and recall of the cited characters | Harbor adapter to write |
| OfficeBench (100) | 100 of 300 | multi-step work across Word, Excel, PDF, email and calendar | the benchmark's file checks | Harbor adapter to write |

Why these and not GDP.pdf or MMLongBench-Doc: the platform repository's
`docs/proposals/agentic-accuracy-benchmarks.md` (Office).

## Task lists

`tasks/*.txt` hold the fixed task ids; `scripts/select_tasks.py` wrote them from the pinned task sets
and writes the same lists again:

- SpreadsheetBench: per instruction type (cell level, sheet level) ordered by
  `sha256("spreadsheetbench-verified150/1.0.0:<task id>")`, one from each in turn: 75 and 75 (the
  400 have 275 and 125).
- OfficeQA Pro: all 133 tasks with `difficulty = "hard"`. The 113 `easy` ones of OfficeQA Full are
  never graded here: work that needs office traffic (the routing statistics of an expert-pruned
  profile) takes them, so a profile is never measured on the tasks it was built from.

## Prepare a harness host

```sh
ACB_WORK_DIR=~/agentic-benchmarks-work \
OFFICEQA_CORPUS_IMAGE=<registry>/officeqa-corpus@sha256:<digest> \
  accuracy/agentic/office/scripts/prepare.sh
```

It takes the pinned harbor-datasets commit (`pins.env`), copies the listed tasks to
`$ACB_WORK_DIR/office/<benchmark>/` (18 MB and 7 MB; the git cache is about 360 MB) and changes two
settings of every OfficeQA task: `allow_internet = false` (the agent works from the corpus only; about
22 % of the questions need an outside figure and fail without it, the same for every profile) and the
corpus image by digest (the dataset names a floating `:latest` tag). It refuses an image without a
digest.

Then every reference solution must pass before a model runs:

```sh
harbor run -p $ACB_WORK_DIR/office/spreadsheetbench-verified150 -a oracle
harbor run -p $ACB_WORK_DIR/office/officeqa-pro133 -a oracle   # needs force_build: false
```

## What a host needs

Per task, from the task sets: SpreadsheetBench 1 CPU, 4 GB, 10 minutes for the agent; OfficeQA 1 CPU,
8 GB, 30 minutes. With 8 agents at once (the rule of the coding bundle) OfficeQA alone may take 64 GB:
the memory is a limit, not the use, which the first run measures.

## Open

- The OfficeQA corpus image: built by `adapters/officeqa/corpus-image/build.sh` of Harbor's OfficeQA
  adapter (harbor PR 1174, closed when adapters moved to harbor-framework/adapters), from OfficeQA's
  gated Hugging Face dataset. Build it from a pinned revision into our registry.
- The run itself (agent terminus-2, the card's sampling, the usage proxy) and the result file writer
  for `suite: office`, from the coding bundle's `run_job.sh` and `write_agentbench.py`.
- LegalBench-RAG and OfficeBench: Harbor adapters of our own.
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
