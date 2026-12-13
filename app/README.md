# bench-app

Runs the seven benchmarks of the accuracy index (coding: Terminal-Bench, SWE-bench polyglot, Aider
Polyglot; office: SpreadsheetBench, OfficeBench, LegalBench-RAG, OfficeQA Pro) against any
OpenAI-compatible API, and shows which model ran which benchmark with what result.

Its primary user is an agent (see `AGENTS.md`): everything it does is an MCP tool at
`http://127.0.0.1:8400/mcp/` (registered for this repository in `.mcp.json`). The dashboard is a second
client of the same service.

| Tool | What |
|---|---|
| `overview` | everything at once: harbor state, benchmarks (prepared or not), endpoints, models, the index, active runs |
| `add_endpoint`, `list_endpoint_models`, `add_model`, `check_model` | an API and its models; `check_model` sends one real request with the model's settings |
| `start_run` | one benchmark for one model (`limit` for a quick test) |
| `run_status` | progress, score, errors by type, ETA, a hint; `wait_seconds` returns as soon as something changes |
| `set_concurrency`, `pause_run`, `resume_run`, `cancel_run`, `retry_errors` | control a run while it goes |
| `list_tasks`, `task_detail`, `task_steps`, `read_task_file`, `peek_task` | a task's exception, verifier output, agent steps, files and live terminal, without a shell |

For a human:

- **Index**: every model against every benchmark, with the latest run's score: the share of all tasks
  solved (a task without a result counts as not solved).
- **Runs**: one benchmark for one model is one Harbor job. You can change the number of tasks at once
  while a run goes: a higher number starts waiting tasks at once, a lower one lets running tasks finish.
  You can also pause, resume and cancel a run, and retry the tasks that ended in an error.
- **Live view**: the terminals of the running tasks, in a grid (the agent terminus-2 only; other agents
  show their phase).

## How it works

Three Compose services:

| Service | What |
|---|---|
| `harbor` | `harbor serve` from our Harbor fork (branch `onprem/job-concurrency`, which adds `POST /jobs/{job_id}/concurrency`). It queues the tasks and starts their containers through the host's docker socket. |
| `app` | this app: API, MCP, dashboard and live view (FastAPI, SQLite) |
| `init` | writes the key `harbor` and `app` share, once, into a volume |

The app keeps endpoints, models and runs; Harbor keeps the tasks, their results and their files
(under `$ACB_WORK_DIR/harbor-serve`). An endpoint's API key goes to a file (mode 600) in the app's
volume and is never returned by any route.

## Start

1. Prepare the task sets on the host (see `accuracy/README.md`): the office sets with
   `accuracy/office/scripts/prepare.sh`, the coding sets with `accuracy/host/prepare_datasets.sh`.
   A benchmark whose set is missing cannot start; the app says which set and which script.
   `prepare_datasets.sh` needs the `harbor` CLI. A host without it can use the harbor container (the work
   directory has the same path there) for the downloads, then run the script for the rest:
   `docker exec bench-app-harbor-1 harbor datasets download <dataset> -o "$ACB_WORK_DIR/datasets"` for each
   of the four datasets the script names.
2. Put the Harbor fork next to this repository (`../harbor` from the repository root), or set
   `HARBOR_SRC` to its path.
3. Start:

   ```bash
   cd app
   ACB_WORK_DIR=/abs/path/to/work docker compose up -d --build
   ```

   Open <http://127.0.0.1:8400>. Both ports (`8400` app, `8390` harbor) are published on 127.0.0.1
   only: the app has no login.

`ACB_WORK_DIR` is mounted at the same path inside the containers as on the host, because the host's
docker daemon resolves the bind mounts of the task containers Harbor starts.

| Variable | Default | What |
|---|---|---|
| `ACB_WORK_DIR` | (required) | prepared task sets and Harbor's job files |
| `HARBOR_SRC` | `../../harbor` | the Harbor fork checkout |
| `HARBOR_MAX_CONCURRENT` | `32` | tasks at once across all runs |
| `BENCH_PORT`, `HARBOR_PORT` | `8400`, `8390` | published ports |

## Use

An agent: connect to the MCP server and call `overview`; the server's instructions give the workflow
(`add_endpoint`, `add_model`, `check_model`, `start_run`, then `run_status` with `wait_seconds`).

A human, in the dashboard:

1. **Endpoints and models**: add the API (base URL and key; `/v1` is added if only that answers), then
   pick a model it offers and give the sampling values its publisher recommends (temperature, top_p,
   reasoning_effort) and its context length.
2. **Index**: click Start in the model's row under the benchmark, choose the number of tasks at once.
3. **Run**: watch the tasks, change the number at once, open the live view.

A check of a task set without a model: `start_run` with `agent="oracle"` (the reference solutions) and
`limit` or `tasks`. Check runs show under Runs, not as index results. OfficeBench has no reference
solutions, so an oracle run fails there.

## Known limits

- Aider Polyglot runs Harbor's built-in aider agent, which sends Aider's default sampling and not the
  model's. The command-line run (`accuracy/host/run_job.sh`) uses `aider_settings_agent.py` instead.
- Result files for the catalog are not written yet: the run's figures are in the app, the task files
  in `$ACB_WORK_DIR/harbor-serve`. The writer step comes next.

## Tests

```bash
cd app
uv sync --extra test && uv run pytest
```
