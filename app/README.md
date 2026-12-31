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
| `start_index_run`, `index_run_status`, `cancel_index_run` | the whole index for a model: one benchmark after the other |
| `llm_stats` | the run's model calls: TTFT, tokens per second, tokens; per task with `by_task` |
| `throughput` | output tokens per second of all runs together now, per run, a history per second, a timeline of the requests in lanes, speed and TTFT per call |
| `run_status` | progress, score, errors by type, ETA, a hint; `wait_seconds` returns as soon as something changes |
| `set_concurrency`, `pause_run`, `resume_run`, `cancel_run`, `retry_errors` | control a run while it goes |
| `list_tasks`, `task_detail`, `task_steps`, `read_task_file`, `peek_task` | a task's instruction, exception, verifier output, agent steps, files and live terminal, without a shell |
| `summarize_task` | the agent's approach on a task in a few lines, written by the run's own model from its steps |

For a human:

- **Index**: every model against every benchmark, with the latest run's score: the share of all tasks
  solved (a task without a result counts as not solved).
- **Runs**: one benchmark for one model is one Harbor job. You can change the number of tasks at once
  while a run goes: a higher number starts waiting tasks at once, a lower one lets running tasks finish.
  You can also pause, resume and cancel a run, and retry the tasks that ended in an error.
- **Live view**: the terminals of the running tasks, in a grid (the agent terminus-2 only; other agents
  show their phase), and under each what the model writes now (reasoning grey, answer white) with the
  call's TTFT and tokens per second; the header shows the calls in flight and the run's tokens per second.
- **Index runs**: "Run whole index" in a model's row runs every prepared benchmark, one after the other.
  Give only the number of tasks at once; a second number makes it a test over the first N tasks of each.
- **Throughput**: the output tokens per second of all runs together as a large live number (the last
  3 seconds), a chart of the last 10 minutes, the calls in flight and the runs by tokens per second.
  Per request (what one user would feel): a gauge with the median decode speed per call of the last minute
  and its spread, each call of the last 5 minutes as a dot (speed and TTFT) over reference ranges (reading
  speed, interactive targets, response-time limits). Requests: packed into lanes (as many busy lanes as
  calls in flight), per second time to first token, thinking and writing, brighter with more tokens.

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

### Model relay

A run's agents call the model through the app (`/relay/{run}/v1`), not the endpoint directly. The relay
asks the endpoint for a streamed answer, measures each call (time to first token, time to the first answer
token, duration, output tokens per second, prompt, completion, reasoning and cached tokens) and hands the
agent the answer the way it asked for it (streamed, or assembled whole). The agents get a token of the run
as their API key; the endpoint's key stays in the app. A call is matched to its task by the trial's session
id where the agent sends one, else by the task's instruction in the conversation's first user message;
Aider's helper calls (commit messages) carry neither and count as not attributed. `start_run` with
`relay=false` gives the agents the endpoint directly (then there are no call figures).

The relay also sends the model's own settings (`temperature`, `top_p`, `reasoning_effort` of `add_model`) on
every call that lacks them: agents and their client libraries drop or leave out these fields (terminus-2 through
LiteLLM drops `reasoning_effort` for an `openai/<name>` model), and a model like DeepSeek V4.1 then answers
without thinking. A call that sets a field itself keeps its value. `llm_stats` counts the calls the relay filled
(`filled_calls`); each call row names the fields (`filled`).

Apart from that the relay passes every field on as the agent sent it, and records it: `sent` holds every field a
call carried in the end (messages left out, tools counted), and `llm_stats` lists each combination with its call
count. Two kinds of field are warned about in `run_status`'s hint, in `llm_stats` and in the index cell
(`unexpected params`), since they may change a result without anyone seeing it:
- `unknown_fields`: fields the relay does not know (anything but the model's settings, `max_tokens`,
  `max_completion_tokens`, `model`, `messages`, `tools`, `tool_choice`, `parallel_tool_calls` and streaming), such
  as a seed, stop words, penalties or `chat_template_kwargs`;
- `differing`: a model setting the agent sent with another value. The agent's value is used, not replaced.

