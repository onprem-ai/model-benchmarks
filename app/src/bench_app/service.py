"""Everything the app does, once. The MCP tools (tools.py, the primary interface: the main user is an agent)
and the REST API for the dashboard (api.py) are both thin layers over this.

Rules for what comes back: compact (a 150-task run does not dump 150 rows unless asked), named (models by name,
benchmarks by key), and every error says what to do next.
"""
import asyncio
import collections
import json
import logging
import secrets
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import BaseModel, Field, computed_field

from bench_app.benchmarks import (BENCHMARKS, BY_KEY, SUITES, AgentKind, Benchmark, ModelSettings, TaskSetMissing, agent_networks,
                                  job_config, task_names)
from bench_app.config import Settings
from bench_app.harbor import Harbor, HarborError
from bench_app.store import TIMEOUT_TYPES, Endpoint, IndexRun, Model, Run, Store, is_error, new_id, now, run_outcome

ACTIVE = {"queued", "running", "paused", "cancelling"}
MAX_WAIT_SEC = 300
log = logging.getLogger("bench_app.service")


class BenchError(Exception):
    """A refused or failed request; the message says what to do next. status: the HTTP status for the REST API."""

    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def _harbor_failed(exc: HarborError) -> BenchError:
    return BenchError(exc.status if exc.status and 400 <= exc.status < 500 else 502, str(exc))


def _ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _age(value) -> float | None:
    t = _ts(value)
    return round((datetime.now(UTC) - t).total_seconds(), 1) if t else None


def _clip(text: str | None, limit: int, from_end: bool = False) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return ("…" + text[-limit:]) if from_end else (text[:limit] + "…")


# ---------------------------------------------------------------- result shapes

class BenchmarkInfo(BaseModel):
    key: str = Field(description="what start_run takes")
    id: str = Field(description="the benchmark id of the result files")
    suite: str
    title: str
    agent: str = Field(description="the agent the benchmark runs with")
    prepared: bool = Field(description="the task set is on this host and fit to run; a benchmark that is not cannot start")
    n_tasks: int | None = Field(description="tasks of a full run")
    agent_network: dict[str, int] | None = Field(default=None, description="how many tasks give the agent which network (no-network, allowlist, public)")
    problem: str | None = Field(default=None, description="why it cannot start, and how to fix it")
    note: str | None = None


class OfferedModel(BaseModel):
    id: str = Field(description="the model name to send in requests (served_model_name of add_model)")
    context_tokens: int | None = Field(default=None, description="context length, if the endpoint reports it (vLLM: max_model_len)")
    owned_by: str | None = None


class EndpointAdded(BaseModel):
    endpoint: Endpoint
    offered_models: list[OfferedModel] = Field(default_factory=list)
    models_error: str | None = Field(default=None, description="why the model list could not be read; the endpoint is kept")


class ModelCheck(BaseModel):
    ok: bool
    model: str
    latency_sec: float | None = None
    reply: str | None = Field(default=None, description="what the model answered (clipped)")
    reasoning_chars: int = Field(default=0, description="length of reasoning_content/reasoning in the answer, if any")
    finish_reason: str | None = None
    usage: dict | None = None
    sent: dict = Field(description="the request parameters sent (no key)")
    error: str | None = Field(default=None, description="the endpoint's error, verbatim (clipped)")


class TaskRow(BaseModel):
    task: str
    rollout_id: str
    state: str
    phase: str | None
    reward: float | None
    error_type: str | None
    attempts: int = Field(description="1, or more after retries")
    started_at: str | None
    finished_at: str | None
    duration_sec: float | None = None

    @computed_field(description="solved (reward 1), partial, unsolved, timeout (the agent ran out of time: scored "
                                "0), error (something broke: no answer judged), else the state")
    @property
    def outcome(self) -> str:
        if self.state != "finished":
            return self.state
        if self.error_type in TIMEOUT_TYPES:
            return "timeout"
        if self.error_type:
            return "error"
        if self.reward is not None and self.reward >= 1:
            return "solved"
        return "partial" if self.reward else "unsolved"


class LlmFigures(BaseModel):
    """Model calls through the relay. tok_s: output tokens per second of one call after its first token."""
    calls: int
    errors: int = Field(description="calls that failed (endpoint error, broken stream, agent gave up)")
    error_messages: dict[str, int] = Field(default_factory=dict, description="the most frequent errors, with their "
                                           "call count")
    in_flight: int = Field(description="calls running now")
    ttft_p50_sec: float | None = Field(description="time to first token (reasoning or answer), median")
    ttft_p90_sec: float | None
    tok_s_p50: float | None = Field(description="output tokens per second of a call, median")
    call_sec_p50: float | None = Field(description="duration of a call, median")
    call_sec_max: float | None
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    cached_tokens: int
    length_stops: int = Field(description="calls cut at the output limit (finish_reason length)")
    filled_calls: int = Field(default=0, description="calls that lacked one of the model's settings (temperature, "
                                                    "top_p, reasoning_effort); the relay put the model's value in")
    sent: dict[str, int] = Field(default_factory=dict, description="every field the calls carried (after the relay "
                                 "filled the model's settings; messages left out, tools counted), each combination "
                                 "with its call count")
    unknown_fields: dict[str, int] = Field(default_factory=dict, description="fields the agent sent that the relay "
                                           "does not know, with their call count: passed on unchanged, but they may "
                                           "change the result")
    differing: dict[str, int] = Field(default_factory=dict, description="the model's settings the agent sent with "
                                      "another value (field=value), with their call count: the agent's value was used")


class LlmTask(LlmFigures):
    task: str | None = Field(description="None: calls the relay could not attribute to a task")
    now: dict | None = Field(default=None, description="the task's latest call: phase (waiting, thinking, "
                                                       "writing, done, error), elapsed_sec, ttft_sec, tokens, tok_s")


class LlmStats(LlmFigures):
    run_id: str
    relay: bool = Field(description="whether the run's model calls go through the relay (else no figures)")
    tok_s_now: float = Field(description="output tokens per second of the whole run over the last 10 seconds")
    thinking_now: int = Field(description="calls in flight that are still in their reasoning")
    tasks: list[LlmTask] | None = Field(default=None, description="per task, with by_task")


class LlmBrief(BaseModel):
    in_flight: int
    tok_s_now: float
    ttft_p50_sec: float | None
    tok_s_p50: float | None
    calls: int
    errors: int


class RunThroughput(BaseModel):
    run_id: str
    model: str | None
    benchmark: str | None
    tok_s: float = Field(description="output tokens per second over the last 10 s")
    in_flight: int


class LaneCall(BaseModel):
    at: int = Field(description="index of the call's first second in the row")
    task: str | None = Field(description="none: the call was not matched to a task")


class TimelineRow(BaseModel):
    """One lane of model calls: a call takes the lowest lane of its run without a call in flight, so the lanes
    busy in a second are the calls in flight then."""
    run_id: str
    model: str | None
    benchmark: str | None
    lane: int
    tasks: list[LaneCall] = Field(description="the lane's calls in this window, in order, with their tasks")
    phases: str = Field(description="one character per second, oldest first: '.' no model call (the agent works or "
                                    "waits), 'p' prefill (sent, no token yet), 't' thinking, 'w' writing the answer")
    tokens: list[int] = Field(description="output tokens per second (estimated while streaming)")


class CallSpeed(BaseModel):
    run_id: str
    ago_sec: float = Field(description="seconds since the call ended")
    tok_s: float = Field(description="output tokens per second from its first token to its end (decode speed)")
    ttft_sec: float = Field(description="time to first token: queueing and prefill")
    tokens: int = Field(description="output tokens of the call")


class PerRequest(BaseModel):
    """What one user of the endpoint would feel, from the calls that ended in the last minute. Guide: about 5
    tok/s is average reading speed (238 words a minute, Brysbaert 2019), 10 a comfortable reading floor, above
    20 extra speed only shortens the wait for the whole answer, 40 (25 ms a token) a strict interactive target;
    TTFT under 1 s keeps the flow of thought, over 10 s loses attention (Nielsen)."""
    calls: int = Field(description="calls that ended in the last 60 s")
    tok_s_p10: float | None = Field(description="decode speed per call: the slowest tenth is below this")
    tok_s_p50: float | None = Field(description="decode speed per call: median")
    tok_s_p90: float | None = Field(description="decode speed per call: the fastest tenth is above this")
    ttft_p50: float | None = Field(description="time to first token, seconds: median")
    ttft_p90: float | None = Field(description="time to first token, seconds: 90th percentile")


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))], 2)


