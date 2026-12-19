"""The MCP tools: the app's primary interface. The main user is an agent, so everything the app can do is a
typed tool here first; the dashboard is a second client of the same service (service.py).

Built so an agent prefers it over SSH: one call for the whole picture (overview), waiting instead of polling
(run_status wait_seconds), a task's files, steps and live terminal without docker or a shell (task_detail,
task_steps, read_task_file, peek_task), a real request against the model before an hours-long run
(check_model), and errors that name the next step.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from bench_app.service import (Bench, BenchmarkInfo, EndpointAdded, FileContent, Throughput, ModelCheck, OfferedModel, Overview,
                               IndexRunStatus, LlmStats, RunStatus, TaskDetail, TaskPeek, TaskRow, TaskSteps, TaskSummary)
from bench_app.store import Endpoint, Model, Run

INSTRUCTIONS = """\
bench-app runs the ten benchmarks of the onprem.ai accuracy index (coding: tb, swep, aider; office: ssb, ob,
lbr, oqa; cyber: cyb, cgym, exc) against any OpenAI-compatible API, through harbor serve. One run = one benchmark for one model.

Start with overview: harbor state, prepared benchmarks, endpoints, models, the index and the active runs.

Typical flow:
1. add_endpoint (base URL and key; answers with the models it offers), add_model (sampling values the model's
   publisher recommends, context length), check_model (one real request with those settings).
   update_endpoint and update_model rename or correct them later.
2. start_run(model, benchmark, concurrency). For a quick test first: limit=3.
3. run_status(run, wait_seconds=120) returns as soon as something changes (or at the timeout): no sleep loops.
   set_concurrency changes tasks at once while the run goes; pause_run, resume_run, cancel_run.
   The whole index for a model: start_index_run (one benchmark after the other), index_run_status.
   The model calls go through the app's relay: llm_stats shows TTFT, tokens per second and tokens, per task too.
4. When tasks fail: list_tasks(errors_only=true), task_detail (exception, verifier output, files),
   task_steps (what the agent did), read_task_file, peek_task (live terminal of a running task).
   retry_errors once the cause is fixed. A timeout (the agent ran out of time) is the model's result, scored 0:
   run_status counts timeouts apart from errors, and retry_errors leaves them alone.
