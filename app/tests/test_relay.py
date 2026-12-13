"""The model relay and index runs."""
import json

import httpx
import respx

from test_api import HARBOR, JOB, call, client, job, mock_harbor, setup_model, work  # noqa: F401 (fixtures)

SSE = "".join(f"data: {json.dumps(c)}\n\n" for c in [
    {"id": "c1", "model": "org/model-a", "created": 1, "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
    {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "Let me think. "}}]},
    {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "Done."}}]},
    {"id": "c1", "choices": [{"index": 0, "delta": {"content": "Hello"}}]},
    {"id": "c1", "choices": [{"index": 0, "delta": {"content": " world"}, "finish_reason": "stop"}]},
    {"id": "c1", "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5,
                                          "completion_tokens_details": {"reasoning_tokens": 2}}},
]) + "data: [DONE]\n\n"


def upstream():
    return respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=SSE.encode()))


async def start(client):
    mock_harbor()
    await setup_model(client)
    err, status = await call(client, "start_run", model="model-a", benchmark="ob", limit=1)
    assert not err, status
    submit = next(c for c in respx.calls if c.request.url.path == "/jobs/submit")
    agent = json.loads(submit.request.content)["config"]["agents"][0]
    return status["run_id"], agent["kwargs"]["llm_kwargs"]["api_key"], agent


@respx.mock
async def test_agents_get_the_relay_not_the_endpoint(client):
    run_id, token, agent = await start(client)
    assert agent["kwargs"]["api_base"] == f"http://app:8400/relay/{run_id}/v1"  # terminus-2: from the harbor container
    assert token != "sk-secret" and len(token) > 20


@respx.mock
async def test_relay_assembles_the_answer_and_measures_the_call(client):
    run_id, token, _ = await start(client)
    route = upstream()
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.6}
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body,
                          headers={"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"})
    assert r.status_code == 200, r.text
    message = r.json()["choices"][0]["message"]
    assert message["content"] == "Hello world" and message["reasoning_content"] == "Let me think. Done."
    assert r.json()["usage"]["completion_tokens"] == 5 and r.json()["choices"][0]["finish_reason"] == "stop"
    sent = json.loads(route.calls[0].request.content)
    assert sent["stream"] is True and sent["stream_options"] == {"include_usage": True} and sent["temperature"] == 0.6
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-secret"  # the key stays in the app
    err, stats = await call(client, "llm_stats", run=run_id, by_task=True)
    assert not err, stats
    assert stats["calls"] == 1 and stats["completion_tokens"] == 5 and stats["reasoning_tokens"] == 2
    assert stats["prompt_tokens"] == 12 and stats["ttft_p50_sec"] is not None and stats["errors"] == 0
    assert [t["task"] for t in stats["tasks"]] == ["1-1_0"] and stats["tasks"][0]["now"]["phase"] == "done"
    err, status = await call(client, "run_status", run=run_id)
    assert status["llm"]["calls"] == 1


@respx.mock
async def test_relay_passes_a_stream_through(client):
    run_id, token, _ = await start(client)
    upstream()
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    chunks = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data: {")]
    assert "".join((c["choices"][0]["delta"].get("content") or "") for c in chunks if c["choices"]) == "Hello world"
    assert r.text.rstrip().endswith("data: [DONE]")


@respx.mock
async def test_relay_refuses_a_wrong_token_and_passes_endpoint_errors(client):
    run_id, token, _ = await start(client)
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json={"messages": []},
                          headers={"Authorization": "Bearer sk-secret"})
    assert r.status_code == 401
    respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(400, json={"error": "bad top_p"}))
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json={"messages": []},
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 400 and "bad top_p" in r.text
    _, stats = await call(client, "llm_stats", run=run_id)
    assert stats["calls"] == 1 and stats["errors"] == 1


@respx.mock
async def test_calls_without_a_trial_session_are_matched_by_the_task_instruction(client, work):
    for task, text in (("1-1_0", "Open the sales sheet and sum column B for the region North."),
                       ("1-2_0", "Rename every file in the folder to lower case and report the count.")):
        (work / "office/officebench100" / task / "instruction.md").write_text(text + "\n")
    run_id, token, _ = await start(client)
    upstream()
    prompt = "You are an agent.\n\nTask:\nRename every file in the folder\nto lower case and report the count.\n"
    for _ in range(2):  # the second call: by its session id, without searching again
        r = await client.post(f"/relay/{run_id}/v1/chat/completions",
                              json={"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": prompt}]},
                              headers={"Authorization": f"Bearer {token}", "X-Session-ID": "6f1c2a9e-random"})
        assert r.status_code == 200
    _, stats = await call(client, "llm_stats", run=run_id, by_task=True)
    assert [(t["task"], t["calls"]) for t in stats["tasks"]] == [("1-2_0", 2)]


@respx.mock
async def test_a_test_run_is_not_an_index_result(client):
    mock_harbor()
    respx.post(f"{HARBOR}/jobs/submit").mock(side_effect=[httpx.Response(200, json={"job_id": f"job-{i}"})
                                                           for i in range(2)])
    respx.get(url__regex=rf"{HARBOR}/jobs/job-\d").mock(
        return_value=httpx.Response(200, json={"job": job(state="finished", finished=1)}))
    await setup_model(client)
    _, test = await call(client, "start_run", model="model-a", benchmark="ob", limit=1)
    assert test["partial"] is True and test["n_benchmark_tasks"] == 3
    rows = (await client.get("/api/index")).json()
    cell = next(c for c in rows[0]["cells"] if c["benchmark_key"] == "ob")
    assert cell["run"] is None and cell["n_tests"] == 1 and cell["latest_test"]["partial"] is True
    _, full = await call(client, "start_run", model="model-a", benchmark="ob")
    assert full["partial"] is False
    rows = (await client.get("/api/index")).json()
    cell = next(c for c in rows[0]["cells"] if c["benchmark_key"] == "ob")
    assert cell["run"]["run_id"] == full["run_id"]


@respx.mock
async def test_index_run_runs_the_prepared_benchmarks_one_after_the_other(client):
    mock_harbor()
    await setup_model(client)
    err, text = await call(client, "start_index_run", model="model-a", benchmarks=["ob", "lbr"])
    assert err and "not ready" in text and "lbr" in text
    err, status = await call(client, "start_index_run", model="model-a", limit=1)
    assert not err, status
    assert [i["benchmark"] for i in status["items"]] == ["ob"]  # the only prepared set in the test work dir
    assert status["items"][0]["state"] in ("queued", "running") and status["current"] == "ob"
    err, text = await call(client, "start_index_run", model="model-a")
    assert err and "has an index run going" in text
    # the run ends: the next look finishes the index run
    respx.get(f"{HARBOR}/jobs/{JOB}").mock(return_value=httpx.Response(200, json={"job": job(state="finished", finished=1)}))
    await client.app_bench.advance_index_runs()
    _, status = await call(client, "index_run_status")
    assert status["state"] == "finished" and status["items"][0]["state"] == "finished" and status["done"] == 1
    _, overview = await call(client, "overview")
    assert overview["active_index_runs"] == []