class Throughput(BaseModel):
    tok_s: float = Field(description="output tokens per second of all runs together, over the last 3 s")
    tok_s_10s: float = Field(description="the same over the last 10 s (steadier)")
    peak_tok_s: float = Field(description="the highest second of the last 10 minutes")
    tokens_last_min: int = Field(description="output tokens in the last 60 s")
    prefill_tok_s: float = Field(default=0.0, description="prompt tokens the endpoint computed per second, last 10 s "
                                 "(estimated from the request size at the first token, settled with the usage; "
                                 "prefix-cache hits left out when the endpoint reports them)")
    prefill_peak_tok_s: float = Field(default=0.0, description="the highest prefill second of the last 10 minutes")
    prefill_history: list[float] = Field(default_factory=list, description="prefill tokens per second, one value per "
                                         "second, oldest first (history_seconds)")
    in_flight: int = Field(description="model calls going now")
    thinking: int = Field(description="calls in flight in their reasoning")
    writing: int = Field(description="calls in flight writing their answer or a tool call")
    waiting: int = Field(description="calls in flight without a first token yet (queued or in prefill)")
    runs: list[RunThroughput] = Field(description="runs with tokens in the last 10 s or calls in flight, busiest first")
    history: list[float] = Field(description="tokens per second, one value per second, oldest first (history_seconds)")
    timeline: list[TimelineRow] = Field(default_factory=list, description="per lane of calls and second (timeline_seconds)")
    per_request: PerRequest = Field(description="what one user would feel: speed and TTFT per call, last 60 s")
    calls: list[CallSpeed] = Field(default_factory=list, description="each finished call (calls_seconds), oldest first")
    changed: bool | None = Field(default=None, description="with wait_seconds: whether tokens started or stopped flowing")


class RunningTask(BaseModel):
    task: str
    phase: str | None
    running_sec: float | None


class RunStatus(BaseModel):
    run_id: str
    model: str
    benchmark: str
    agent: str
    state: str
    concurrency: int | None = Field(description="tasks at once now")
    n_tasks: int
    n_benchmark_tasks: int | None = Field(default=None, description="tasks of the whole benchmark")
    partial: bool = Field(default=False, description="a test run over part of the benchmark: its score is not an index result")
    queued: int
    running: int
    finished: int
    errors: int = Field(description="finished tasks whose latest attempt ended in an error (no answer judged); "
                                    "timeouts are counted apart")
    timeouts: int = Field(default=0, description="finished tasks whose agent ran out of time: scored 0, a result of "
                                                 "the model, not an error")
    outcome: str | None = Field(default=None, description="an ended run: ok, errors or failed (every finished task "
                                                          "ended in an error: the score is no result)")
    solved: int = Field(description="finished tasks with reward 1")
    score: float | None = Field(description="solved share of all tasks: the index figure (unfinished counts 0)")
    score_of_finished: float | None = Field(description="mean reward of the finished tasks: where the score is heading")
    error_types: dict[str, int] = Field(default_factory=dict, description="the errors by type (timeouts not included)")
    running_tasks: list[RunningTask] = Field(default_factory=list)
    recent: list[TaskRow] = Field(default_factory=list, description="the last finished tasks, newest first")
    elapsed_sec: float | None = None
    eta_sec: float | None = Field(default=None, description="rough: remaining tasks x mean task time / concurrency")
    changed: bool | None = Field(default=None, description="with wait_seconds: whether anything changed while waiting")
    harbor_error: str | None = None
    hint: str | None = Field(default=None, description="the next useful step, if one stands out")
    llm: LlmBrief | None = Field(default=None, description="model calls through the relay; llm_stats has more")


class RunDetail(BaseModel):
    """For the dashboard: the run with all its tasks."""
    run: Run
    benchmark: Benchmark
    model: Model
    concurrency: int | None
    counts: dict[str, int] = Field(default_factory=dict)
    tasks: list[TaskRow] = Field(default_factory=list)
    error_types: dict[str, int] = Field(default_factory=dict)
    harbor_error: str | None = None


class FileInfo(BaseModel):
    path: str
    bytes: int


class TaskDetail(BaseModel):
    run_id: str
    task: str
    latest: TaskRow
    benchmark: str | None = Field(default=None, description="the benchmark's title")
    model: str | None = None
    agent: str | None = None
    instruction: str | None = Field(default=None, description="the task as the agent gets it (instruction.md, clipped)")
    earlier_attempts: list[TaskRow] = Field(default_factory=list)
    exception: str | None = Field(default=None, description="the end of exception.txt, if the attempt failed")
    reward_file: str | None = Field(default=None, description="verifier/reward.txt")
    verifier_output: str | None = Field(default=None, description="the end of verifier/test-stdout.txt")
    agent_steps: int | None = Field(default=None, description="steps in agent/trajectory.json")
    tokens: dict | None = Field(default=None, description="prompt/completion token totals so far")
    last_step: str | None = Field(default=None, description="the agent's last message (clipped)")
    files: list[FileInfo] = Field(default_factory=list, description="read any of them with read_task_file")
    task_dir: str | None = Field(default=None, description="the attempt's directory on the host")


class TaskSummary(BaseModel):
    run_id: str
    task: str
    summary: str = Field(description="what the agent did and where it stands, written by the model under test")
    model: str
    steps_total: int
    steps_used: int = Field(description="steps the summary was written from (the first ones and the latest, if cut)")
    latency_sec: float
    usage: dict | None = None


SUMMARY_PROMPT = """Below are a task and the steps an AI agent has taken on it so far (its notes, the commands \
it sent, the ends of what came back). Write a short summary of the agent's approach for a person watching the run:

- Goal: what the task asks, in one sentence.
- Approach: the main steps in order, at most six bullets.
- Problems: errors, dead ends or repeated attempts, if any.
- State: where it stands now, or how it ended.

Plain text with these four headings, no preamble, at most 200 words. Only what the steps show."""


def approach_digest(instruction: str | None, steps: list[dict], budget: int = 40000) -> tuple[str, int]:
    """The task and the agent's steps as text for the summary, within `budget` characters: every step shortened;
    if they still do not fit, the first three and as many of the latest as fit. Returns the text and how many
    steps it holds."""
    def one(s: dict) -> str:
        parts = [f"## Step {s.get('step_id')} ({s.get('source') or '?'})"]
        if s.get("message"):
            parts.append(_clip(str(s["message"]).strip(), 700))
        calls = s.get("tool_calls") or []
        for c in calls if isinstance(calls, list) else []:
            args = c.get("arguments") or {}
            command = args.get("keystrokes") if isinstance(args, dict) and "keystrokes" in args \
                else f"{c.get('function_name')}({json.dumps(args)[:300]})"
            parts.append("$ " + (_clip(str(command).strip(), 300) or ""))
        obs = s.get("observation")
        if isinstance(obs, dict):
            obs = "\n".join(str(r.get("content", "")) for r in obs.get("results") or [])
        if obs:
            parts.append("-> " + (_clip(str(obs).rstrip(), 400, from_end=True) or ""))
        return "\n".join(parts)

    head = "# Task\n" + (_clip((instruction or "").strip(), 4000) or "(instruction not found)") + "\n\n# Steps\n"
    steps = [s for s in steps if s.get("source") != "system"]
    texts = [one(s) for s in steps]
    room = budget - len(head)
    if sum(len(t) + 2 for t in texts) <= room:
        return head + "\n\n".join(texts), len(texts)
    first = texts[:3]
    room -= sum(len(t) + 2 for t in first) + 60
    last: list[str] = []
    for t in reversed(texts[3:]):
        if len(t) + 2 > room:
            break
        last.insert(0, t)
        room -= len(t) + 2
    skipped = len(texts) - len(first) - len(last)
    return head + "\n\n".join(first + [f"(... {skipped} steps left out ...)"] + last), len(first) + len(last)


class Step(BaseModel):
    step: str
    source: str | None
    message: str | None
    reasoning: str | None
    commands: list[str] = Field(default_factory=list, description="keystrokes or tool calls the agent sent")
    observation: str | None
    tokens: dict | None


class TaskSteps(BaseModel):
    run_id: str
    task: str
    total_steps: int
    steps: list[Step]


class FileContent(BaseModel):
    path: str
    bytes: int
    content: str
    truncated: bool = Field(description="only part of the file is shown (see from_end)")


class TaskPeek(BaseModel):
    run_id: str
    task: str
    state: str
    phase: str | None
    terminal: str | None = Field(default=None, description="the end of the agent's terminal (terminus-2 only)")
    last_step: str | None = None
    agent_steps: int | None = None
    note: str | None = None


class IndexCell(BaseModel):
    benchmark_key: str
    run: Run | None = Field(description="the latest full run (all tasks) with the benchmark's own agent; none: never run")
    n_runs: int
    n_checks: int = Field(description="runs with another agent (oracle, nop): checks of the task set, not results")
    n_tests: int = Field(default=0, description="partial runs (limit or tasks): tests, not results")
    latest_test: Run | None = None
    thinking_calls: int | None = Field(default=None, description="the run's model calls that thought (reasoning "
                                       "tokens counted or reasoning text streamed); 0: the model did not think; none: "
                                       "no relay figures")
    calls: int = Field(default=0, description="the run's model calls the relay recorded")
    unexpected_calls: int = Field(default=0, description="the run's model calls that carried fields the relay does "
                                  "not know or other values than the model's settings (llm_stats has which)")


class IndexRow(BaseModel):
    model: Model
    cells: list[IndexCell]
    complete: int = Field(description="benchmarks with a finished run")


