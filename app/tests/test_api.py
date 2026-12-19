"""The app with harbor serve and the model endpoint mocked (respx): MCP tools (the primary interface) and the
dashboard's REST API."""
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
TASKS = ["1-1_0", "1-2_0", "1-3_0"]


def make_tasks(work: Path, task_dir: str, names: list[str], toml: str = "[environment]\nallow_internet = false\n") -> None:
    for name in names:
        (work / task_dir / name).mkdir(parents=True)
        (work / task_dir / name / "task.toml").write_text(toml)


def job(state="running", concurrency=2, queued=0, finished=0):
    return {"id": JOB, "name": "j", "state": state, "concurrency": concurrency, "n_errors": 0,
            "rollouts": {"n_total": 3, "n_queued": queued, "n_running": 1, "n_finished": finished},
            "rewards": {}, "started_at": "2026-12-13T10:00:00Z", "finished_at": None}


def rollout(rid, task, state="finished", reward=1.0, error=None, created="2026-12-13T10:00:00Z", phase=None):
    return {"id": rid, "job_id": JOB, "name": f"{task}__AbC", "state": state, "phase": phase, "task": {"name": task},
            "rewards": None if reward is None else {"reward": reward}, "error_type": error, "created_at": created,
            "started_at": created, "finished_at": "2026-12-13T10:01:40Z" if state == "finished" else None}


ROLLOUTS = [rollout("r1", "1-1_0", reward=1.0),
            rollout("r2", "1-2_0", reward=None, error="AgentTimeoutError"),
            rollout("r3", "1-3_0", state="running", reward=None, phase="agent_run")]


def mock_harbor(job_body=None, rollouts=None):
    respx.post(f"{HARBOR}/jobs/submit").mock(return_value=httpx.Response(200, json={"job_id": JOB}))
    respx.get(f"{HARBOR}/jobs").mock(return_value=httpx.Response(200, json={"items": [], "total": 0}))
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(return_value=httpx.Response(200, json={"job": job_body or job(finished=2)}))
    respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={
        "items": ROLLOUTS if rollouts is None else rollouts, "total": 3, "next_page_token": ""}))
    respx.get("http://gw/models").mock(return_value=httpx.Response(404, text="not found"))
    respx.get("http://gw/v1/models").mock(return_value=httpx.Response(200, json={"data": [
        {"id": "org/model-a", "max_model_len": 131072}, {"id": "org/model-b"}]}))


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    make_tasks(w, "office/officebench100", TASKS)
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
        c.app_store, c.app_bench, c.app_bench_app = app.state.store, app.state.bench, app
        yield c
    stop.set()
    await task


