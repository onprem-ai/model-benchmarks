"""The HTTP API: endpoints and models to test, the index, and runs with their controls.

Every route is also an MCP tool (bench_app.mcp), so an agent and the dashboard use one API.
"""
from datetime import datetime

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from bench_app.benchmarks import BENCHMARKS, BY_KEY, AgentKind, Benchmark, ModelSettings, TaskSetMissing, job_config, task_names
from bench_app.harbor import HarborError
from bench_app.store import Endpoint, Model, Run, new_id, now

router = APIRouter(prefix="/api")
ACTIVE = {"queued", "running", "paused", "cancelling"}


def ctx(request: Request):
    return request.app.state


def harbor_failed(exc: HarborError) -> HTTPException:
    status = exc.status if exc.status and 400 <= exc.status < 500 else 502
    return HTTPException(status_code=status, detail=str(exc))


# ---------------------------------------------------------------- benchmarks, endpoints, models

@router.get("/benchmarks", summary="List the index benchmarks", response_model=list[Benchmark])
async def list_benchmarks() -> list[Benchmark]:
    """The seven benchmarks of the accuracy index (coding and office), with the agent each runs with."""
    return BENCHMARKS


class EndpointCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="a name for the API, e.g. gateway node A")
    base_url: str = Field(pattern=r"^https?://", description="OpenAI-compatible base URL ending in /v1")
    api_key: str = Field(min_length=1, description="the API key; stored in a file, never returned")


@router.get("/endpoints", summary="List the APIs under test", response_model=list[Endpoint])
async def list_endpoints(request: Request) -> list[Endpoint]:
    return await ctx(request).store.endpoints()


class DiscoveryFailed(Exception):
    pass


async def _model_list(http: httpx.AsyncClient, base: str, api_key: str) -> list[dict]:
    url = f"{base}/models"
    try:
        response = await http.get(url, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        raise DiscoveryFailed(f"{url} could not be reached from the app container: {type(exc).__name__}: {exc}. "
                              "localhost there is the container itself; use host.docker.internal for the host.") from exc
    if response.status_code >= 400:
        raise DiscoveryFailed(f"{url} answered {response.status_code}: {response.text[:500]}")
    try:
        items = response.json()["data"]
        assert isinstance(items, list)
        return items
    except (ValueError, KeyError, TypeError, AssertionError) as exc:
        raise DiscoveryFailed(f"{url} did not return an OpenAI model list (status {response.status_code}): "
                              f"{response.text[:300]}") from exc


async def discover(base_url: str, api_key: str) -> tuple[str, list[dict]]:
    """The base URL that answers the OpenAI model list (the given one, else with /v1 added) and its models."""
    base = base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=20) as http:
        try:
            return base, await _model_list(http, base, api_key)
        except DiscoveryFailed as first:
            if base.endswith("/v1"):
                raise
            try:
                return f"{base}/v1", await _model_list(http, f"{base}/v1", api_key)
            except DiscoveryFailed:
                raise first from None


@router.post("/endpoints", summary="Add an API under test", response_model=Endpoint, status_code=201)
async def add_endpoint(body: EndpointCreate, request: Request) -> Endpoint:
    """Adds an OpenAI-compatible API. The key goes to a file only the app reads; no route returns it.
    A base URL without /v1 gets it when only {base_url}/v1/models answers. An endpoint that does not answer
    is still added (it may be started later); its model list then says why."""
    base = body.base_url.rstrip("/")
    try:
        base, _ = await discover(base, body.api_key)
    except DiscoveryFailed:
        pass
    return await ctx(request).store.add_endpoint(body.name, base, body.api_key)


class ModelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="the name the index shows")
    endpoint_id: str
    served_model_name: str = Field(min_length=1, description="the model name the endpoint expects")
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    reasoning_effort: str | None = Field(default=None, description="low, medium, high, ...; empty sends none")
    context_tokens: int = Field(gt=0, description="the model's context length; the agent keeps its history within it")
    card: str | None = Field(default=None, description="deploy profile path in the catalog, for result files")


@router.get("/models", summary="List the models under test", response_model=list[Model])
async def list_models(request: Request) -> list[Model]:
    return await ctx(request).store.models()