class BenchmarkBrief(BaseModel):
    key: str
    title: str
    agent: str
    tasks: int | None = Field(description="tasks of a full run; none: not prepared")
    prepare_with: str | None = Field(default=None, description="the script that prepares it, if it is not (list_benchmarks has the details)")


class Overview(BaseModel):
    harbor: str = Field(description="ok, or why harbor serve cannot be reached")
    benchmarks: list[BenchmarkBrief]
    endpoints: list[Endpoint]
    models: list[Model]
    index: list[dict] = Field(description="per model: benchmark key -> latest result ('63.3% finished', 'running 12/150', '-')")
    active_runs: list[RunStatus]
    active_index_runs: list["IndexRunStatus"] = Field(default_factory=list)


class IndexItem(BaseModel):
    benchmark: str
    title: str
    state: str = Field(description="pending, queued, running, paused, finished, cancelled or skipped")
    run_id: str | None = None
    n_tasks: int | None = None
    finished: int | None = None
    score: float | None = None
    note: str | None = Field(default=None, description="why a benchmark was skipped")


class IndexRunStatus(BaseModel):
    index_run_id: str
    model: str
    state: str = Field(description="running, finished or cancelled")
    concurrency: int
    task_limit: int | None
    test: bool = Field(description="a test of the whole index (task_limit): its runs are test runs, not index results")
    items: list[IndexItem] = Field(description="the benchmarks in the order they run")
    current: str | None = Field(description="benchmark key of the run going now")
    done: int = Field(description="benchmarks finished, cancelled or skipped")
    created_at: str
    finished_at: str | None
    changed: bool | None = Field(default=None, description="with wait_seconds: whether anything changed while waiting")
    hint: str | None = None


Overview.model_rebuild()


# ---------------------------------------------------------------- the service

