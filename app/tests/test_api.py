"""API tests with harbor serve mocked (respx): index, run start, controls, failures, MCP tools."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient

from bench_app.config import Settings
from bench_app.main import create_app

HARBOR = "http://harbor.test:8390"
JOB = "11111111-1111-1111-1111-111111111111"


def make_tasks(work: Path, task_dir: str, names: list[str]) -> None:
    for name in names:
        (work / task_dir / name).mkdir(parents=True)
        (work / task_dir / name / "task.toml").write_text("")


def job(state="running", n_finished=0, concurrency=2, reward=None, n_errors=0):
    return {"id": JOB, "name": "j", "state": state, "concurrency": concurrency, "n_errors": n_errors,
            "rollouts": {"n_total": 3, "n_running": 1, "n_queued": 2 - n_finished, "n_finished": n_finished},
            "rewards": {"reward": reward} if reward else {}, "finished_at": None}


def rollout(rid, task, state="finished", reward=1.0, error=None, created="2026-12-13T10:00:00Z"):
    return {"id": rid, "job_id": JOB, "name": f"{task}__abc", "state": state, "phase": None, "task": {"name": task},
            "rewards": None if reward is None else {"reward": reward}, "error_type": error, "created_at": created,
            "started_at": created, "finished_at": None}


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    make_tasks(w, "office/officebench100", ["1-1_0", "1-2_0", "1-3_0"])
    return w


@pytest.fixture
async def client(tmp_path, work):
    settings = Settings(harbor_url=HARBOR, work_dir=work, repo_dir=tmp_path / "repo", data_dir=tmp_path / "data")
    app = create_app(settings)
    started, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():  # enter and leave in one task: the MCP session manager holds a task group
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    await started.wait()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://app") as c:
        c.app_store = app.state.store
        yield c
    stop.set()
    await task


async def add_model(client) -> str:
    respx.get("http://gw/v1/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "org/model-a"}]}))
    ep =(await client.post("/api/endpoints", json={"name": "gw", "base_url": "http://gw/v1/", "api_key": "sk-secret"})).json()
    assert "api_key" not in ep and ep["base_url"] == "http://gw/v1"
    m = await client.post("/api/models", json={"name": "model a", "endpoint_id": ep["endpoint_id"], "served_model_name": "org/model-a",
                                               "temperature": 0.6, "top_p": 0.95, "reasoning_effort": "high", "context_tokens": 131072})
    assert m.status_code == 201, m.text
    return m.json()["model_id"]


async def test_key_stays_in_a_file(client, tmp_path):
    await add_model(client)
    keys = list((tmp_path / "data" / "keys").iterdir())
    assert len(keys) == 1 and keys[0].read_text() == "sk-secret" and oct(keys[0].stat().st_mode & 0o777) == "0o600"
    listing = (await client.get("/api/endpoints")).text
    assert "sk-secret" not in listing


@respx.mock
async def test_start_run_submits_the_job_config(client, work):
    model_id = await add_model(client)
    submit = respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(200, json={"job_id": JOB}))
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob", "concurrency": 3})
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["n_tasks"] == 3 and run["harbor_job_id"] == JOB and run["agent"] == "terminus-2"
    sent = json.loads(submit.calls[0].request.content)["config"]
    assert submit.calls[0].request.headers["Idempotency-Key"] == run["run_id"]
    assert sent["n_concurrent_trials"] == 3
    assert sent["datasets"] == [{"path": str(work / "office/officebench100"), "task_names": ["1-1_0", "1-2_0", "1-3_0"]}]
    agent = sent["agents"][0]
    assert agent["model_name"] == "openai/org/model-a"
    assert agent["kwargs"]["llm_kwargs"] == {"api_key": "sk-secret"}
    assert agent["kwargs"]["api_base"] == "http://gw/v1"
    assert agent["kwargs"]["temperature"] == 0.6 and agent["kwargs"]["llm_call_kwargs"] == {"top_p": 0.95}
    assert agent["kwargs"]["reasoning_effort"] == "high"
    assert agent["kwargs"]["model_info"]["max_input_tokens"] == 131072


async def test_start_run_refuses_unprepared_task_set(client):
    model_id = await add_model(client)
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "oqa"})
    assert r.status_code == 409 and "not prepared" in r.json()["detail"] and "prepare.sh" in r.json()["detail"]


async def test_start_run_unknown_model_and_benchmark(client):
    model_id = await add_model(client)
    assert (await client.post("/api/runs", json={"model_id": "m-nope", "benchmark_key": "ob"})).status_code == 404
    assert (await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "xx"})).status_code == 404


@respx.mock
async def test_harbor_refusal_reaches_the_caller(client):
    model_id = await add_model(client)
    respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(400, json={"detail": "agent not allowed"}))
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})
    assert r.status_code == 400 and "agent not allowed" in r.json()["detail"]
    respx.post(f"{HARBOR}/jobs/submit").mock(side_effect=httpx.ConnectError("refused"))
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})
    assert r.status_code == 502 and "unreachable" in r.json()["detail"]


@respx.mock
async def test_run_detail_index_and_controls(client):
    model_id = await add_model(client)
    respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(200, json={"job_id": JOB}))
    run_id = (await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})).json()["run_id"]
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(return_value=httpx.Response(200, json={"job": job(n_finished=2, n_errors=1)}))
    respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={"items": [
        rollout("r1", "1-1_0", reward=1.0),
        rollout("r2", "1-2_0", reward=None, error="AgentTimeoutError"),
        rollout("r2b", "1-2_0", state="running", reward=None, created="2026-12-13T11:00:00Z"),
        rollout("r3", "1-3_0", state="queued", reward=None),
    ], "total": 4, "next_page_token": ""}))
    d = (await client.get(f"/api/runs/{run_id}")).json()
    assert d["concurrency"] == 2
    assert [(t["task"], t["state"], t["attempts"]) for t in d["tasks"]] == [
        ("1-1_0", "finished", 1), ("1-2_0", "running", 2), ("1-3_0", "queued", 1)]
    assert d["run"]["score"] == pytest.approx(1 / 3)  # unsolved and unfinished tasks count 0
    assert d["error_types"] == {}  # the error attempt was replaced by its retry

    index = (await client.get("/api/index")).json()
    ob = next(c for c in index[0]["cells"] if c["benchmark_key"] == "ob")
    assert ob["run"]["run_id"] == run_id and index[0]["complete"] == 0
    assert all(c["run"] is None for c in index[0]["cells"] if c["benchmark_key"] != "ob")

    conc = respx.post(f"{HARBOR}/jobs/{JOB}/concurrency").mock(return_value=httpx.Response(200, json={"job": job(concurrency=8)}))
    assert (await client.post(f"/api/runs/{run_id}/concurrency", json={"concurrency": 8})).status_code == 200
    assert json.loads(conc.calls[0].request.content) == {"concurrency": 8}
    assert (await client.post(f"/api/runs/{run_id}/concurrency", json={"concurrency": 0})).status_code == 422

    cancel = respx.post(f"{HARBOR}/jobs/{JOB}/cancel").mock(return_value=httpx.Response(200, json={"job": job("cancelling")}))
    assert (await client.post(f"/api/runs/{run_id}/cancel", json={"force": True})).status_code == 200
    assert json.loads(cancel.calls[0].request.content) == {"force": True}


@respx.mock
async def test_retry_errors_retries_only_failed_latest_attempts(client):
    model_id = await add_model(client)
    respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(200, json={"job_id": JOB}))
    run_id = (await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})).json()["run_id"]
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(return_value=httpx.Response(200, json={"job": job("finished", n_finished=3)}))
    respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={"items": [
        rollout("r1", "1-1_0", reward=0.0), rollout("r2", "1-2_0", reward=None, error="AgentTimeoutError"),
        rollout("r3", "1-3_0", reward=1.0)], "total": 3, "next_page_token": ""}))
    retry = respx.post(f"{HARBOR}/rollouts/r2/retry").mock(return_value=httpx.Response(200, json={"rollout_id": "r2b"}))
    r = await client.post(f"/api/runs/{run_id}/retry-errors")
    assert r.json() == {"retried": ["1-2_0"]} and retry.called


@respx.mock
async def test_harbor_down_keeps_last_known_state(client):
    model_id = await add_model(client)
    respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(200, json={"job_id": JOB}))
    run_id = (await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})).json()["run_id"]
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(side_effect=httpx.ConnectError("refused"))
    d = (await client.get(f"/api/runs/{run_id}")).json()
    assert d["harbor_error"] and "unreachable" in d["harbor_error"] and d["run"]["state"] == "queued"
    assert (await client.get("/api/index")).status_code == 200


@respx.mock
async def test_endpoint_models_lists_what_the_endpoint_offers(client):
    route = respx.get("http://gw/v1/models").mock(return_value=httpx.Response(200, json={"object": "list", "data": [
        {"id": "org/model-b", "owned_by": "vllm", "max_model_len": 262144}, {"id": "org/model-a"}]}))
    ep = (await client.post("/api/endpoints", json={"name": "gw", "base_url": "http://gw/v1", "api_key": "sk-secret"})).json()
    r =await client.get(f"/api/endpoints/{ep['endpoint_id']}/models")
    assert r.json() == [{"id": "org/model-a", "context_tokens": None, "owned_by": None},
                        {"id": "org/model-b", "context_tokens": 262144, "owned_by": "vllm"}]
    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-secret"
    respx.get("http://gw/v1/models").mock(side_effect=httpx.ConnectError("refused"))
    r = await client.get(f"/api/endpoints/{ep['endpoint_id']}/models")
    assert r.status_code == 502 and "host.docker.internal" in r.json()["detail"]
    assert (await client.get("/api/endpoints/ep-nope/models")).status_code == 404


@respx.mock
async def test_base_url_without_v1_is_corrected(client):
    respx.get("https://gw.example/models").mock(return_value=httpx.Response(307))
    respx.get("https://gw.example/v1/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "m1"}]}))
    ep = (await client.post("/api/endpoints", json={"name": "gw", "base_url": "https://gw.example/", "api_key": "k"})).json()
    assert ep["base_url"] == "https://gw.example/v1"
    # an endpoint stored without /v1 (added before, or down at the time) is corrected when its models are listed
    await client.app_store.set_base_url(ep["endpoint_id"], "https://gw.example")
    assert [m["id"] for m in (await client.get(f"/api/endpoints/{ep['endpoint_id']}/models")).json()] == ["m1"]
    assert (await client.get("/api/endpoints")).json()[0]["base_url"] == "https://gw.example/v1"


async def test_mcp_lists_the_api_as_tools(client):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    r = await client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    assert r.status_code == 200, r.text
    r = await client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"start_run", "change_concurrency", "index", "get_run", "add_model", "retry_errors"} <= names
    r = await client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                          "params": {"name": "list_benchmarks", "arguments": {}}})
    assert "officebench100/1.0.0" in r.text