class OfferedModel(BaseModel):
    id: str = Field(description="the model name to send in requests")
    context_tokens: int | None = Field(default=None, description="context length, if the endpoint reports it (vLLM: max_model_len)")
    owned_by: str | None = None


@router.get("/endpoints/{endpoint_id}/models", summary="List the models an endpoint offers",
            response_model=list[OfferedModel])
async def endpoint_models(endpoint_id: str, request: Request) -> list[OfferedModel]:
    """Asks the endpoint (GET {base_url}/models, the OpenAI model list) with its key. If the base URL lacks /v1
    and {base_url}/v1/models answers, the endpoint's base URL is corrected to the /v1 form (the agents need it)."""
    store = ctx(request).store
    endpoint = await store.endpoint(endpoint_id)
    if endpoint is None:
        raise HTTPException(404, f"endpoint {endpoint_id} does not exist")
    try:
        base, items = await discover(endpoint.base_url, store.api_key(endpoint_id))
    except DiscoveryFailed as exc:
        raise HTTPException(502, str(exc)) from exc
    if base != endpoint.base_url:
        await store.set_base_url(endpoint_id, base)
    offered = []
    for item in items:
        context = item.get("max_model_len") or item.get("context_length") or item.get("context_window")
        offered.append(OfferedModel(id=item["id"], context_tokens=context if isinstance(context, int) and context > 0 else None,
                                    owned_by=item.get("owned_by")))
    return sorted(offered, key=lambda m: m.id)


@router.post("/models", summary="Add a model under test", response_model=Model, status_code=201)
async def add_model(body: ModelCreate, request: Request) -> Model:
    """Adds a model served by an endpoint, with the sampling values its publisher recommends."""
    store = ctx(request).store
    if await store.endpoint(body.endpoint_id) is None:
        raise HTTPException(404, f"endpoint {body.endpoint_id} does not exist; add it with POST /api/endpoints")
    return await store.add_model(**body.model_dump())


# ---------------------------------------------------------------- runs

def summarize(job: dict, rollouts: list[dict] | None, n_tasks: int) -> dict:
    """The run's figures from Harbor's job (and its rollouts, when read): state, counts, score."""
    counts = job["rollouts"]
    if rollouts is not None:
        latest = {}
        for r in rollouts:  # the latest attempt of a task counts (a retry replaces the original)
            name = r["task"]["name"]
            if name not in latest or r["created_at"] > latest[name]["created_at"]:
                latest[name] = r
        total = sum(float((r.get("rewards") or {}).get("reward") or 0) for r in latest.values())
        score = total / n_tasks if n_tasks else None
    else:
        reward = (job.get("rewards") or {}).get("reward") or {}
        score = (reward["mean"] * reward["count"] / n_tasks) if reward.get("mean") is not None and n_tasks else None
    return {"state": job["state"], "n_finished": counts.get("n_finished", 0), "n_errors": job.get("n_errors", 0),
            "score": score, "finished_at": job.get("finished_at")}


async def refresh(request: Request, run: Run, rollouts: list[dict] | None = None) -> Run:
    """Reads the run's job from Harbor and stores what it says; returns the stored run unchanged if Harbor is down."""
    state = ctx(request)
    try:
        job = await state.harbor.job(run.harbor_job_id)
    except HarborError:
        return run
    figures = summarize(job, rollouts, run.n_tasks)
    if isinstance(figures["finished_at"], datetime):
        figures["finished_at"] = figures["finished_at"].isoformat()
    await state.store.update_run(run.run_id, **figures)
    return run.model_copy(update=figures)


class RunCreate(BaseModel):
    model_id: str
    benchmark_key: str = Field(description="tb, swep, aider, ssb, ob, lbr or oqa (GET /api/benchmarks)")
    concurrency: int = Field(default=4, ge=1, le=256, description="tasks at once; change it later while the run goes")
    agent: AgentKind | None = Field(default=None, description="override the agent: oracle or nop check a task set without a model")
    tasks: list[str] | None = Field(default=None, description="only these task ids (a subset run); default: all of the benchmark")