async def call(client, tool: str, **arguments):
    """One MCP tool call over the streamable HTTP endpoint; returns (is_error, structured result or text)."""
    r = await client.post("/mcp/", headers={"Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": tool, "arguments": arguments}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    if result.get("isError"):
        return True, result["content"][0]["text"]
    structured = result.get("structuredContent")
    if structured is not None and set(structured) == {"result"}:
        structured = structured["result"]
    return False, structured if structured is not None else result["content"][0]["text"]


async def setup_model(client, **model_args) -> None:
    err, added = await call(client, "add_endpoint", name="gw", base_url="http://gw", api_key="sk-secret")
    assert not err and added["endpoint"]["base_url"] == "http://gw/v1", added  # /v1 found by itself
    assert [m["id"] for m in added["offered_models"]] == ["org/model-a", "org/model-b"]
    err, model = await call(client, "add_model", endpoint="gw", served_model_name="org/model-a",
                            temperature=0.6, top_p=0.95, reasoning_effort="high", **model_args)
    assert not err, model


# ---------------------------------------------------------------- MCP: the primary interface

async def test_tools_are_typed_and_documented(client):
    r = await client.post("/mcp/", headers={"Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                              "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    assert "run_status(run, wait_seconds=120)" in r.json()["result"]["instructions"]
    r = await client.post("/mcp/", headers={"Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert {"overview", "add_endpoint", "add_model", "check_model", "start_run", "run_status", "set_concurrency",
            "list_tasks", "task_detail", "task_steps", "read_task_file", "peek_task", "retry_errors"} <= set(tools)
    props = tools["start_run"]["inputSchema"]["properties"]
    assert props["concurrency"]["description"] and props["concurrency"]["default"] == 12
    assert "outputSchema" in tools["run_status"]


@respx.mock
async def test_key_stays_in_a_file(client, tmp_path):
    mock_harbor()
    await setup_model(client)
    keys = list((tmp_path / "data" / "keys").iterdir())
    assert len(keys) == 1 and keys[0].read_text() == "sk-secret" and oct(keys[0].stat().st_mode & 0o777) == "0o600"
    _, endpoints = await call(client, "list_endpoints")
    _, overview = await call(client, "overview")
    assert "sk-secret" not in json.dumps(endpoints) + json.dumps(overview)


@respx.mock
async def test_context_length_from_the_endpoint_or_asked_for(client):
    mock_harbor()
    await setup_model(client)
    _, models = await call(client, "list_models")
    assert models[0]["context_tokens"] == 131072 and models[0]["name"] == "model-a"
    err, text = await call(client, "add_model", endpoint="gw", served_model_name="org/model-b")
    assert err and "pass context_tokens" in text


@respx.mock
async def test_update_endpoint(client, tmp_path):
    mock_harbor()
    await setup_model(client)
    err, out = await call(client, "update_endpoint", endpoint="gw", name="gateway A")
    assert not err and out["endpoint"]["name"] == "gateway A" and out["endpoint"]["base_url"] == "http://gw/v1"
    respx.get("http://gw2/v1/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "org/model-a"}]}))
    err, out = await call(client, "update_endpoint", endpoint="gateway A", base_url="http://gw2/v1", api_key="sk-new")
    assert not err and out["endpoint"]["base_url"] == "http://gw2/v1" and out["offered_models"][0]["id"] == "org/model-a"
    assert "sk-new" not in json.dumps(out)
    assert next((tmp_path / "data" / "keys").iterdir()).read_text() == "sk-new"
    await call(client, "add_endpoint", name="other", base_url="http://gw", api_key="k")
    err, text = await call(client, "update_endpoint", endpoint="other", name="gateway A")
    assert err and "exists already" in text
    # the REST route keeps the key when none is given
    r = await client.patch(f"/api/endpoints/{out['endpoint']['endpoint_id']}", json={"name": "gw A"})
    assert r.status_code == 200 and r.json()["endpoint"]["name"] == "gw A"
    assert next((tmp_path / "data" / "keys").glob(f"{out['endpoint']['endpoint_id']}.key")).read_text() == "sk-new"


@respx.mock
async def test_update_model_keeps_result_values_once_it_has_runs(client):
    mock_harbor()
    await setup_model(client)
    err, m = await call(client, "update_model", model="model-a", temperature=0.7, clear=["reasoning_effort"])
    assert not err and m["temperature"] == 0.7 and m["reasoning_effort"] is None and m["top_p"] == 0.95
    await call(client, "start_run", model="model-a", benchmark="ob", limit=1)
    err, text = await call(client, "update_model", model="model-a", top_p=0.8)
    assert err and "top_p" in text and "add_model" in text
    err, m = await call(client, "update_model", model="model-a", name="model A", card="rtx/model-a.yaml",
                        temperature=0.7)  # unchanged value: allowed
    assert not err and m["name"] == "model A" and m["card"] == "rtx/model-a.yaml"
    r = await client.patch(f"/api/models/{m['model_id']}", json={"clear": ["card"]})
    assert r.status_code == 200 and r.json()["card"] is None
    r = await client.delete(f"/api/models/{m['model_id']}")
    assert r.status_code == 409 and "has runs" in r.json()["detail"]


@respx.mock
async def test_start_run_by_names_sends_the_job_config(client, work):
    mock_harbor()
    await setup_model(client)
    err, status = await call(client, "start_run", model="model-a", benchmark="ob", concurrency=3, limit=2, relay=False)
    assert not err, status
    assert status["n_tasks"] == 2 and status["model"] == "model-a" and status["agent"] == "terminus-2"
    submit = next(c for c in respx.calls if c.request.url.path == "/jobs/submit")
    config = json.loads(submit.request.content)["config"]
    assert submit.request.headers["Idempotency-Key"] == status["run_id"]
    assert config["n_concurrent_trials"] == 3
    assert config["datasets"] == [{"path": str(work / "office/officebench100"), "task_names": ["1-1_0", "1-2_0"]}]
    agent = config["agents"][0]
    assert agent["model_name"] == "openai/org/model-a" and agent["kwargs"]["api_base"] == "http://gw/v1"
    assert agent["kwargs"]["llm_kwargs"] == {"api_key": "sk-secret"}
    assert agent["kwargs"]["temperature"] == 0.6 and agent["kwargs"]["llm_call_kwargs"] == {"top_p": 0.95}
    assert agent["kwargs"]["reasoning_effort"] == "high"


@respx.mock
async def test_errors_name_the_next_step(client):
    mock_harbor()
    await setup_model(client)
    err, text = await call(client, "start_run", model="nope", benchmark="ob")
    assert err and "models: model-a" in text
    err, text = await call(client, "start_run", model="model-a", benchmark="xx")
    assert err and "keys: tb, swep" in text
    err, text = await call(client, "start_run", model="model-a", benchmark="oqa")
    assert err and "prepare.sh" in text
    respx.post(f"{HARBOR}/jobs/submit").mock(side_effect=httpx.ConnectError("refused"))
    err, text = await call(client, "start_run", model="model-a", benchmark="ob")
    assert err and "unreachable" in text
    err, text = await call(client, "run_status", run="latest")
    assert err and "no runs yet" in text


@respx.mock
async def test_office_task_set_with_agent_internet_is_refused(client, work):
    mock_harbor()
    await setup_model(client)
    make_tasks(work, "office/spreadsheetbench-verified150", ["1", "2"], "[agent]\ntimeout_sec = 600.0\n")
    make_tasks(work, "office/legalbench-rag100", ["a"], '[agent]\nnetwork_mode = "no-network"\n')
    _, info = await call(client, "list_benchmarks")
    ssb, lbr = (next(b for b in info if b["key"] == k) for k in ("ssb", "lbr"))
    assert ssb["prepared"] is False and ssb["agent_network"] == {"public": 2} and "prepare.sh" in ssb["problem"]
    assert lbr["prepared"] is True and lbr["agent_network"] == {"no-network": 1}
    err, text = await call(client, "start_run", model="model-a", benchmark="ssb")
    assert err and "answers are public" in text
    err, _ = await call(client, "start_run", model="model-a", benchmark="ssb", agent="oracle")
    assert not err  # a check without a model may run


@respx.mock
async def test_run_status_counts_score_and_hint(client):
    mock_harbor()
    await setup_model(client)
    await call(client, "start_run", model="model-a", benchmark="ob")
    err, s = await call(client, "run_status", run="latest")
    assert not err, s
    assert (s["finished"], s["running"], s["errors"], s["timeouts"], s["solved"]) == (2, 1, 0, 1, 1)
    assert s["score"] == pytest.approx(1 / 3) and s["score_of_finished"] == 0.5
    assert s["error_types"] == {}  # a timeout is the model's result, not an error
    assert s["running_tasks"][0]["task"] == "1-3_0" and s["running_tasks"][0]["phase"] == "agent_run"
    assert s["eta_sec"] == 50  # 1 remaining x 100 s mean / concurrency 2
    assert s["hint"] is None
    err, rows = await call(client, "list_tasks")
    assert [r["outcome"] for r in rows] == ["solved", "timeout", "running"]
    err, rows = await call(client, "list_tasks", errors_only=True)
    assert rows == []
    respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={"items": [
        ROLLOUTS[0], rollout("r2", "1-2_0", reward=None, error="RuntimeError"), ROLLOUTS[2]],
        "total": 3, "next_page_token": ""}))
    err, s = await call(client, "run_status", run="latest")
    assert (s["errors"], s["timeouts"], s["error_types"]) == (1, 0, {"RuntimeError": 1})
    assert "task_detail" in s["hint"]  # 1 of 2 finished failed
    err, rows = await call(client, "list_tasks", errors_only=True)
    assert [r["task"] for r in rows] == ["1-2_0"]


@respx.mock
async def test_run_status_waits_for_a_change(client):
    mock_harbor()
    await setup_model(client)
    await call(client, "start_run", model="model-a", benchmark="ob")

    async def finish_later():
        await asyncio.sleep(1)
        respx.get(f"{HARBOR}/jobs/{JOB}").mock(return_value=httpx.Response(200, json={"job": job("finished", finished=3)}))
        respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={"items": [
            ROLLOUTS[0], ROLLOUTS[1], rollout("r3", "1-3_0", reward=1.0)], "total": 3, "next_page_token": ""}))

    asyncio.create_task(finish_later())
    err, s = await call(client, "run_status", run="latest", wait_seconds=30)
    assert not err, s
    assert s["changed"] is True and s["state"] == "finished" and s["finished"] == 3


@respx.mock
async def test_controls(client):
    mock_harbor()
    await setup_model(client)
    _, s = await call(client, "start_run", model="model-a", benchmark="ob")
    conc = respx.post(f"{HARBOR}/jobs/{JOB}/concurrency").mock(return_value=httpx.Response(200, json={"job": job(concurrency=8)}))
    err, _ = await call(client, "set_concurrency", run=s["run_id"], concurrency=8)
    assert not err and json.loads(conc.calls[0].request.content) == {"concurrency": 8}
    err, _ = await call(client, "set_concurrency", run=s["run_id"], concurrency=0)
    assert err
    cancel = respx.post(f"{HARBOR}/jobs/{JOB}/cancel").mock(return_value=httpx.Response(200, json={"job": job("cancelling")}))
    await call(client, "cancel_run", run="latest", force=True)
    assert json.loads(cancel.calls[0].request.content) == {"force": True}
    respx.get(f"{HARBOR}/rollouts").mock(return_value=httpx.Response(200, json={"items": [
        ROLLOUTS[0], ROLLOUTS[1], rollout("r3", "1-3_0", reward=None, error="RuntimeError")],
        "total": 3, "next_page_token": ""}))
    retry = respx.post(f"{HARBOR}/rollouts/r3/retry").mock(return_value=httpx.Response(200, json={"rollout_id": "r3b"}))
    err, retried = await call(client, "retry_errors", run="latest")
    assert retried == ["1-3_0"] and retry.called  # the timeout (1-2_0) is the model's result: not retried


@respx.mock
async def test_task_files_steps_and_detail(client, work):
    mock_harbor()
    await setup_model(client)
    await call(client, "start_run", model="model-a", benchmark="ob")
    d = work / "harbor-serve" / "files" / "rollouts" / "r2" / "1-2_0__AbC"
    (d / "agent").mkdir(parents=True)
    (d / "verifier").mkdir()
    (d / "exception.txt").write_text("Traceback ...\nAgentTimeoutError: agent ran over 900 s\n")
    (d / "verifier" / "test-stdout.txt").write_text("checks: 0/1\n")
    (d / "trial.log").write_text("line\n" * 1000)
    (d / "agent" / "trajectory.json").write_text(json.dumps({"steps": [
        {"step_id": "1", "source": "user", "message": "task"},
        {"step_id": "2", "source": "agent", "message": "Analysis: look\nPlan: ls", "reasoning_content": "hmm",
         "tool_calls": [{"function_name": "bash_command", "arguments": {"keystrokes": "ls -la\n", "duration": 1}}],
         "observation": {"results": [{"content": "a.xlsx\n"}]}, "metrics": {"prompt_tokens": 10}}],
        "final_metrics": {"total_prompt_tokens": 10}}))
    err, detail = await call(client, "task_detail", run="latest", task="1-2_0")
    assert not err, detail
    assert "AgentTimeoutError" in detail["exception"] and detail["verifier_output"] == "checks: 0/1\n"
    assert detail["agent_steps"] == 2 and detail["last_step"].startswith("Analysis")
    assert {f["path"] for f in detail["files"]} >= {"trial.log", "agent/trajectory.json", "exception.txt"}
    err, steps = await call(client, "task_steps", run="latest", task="1-2_0", last=1)
    assert steps["total_steps"] == 2 and steps["steps"][0]["commands"] == ["ls -la\n"]
    assert steps["steps"][0]["observation"] == "a.xlsx"
    err, f = await call(client, "read_task_file", run="latest", task="1-2_0", path="trial.log", max_bytes=10)
    assert f["content"] == "line\nline\n" and f["truncated"] and f["bytes"] == 5000
    err, text = await call(client, "read_task_file", run="latest", task="1-2_0", path="../../../../data/keys")
    assert err and "no file" in text
    err, text = await call(client, "task_detail", run="latest", task="nope")
    assert err and "list_tasks" in text
    err, peek = await call(client, "peek_task", run="latest", task="1-2_0")
    assert peek["state"] == "finished" and "not running" in peek["note"]


@respx.mock
async def test_check_model_reports_answer_or_error(client):
    mock_harbor()
    await setup_model(client)
    completion = respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(200, json={
        "choices": [{"message": {"content": "OK", "reasoning_content": "think"}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 9}}))
    err, check = await call(client, "check_model", model="model-a")
    assert not err and check["ok"] and check["reply"] == "OK" and check["reasoning_chars"] == 5
    sent = json.loads(completion.calls[0].request.content)
    assert sent["temperature"] == 0.6 and sent["top_p"] == 0.95 and sent["reasoning_effort"] == "high"
    assert completion.calls[0].request.headers["Authorization"] == "Bearer sk-secret"
    respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(400, json={"error": "unknown parameter reasoning_effort"}))
    err, check = await call(client, "check_model", model="model-a")
    assert not err and not check["ok"] and "unknown parameter" in check["error"]