A full run of a benchmark with its own agent is an index result and always goes through the relay; `relay=false`
is refused unless the run is a test run (`limit` or `tasks`).

A model set to reason (`reasoning_effort`) whose first 8 answered calls in a run carry no reasoning has a broken
setup: the relay pauses the run, and `run_status` says why in its `hint` (`resume_run` if the model does not reason
by design). A call counts as thinking when the endpoint counted reasoning tokens or reasoning text streamed
(SGLang with DeepSeek V4.1 streams `reasoning_content` but reports no reasoning tokens). The index marks every cell
with relay figures `thinking` or `no thinking` (warn colour when the model
was set to reason), so two models are only compared side by side when they thought alike.

An endpoint may report a failure inside a stream it has already opened with HTTP 200 (an API gateway whose
first-token deadline passed). The relay records such a call as failed and answers 503, or the endpoint's own
error status, so the agent tries again. `run_status` warns in its `hint` when more than 1 % of the calls failed.

Tokens per second while calls stream are estimated from the streamed text: one chunk can carry several
tokens (speculative decoding), so chunks are not counted as tokens. Each run learns its tokens per
character from its finished calls; when a call ends, the endpoint's own count (usage) settles the
difference, so totals are exact and the live figure is close.

Restarting the app cuts the model calls in flight. terminus-2 retries a failed call twice (after 4 and
8 more seconds), so build first and swap quickly: `docker compose build app`, then
`docker compose up -d --no-build --timeout 2 app`.

terminus-2 calls the model from the harbor container, which reaches the app by its service name.
mini-swe-agent and Aider call it from inside the task container, through the host: with Docker Desktop at
`host.docker.internal` (the default). On a Linux host publish the app on the docker bridge address and say
so: `BENCH_BIND=172.17.0.1 BENCH_RELAY_URL_TASKS=http://172.17.0.1:8400` (the dashboard is then at that
address). Tasks without network (the office benchmarks) use terminus-2, so the relay does not need them
to have any.

### Index runs

`start_index_run` (or "Run whole index") queues the prepared benchmarks of the index for a model. The app
starts the next one when a run has ended (finished or cancelled), checking every 10 seconds, also while
nobody watches and across app restarts. A benchmark that cannot start is skipped with a note.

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
| `BENCH_RELAY_RID_ENDPOINTS` | (none) | endpoints (by name, comma-separated) whose calls carry SGLang's request id `rid` = `<run>:<task>:<call>`, so an engine that counts per request (routing statistics) can attribute them to tasks; only for engines that accept the field |
| `BENCH_BIND` | `127.0.0.1` | address the app is published on (Linux: the docker bridge address, for the relay) |
| `BENCH_RELAY_URL_TASKS` | `http://host.docker.internal:8400` | the app as task containers reach it |

## Use

An agent: connect to the MCP server and call `overview`; the server's instructions give the workflow
(`add_endpoint`, `add_model`, `check_model`, `start_run`, then `run_status` with `wait_seconds`).

A human, in the dashboard:

1. **Endpoints and models**: add the API (base URL and key; `/v1` is added if only that answers), then
   pick a model it offers and give the sampling values its publisher recommends (temperature, top_p,
   reasoning_effort) and its context length.
2. **Index**: click Start in the model's row under the benchmark, choose the number of tasks at once.
3. **Run**: watch the tasks, change the number at once, open the live view.

The dashboard's look follows `docs/ui-style.md`.

A check of a task set without a model: `start_run` with `agent="oracle"` (the reference solutions) and
`limit` or `tasks`. Check runs show under Runs, not as index results. OfficeBench has no reference
solutions, so an oracle run fails there.

## Known limits

- Aider gets the model's sampling through the `extra_params` option of our Harbor fork, plus a 32768 token
  output limit (like the other agents); the command-line run (`accuracy/host/run_job.sh`) sets no limit.
- SWE-bench publishes its task images for x86_64 only: on an ARM host `start_run` refuses SWE-bench polyglot and an index run skips it with that note.
- Result files for the catalog are not written yet: the run's figures are in the app, the task files
  in `$ACB_WORK_DIR/harbor-serve`. The writer step comes next.

## Tests

```bash
cd app
uv sync --extra test && uv run pytest
```