@router.post("/runs", summary="Start a run", response_model=Run, status_code=201)
async def start_run(body: RunCreate, request: Request) -> Run:
    """Starts one benchmark for one model as a Harbor job; the run appears in the index at once."""
    state = ctx(request)
    model = await state.store.model(body.model_id)
    if model is None:
        raise HTTPException(404, f"model {body.model_id} does not exist; add it with POST /api/models")
    benchmark = BY_KEY.get(body.benchmark_key)
    if benchmark is None:
        raise HTTPException(404, f"benchmark {body.benchmark_key} is not in the index; GET /api/benchmarks lists them")
    try:
        tasks = task_names(benchmark, state.settings)
    except TaskSetMissing as exc:
        raise HTTPException(409, f"{exc}. Prepare it on the host (accuracy/office/scripts/prepare.sh or "
                                 f"accuracy/host/prepare_datasets.sh), then start the run again.") from exc
    if body.tasks:
        unknown = sorted(set(body.tasks) - set(tasks))
        if unknown:
            raise HTTPException(400, f"tasks not in {benchmark.title}: {', '.join(unknown[:5])}")
        tasks = [t for t in tasks if t in set(body.tasks)]
    endpoint = await state.store.endpoint(model.endpoint_id)
    settings = ModelSettings(base_url=endpoint.base_url, model_id=model.served_model_name, temperature=model.temperature,
                             top_p=model.top_p, reasoning_effort=model.reasoning_effort, context_tokens=model.context_tokens)
    run_id = new_id("run")
    agent = body.agent or benchmark.agent
    config = job_config(benchmark, tasks, settings=state.settings, model=settings,
                        api_key=state.store.api_key(endpoint.endpoint_id), concurrency=body.concurrency,
                        job_name=f"{benchmark.key}-{model.name}-{run_id}".replace("/", "_"), agent=agent)
    try:
        job_id = await state.harbor.submit(config, idempotency_key=run_id)
    except HarborError as exc:
        raise harbor_failed(exc) from exc
    run = Run(run_id=run_id, model_id=model.model_id, benchmark_key=benchmark.key, agent=agent, harbor_job_id=job_id,
              n_tasks=len(tasks), state="queued", n_finished=0, n_errors=0, score=None, created_at=now(),
              finished_at=None)
    await state.store.add_run(run)
    return run


@router.get("/runs", summary="List runs", response_model=list[Run])
async def list_runs(request: Request, model_id: str | None = None) -> list[Run]:
    """Every run, newest first; active runs are read from Harbor first."""
    runs = await ctx(request).store.runs(model_id)
    return [await refresh(request, r) if r.state in ACTIVE else r for r in runs]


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


class RunDetail(BaseModel):
    run: Run
    benchmark: Benchmark
    model: Model
    concurrency: int | None = Field(description="tasks at once now; none when Harbor could not be read")
    counts: dict[str, int] = Field(default_factory=dict)
    tasks: list[TaskRow] = Field(default_factory=list)
    error_types: dict[str, int] = Field(default_factory=dict)
    harbor_error: str | None = Field(default=None, description="why Harbor could not be read, if it could not")


@router.get("/runs/{run_id}", summary="Get a run with its tasks", response_model=RunDetail)
async def get_run(run_id: str, request: Request) -> RunDetail:
    state = ctx(request)
    run = await state.store.run(run_id)
    if run is None:
        raise HTTPException(404, f"run {run_id} does not exist")
    benchmark, model = BY_KEY[run.benchmark_key], await state.store.model(run.model_id)
    try:
        job = await state.harbor.job(run.harbor_job_id)
        rollouts = await state.harbor.rollouts(run.harbor_job_id)
    except HarborError as exc:
        return RunDetail(run=run, benchmark=benchmark, model=model, concurrency=None, harbor_error=str(exc))
    run = await refresh(request, run, rollouts)
    groups: dict[str, list[dict]] = {}
    for r in rollouts:
        groups.setdefault(r["task"]["name"], []).append(r)
    rows, error_types = [], {}
    for name, attempts in sorted(groups.items()):
        r = max(attempts, key=lambda a: a["created_at"])
        if r.get("error_type"):
            error_types[r["error_type"]] = error_types.get(r["error_type"], 0) + 1
        reward = (r.get("rewards") or {}).get("reward")
        rows.append(TaskRow(task=name, rollout_id=r["id"], state=r["state"], phase=r.get("phase"),
                            reward=None if reward is None else float(reward), error_type=r.get("error_type"),
                            attempts=len(attempts), started_at=r.get("started_at"), finished_at=r.get("finished_at")))
    return RunDetail(run=run, benchmark=benchmark, model=model, concurrency=job.get("concurrency"),
                     counts=job["rollouts"], tasks=rows, error_types=error_types)


