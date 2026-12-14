"""The REST API for the dashboard: a thin layer over the service (service.py). Agents use the MCP tools
(tools.py), which offer more: waiting for changes, task files and steps, the live terminal, model checks."""
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from bench_app.benchmarks import AgentKind
from bench_app.service import (Bench, BenchmarkInfo, EndpointAdded, IndexRow, Throughput, ModelCheck, OfferedModel, RunDetail,
                               IndexRunStatus, LlmStats, RunStatus, TaskDetail, TaskSteps, TaskSummary)
from bench_app.store import Endpoint, Model, Run

router = APIRouter(prefix="/api")


def bench(request: Request) -> Bench:
    return request.app.state.bench


@router.get("/benchmarks", summary="List the index benchmarks")
async def list_benchmarks(request: Request) -> list[BenchmarkInfo]:
    return bench(request).benchmarks()


class EndpointCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(pattern=r"^https?://", description="OpenAI-compatible base URL; /v1 is added if only that answers")
    api_key: str = Field(min_length=1, description="stored in a file, never returned")


@router.get("/endpoints", summary="List the APIs under test")
async def list_endpoints(request: Request) -> list[Endpoint]:
    return await bench(request).store.endpoints()


@router.post("/endpoints", summary="Add an API under test", status_code=201)
async def add_endpoint(body: EndpointCreate, request: Request) -> EndpointAdded:
    return await bench(request).add_endpoint(body.name, body.base_url, body.api_key)


class EndpointUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    base_url: str | None = Field(default=None, pattern=r"^https?://")
    api_key: str | None = Field(default=None, description="empty or missing keeps the stored key")


@router.patch("/endpoints/{endpoint_id}", summary="Rename an endpoint or change its URL or key")
async def update_endpoint(endpoint_id: str, body: EndpointUpdate, request: Request) -> EndpointAdded:
    return await bench(request).update_endpoint(endpoint_id, **body.model_dump())


@router.delete("/endpoints/{endpoint_id}", summary="Remove an endpoint without models")
async def remove_endpoint(endpoint_id: str, request: Request) -> dict:
    return {"message": await bench(request).remove_endpoint(endpoint_id)}


@router.get("/endpoints/{endpoint_id}/models", summary="List the models an endpoint offers")
async def endpoint_models(endpoint_id: str, request: Request) -> list[OfferedModel]:
    return await bench(request).endpoint_models(endpoint_id)


class ModelCreate(BaseModel):
    endpoint_id: str
    served_model_name: str = Field(min_length=1)
    name: str | None = Field(default=None, max_length=100)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    reasoning_effort: str | None = None
    context_tokens: int | None = Field(default=None, gt=0)
    card: str | None = None


@router.get("/models", summary="List the models under test")
async def list_models(request: Request) -> list[Model]:
    return await bench(request).store.models()


@router.post("/models", summary="Add a model under test", status_code=201)
async def add_model(body: ModelCreate, request: Request) -> Model:
    fields = body.model_dump()
    return await bench(request).add_model(endpoint=fields.pop("endpoint_id"), **fields)


class ModelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    card: str | None = None
    endpoint_id: str | None = None
    served_model_name: str | None = Field(default=None, min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    reasoning_effort: str | None = None
    context_tokens: int | None = Field(default=None, gt=0)
    clear: list[Literal["temperature", "top_p", "reasoning_effort", "card"]] = Field(
        default_factory=list, description="fields to unset")


@router.patch("/models/{model_id}", summary="Change a model (its sampling values only while it has no runs)")
async def update_model(model_id: str, body: ModelUpdate, request: Request) -> Model:
    fields = body.model_dump()
    return await bench(request).update_model(model_id, endpoint=fields.pop("endpoint_id"), **fields)


@router.delete("/models/{model_id}", summary="Remove a model without runs")
async def remove_model(model_id: str, request: Request) -> dict:
    return {"message": await bench(request).remove_model(model_id)}


@router.post("/models/{model_id}/check", summary="Send one request with the model's settings")
async def check_model(model_id: str, request: Request) -> ModelCheck:
    return await bench(request).check_model(model_id)


class RunCreate(BaseModel):
    model_id: str
    benchmark_key: str
    concurrency: int = Field(default=12, ge=1, le=256)
    agent: AgentKind | None = None
    tasks: list[str] | None = None
    limit: int | None = Field(default=None, gt=0)


@router.post("/runs", summary="Start a run", status_code=201)
async def start_run(body: RunCreate, request: Request) -> RunStatus:
    return await bench(request).start_run(model=body.model_id, benchmark=body.benchmark_key,
                                          concurrency=body.concurrency, tasks=body.tasks, limit=body.limit,
                                          agent=body.agent)


@router.get("/runs", summary="List runs")
async def list_runs(request: Request, model_id: str | None = None) -> list[Run]:
    return await bench(request).runs(model_id)


@router.get("/runs/{run_id}", summary="A run with all its tasks")
async def get_run(run_id: str, request: Request) -> RunDetail:
    return await bench(request).detail(run_id)


@router.get("/runs/{run_id}/status", summary="A run's progress")
async def run_status(run_id: str, request: Request, wait_seconds: float = 0) -> RunStatus:
    return await bench(request).status(run_id, wait_seconds)


class ConcurrencyChange(BaseModel):
    concurrency: int = Field(ge=1, le=256)


@router.post("/runs/{run_id}/concurrency", summary="Change how many tasks run at once")
async def change_concurrency(run_id: str, body: ConcurrencyChange, request: Request) -> RunStatus:
    return await bench(request).set_concurrency(run_id, body.concurrency)


@router.post("/runs/{run_id}/pause", summary="Pause a run")
async def pause_run(run_id: str, request: Request) -> RunStatus:
    return await bench(request).pause(run_id)


@router.post("/runs/{run_id}/resume", summary="Resume a paused run")
async def resume_run(run_id: str, request: Request) -> RunStatus:
    return await bench(request).resume(run_id)


class CancelChange(BaseModel):
    force: bool = False


@router.post("/runs/{run_id}/cancel", summary="Cancel a run")
async def cancel_run(run_id: str, body: CancelChange, request: Request) -> RunStatus:
    return await bench(request).cancel(run_id, body.force)


class RetryResult(BaseModel):
    retried: list[str]


@router.post("/runs/{run_id}/retry-errors", summary="Retry the tasks that ended in an error")
async def retry_errors(run_id: str, request: Request) -> RetryResult:
    return RetryResult(retried=await bench(request).retry_errors(run_id))


@router.get("/runs/{run_id}/tasks/{task}", summary="One task: exception, verifier output, files")
async def task_detail(run_id: str, task: str, request: Request) -> TaskDetail:
    return await bench(request).task_detail(run_id, task)


@router.post("/runs/{run_id}/tasks/{task}/summary", summary="A summary of the agent's approach, by the run's model")
async def summarize_task(run_id: str, task: str, request: Request) -> TaskSummary:
    return await bench(request).summarize_task(run_id, task)


@router.get("/runs/{run_id}/tasks/{task}/steps", summary="The agent's steps")
async def task_steps(run_id: str, task: str, request: Request, last: int = 5) -> TaskSteps:
    return await bench(request).task_steps(run_id, task, last)


@router.get("/index", summary="Every model against every benchmark")
async def index(request: Request) -> list[IndexRow]:
    return await bench(request).index()


@router.get("/throughput", summary="Output tokens per second of all runs now")
async def throughput(request: Request, history_seconds: int = Query(0, ge=0, le=600)) -> Throughput:
    return await bench(request).throughput(history_seconds=history_seconds)


@router.get("/runs/{run_id}/llm", summary="The run's model calls: TTFT, tokens per second, tokens")
async def llm_stats(run_id: str, request: Request, by_task: bool = False) -> LlmStats:
    return await bench(request).llm_stats(run_id, by_task=by_task)


class IndexRunCreate(BaseModel):
    model_id: str
    benchmarks: list[str] | None = Field(default=None, description="default: every prepared benchmark")
    concurrency: int = Field(default=12, ge=1, le=256)
    limit: int | None = Field(default=None, gt=0)


@router.post("/index-runs", summary="Run every benchmark for a model, one after the other", status_code=201)
async def start_index_run(body: IndexRunCreate, request: Request) -> IndexRunStatus:
    return await bench(request).start_index_run(model=body.model_id, benchmarks=body.benchmarks,
                                                concurrency=body.concurrency, limit=body.limit)


@router.get("/index-runs", summary="The index runs, newest first")
async def list_index_runs(request: Request) -> list[IndexRunStatus]:
    b = bench(request)
    return [await b.index_run_status(ir.index_run_id) for ir in await b.store.index_runs()]


@router.post("/index-runs/{index_run_id}/cancel", summary="Stop an index run")
async def cancel_index_run(index_run_id: str, request: Request) -> IndexRunStatus:
    return await bench(request).cancel_index_run(index_run_id)