class Bench:
    def __init__(self, settings: Settings, store: Store, harbor: Harbor):
        self.settings, self.store, self.harbor = settings, store, harbor
        self.relay = None  # the model relay (relay.Relay), set by the app at startup
        self._arch: str | None = None  # the docker host's architecture, asked once

    @property
    def harbor_files(self) -> Path:
        return (self.settings.harbor_data_dir or self.settings.work_dir / "harbor-serve") / "files"

    # ------------------------------------------------ resolving references
    async def endpoint_ref(self, ref: str) -> Endpoint:
        for e in await self.store.endpoints():
            if ref in (e.endpoint_id, e.name):
                return e
        names = ", ".join(e.name for e in await self.store.endpoints()) or "none yet"
        raise BenchError(404, f"no endpoint {ref!r}; endpoints: {names}. Add one with add_endpoint.")

    async def model_ref(self, ref: str) -> Model:
        models = await self.store.models()
        for m in models:
            if ref in (m.model_id, m.name):
                return m
        served = [m for m in models if m.served_model_name == ref]
        if len(served) == 1:
            return served[0]
        names = ", ".join(m.name for m in models) or "none yet"
        raise BenchError(404, f"no model {ref!r}; models: {names}. Add one with add_model.")

    async def run_ref(self, ref: str) -> Run:
        if ref == "latest":
            runs = await self.store.runs()
            if not runs:
                raise BenchError(404, "no runs yet; start one with start_run")
            return runs[0]
        run = await self.store.run(ref)
        if run is None:
            raise BenchError(404, f"no run {ref!r}; list_runs shows the runs (or pass 'latest')")
        return run

    @staticmethod
    def benchmark_ref(key: str) -> Benchmark:
        b = BY_KEY.get(key) or next((x for x in BENCHMARKS if key in (x.id, x.title)), None)
        if b is None:
            raise BenchError(404, f"no benchmark {key!r}; keys: {', '.join(BY_KEY)}")
        return b

    # ------------------------------------------------ benchmarks
    def benchmarks(self) -> list[BenchmarkInfo]:
        out = []
        for b in BENCHMARKS:
            networks = None
            try:
                names = task_names(b, self.settings)
                n, networks = len(names), agent_networks(b, self.settings, names)
                problem = self._network_problem(b, networks)
            except TaskSetMissing as exc:
                n, problem = None, f"{exc}. {self._prepare_hint(b)}"
            out.append(BenchmarkInfo(key=b.key, id=b.id, suite=b.suite, title=b.title, agent=b.agent,
                                     prepared=problem is None, n_tasks=n, agent_network=networks, problem=problem,
                                     note=b.note))
        return out

    def _network_problem(self, b: Benchmark, networks: dict[str, int]) -> str | None:
        """Office and cyber tasks have public answers (repositories, datasets, CTF write-ups): an agent with
        internet can look them up."""
        open_ = sum(n for mode, n in networks.items() if mode != "no-network")
        if b.suite not in ("office", "cyber") or not open_:
            return None
        return (f"{b.title}: {open_} tasks give the agent network access ({networks}); the answers are public, so "
                f"a run would not be valid. {self._prepare_hint(b)} again: it closes the agent's network.")

    @staticmethod
    def _prepare_hint(b: Benchmark) -> str:
        script = SUITES[b.suite]
        return f"Prepare it on the host with {script} (see accuracy/README.md)."

    # ------------------------------------------------ endpoints and models
    async def _model_list(self, http: httpx.AsyncClient, base: str, api_key: str) -> list[dict]:
        url = f"{base}/models"
        try:
            response = await http.get(url, headers={"Authorization": f"Bearer {api_key}"})
        except httpx.HTTPError as exc:
            raise BenchError(502, f"{url} could not be reached from the app container: {type(exc).__name__}: {exc}. "
                                  "localhost there is the container itself; use host.docker.internal for the host.") from exc
        if response.status_code >= 400:
            raise BenchError(502, f"{url} answered {response.status_code}: {response.text[:500]}")
        try:
            items = response.json()["data"]
            if not isinstance(items, list):
                raise TypeError
            return items
        except (ValueError, KeyError, TypeError) as exc:
            raise BenchError(502, f"{url} did not return an OpenAI model list (status {response.status_code}): "
                                  f"{response.text[:300]}") from exc

    async def discover(self, base_url: str, api_key: str) -> tuple[str, list[OfferedModel]]:
        """The base URL that answers the OpenAI model list (as given, else with /v1 added), and its models."""
        base = base_url.rstrip("/")
        async with httpx.AsyncClient(timeout=20) as http:
            try:
                items = await self._model_list(http, base, api_key)
            except BenchError as first:
                if base.endswith("/v1"):
                    raise
                try:
                    base, items = f"{base}/v1", await self._model_list(http, f"{base}/v1", api_key)
                except BenchError:
                    raise first from None
        offered = []
        for item in items:
            context = item.get("max_model_len") or item.get("context_length") or item.get("context_window")
            offered.append(OfferedModel(id=item["id"], owned_by=item.get("owned_by"),
                                        context_tokens=context if isinstance(context, int) and context > 0 else None))
        return base, sorted(offered, key=lambda m: m.id)

    async def add_endpoint(self, name: str, base_url: str, api_key: str) -> EndpointAdded:
        if any(e.name == name for e in await self.store.endpoints()):
            raise BenchError(409, f"an endpoint named {name!r} exists already; pick another name")
        base, offered, error = base_url.rstrip("/"), [], None
        try:
            base, offered = await self.discover(base, api_key)
        except BenchError as exc:
            error = str(exc)
        endpoint = await self.store.add_endpoint(name, base, api_key)
        return EndpointAdded(endpoint=endpoint, offered_models=offered, models_error=error)

    async def endpoint_models(self, ref: str) -> list[OfferedModel]:
        endpoint = await self.endpoint_ref(ref)
        base, offered = await self.discover(endpoint.base_url, self.store.api_key(endpoint.endpoint_id))
        if base != endpoint.base_url:
            await self.store.set_base_url(endpoint.endpoint_id, base)
        return offered

    async def update_endpoint(self, ref: str, *, name: str | None = None, base_url: str | None = None,
                              api_key: str | None = None) -> EndpointAdded:
        """Rename an endpoint, or point it at a new URL or key (checked against the endpoint's model list)."""
        endpoint = await self.endpoint_ref(ref)
        if name is not None:
            name = name.strip()
            if not name:
                raise BenchError(400, "name must not be empty")
            if any(e.name == name and e.endpoint_id != endpoint.endpoint_id for e in await self.store.endpoints()):
                raise BenchError(409, f"an endpoint named {name!r} exists already; pick another name")
        api_key = api_key or None  # an empty key keeps the stored one
        base, offered, error = (base_url or endpoint.base_url).rstrip("/"), [], None
        if base_url is not None or api_key is not None:
            try:
                base, offered = await self.discover(base, api_key or self.store.api_key(endpoint.endpoint_id))
            except BenchError as exc:
                error = f"saved, but {exc}"
        await self.store.update_endpoint(endpoint.endpoint_id, name=name or endpoint.name, base_url=base,
                                         api_key=api_key)
        return EndpointAdded(endpoint=await self.store.endpoint(endpoint.endpoint_id), offered_models=offered,
                             models_error=error)

    async def remove_endpoint(self, ref: str) -> str:
        endpoint = await self.endpoint_ref(ref)
        used = [m.name for m in await self.store.models() if m.endpoint_id == endpoint.endpoint_id]
        if used:
            raise BenchError(409, f"endpoint {endpoint.name!r} still has models: {', '.join(used)}; remove them first")
        await self.store.remove_endpoint(endpoint.endpoint_id)
        return f"removed endpoint {endpoint.name!r} and its key"

    async def add_model(self, *, endpoint: str, served_model_name: str, name: str | None = None,
                        temperature: float | None = None, top_p: float | None = None,
                        reasoning_effort: str | None = None, context_tokens: int | None = None,
                        card: str | None = None) -> Model:
        ep = await self.endpoint_ref(endpoint)
        name = name or served_model_name.split("/")[-1]
        if any(m.name == name for m in await self.store.models()):
            raise BenchError(409, f"a model named {name!r} exists already; pass another name")
        if context_tokens is None:
            try:
                offered = await self.endpoint_models(ep.endpoint_id)
            except BenchError:
                offered = []
            context_tokens = next((m.context_tokens for m in offered if m.id == served_model_name), None)
            if context_tokens is None:
                raise BenchError(400, f"{ep.name!r} does not report the context length of {served_model_name!r}: "
                                      "pass context_tokens (the model's maximum context, e.g. from its card)")
        return await self.store.add_model(name=name, endpoint_id=ep.endpoint_id, served_model_name=served_model_name,
                                          temperature=temperature, top_p=top_p,
                                          reasoning_effort=reasoning_effort or None, context_tokens=context_tokens,
                                          card=card)

    # what a run's result depends on: fixed once a model has runs
    RESULT_FIELDS = ("served_model_name", "temperature", "top_p", "reasoning_effort", "context_tokens")
    CLEARABLE = ("temperature", "top_p", "reasoning_effort", "card")

    async def update_model(self, ref: str, *, clear: list[str] | None = None, **changes) -> Model:
        """Change a model's fields; None leaves a field as it is, clear lists the fields to unset."""
        model = await self.model_ref(ref)
        clear = clear or []
        if bad := [f for f in clear if f not in self.CLEARABLE]:
            raise BenchError(400, f"cannot clear {', '.join(bad)}; clearable: {', '.join(self.CLEARABLE)}")
        changes = {k: v for k, v in changes.items() if v is not None}
        if "reasoning_effort" in changes and changes["reasoning_effort"] == "":
            del changes["reasoning_effort"]; clear.append("reasoning_effort")
        if "endpoint" in changes:
            changes["endpoint_id"] = (await self.endpoint_ref(changes.pop("endpoint"))).endpoint_id
        if "name" in changes:
            changes["name"] = changes["name"].strip()
            if not changes["name"]:
                raise BenchError(400, "name must not be empty")
            if any(m.name == changes["name"] and m.model_id != model.model_id for m in await self.store.models()):
                raise BenchError(409, f"a model named {changes['name']!r} exists already; pick another name")
        new = model.model_copy(update={**changes, **{f: None for f in clear}})
        changed = [f for f in self.RESULT_FIELDS if getattr(new, f) != getattr(model, f)]
        if changed and (runs := await self.store.runs(model.model_id)):
            raise BenchError(409, f"model {model.name!r} has {len(runs)} runs, and {', '.join(changed)} would change "
                                  "what their results mean. Add the new settings as another model (add_model); "
                                  "name, card and endpoint can still change here.")
        try:
            new = Model(**new.model_dump())  # validate (context_tokens > 0)
        except ValueError as exc:
            raise BenchError(400, str(exc)) from exc
        await self.store.update_model(new)
        return new

    async def remove_model(self, ref: str) -> str:
        model = await self.model_ref(ref)
        if await self.store.runs(model.model_id):
            raise BenchError(409, f"model {model.name!r} has runs; results stay tied to it, so it cannot be removed. "
                                  "Add the corrected model under a new name instead.")
        await self.store.remove_model(model.model_id)
        return f"removed model {model.name!r}"

    async def check_model(self, ref: str, prompt: str = "Reply with exactly one word: OK") -> ModelCheck:
        model = await self.model_ref(ref)
        endpoint = await self.store.endpoint(model.endpoint_id)
        body: dict = {"model": model.served_model_name, "messages": [{"role": "user", "content": prompt}],
                      "max_tokens": 2048}
        for key, value in (("temperature", model.temperature), ("top_p", model.top_p),
                           ("reasoning_effort", model.reasoning_effort)):
            if value not in (None, ""):
                body[key] = value
        sent = {k: v for k, v in body.items() if k != "messages"}
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=180) as http:
                response = await http.post(f"{endpoint.base_url}/chat/completions", json=body,
                                           headers={"Authorization": f"Bearer {self.store.api_key(endpoint.endpoint_id)}"})
        except httpx.HTTPError as exc:
            return ModelCheck(ok=False, model=model.name, sent=sent, error=f"{type(exc).__name__}: {exc}")
        latency = round(time.monotonic() - started, 2)
        if response.status_code >= 400:
            return ModelCheck(ok=False, model=model.name, sent=sent, latency_sec=latency,
                              error=f"{response.status_code}: {response.text[:1500]}")
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice.get("message") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            return ModelCheck(ok=False, model=model.name, sent=sent, latency_sec=latency,
                              error=f"not a chat completion: {response.text[:500]}")
        reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
        reply = message.get("content")
        return ModelCheck(ok=bool(reply), model=model.name, sent=sent, latency_sec=latency, reply=_clip(reply, 500),
                          reasoning_chars=len(reasoning), finish_reason=choice.get("finish_reason"),
                          usage=data.get("usage"),
                          error=None if reply else "the answer has no content (all tokens went to reasoning? "
                                                   "finish_reason tells)")

    # ------------------------------------------------ runs
    @staticmethod
    def _latest_attempts(rollouts: list[dict]) -> dict[str, list[dict]]:
        groups: dict[str, list[dict]] = {}
        for r in rollouts:
            groups.setdefault(r["task"]["name"], []).append(r)
        for attempts in groups.values():
            attempts.sort(key=lambda a: str(a["created_at"]), reverse=True)
        return groups

    @staticmethod
    def _row(r: dict, attempts: int) -> TaskRow:
        reward = (r.get("rewards") or {}).get("reward")
        start, end = _ts(r.get("started_at")), _ts(r.get("finished_at"))
        return TaskRow(task=r["task"]["name"], rollout_id=str(r["id"]), state=r["state"], phase=r.get("phase"),
                       reward=None if reward is None else float(reward), error_type=r.get("error_type"),
                       attempts=attempts, started_at=str(r["started_at"]) if r.get("started_at") else None,
                       finished_at=str(r["finished_at"]) if r.get("finished_at") else None,
                       duration_sec=round((end - start).total_seconds(), 1) if start and end else None)

    async def _store_figures(self, run: Run, job: dict, rows: list[TaskRow] | None) -> Run:
        if rows is not None:
            score = sum(r.reward or 0 for r in rows if r.state == "finished") / run.n_tasks if run.n_tasks else None
        else:
            reward = (job.get("rewards") or {}).get("reward") or {}
            score = (reward["mean"] * reward["count"] / run.n_tasks) if reward.get("mean") is not None and run.n_tasks else None
        figures = {"state": job["state"], "n_finished": job["rollouts"].get("n_finished", 0),
                   "n_errors": sum(1 for r in rows if is_error(r.error_type)) if rows is not None else job.get("n_errors", 0),
                   "n_timeouts": sum(1 for r in rows if r.error_type in TIMEOUT_TYPES) if rows is not None else run.n_timeouts,
                   "score": score, "finished_at": str(job["finished_at"]) if job.get("finished_at") else None}
        if any(getattr(run, k) != v for k, v in figures.items()):
            await self.store.update_run(run.run_id, **figures)
        return run.model_copy(update=figures)

    async def refresh(self, run: Run) -> Run:
        """The run with Harbor's current figures; unchanged when Harbor cannot be read."""
        if run.state not in ACTIVE:
            return run
        try:
            job = await self.harbor.job(run.harbor_job_id)
        except HarborError:
            return run
        return await self._store_figures(run, job, None)

    async def _read(self, run: Run) -> tuple[Run, dict, list[TaskRow]]:
        try:
            job = await self.harbor.job(run.harbor_job_id)
            rollouts = await self.harbor.rollouts(run.harbor_job_id)
        except HarborError as exc:
            raise _harbor_failed(exc) from exc
        rows = [self._row(attempts[0], len(attempts)) for _, attempts in sorted(self._latest_attempts(rollouts).items())]
        return await self._store_figures(run, job, rows), job, rows

    async def docker_arch(self) -> str | None:
        """The docker host's architecture (x86_64, aarch64), from docker info; none if docker does not answer."""
        if self._arch is None:
            try:
                proc = await asyncio.create_subprocess_exec("docker", "info", "--format", "{{.Architecture}}",
                                                            stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.DEVNULL)
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
                arch = out.decode().strip()
                self._arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch) or None
            except (OSError, TimeoutError):
                return None
        return self._arch

    async def start_run(self, *, model: str, benchmark: str, concurrency: int = 12, tasks: list[str] | None = None,
                        limit: int | None = None, agent: AgentKind | None = None, relay: bool = True,
                        index_run_id: str | None = None) -> RunStatus:
        m = await self.model_ref(model)
        b = self.benchmark_ref(benchmark)
        if not 1 <= concurrency <= 256:
            raise BenchError(400, "concurrency must be 1 to 256")
        if b.needs_arch and (arch := await self.docker_arch()) and arch != b.needs_arch:
            raise BenchError(409, f"{b.title} publishes its task images for {b.needs_arch} only; this docker host is "
                                  f"{arch}. Run it on an {b.needs_arch} host.")
        try:
            names = task_names(b, self.settings)
        except TaskSetMissing as exc:
            raise BenchError(409, f"{exc}. {self._prepare_hint(b)}") from exc
        if agent is None and (problem := self._network_problem(b, agent_networks(b, self.settings, names))):
            raise BenchError(409, problem)
        n_benchmark = len(names)
        if not relay and agent in (None, b.agent) and not tasks and not limit:
            raise BenchError(400, f"a full run of {b.title} with its own agent is an index result and goes through the "
                                  "relay (it fills the model's settings, checks the reasoning, records every call); "
                                  "relay=false is for test runs only (limit or tasks)")
        if tasks:
            unknown = sorted(set(tasks) - set(names))
            if unknown:
                raise BenchError(400, f"not tasks of {b.title}: {', '.join(unknown[:5])}; list_tasks of an earlier run "
                                      f"or the task set directory shows the ids")
            names = [t for t in names if t in set(tasks)]
        if limit:
            names = names[:limit]
        endpoint = await self.store.endpoint(m.endpoint_id)
        run_id, kind = new_id("run"), agent or b.agent
        # Through the relay (default) the agents get the app's relay address and a token of this run as key;
        # the endpoint's key stays in the app.
        relay_token = secrets.token_urlsafe(24) if relay and kind not in ("oracle", "nop") else None
        if relay_token:
            reach = self.settings.relay_url_harbor if kind == "terminus-2" else self.settings.relay_url_tasks
            base_url, api_key = f"{reach.rstrip('/')}/relay/{run_id}/v1", relay_token
        else:
            base_url, api_key = endpoint.base_url, self.store.api_key(endpoint.endpoint_id)
        settings = ModelSettings(base_url=base_url, model_id=m.served_model_name, temperature=m.temperature,
                                 top_p=m.top_p, reasoning_effort=m.reasoning_effort, context_tokens=m.context_tokens)
        config = job_config(b, names, settings=self.settings, model=settings, api_key=api_key,
                            concurrency=concurrency, job_name=f"{b.key}-{m.name}-{run_id}".replace("/", "_"),
                            agent=kind)
        try:
            job_id = await self.harbor.submit(config, idempotency_key=run_id)
        except HarborError as exc:
            raise _harbor_failed(exc) from exc
        run = Run(run_id=run_id, model_id=m.model_id, benchmark_key=b.key, agent=kind, harbor_job_id=job_id,
                  n_tasks=len(names), state="queued", n_finished=0, n_errors=0, score=None, created_at=now(),
                  finished_at=None, index_run_id=index_run_id, relay_token=relay_token, n_benchmark_tasks=n_benchmark)
        await self.store.add_run(run)
        return await self.status(run_id)

    async def runs(self, model: str | None = None, active_only: bool = False) -> list[Run]:
        model_id = (await self.model_ref(model)).model_id if model else None
        runs = [await self.refresh(r) for r in await self.store.runs(model_id)]
        return [r for r in runs if r.state in ACTIVE] if active_only else runs

    async def detail(self, ref: str) -> RunDetail:
        run = await self.run_ref(ref)
        benchmark, model = BY_KEY[run.benchmark_key], await self.store.model(run.model_id)
        try:
            run, job, rows = await self._read(run)
        except BenchError as exc:
            return RunDetail(run=run, benchmark=benchmark, model=model, concurrency=None, harbor_error=str(exc))
        errors: dict[str, int] = {}
        for r in rows:
            if is_error(r.error_type):
                errors[r.error_type] = errors.get(r.error_type, 0) + 1
        return RunDetail(run=run, benchmark=benchmark, model=model, concurrency=job.get("concurrency"),
                         counts=job["rollouts"], tasks=rows, error_types=errors)

    async def status(self, ref: str, wait_seconds: float = 0) -> RunStatus:
        run = await self.run_ref(ref)
        first = await self._status(run)
        if wait_seconds <= 0 or first.state not in ACTIVE:
            return first
        deadline = time.monotonic() + min(wait_seconds, MAX_WAIT_SEC)
        key = (first.state, first.finished, first.running, first.errors, first.concurrency)
        current = first
        while time.monotonic() < deadline:
            await asyncio.sleep(min(3.0, max(0.1, deadline - time.monotonic())))
            current = await self._status(await self.run_ref(run.run_id))
            if (current.state, current.finished, current.running, current.errors, current.concurrency) != key:
                return current.model_copy(update={"changed": True})
        return current.model_copy(update={"changed": False})

    async def _status(self, run: Run) -> RunStatus:
        model = await self.store.model(run.model_id)
        b = BY_KEY[run.benchmark_key]
        base = dict(run_id=run.run_id, model=model.name, benchmark=b.key, agent=run.agent, n_tasks=run.n_tasks,
                    n_benchmark_tasks=run.n_benchmark_tasks, partial=run.partial)
        try:
            run, job, rows = await self._read(run)
        except BenchError as exc:
            return RunStatus(**base, state=run.state, concurrency=None, queued=0, running=0, finished=run.n_finished,
                             errors=run.n_errors, timeouts=run.n_timeouts, solved=0, score=run.score, score_of_finished=None,
                             harbor_error=str(exc), hint="harbor serve cannot be read; the figures are the last seen")
        finished = [r for r in rows if r.state == "finished"]
        errors: dict[str, int] = {}
        for r in finished:
            if is_error(r.error_type):
                errors[r.error_type] = errors.get(r.error_type, 0) + 1
        durations = [r.duration_sec for r in finished if r.duration_sec]
        concurrency = job.get("concurrency") or 1
        remaining = run.n_tasks - len(finished)
        eta = (remaining * (sum(durations) / len(durations)) / concurrency) if durations and run.state in ACTIVE else None
        running = [RunningTask(task=r.task, phase=r.phase, running_sec=_age(r.started_at))
                   for r in rows if r.state in ("running", "cancelling")]
        recent = sorted(finished, key=lambda r: r.finished_at or "", reverse=True)[:5]
        status = RunStatus(
            **base, state=run.state, concurrency=job.get("concurrency"),
            queued=job["rollouts"].get("n_queued", 0) + job["rollouts"].get("n_paused", 0),
            running=len(running), finished=len(finished), errors=sum(errors.values()),
            timeouts=sum(1 for r in finished if r.error_type in TIMEOUT_TYPES),
            solved=sum(1 for r in finished if (r.reward or 0) >= 1), score=run.score,
            score_of_finished=round(sum(r.reward or 0 for r in finished) / len(finished), 4) if finished else None,
            error_types=errors, running_tasks=running[:20], recent=recent, elapsed_sec=_age(job.get("started_at")),
            eta_sec=round(eta) if eta else None)
        status.outcome = run_outcome(status.state, status.finished, status.errors)
        status.hint = self._hint(status)
        if status.partial and status.hint is None:
            status.hint = (f"a test run over {run.n_tasks} of {run.n_benchmark_tasks} tasks: its score is not an index "
                           "result; start_run without limit or tasks for one")
        if run.relay_token:
            s = await self.llm_stats(run.run_id)
            status.llm = LlmBrief(in_flight=s.in_flight, tok_s_now=s.tok_s_now, ttft_p50_sec=s.ttft_p50_sec,
                                  tok_s_p50=s.tok_s_p50, calls=s.calls, errors=s.errors)
            why = self.relay.no_reasoning.get(run.run_id) if self.relay else None
            if why:
                status.hint = why
            if s.errors > 0.01 * s.calls:  # below that it is mostly agents that hang up at their time limit
                note = (f"{s.errors} of {s.calls} model calls failed, most often: {next(iter(s.error_messages))}. "
                        "Tasks may have failed for that reason; llm_stats by_task shows which were hit")
                status.hint = f"{status.hint}; {note}" if status.hint else note
            odd = []
            if s.unknown_fields:
                odd.append("fields the relay does not know (" + ", ".join(sorted(s.unknown_fields)) + ")")
            if s.differing:
                odd.append("other values than the model's settings (" + ", ".join(sorted(s.differing)) + ")")
            if odd:
                note = ("the agent sent " + " and ".join(odd) + ": passed on as sent, they may change the result; "
                        "llm_stats counts the calls")
                status.hint = f"{status.hint}; {note}" if status.hint else note
        return status

    # ------------------------------------------------ model calls (relay)
    @staticmethod
    def _figures(rows: list[dict], inflight: int) -> dict:
        def pct(values: list[float], p: float) -> float | None:
            values = sorted(v for v in values if v is not None)
            return round(values[min(len(values) - 1, int(p * len(values)))], 2) if values else None

        rates = [r["completion_tokens"] / (r["duration_sec"] - r["ttft_sec"]) for r in rows
                 if r["completion_tokens"] and r["ttft_sec"] is not None and r["duration_sec"]
                 and r["duration_sec"] - r["ttft_sec"] > 0.2]
        durations = [r["duration_sec"] for r in rows if r["duration_sec"] is not None]
        return dict(calls=len(rows), errors=sum(1 for r in rows if r["error"]), in_flight=inflight,
                    error_messages=dict(collections.Counter(r["error"][:160] for r in rows if r["error"]).most_common(5)),
                    ttft_p50_sec=pct([r["ttft_sec"] for r in rows], .5), ttft_p90_sec=pct([r["ttft_sec"] for r in rows], .9),
                    tok_s_p50=round(statistics.median(rates), 1) if rates else None,
                    call_sec_p50=pct(durations, .5), call_sec_max=round(max(durations), 1) if durations else None,
                    prompt_tokens=sum(r["prompt_tokens"] or 0 for r in rows),
                    completion_tokens=sum(r["completion_tokens"] or 0 for r in rows),
                    reasoning_tokens=sum(r["reasoning_tokens"] or 0 for r in rows),
                    cached_tokens=sum(r["cached_tokens"] or 0 for r in rows),
                    length_stops=sum(1 for r in rows if r["finish_reason"] == "length"),
                    filled_calls=sum(1 for r in rows if r.get("filled")),
                    sent=dict(collections.Counter(r["sent"] for r in rows if r.get("sent"))),
                    unknown_fields=dict(collections.Counter(k for r in rows if r.get("unknown")
                                                            for k in json.loads(r["unknown"]))),
                    differing=dict(collections.Counter(f"{k}={json.dumps(v)}" for r in rows if r.get("differs")
                                                       for k, v in json.loads(r["differs"]).items())))

    async def throughput(self, history_seconds: int = 0, wait_seconds: float = 0,
                         timeline_seconds: int = 0, calls_seconds: int = 0) -> Throughput:
        """Output tokens per second of all runs now, from the relay. wait_seconds: return as soon as tokens start
        or stop flowing (or the wait ends)."""
        empty = {"tok_s": 0.0, "tok_s_10s": 0.0, "peak_tok_s": 0, "tokens_last_min": 0, "in_flight": 0,
                 "prefill_tok_s": 0.0, "prefill_peak_tok_s": 0, "prefill_history": [],
                 "thinking": 0, "writing": 0, "waiting": 0, "runs": {}, "history": [], "timeline": [],
                 "per_request": [], "calls": []}
        get = ((lambda: self.relay.overall(history_seconds, timeline_seconds, calls_seconds)) if self.relay
               else (lambda: empty))
        now = get()
        changed = None
        if wait_seconds > 0:
            flowing = now["tok_s"] > 0
            deadline = time.monotonic() + min(wait_seconds, MAX_WAIT_SEC)
            changed = False
            while time.monotonic() < deadline:
                await asyncio.sleep(min(1.0, max(0.1, deadline - time.monotonic())))
                now = get()
                if (now["tok_s"] > 0) != flowing:
                    changed = True
                    break
        runs = []
        for run_id, r in now["runs"].items():
            run = await self.store.run(run_id)
            model = await self.store.model(run.model_id) if run else None
            runs.append(RunThroughput(run_id=run_id, model=model.name if model else None,
                                      benchmark=run.benchmark_key if run else None, **r))
        runs.sort(key=lambda r: (-r.tok_s, -r.in_flight))
        labels: dict[str, tuple[str | None, str | None]] = {}
        timeline = []
        for row in now["timeline"]:
            if row["run_id"] not in labels:
                run = await self.store.run(row["run_id"])
                model = await self.store.model(run.model_id) if run else None
                labels[row["run_id"]] = (model.name if model else None, run.benchmark_key if run else None)
            timeline.append(TimelineRow(**row, model=labels[row["run_id"]][0], benchmark=labels[row["run_id"]][1]))
        last = now["per_request"]
        speeds, ttfts = [c["tok_s"] for c in last], [c["ttft_sec"] for c in last]
        per_request = PerRequest(calls=len(last), tok_s_p10=_pct(speeds, 0.1), tok_s_p50=_pct(speeds, 0.5),
                                 tok_s_p90=_pct(speeds, 0.9), ttft_p50=_pct(ttfts, 0.5), ttft_p90=_pct(ttfts, 0.9))
        return Throughput(**{**now, "runs": runs, "timeline": timeline, "per_request": per_request}, changed=changed)

    async def llm_stats(self, ref: str, by_task: bool = False, task: str | None = None) -> LlmStats:
        run = await self.run_ref(ref)
        rows = await self.store.llm_calls(run.run_id, task)
        live = self.relay.live(run.run_id) if self.relay else {"in_flight": 0, "thinking": 0, "tok_s": 0.0, "tasks": {}}
        inflight = live["in_flight"] if task is None else sum(
            1 for c in (self.relay.inflight.values() if self.relay else []) if c.run_id == run.run_id and c.task == task)
        stats = LlmStats(run_id=run.run_id, relay=bool(run.relay_token), tok_s_now=live["tok_s"],
                         thinking_now=live["thinking"], **self._figures(rows, inflight))
        if by_task or task:
            groups: dict[str | None, list[dict]] = {}
            for r in rows:
                groups.setdefault(r["task"], []).append(r)
            for t in live["tasks"]:
                groups.setdefault(t, [])
            per_task = []
            for t, task_rows in groups.items():
                now_ = live["tasks"].get(t)
                running = 1 if now_ and now_["phase"] in ("waiting", "thinking", "writing") else 0
                per_task.append(LlmTask(task=t, **self._figures(task_rows, running),
                                        now={k: now_[k] for k in ("phase", "elapsed_sec", "ttft_sec", "tokens", "tok_s",
                                                                  "finish_reason", "error")} if now_ else None))
            stats.tasks = sorted(per_task, key=lambda x: (x.task is None, x.task or ""))
        return stats

    @staticmethod
    def _hint(s: RunStatus) -> str | None:
        if s.outcome == "failed":
            worst = max(s.error_types, key=s.error_types.get) if s.error_types else "an error"
            return (f"every finished task ended in an error ({worst}), so the score is no result. Usually the setup "
                    "is the cause, not the model: task_detail shows the exception; retry_errors once it is fixed")
        if s.finished and s.errors / s.finished > 0.3:
            worst = max(s.error_types, key=s.error_types.get)
            return (f"{s.errors} of {s.finished} finished tasks ended in an error (mostly {worst}): look at one with "
                    f"task_detail before spending more; retry_errors starts them again once the cause is fixed")
        if s.state == "finished" and s.errors:
            return f"finished with {s.errors} errors: retry_errors runs them again"
        if s.state in ("queued", "running") and s.running == 0 and s.queued:
            return "nothing runs: harbor serve's global limit (HARBOR_MAX_CONCURRENT) may be taken by other runs"
        return None

    async def tasks(self, ref: str, state: str | None = None, errors_only: bool = False,
                    limit: int = 50, offset: int = 0) -> list[TaskRow]:
        _, _, rows = await self._read(await self.run_ref(ref))
        if state:
            rows = [r for r in rows if r.state == state]
        if errors_only:
            rows = [r for r in rows if is_error(r.error_type)]
        return rows[offset:offset + limit]

    async def _action(self, ref: str, action) -> RunStatus:
        run = await self.run_ref(ref)
        try:
            await action(run.harbor_job_id)
        except HarborError as exc:
            raise _harbor_failed(exc) from exc
        return await self.status(run.run_id)

    async def set_concurrency(self, ref: str, concurrency: int) -> RunStatus:
        if not 1 <= concurrency <= 256:
            raise BenchError(400, "concurrency must be 1 to 256")
        return await self._action(ref, lambda job: self.harbor.set_concurrency(job, concurrency))

    async def pause(self, ref: str) -> RunStatus:
        return await self._action(ref, self.harbor.pause)

    async def resume(self, ref: str) -> RunStatus:
        return await self._action(ref, self.harbor.resume)

    async def cancel(self, ref: str, force: bool = False) -> RunStatus:
        return await self._action(ref, lambda job: self.harbor.cancel(job, force))

    # ------------------------------------------------ index runs: every benchmark, one after the other
    async def index_run_ref(self, ref: str) -> IndexRun:
        runs = await self.store.index_runs()
        if ref == "latest":
            if not runs:
                raise BenchError(404, "no index runs yet; start one with start_index_run")
            return runs[0]
        for ir in runs:
            if ir.index_run_id == ref:
                return ir
        raise BenchError(404, f"no index run {ref!r}; overview lists the active ones (or pass 'latest')")

    async def start_index_run(self, *, model: str, benchmarks: list[str] | None = None, concurrency: int = 12,
                              limit: int | None = None) -> IndexRunStatus:
        m = await self.model_ref(model)
        if not 1 <= concurrency <= 256:
            raise BenchError(400, "concurrency must be 1 to 256")
        info = {b.key: b for b in self.benchmarks()}
        if benchmarks:
            keys = [self.benchmark_ref(k).key for k in benchmarks]
            if problems := [f"{k}: {info[k].problem}" for k in keys if not info[k].prepared]:
                raise BenchError(409, "not ready: " + " | ".join(problems) + " Leave them out, or prepare them first.")
        else:
            keys = [k for k, b in info.items() if b.prepared]
            if not keys:
                raise BenchError(409, "no benchmark is prepared on this host; list_benchmarks says how to prepare them")
        for ir in await self.store.index_runs():
            if ir.model_id == m.model_id and ir.state == "running":
                raise BenchError(409, f"model {m.name!r} has an index run going ({ir.index_run_id}); "
                                      "cancel_index_run first, or wait for it")
        ir = IndexRun(index_run_id=new_id("idx"), model_id=m.model_id, benchmarks=keys, concurrency=concurrency,
                      task_limit=limit, state="running", skipped={}, created_at=now(), finished_at=None)
        await self.store.add_index_run(ir)
        await self.advance_index_run(ir)
        return await self.index_run_status(ir.index_run_id)

    async def advance_index_run(self, ir: IndexRun) -> None:
        """Start the next benchmark once the previous run has ended; called at start and by the app's loop."""
        if ir.state != "running":
            return
        runs = [await self.refresh(r) for r in await self.store.runs_of_index_run(ir.index_run_id)]
        if any(r.state in ACTIVE for r in runs):
            return
        started = {r.benchmark_key for r in runs}
        for key in ir.benchmarks:
            if key in started or key in ir.skipped:
                continue
            try:
                await self.start_run(model=ir.model_id, benchmark=key, concurrency=ir.concurrency, limit=ir.task_limit,
                                     index_run_id=ir.index_run_id)
                return
            except BenchError as exc:  # not startable now (set gone, network rule): note it and go on
                ir.skipped[key] = str(exc)
                await self.store.update_index_run(ir)
        ir.state, ir.finished_at = "finished", now()
        await self.store.update_index_run(ir)

    async def backfill_benchmark_sizes(self) -> None:
        """Runs from before n_benchmark_tasks: the size of the benchmark's prepared task set."""
        for r in await self.store.runs():
            if r.n_benchmark_tasks is None and r.benchmark_key in BY_KEY:
                try:
                    await self.store.set_benchmark_tasks(r.run_id, len(task_names(BY_KEY[r.benchmark_key], self.settings)))
                except TaskSetMissing:
                    pass

    async def recount_ended_errors(self) -> None:
        """Ended runs whose stored errors may still hold timeouts (counted apart since n_timeouts): their figures
        once more from Harbor. Runs with errors only; one that Harbor cannot read keeps its figures."""
        for r in await self.store.runs():
            if r.state not in ACTIVE and r.n_errors:
                try:
                    await self._read(r)
                except BenchError:
                    pass

    async def advance_index_runs(self) -> None:
        for ir in await self.store.index_runs():
            if ir.state == "running":
                try:
                    await self.advance_index_run(ir)
                except Exception:  # one broken index run must not stop the others
                    log.exception("index run %s", ir.index_run_id)

    async def _index_status(self, ir: IndexRun) -> IndexRunStatus:
        model = await self.store.model(ir.model_id)
        by_key = {r.benchmark_key: await self.refresh(r) for r in await self.store.runs_of_index_run(ir.index_run_id)}
        items = []
        for key in ir.benchmarks:
            r = by_key.get(key)
            if r is not None:
                items.append(IndexItem(benchmark=key, title=BY_KEY[key].title, state=r.state, run_id=r.run_id,
                                       n_tasks=r.n_tasks, finished=r.n_finished, score=r.score))
            elif key in ir.skipped:
                items.append(IndexItem(benchmark=key, title=BY_KEY[key].title, state="skipped", note=ir.skipped[key]))
            else:
                items.append(IndexItem(benchmark=key, title=BY_KEY[key].title,
                                       state="cancelled" if ir.state == "cancelled" else "pending"))
        current = next((i.benchmark for i in items if i.state in ACTIVE), None)
        status = IndexRunStatus(index_run_id=ir.index_run_id, model=model.name, state=ir.state,
                                concurrency=ir.concurrency, task_limit=ir.task_limit, test=ir.task_limit is not None,
                                items=items, current=current,
                                done=sum(1 for i in items if i.state in ("finished", "cancelled", "skipped")),
                                created_at=ir.created_at, finished_at=ir.finished_at)
        if current:
            status.hint = f"run_status({by_key[current].run_id}) for the benchmark going now"
        elif any(i.state == "skipped" for i in items):
            status.hint = "some benchmarks were skipped: their note says why"
        return status

    async def index_run_status(self, ref: str = "latest", wait_seconds: float = 0) -> IndexRunStatus:
        ir = await self.index_run_ref(ref)
        first = await self._index_status(ir)
        if wait_seconds <= 0 or first.state != "running":
            return first
        key = [(i.state, i.finished) for i in first.items]
        deadline = time.monotonic() + min(wait_seconds, MAX_WAIT_SEC)
        current = first
        while time.monotonic() < deadline:
            await asyncio.sleep(min(5.0, max(0.1, deadline - time.monotonic())))
            current = await self._index_status(await self.index_run_ref(ir.index_run_id))
            if [(i.state, i.finished) for i in current.items] != key or current.state != first.state:
                return current.model_copy(update={"changed": True})
        return current.model_copy(update={"changed": False})

    async def cancel_index_run(self, ref: str) -> IndexRunStatus:
        ir = await self.index_run_ref(ref)
        if ir.state != "running":
            raise BenchError(409, f"index run {ir.index_run_id} is {ir.state} already")
        ir.state, ir.finished_at = "cancelled", now()
        await self.store.update_index_run(ir)
        for r in await self.store.runs_of_index_run(ir.index_run_id):
            if r.state in ACTIVE:
                await self.cancel(r.run_id)
        return await self._index_status(ir)

    async def retry_errors(self, ref: str) -> list[str]:
        retried = []
        for row in await self.tasks(ref, errors_only=True, limit=100000):
            if row.state == "finished":
                try:
                    await self.harbor.retry(row.rollout_id)
                except HarborError as exc:
                    raise _harbor_failed(exc) from exc
                retried.append(row.task)
        return retried

    # ------------------------------------------------ one task, from its files
    async def _attempts(self, ref: str, task: str) -> tuple[Run, list[dict]]:
        run = await self.run_ref(ref)
        try:
            rollouts = await self.harbor.rollouts(run.harbor_job_id)
        except HarborError as exc:
            raise _harbor_failed(exc) from exc
        attempts = self._latest_attempts(rollouts).get(task)
        if not attempts:
            raise BenchError(404, f"no task {task!r} in run {run.run_id}; list_tasks shows its tasks")
        return run, attempts

    def _task_dir(self, rollout: dict) -> Path | None:
        d = self.harbor_files / "rollouts" / str(rollout["id"]) / rollout["name"]
        return d if d.is_dir() else None

    @staticmethod
    def _trajectory(d: Path | None) -> dict | None:
        if d is None or not (d / "agent" / "trajectory.json").is_file():
            return None
        try:
            return json.loads((d / "agent" / "trajectory.json").read_text(errors="replace"))
        except ValueError:
            return None  # being written

    @staticmethod
    def _tail(path: Path, limit: int) -> str | None:
        if not path.is_file():
            return None
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - limit))
            text = f.read().decode(errors="replace")
        return ("…" + text) if size > limit else text

    async def task_detail(self, ref: str, task: str) -> TaskDetail:
        run, attempts = await self._attempts(ref, task)
        latest = attempts[0]
        d = self._task_dir(latest)
        traj = self._trajectory(d)
        steps = (traj or {}).get("steps") or []
        files = sorted((FileInfo(path=str(p.relative_to(d)), bytes=p.stat().st_size)
                        for p in d.rglob("*") if p.is_file()), key=lambda f: f.path) if d else []
        model = await self.store.model(run.model_id)
        benchmark = BY_KEY.get(run.benchmark_key)
        return TaskDetail(
            run_id=run.run_id, task=task, latest=self._row(latest, len(attempts)),
            benchmark=benchmark.title if benchmark else run.benchmark_key, model=model.name if model else None,
            agent=benchmark.agent if benchmark else None, instruction=_clip(self._instruction(run, task), 20000),
            earlier_attempts=[self._row(a, len(attempts)) for a in attempts[1:]],
            exception=self._tail(d / "exception.txt", 3000) if d else None,
            reward_file=(self._tail(d / "verifier" / "reward.txt", 200) or "").strip() or None if d else None,
            verifier_output=self._tail(d / "verifier" / "test-stdout.txt", 2500) if d else None,
            agent_steps=len(steps) if traj else None, tokens=(traj or {}).get("final_metrics"),
            last_step=_clip(steps[-1].get("message"), 800) if steps else None,
            files=files, task_dir=str(d) if d else None)

    def _instruction(self, run: Run, task: str) -> str | None:
        benchmark = BY_KEY.get(run.benchmark_key)
        if benchmark is None or "/" in task or task.startswith("."):
            return None
        f = Path(self.settings.work_dir) / benchmark.task_dir / task / "instruction.md"
        return f.read_text(errors="replace") if f.is_file() else None

    async def summarize_task(self, ref: str, task: str) -> TaskSummary:
        """Asks the run's own model (directly, not through the relay: the call stays out of the run's figures)
        for a summary of what the agent did on a task, from its trajectory."""
        run, attempts = await self._attempts(ref, task)
        traj = self._trajectory(self._task_dir(attempts[0]))
        steps = (traj or {}).get("steps") or []
        if not steps:
            raise BenchError(404, f"{task}: no agent steps to summarize yet (no agent/trajectory.json: the agent "
                                  "has not started, or it writes none, like Aider)")
        digest, used = approach_digest(self._instruction(run, task), steps)
        model = await self.store.model(run.model_id)
        endpoint = await self.store.endpoint(model.endpoint_id)
        body: dict = {"model": model.served_model_name, "max_tokens": 4096,
                      "messages": [{"role": "user", "content": SUMMARY_PROMPT + "\n\n" + digest}]}
        if model.reasoning_effort not in (None, ""):
            body["reasoning_effort"] = model.reasoning_effort
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=300) as http:
                response = await http.post(f"{endpoint.base_url}/chat/completions", json=body,
                                           headers={"Authorization": f"Bearer {self.store.api_key(endpoint.endpoint_id)}"})
        except httpx.HTTPError as exc:
            raise BenchError(502, f"the model endpoint did not answer: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise BenchError(502, f"the model endpoint answered {response.status_code}: {response.text[:800]}")
        try:
            data = response.json()
            text = (data["choices"][0].get("message") or {}).get("content")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise BenchError(502, f"not a chat completion: {response.text[:500]}") from exc
        if not text:
            raise BenchError(502, "the model's answer has no content (all tokens went to reasoning?)")
        return TaskSummary(run_id=run.run_id, task=task, summary=text.strip(), model=model.name,
                           steps_total=len([s for s in steps if s.get("source") != "system"]), steps_used=used,
                           latency_sec=round(time.monotonic() - started, 1), usage=data.get("usage"))

    async def task_steps(self, ref: str, task: str, last: int = 5, start: int | None = None) -> TaskSteps:
        run, attempts = await self._attempts(ref, task)
        traj = self._trajectory(self._task_dir(attempts[0]))
        if traj is None:
            raise BenchError(404, f"{task}: no agent/trajectory.json yet (the agent has not started, or it writes none)")
        steps = traj.get("steps") or []
        chosen = steps[start:start + last] if start is not None else steps[-last:]
        out = []
        for s in chosen:
            calls = s.get("tool_calls") or []
            commands = []
            for c in calls if isinstance(calls, list) else []:
                args = c.get("arguments") or {}
                commands.append(args.get("keystrokes") if isinstance(args, dict) and "keystrokes" in args
                                else f"{c.get('function_name')}({json.dumps(args)[:300]})")
            obs = s.get("observation")
            if isinstance(obs, dict):
                obs = "\n".join(str(r.get("content", "")) for r in obs.get("results") or []) or json.dumps(obs)
            out.append(Step(step=str(s.get("step_id")), source=s.get("source"), message=_clip(s.get("message"), 1500),
                            reasoning=_clip(s.get("reasoning_content"), 800), commands=[_clip(c, 500) for c in commands],
                            observation=_clip(str(obs).rstrip() if obs else None, 1500, from_end=True),
                            tokens=s.get("metrics")))
        return TaskSteps(run_id=run.run_id, task=task, total_steps=len(steps), steps=out)

    async def read_task_file(self, ref: str, task: str, path: str, max_bytes: int = 20000,
                             from_end: bool = True) -> FileContent:
        run, attempts = await self._attempts(ref, task)
        d = self._task_dir(attempts[0])
        if d is None:
            raise BenchError(404, f"{task}: its directory does not exist yet")
        target = (d / path).resolve()
        if not target.is_relative_to(d.resolve()) or not target.is_file():
            raise BenchError(404, f"no file {path!r} in the task directory; task_detail lists its files")
        size = target.stat().st_size
        max_bytes = max(1, min(max_bytes, 200_000))
        with target.open("rb") as f:
            if from_end:
                f.seek(max(0, size - max_bytes))
            content = f.read(max_bytes).decode(errors="replace")
        return FileContent(path=path, bytes=size, content=content, truncated=size > max_bytes)

    async def peek_task(self, ref: str, task: str, max_bytes: int = 4000) -> TaskPeek:
        from bench_app.stream import PANE, _containers, _exec, compose_project
        run, attempts = await self._attempts(ref, task)
        latest = attempts[0]
        traj = self._trajectory(self._task_dir(latest))
        steps = (traj or {}).get("steps") or []
        peek = TaskPeek(run_id=run.run_id, task=task, state=latest["state"], phase=latest.get("phase"),
                        last_step=_clip(steps[-1].get("message"), 800) if steps else None,
                        agent_steps=len(steps) if traj else None)
        if latest["state"] not in ("running", "cancelling"):
            peek.note = "the task is not running; task_detail and task_steps show what it did"
            return peek
        try:
            container = (await _containers()).get(compose_project(latest["name"]))
        except RuntimeError as exc:
            peek.note = str(exc)
            return peek
        if container is None:
            peek.note = "its container is not up yet (environment setup)"
            return peek
        max_bytes = max(200, min(max_bytes, 50_000))
        peek.terminal = await _exec(container, f"tail -c {max_bytes} {PANE} 2>/dev/null")
        if not peek.terminal:
            peek.note = "no terminal file: only terminus-2 writes one; task_steps shows the agent's steps"
        return peek

    # ------------------------------------------------ the index
    async def index(self) -> list[IndexRow]:
        rows = []
        by_run = await self.store.calls_by_run()
        for model in await self.store.models():
            runs = await self.store.runs(model.model_id)
            cells = []
            for b in BENCHMARKS:
                mine = [r for r in runs if r.benchmark_key == b.key and r.agent == b.agent and not r.partial]
                latest = await self.refresh(mine[0]) if mine else None
                checks = sum(1 for r in runs if r.benchmark_key == b.key and r.agent != b.agent)
                tests = [r for r in runs if r.benchmark_key == b.key and r.agent == b.agent and r.partial]
                calls, thought, odd = by_run.get(latest.run_id, (0, 0, 0)) if latest else (0, 0, 0)
                cells.append(IndexCell(benchmark_key=b.key, run=latest, n_runs=len(mine), n_checks=checks,
                                       n_tests=len(tests), latest_test=tests[0] if tests else None,
                                       thinking_calls=thought if calls else None, calls=calls,
                                       unexpected_calls=odd))
            rows.append(IndexRow(model=model, cells=cells,
                                 complete=sum(1 for c in cells if c.run and c.run.state == "finished" and c.run.outcome != "failed")))
        return rows

    async def overview(self) -> Overview:
        try:
            await self.harbor.ping()
            harbor = "ok"
        except HarborError as exc:
            harbor = str(exc)
        index = []
        for row in await self.index():
            cells = {}
            for c in row.cells:
                r = c.run
                if r is None:
                    t = c.latest_test
                    cells[c.benchmark_key] = "-" if t is None else (
                        f"- (test {t.state} {t.n_finished}/{t.n_tasks} of {t.n_benchmark_tasks}, {t.run_id})")
                elif r.state in ACTIVE:
                    cells[c.benchmark_key] = f"{r.state} {r.n_finished}/{r.n_tasks} ({r.run_id})"
                else:
                    score = f"{100 * r.score:.1f}%" if r.score is not None else "no score"
                    cells[c.benchmark_key] = f"{score} {r.state} ({r.run_id})"
            index.append({"model": row.model.name, **cells})
        active = [(await self.status(r.run_id)).model_copy(update={"recent": []})
                  for r in await self.store.runs() if r.state in ACTIVE]
        briefs = [BenchmarkBrief(key=b.key, title=b.title, agent=b.agent, tasks=b.n_tasks,
                                 prepare_with=None if b.prepared else self._prepare_hint(BY_KEY[b.key]).split(" with ")[1].split(" ")[0])
                  for b in self.benchmarks()]
        return Overview(harbor=harbor, benchmarks=briefs, endpoints=await self.store.endpoints(),
                        models=await self.store.models(), index=index, active_runs=active,
                        active_index_runs=[await self._index_status(ir) for ir in await self.store.index_runs()
                                           if ir.state == "running"])