class ConcurrencyChange(BaseModel):
    concurrency: int = Field(ge=1, le=256, description="tasks at once from now on; running tasks are never stopped")


async def _job_action(request: Request, run_id: str, action) -> Run:
    state = ctx(request)
    run = await state.store.run(run_id)
    if run is None:
        raise HTTPException(404, f"run {run_id} does not exist")
    try:
        await action(state.harbor, run.harbor_job_id)
    except HarborError as exc:
        raise harbor_failed(exc) from exc
    return await refresh(request, run)


@router.post("/runs/{run_id}/concurrency", summary="Change how many tasks run at once", response_model=Run)
async def change_concurrency(run_id: str, body: ConcurrencyChange, request: Request) -> Run:
    """Takes effect at the next task start: higher starts waiting tasks, lower lets running tasks finish."""
    return await _job_action(request, run_id, lambda h, j: h.set_concurrency(j, body.concurrency))


@router.post("/runs/{run_id}/pause", summary="Pause a run", response_model=Run)
async def pause_run(run_id: str, request: Request) -> Run:
    """Waiting tasks do not start; running tasks finish."""
    return await _job_action(request, run_id, lambda h, j: h.pause(j))


@router.post("/runs/{run_id}/resume", summary="Resume a paused run", response_model=Run)
async def resume_run(run_id: str, request: Request) -> Run:
    return await _job_action(request, run_id, lambda h, j: h.resume(j))


class CancelChange(BaseModel):
    force: bool = Field(default=False, description="true stops running tasks too; false lets them finish")


@router.post("/runs/{run_id}/cancel", summary="Cancel a run", response_model=Run)
async def cancel_run(run_id: str, body: CancelChange, request: Request) -> Run:
    return await _job_action(request, run_id, lambda h, j: h.cancel(j, body.force))


class RetryResult(BaseModel):
    retried: list[str] = Field(description="task ids started again")


@router.post("/runs/{run_id}/retry-errors", summary="Retry the tasks that ended in an error", response_model=RetryResult)
async def retry_errors(run_id: str, request: Request) -> RetryResult:
    """Starts every finished task whose latest attempt ended in an error (not a wrong answer) again."""
    detail = await get_run(run_id, request)
    if detail.harbor_error:
        raise HTTPException(502, detail.harbor_error)
    retried = []
    for row in detail.tasks:
        if row.error_type and row.state == "finished":
            try:
                await ctx(request).harbor.retry(row.rollout_id)
            except HarborError as exc:
                raise harbor_failed(exc) from exc
            retried.append(row.task)
    return RetryResult(retried=retried)


# ---------------------------------------------------------------- the index

class IndexCell(BaseModel):
    benchmark_key: str
    run: Run | None = Field(description="the latest run with the benchmark's own agent; none: never run")
    n_runs: int
    n_checks: int = Field(description="runs with another agent (oracle, nop): checks of the task set, not results")


class IndexRow(BaseModel):
    model: Model
    cells: list[IndexCell]
    complete: int = Field(description="benchmarks with a finished run")


@router.get("/index", summary="The index: every model against every benchmark", response_model=list[IndexRow])
async def index(request: Request) -> list[IndexRow]:
    """One row per model, one cell per benchmark with its latest run: which benchmarks ran, which are missing."""
    store = ctx(request).store
    rows = []
    for model in await store.models():
        runs = await store.runs(model.model_id)
        cells = []
        for b in BENCHMARKS:
            mine = [r for r in runs if r.benchmark_key == b.key and r.agent == b.agent]
            latest = mine[0] if mine else None
            if latest and latest.state in ACTIVE:
                latest = await refresh(request, latest)
            checks = sum(1 for r in runs if r.benchmark_key == b.key and r.agent != b.agent)
            cells.append(IndexCell(benchmark_key=b.key, run=latest, n_runs=len(mine), n_checks=checks))
        rows.append(IndexRow(model=model, cells=cells,
                             complete=sum(1 for c in cells if c.run and c.run.state == "finished")))
    return rows