Runs are referenced by run_id or 'latest'; models by name or id; benchmarks by key.
The score is the solved share of all tasks of the run (an unfinished or failed task counts 0)."""

Run_ = Annotated[str, Field(description="run_id, or 'latest' for the newest run")]
Task_ = Annotated[str, Field(description="task id, as list_tasks shows it")]


def build_tools(bench: "callable") -> FastMCP:
    """bench: returns the Bench of the running app (it exists only after startup)."""
    mcp = FastMCP("bench-app", instructions=INSTRUCTIONS, host="0.0.0.0", streamable_http_path="/",
                  stateless_http=True, json_response=True)
    # host 0.0.0.0: no Host header check (compose publishes the port on 127.0.0.1 only, as for the REST API).

    @mcp.tool()
    async def overview() -> Overview:
        """Everything at once: harbor serve reachable, benchmarks (prepared or not), endpoints, models, the index
        (per model: benchmark -> latest result) and the status of every active run. Call this first."""
        return await bench().overview()

    @mcp.tool()
    async def list_benchmarks() -> list[BenchmarkInfo]:
        """The ten index benchmarks: key (what start_run takes), agent, task count, whether the task set is
        prepared on this host and how to prepare it if not."""
        return bench().benchmarks()

    @mcp.tool()
    async def add_endpoint(
        name: Annotated[str, Field(description="a short name, e.g. 'gateway node A'")],
        base_url: Annotated[str, Field(description="OpenAI-compatible base URL; /v1 is added if only that answers")],
        api_key: Annotated[str, Field(description="the API key; stored in a file, never returned by any tool")],
    ) -> EndpointAdded:
        """Adds an OpenAI-compatible API and lists the models it offers. An endpoint that does not answer is kept
        (it may come up later); models_error then says why."""
        return await bench().add_endpoint(name, base_url, api_key)

    @mcp.tool()
    async def list_endpoints() -> list[Endpoint]:
        """The APIs added so far (never their keys)."""
        return await bench().store.endpoints()

    @mcp.tool()
    async def list_endpoint_models(
        endpoint: Annotated[str, Field(description="endpoint name or id")],
    ) -> list[OfferedModel]:
        """The models an endpoint offers now (its GET /models), with the context length where it reports one."""
        return await bench().endpoint_models(endpoint)

    @mcp.tool()
    async def update_endpoint(
        endpoint: Annotated[str, Field(description="endpoint name or id")],
        name: Annotated[str | None, Field(description="new name; none keeps it")] = None,
        base_url: Annotated[str | None, Field(description="new base URL; none keeps it")] = None,
        api_key: Annotated[str | None, Field(description="new API key, stored in a file and never returned; none keeps it")] = None,
    ) -> EndpointAdded:
        """Renames an endpoint or points it at a new URL or key; its models follow. A new URL or key is checked
        against the endpoint's model list and saved even if that fails (models_error says why)."""
        return await bench().update_endpoint(endpoint, name=name, base_url=base_url, api_key=api_key)

    @mcp.tool()
    async def remove_endpoint(endpoint: Annotated[str, Field(description="endpoint name or id")]) -> str:
        """Removes an endpoint and its stored key; refused while models use it."""
        return await bench().remove_endpoint(endpoint)

    @mcp.tool()
    async def add_model(
        endpoint: Annotated[str, Field(description="endpoint name or id")],
        served_model_name: Annotated[str, Field(description="the model name the endpoint expects (list_endpoint_models)")],
        name: Annotated[str | None, Field(description="name in the index; default: served_model_name")] = None,
        temperature: Annotated[float | None, Field(ge=0, le=2, description="the publisher's recommended value; none sends none")] = None,
        top_p: Annotated[float | None, Field(gt=0, le=1, description="the publisher's recommended value; none sends none")] = None,
        reasoning_effort: Annotated[str | None, Field(description="low, medium, high, ...; none sends none")] = None,
        context_tokens: Annotated[int | None, Field(gt=0, description="maximum context; default: what the endpoint reports (an error if it reports none)")] = None,
        card: Annotated[str | None, Field(description="deploy profile path in the deployment catalog, for result files")] = None,
    ) -> Model:
        """Adds a model of an endpoint with its sampling values. update_model changes it; its sampling values are
        fixed once it has runs (then add a new model under another name)."""
        return await bench().add_model(endpoint=endpoint, served_model_name=served_model_name, name=name,
                                       temperature=temperature, top_p=top_p, reasoning_effort=reasoning_effort,
                                       context_tokens=context_tokens, card=card)

    @mcp.tool()
    async def list_models() -> list[Model]:
        """The models under test with their sampling values."""
        return await bench().store.models()

    @mcp.tool()
    async def update_model(
        model: Annotated[str, Field(description="model name or id")],
        name: Annotated[str | None, Field(description="new name in the index")] = None,
        card: Annotated[str | None, Field(description="deploy profile path in the deployment catalog")] = None,
        endpoint: Annotated[str | None, Field(description="move the model to another endpoint (name or id) that serves it")] = None,
        served_model_name: Annotated[str | None, Field(description="the model name the endpoint expects")] = None,
        temperature: Annotated[float | None, Field(ge=0, le=2)] = None,
        top_p: Annotated[float | None, Field(gt=0, le=1)] = None,
        reasoning_effort: Annotated[str | None, Field(description="low, medium, high, ...")] = None,
        context_tokens: Annotated[int | None, Field(gt=0)] = None,
        clear: Annotated[list[Literal["temperature", "top_p", "reasoning_effort", "card"]] | None,
                         Field(description="fields to unset (then none is sent)")] = None,
    ) -> Model:
        """Changes a model; a field left out stays as it is. Name, card and endpoint can always change. The values
        a result depends on (served_model_name, temperature, top_p, reasoning_effort, context_tokens) only while
        the model has no runs: otherwise add the new values as another model."""
        return await bench().update_model(model, clear=clear, name=name, card=card, endpoint=endpoint,
                                          served_model_name=served_model_name, temperature=temperature, top_p=top_p,
                                          reasoning_effort=reasoning_effort, context_tokens=context_tokens)

    @mcp.tool()
    async def remove_model(model: Annotated[str, Field(description="model name or id")]) -> str:
        """Removes a model that has no runs (a typo, wrong values)."""
        return await bench().remove_model(model)

    @mcp.tool()
    async def check_model(
        model: Annotated[str, Field(description="model name or id")],
        prompt: Annotated[str, Field(description="what to send")] = "Reply with exactly one word: OK",
    ) -> ModelCheck:
        """Sends one chat completion with the model's settings (temperature, top_p, reasoning_effort) from the app,
        and reports the answer, latency, token use and any error verbatim. Do this before starting a long run:
        a refused parameter or an unreachable endpoint shows here in seconds instead of as 150 failed tasks."""
        return await bench().check_model(model, prompt)

    @mcp.tool()
    async def start_run(
        model: Annotated[str, Field(description="model name or id")],
        benchmark: Annotated[str, Field(description="benchmark key: tb, swep, aider, ssb, ob, lbr, oqa")],
        concurrency: Annotated[int, Field(ge=1, le=256, description="tasks at once; set_concurrency changes it later")] = 12,
        limit: Annotated[int | None, Field(gt=0, description="only the first N tasks (a quick test run)")] = None,
        tasks: Annotated[list[str] | None, Field(description="only these task ids")] = None,
        agent: Annotated[Literal["oracle", "nop"] | None, Field(description="check the task set without a model: oracle runs the reference solutions (OfficeBench has none), nop does nothing")] = None,
        relay: Annotated[bool, Field(description="model calls through the app's relay (live text, TTFT, tokens/s per call); false: the agents call the endpoint directly, only for test runs (limit or tasks)")] = True,
    ) -> RunStatus:
        """Starts one benchmark for one model. Returns the run's status; follow it with run_status(wait_seconds=...).
        A run with limit or tasks is a partial run: its score counts only its own tasks."""
        return await bench().start_run(model=model, benchmark=benchmark, concurrency=concurrency, tasks=tasks,
                                       limit=limit, agent=agent, relay=relay)

    @mcp.tool()
    async def start_index_run(
        model: Annotated[str, Field(description="model name or id")],
        benchmarks: Annotated[list[str] | None, Field(description="benchmark keys in run order; default: every prepared benchmark of the index")] = None,
        concurrency: Annotated[int, Field(ge=1, le=256, description="tasks at once in each run")] = 12,
        limit: Annotated[int | None, Field(gt=0, description="only the first N tasks of each benchmark (a test of the whole index)")] = None,
    ) -> IndexRunStatus:
        """Runs the whole index for a model: one benchmark after the other, each as its own run. The app starts the
        next benchmark when a run has ended (finished or cancelled), also while nobody watches. A benchmark that
        cannot start is skipped with a note. Follow it with index_run_status(wait_seconds=...)."""
        return await bench().start_index_run(model=model, benchmarks=benchmarks, concurrency=concurrency, limit=limit)

    @mcp.tool()
    async def index_run_status(
        index_run: Annotated[str, Field(description="index_run_id, or 'latest'")] = "latest",
        wait_seconds: Annotated[float, Field(ge=0, le=300, description="wait up to this long for a change (a run started or ended, tasks finished)")] = 0,
    ) -> IndexRunStatus:
        """Where an index run is: each benchmark's state, run id, progress and score."""
        return await bench().index_run_status(index_run, wait_seconds)

    @mcp.tool()
    async def cancel_index_run(
        index_run: Annotated[str, Field(description="index_run_id, or 'latest'")] = "latest",
    ) -> IndexRunStatus:
        """Stops an index run: no further benchmark starts, and the run going now is cancelled (its finished tasks
        stay)."""
        return await bench().cancel_index_run(index_run)

    @mcp.tool()
    async def throughput(
        history_seconds: Annotated[int, Field(ge=0, le=600, description="also tokens per second for each of the last N seconds; 0: none")] = 0,
        wait_seconds: Annotated[float, Field(ge=0, le=300, description="wait up to this long until tokens start or stop flowing; 0: answer at once")] = 0,
        timeline_seconds: Annotated[int, Field(ge=0, le=600, description="also per lane of concurrent calls and second what the calls do: prefill, thinking, writing, with tokens and tasks; 0: none")] = 0,
        calls_seconds: Annotated[int, Field(ge=0, le=600, description="also each call that ended in the last N seconds: decode tok/s, TTFT, tokens; 0: none")] = 0,
    ) -> Throughput:
        """Output tokens per second of all runs together, now (3 s) and steadier (10 s), the peak of the last 10
        minutes, prompt tokens computed per second (prefill, 10 s), calls in flight (waiting, thinking, writing)
        and the busiest runs. Measured by the relay as the tokens stream; a finished call's own token count settles the estimate. per_request: what one user would
        feel (decode speed and TTFT per call, last minute, with reference ranges). One run's figures: llm_stats."""
        return await bench().throughput(history_seconds=history_seconds, wait_seconds=wait_seconds,
                                        timeline_seconds=timeline_seconds, calls_seconds=calls_seconds)

    @mcp.tool()
    async def llm_stats(
        run: Run_ = "latest",
        by_task: Annotated[bool, Field(description="also one row per task, with what its latest model call is doing now")] = False,
        task: Annotated[str | None, Field(description="only this task")] = None,
    ) -> LlmStats:
        """The run's model calls, measured by the relay: calls, errors, TTFT (p50, p90), output tokens per second
        per call (p50) and for the whole run now, call durations, tokens (prompt, completion, reasoning, cached),
        calls cut at the output limit. With by_task: the same per task, and each task's current call (waiting,
        thinking, writing). A slow run: compare ttft (queueing, prefill) with tok_s (decoding)."""
        return await bench().llm_stats(run, by_task=by_task, task=task)

    @mcp.tool()
    async def run_status(
        run: Run_ = "latest",
        wait_seconds: Annotated[float, Field(ge=0, le=300, description="wait up to this long for a change (a task finished or started, state, concurrency); 0: answer at once")] = 0,
    ) -> RunStatus:
        """A run's progress: counts, solved, score, score of the finished tasks, errors by type, running tasks with
        phase and time, the last finished tasks, ETA and a hint for the next step. With wait_seconds it returns
        as soon as something changes, so a loop of run_status(wait_seconds=300) follows a run without sleeping."""
        return await bench().status(run, wait_seconds)

    @mcp.tool()
    async def list_runs(
        model: Annotated[str | None, Field(description="only this model (name or id)")] = None,
        active_only: Annotated[bool, Field(description="only queued, running, paused or cancelling runs")] = False,
    ) -> list[Run]:
        """Runs, newest first."""
        return await bench().runs(model, active_only)

    @mcp.tool()
    async def list_tasks(
        run: Run_ = "latest",
        state: Annotated[Literal["queued", "running", "paused", "cancelling", "finished", "cancelled"] | None,
                         Field(description="only tasks in this state")] = None,
        errors_only: Annotated[bool, Field(description="only tasks whose latest attempt ended in an error (not a timeout)")] = False,
        limit: Annotated[int, Field(ge=1, le=1000)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[TaskRow]:
        """A run's tasks (latest attempt each): state, phase, reward, error type, attempts, duration."""
        return await bench().tasks(run, state, errors_only, limit, offset)

    @mcp.tool()
    async def set_concurrency(
        run: Run_,
        concurrency: Annotated[int, Field(ge=1, le=256, description="tasks at once from now on")],
    ) -> RunStatus:
        """Changes tasks at once while the run goes: higher starts waiting tasks at once, lower lets running tasks
        finish (nothing is stopped). harbor serve's global limit (HARBOR_MAX_CONCURRENT) still applies."""
        return await bench().set_concurrency(run, concurrency)

    @mcp.tool()
    async def pause_run(run: Run_) -> RunStatus:
        """No further task starts; running tasks finish. resume_run continues."""
        return await bench().pause(run)

    @mcp.tool()
    async def resume_run(run: Run_) -> RunStatus:
        """Continues a paused run."""
        return await bench().resume(run)

    @mcp.tool()
    async def cancel_run(
        run: Run_,
        force: Annotated[bool, Field(description="true also stops running tasks; false lets them finish")] = False,
    ) -> RunStatus:
        """Cancels a run. Its finished tasks and their results stay."""
        return await bench().cancel(run, force)

    @mcp.tool()
    async def retry_errors(run: Run_) -> list[str]:
        """Starts every finished task whose latest attempt ended in an error (not a wrong answer) again; returns
        their ids. The new attempt replaces the old one in the score."""
        return await bench().retry_errors(run)

    @mcp.tool()
    async def task_detail(run: Run_, task: Task_) -> TaskDetail:
        """One task: its instruction (the task as the agent gets it), benchmark, model and agent, its latest
        attempt (and earlier ones), the end of its exception, the verifier's reward and output, the agent's step count, tokens and last message, and the list of its files."""
        return await bench().task_detail(run, task)

    @mcp.tool()
    async def task_steps(
        run: Run_,
        task: Task_,
        last: Annotated[int, Field(ge=1, le=50, description="how many steps")] = 5,
        start: Annotated[int | None, Field(ge=0, description="from this step index instead of the last ones")] = None,
    ) -> TaskSteps:
        """What the agent did: its messages, reasoning, the commands it sent and what came back (clipped), per
        step, from agent/trajectory.json. Works while the task runs."""
        return await bench().task_steps(run, task, last, start)

    @mcp.tool()
    async def summarize_task(run: Run_, task: Task_) -> TaskSummary:
        """A short summary of the agent's approach on a task (goal, approach, problems, state), written by the
        run's own model from the task's instruction and the agent's steps. Works while the task runs. One model
        call (up to a few minutes on a busy endpoint), sent directly: it does not count in the run's figures,
        but it is load on the endpoint under test. Agents without a trajectory (Aider) have nothing to summarize."""
        return await bench().summarize_task(run, task)

    @mcp.tool()
    async def read_task_file(
        run: Run_,
        task: Task_,
        path: Annotated[str, Field(description="path in the task directory, as task_detail lists it, e.g. trial.log, verifier/test-stdout.txt")],
        max_bytes: Annotated[int, Field(ge=1, le=200000)] = 20000,
        from_end: Annotated[bool, Field(description="true: the last max_bytes (logs); false: the first")] = True,
    ) -> FileContent:
        """Reads a file of a task's latest attempt (logs, results, verifier output, agent files)."""
        return await bench().read_task_file(run, task, path, max_bytes, from_end)

    @mcp.tool()
    async def peek_task(
        run: Run_,
        task: Task_,
        max_bytes: Annotated[int, Field(ge=200, le=50000)] = 4000,
    ) -> TaskPeek:
        """The live terminal of a running task (the end of what the agent sees; terminus-2 only) and its last
        step. For a task that has ended, task_detail and task_steps."""
        return await bench().peek_task(run, task, max_bytes)

    return mcp