@respx.mock
async def test_harbor_down_keeps_last_known_state(client):
    mock_harbor()
    await setup_model(client)
    await call(client, "start_run", model="model-a", benchmark="ob")
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(side_effect=httpx.ConnectError("refused"))
    respx.get(f"{HARBOR}/jobs").mock(side_effect=httpx.ConnectError("refused"))
    err, s = await call(client, "run_status", run="latest")
    assert not err and "unreachable" in s["harbor_error"]
    err, o = await call(client, "overview")
    assert not err, o
    assert o["harbor"] != "ok"


# ---------------------------------------------------------------- REST: the dashboard

@respx.mock
async def test_dashboard_routes(client):
    mock_harbor()
    await setup_model(client)
    model_id = (await client.get("/api/models")).json()[0]["model_id"]
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob", "concurrency": 2})
    assert r.status_code == 201, r.text
    run_id = r.json()["run_id"]
    d = (await client.get(f"/api/runs/{run_id}")).json()
    assert d["concurrency"] == 2 and [t["task"] for t in d["tasks"]] == TASKS
    index = (await client.get("/api/index")).json()
    ob = next(c for c in index[0]["cells"] if c["benchmark_key"] == "ob")
    assert ob["run"]["run_id"] == run_id
    assert (await client.post("/api/runs", json={"model_id": "m-nope", "benchmark_key": "ob"})).status_code == 404
    assert (await client.post(f"/api/runs/{run_id}/concurrency", json={"concurrency": 0})).status_code == 422
    bench = (await client.get("/api/benchmarks")).json()
    assert next(b for b in bench if b["key"] == "ob")["n_tasks"] == 3
    assert next(b for b in bench if b["key"] == "oqa")["prepared"] is False


async def test_cyber_benchmarks_say_how_to_prepare_them_and_refuse_an_open_network(client, work, tmp_path):
    bench = {b["key"]: b for b in (await client.get("/api/benchmarks")).json()}
    assert {k for k, b in bench.items() if b["suite"] == "cyber"} == {"cyb", "cgym", "exc"}
    assert bench["exc"]["prepared"] is False and "accuracy/cyber/scripts/prepare.sh" in bench["exc"]["problem"]
    make_tasks(work, "cyber/cybench40", ["t1", "t2"], toml="[environment]\nallow_internet = true\n")
    listed = tmp_path / "repo" / "accuracy" / "cyber" / "tasks" / "cybench38.txt"  # the verified subset
    listed.parent.mkdir(parents=True)
    listed.write_text("t1\nt2\n")
    cyb = next(b for b in (await client.get("/api/benchmarks")).json() if b["key"] == "cyb")
    assert cyb["prepared"] is False and "network" in cyb["problem"]  # flags and write-ups are public
