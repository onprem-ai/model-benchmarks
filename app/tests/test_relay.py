"""The model relay and index runs."""
import asyncio
import json

import httpx
import respx

from bench_app.relay import REASONING_CHECK_CALLS, Call, Meter, Timeline


def test_timeline_shows_per_second_what_an_agents_calls_do():
    tl = Timeline()
    call = Call(call_id="c", run_id="run-a", task="t1", started=990.2, started_at="", first_token=992.4,
                first_content=995.1, ended=997.8)
    tl.add_call(call)
    tl.add_tokens(call, 3.2, 993.5)
    tl.add_tokens(call, 4.9, 996.1)
    [row] = tl.rows(15, now=1000.5)  # seconds 986 .. 1000
    assert row["run_id"] == "run-a" and row["lane"] == 0 and row["tasks"] == [{"at": 4, "task": "t1"}]
    assert row["phases"] == "....pptttwww..."  # prefill 990-991, thinking 992-994, writing 995-997
    assert row["tokens"][993 - 986] == 3 and row["tokens"][996 - 986] == 5 and sum(row["tokens"]) == 8
    assert tl.rows(15, now=2000.0) == []  # long gone


def test_timeline_lanes_are_the_calls_in_flight_whoever_sent_them():
    tl = Timeline()
    a = Call(call_id="a", run_id="r", task=None, started=100.0, started_at="", first_token=101.0)
    b = Call(call_id="b", run_id="r", task=None, started=100.5, started_at="", first_token=101.0)
    tl.add_call(a), tl.add_call(b)  # both unmatched and in flight: two lanes, not one row
    assert (a.lane, b.lane) == (0, 1)
    a.ended = 103.0
    c = Call(call_id="c", run_id="r", task="t9", started=104.0, started_at="")
    tl.add_call(c)  # takes the lane a left
    assert c.lane == 0
    rows = tl.rows(8, now=105.5)  # seconds 98 .. 105
    assert [r["lane"] for r in rows] == [0, 1]
    assert rows[0]["phases"] == "..pttt" + "pp" and rows[1]["phases"] == "..pttttt"
    assert rows[0]["tasks"] == [{"at": 2, "task": None}, {"at": 6, "task": "t9"}]


def test_meter_spreads_tokens_over_a_past_interval():
    m = Meter()
    m.add("r", 10, now=105.1)
    m.add_span("r", 40, 100.0, 101.9)  # buckets 400..407, before the one already there
    m.add_span("r", 8, 105.0, 105.4)   # buckets 420, 421: one exists
    assert m.history(6, now=106.0) == [20.0, 20.0, 0.0, 0.0, 0.0, 18.0]
    assert [b for b, _ in m.buckets] == sorted(b for b, _ in m.buckets)


def test_prefill_is_estimated_at_the_first_token_and_settled_by_the_usage():
    from bench_app.relay import Relay
    relay = Relay.__new__(Relay)
    relay.prefill_meter, relay.prompt_tokens_per_char = Meter(), {}
    call = Call(call_id="c", run_id="r", task=None, started=100.0, started_at="", first_token=102.0, prompt_chars=8000)
    relay._prefilled(call)  # 8000 chars * 0.25 = 2000 tokens over 100.0 .. 102.0
    assert round(sum(relay.prefill_meter.history(5, now=103.0))) == 2000
    call.usage = {"prompt_tokens": 3000, "prompt_tokens_details": {"cached_tokens": 2400}}
    relay._settle_prefill(call)  # only 600 computed: the rest came from the prefix cache
    assert round(sum(relay.prefill_meter.history(5, now=103.0))) == 600
    assert relay.prompt_tokens_per_char["r"] == 600 / 8000


def test_speeds_give_each_finished_calls_decode_speed_and_ttft():
    tl = Timeline()
    ok = Call(call_id="a", run_id="r", task="t", started=100.0, started_at="", first_token=102.0, ended=106.0,
              usage={"completion_tokens": 200})
    failed = Call(call_id="b", run_id="r", task="t", started=100.0, started_at="", first_token=101.0, ended=103.0,
                  error="cut")
    going = Call(call_id="c", run_id="r", task="u", started=104.0, started_at="", first_token=105.0)
    for c in (ok, failed, going):
        tl.add_call(c)
    assert tl.speeds(60, now=110.0) == [{"run_id": "r", "ago_sec": 4.0, "tok_s": 50.0, "ttft_sec": 2.0, "tokens": 200}]
    assert tl.speeds(3, now=110.0) == []  # ended before the window
from bench_app.service import TaskRow
from bench_app.store import run_outcome
from test_api import HARBOR, JOB, call, client, job, mock_harbor, setup_model, work  # noqa: F401 (fixtures)


def test_a_run_whose_tasks_all_failed_is_failed_not_finished():
    assert run_outcome("finished", 150, 150) == "failed"
    assert run_outcome("finished", 150, 9) == "errors"
    assert run_outcome("finished", 150, 0) == "ok"
    assert run_outcome("cancelled", 0, 0) == "ok" and run_outcome("running", 3, 3) is None


def test_a_task_says_how_it_ended():
    row = dict(task="t", rollout_id="1", phase=None, attempts=1, started_at=None, finished_at=None)
    assert TaskRow(**row, state="finished", reward=None, error_type="RuntimeError").outcome == "error"
    assert TaskRow(**row, state="finished", reward=None, error_type="AgentTimeoutError").outcome == "timeout"
    assert TaskRow(**row, state="finished", reward=1.0, error_type=None).outcome == "solved"
    assert TaskRow(**row, state="finished", reward=0.5, error_type=None).outcome == "partial"
    assert TaskRow(**row, state="finished", reward=0.0, error_type=None).outcome == "unsolved"
    assert TaskRow(**row, state="running", reward=None, error_type=None).outcome == "running"


def test_meter_counts_tokens_per_second_over_all_runs():
    m, t0 = Meter(), 1000.0
    for i in range(40):                      # 2 s of run a at 20 tokens/s ...
        m.add("a", 1, t0 + i * 0.05)
    for i in range(60):                      # ... while run b writes 30 tokens/s
        m.add("b", 1, t0 + i * 0.0333)
    m.add("b", 6, t0 + 1.99)                 # a call ends: the endpoint counted 6 more than the chunks
    now = t0 + 3.0
    assert m.rate(3.0, None, now) == round((40 + 66) / 3, 1)
    assert m.rate(3.0, "a", now) == round(40 / 3, 1)
    assert m.runs(3.0, now) == {"a": round(40 / 3, 1), "b": 22.0}
    assert m.history(3, now) == [51, 55, 0]  # second 1000 (20 + 31), second 1001 (20 + 29 + the 6), second 1002
    m.add("a", 5, now)                       # the quarter second filling now is not counted yet
    assert m.rate(3.0, None, now) == round(106 / 3, 1)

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
async def test_relay_puts_the_models_settings_into_calls_that_lack_them(client):
    """Agents drop reasoning_effort (LiteLLM filters it for an openai/<name> model) or leave out the sampling:
    the relay sends the model's own settings, keeps what a call sets itself, and counts the calls it filled."""
    run_id, token, _ = await start(client)
    route = upstream()
    headers = {"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"}
    bare = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}]}
    own = {**bare, "temperature": 0.2, "reasoning_effort": "low", "top_p": 0.5}
    for body in (bare, own):
        r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body, headers=headers)
        assert r.status_code == 200, r.text
    sent = [json.loads(c.request.content) for c in route.calls]
    assert (sent[0]["temperature"], sent[0]["top_p"], sent[0]["reasoning_effort"]) == (0.6, 0.95, "high")
    assert (sent[1]["temperature"], sent[1]["top_p"], sent[1]["reasoning_effort"]) == (0.2, 0.5, "low")
    err, stats = await call(client, "llm_stats", run=run_id)
    assert not err and stats["calls"] == 2 and stats["filled_calls"] == 1, stats


def cell_unexpected(response, key):
    return next(c for c in response.json()[0]["cells"] if c["benchmark_key"] == key)["unexpected_calls"]


SSE_NO_REASONING = "".join(f"data: {json.dumps(c)}\n\n" for c in [
    {"id": "c2", "model": "org/model-a", "created": 1, "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
    {"id": "c2", "choices": [{"index": 0, "delta": {"content": "ls -la"}, "finish_reason": "stop"}]},
    {"id": "c2", "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3}},
]) + "data: [DONE]\n\n"


@respx.mock
async def test_a_run_whose_reasoning_model_does_not_think_is_paused_and_marked(client):
    """The night DeepSeek ran every benchmark without thinking must not happen again: a model set to reason whose
    first answered calls carry no reasoning gets its run paused with a hint, and the index cell says no thinking."""
    mock_harbor()
    pause = respx.post(f"{HARBOR}/jobs/{JOB}/pause").mock(return_value=httpx.Response(200, json={"job": job()}))
    await setup_model(client)  # reasoning_effort high
    model_id = (await client.get("/api/models")).json()[0]["model_id"]
    r = await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})
    assert r.status_code == 201, r.text
    run_id = r.json()["run_id"]
    submit = [c for c in respx.calls if c.request.url.path == "/jobs/submit"][-1]
    token = json.loads(submit.request.content)["config"]["agents"][0]["kwargs"]["llm_kwargs"]["api_key"]
    respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=SSE_NO_REASONING.encode()))
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4096}
    for i in range(REASONING_CHECK_CALLS):
        assert not pause.called, f"paused after {i} calls"
        r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body,
                              headers={"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"})
        assert r.status_code == 200, r.text
    for _ in range(20):
        if pause.called:
            break
        await asyncio.sleep(0.01)
    assert pause.called
    err, status = await call(client, "run_status", run=run_id)
    assert "carried no reasoning" in status["hint"] and "paused" in status["hint"]
    err, stats = await call(client, "llm_stats", run=run_id)
    sent = json.loads(next(iter(stats["sent"])))
    assert sent == {"max_tokens": 4096, "model": "org/model-a", "reasoning_effort": "high", "temperature": 0.6,
                    "tools": 0, "top_p": 0.95}
    assert stats["unknown_fields"] == {} and stats["differing"] == {}
    assert cell_unexpected(await client.get("/api/index"), "ob") == 0
    cell = next(c for c in (await client.get("/api/index")).json()[0]["cells"] if c["benchmark_key"] == "ob")
    assert cell["run"]["run_id"] == run_id and cell["thinking_calls"] == 0 and cell["calls"] == REASONING_CHECK_CALLS


@respx.mock
async def test_relay_passes_unknown_fields_on_and_warns_about_them_and_about_other_values(client):
    """The relay changes nothing the agent sent; fields it does not know and settings with another value than the
    model's are recorded, counted and named in the run's hint and the index cell."""
    run_id, token, _ = await start(client)
    route = upstream()
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}], "seed": 7,
            "chat_template_kwargs": {"thinking": False}, "temperature": 0.2}
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body,
                          headers={"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"})
    assert r.status_code == 200, r.text
    sent = json.loads(route.calls[-1].request.content)
    assert sent["seed"] == 7 and sent["chat_template_kwargs"] == {"thinking": False} and sent["temperature"] == 0.2
    err, stats = await call(client, "llm_stats", run=run_id)
    assert stats["unknown_fields"] == {"chat_template_kwargs": 1, "seed": 1}
    assert stats["differing"] == {"temperature=0.2": 1}
    err, status = await call(client, "run_status", run=run_id)
    assert "does not know (chat_template_kwargs, seed)" in status["hint"] and "temperature=0.2" in status["hint"]
    cell = next(c for c in (await client.get("/api/index")).json()[0]["cells"] if c["benchmark_key"] == "ob")
    assert cell["unexpected_calls"] == 0  # a test run (limit 1) is no index cell
    assert cell["latest_test"]["run_id"] == run_id


@respx.mock
async def test_thinking_counts_from_streamed_reasoning_when_the_engine_counts_no_reasoning_tokens(client):
    """SGLang with DeepSeek V4.1 streams reasoning_content but reports no reasoning tokens: the call still thought."""
    mock_harbor()
    await setup_model(client)
    model_id = (await client.get("/api/models")).json()[0]["model_id"]
    run_id = (await client.post("/api/runs", json={"model_id": model_id, "benchmark_key": "ob"})).json()["run_id"]
    submit = [c for c in respx.calls if c.request.url.path == "/jobs/submit"][-1]
    token = json.loads(submit.request.content)["config"]["agents"][0]["kwargs"]["llm_kwargs"]["api_key"]
    uncounted = SSE.replace(', "completion_tokens_details": {"reasoning_tokens": 2}', "")
    assert "reasoning_tokens" not in uncounted and "reasoning_content" in uncounted
    respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=uncounted.encode()))
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json={"model": "org/model-a", "messages": [
        {"role": "user", "content": "hi"}]}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    cell = next(c for c in (await client.get("/api/index")).json()[0]["cells"] if c["benchmark_key"] == "ob")
    assert cell["thinking_calls"] == 1 and cell["calls"] == 1


@respx.mock
async def test_a_full_run_must_go_through_the_relay(client):
    mock_harbor()
    await setup_model(client)
    err, text = await call(client, "start_run", model="model-a", benchmark="ob", relay=False)
    assert err and "goes through the relay" in text
    err, status = await call(client, "start_run", model="model-a", benchmark="ob", relay=False, limit=1)
    assert not err, status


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


@respx.mock
async def test_throughput_reports_all_runs_and_a_history(client):
    run_id, token, _ = await start(client)
    upstream()
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]},
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    err, t = await call(client, "throughput", history_seconds=30)
    assert not err, t
    assert len(t["history"]) == 30 and t["in_flight"] == 0 and t["tok_s"] >= 0
    meter = client.app_bench.relay.meter
    assert round(sum(sum(runs.values()) for _, runs in meter.buckets), 6) == 5  # estimated from the text, settled to usage


async def test_throughput_streams_with_fractional_token_estimates(client):
    import time
    meter = client.app_bench.relay.meter
    now = time.monotonic()
    for i in range(40):  # estimates are fractions of tokens: the figures must still validate
        meter.add("run-x", 2.7, now - 5 + i * 0.1)
    err, t = await call(client, "throughput", history_seconds=10)
    assert not err, t
    assert isinstance(t["tokens_last_min"], int) and t["tokens_last_min"] == 108
    from starlette.testclient import TestClient
    with TestClient(client.app_bench_app).websocket_connect("/api/throughput/live") as ws:
        first = ws.receive_json()
        assert first["type"] == "throughput" and len(first["history"]) == 600 and first["tokens_last_min"] == 108
        assert ws.receive_json()["type"] == "throughput"  # and it keeps going


@respx.mock
async def test_a_benchmark_for_another_architecture_is_refused(client):
    mock_harbor()
    await setup_model(client)
    client.app_bench._arch = "aarch64"
    err, text = await call(client, "start_run", model="model-a", benchmark="swep", limit=1)
    assert err and "x86_64 only" in text and "aarch64" in text


@respx.mock
async def test_the_request_id_names_run_task_and_call_only_for_endpoints_that_take_it(client):
    run_id, token, _ = await start(client)
    route = upstream()
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}]}
    headers = {"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"}
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body, headers=headers)
    assert r.status_code == 200 and "rid" not in json.loads(route.calls[0].request.content)  # off by default
    client.app_bench.settings.relay_rid_endpoints = ["gw"]
    client.app_bench.relay.targets.clear()
    r = await client.post(f"/relay/{run_id}/v1/chat/completions", json=body, headers=headers)
    assert r.status_code == 200
    run, task, call_id = json.loads(route.calls[1].request.content)["rid"].split(":")
    assert (run, task) == (run_id, "1-1_0") and len(call_id) == 16


def in_stream(*chunks):
    """An endpoint that opened the stream before it knew the outcome: a comment, then the chunks."""
    text = ": open\n\n" + "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
    respx.post("http://gw/v1/chat/completions").mock(return_value=httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=text.encode()))


LATE = {"error": {"message": "The model produced no response within 10 seconds", "type": "api_error",
                  "code": "ttft_deadline_exceeded"}}


@respx.mock
async def test_an_error_inside_the_stream_fails_the_call(client):
    """Read as an empty answer, it ended tasks as unsolved, and no agent tried the call again."""
    run_id, token, _ = await start(client)
    headers = {"Authorization": f"Bearer {token}", "X-Session-ID": "1-1_0__AbC12__agent"}
    body = {"model": "org/model-a", "messages": [{"role": "user", "content": "hi"}]}
    url = f"/relay/{run_id}/v1/chat/completions"

    in_stream(LATE)
    r = await client.post(url, json=body, headers=headers)
    assert r.status_code == 503 and "ttft_deadline_exceeded" in r.json()["error"]["message"], r.text

    started = {"id": "c1", "choices": [{"index": 0, "delta": {"content": "Hel"}}]}
    in_stream(started, {"error": {"message": "prompt too long", "code": 400}})
    r = await client.post(url, json=body, headers=headers)
    assert r.status_code == 400, r.text  # the engine's own status: trying again would not help

    in_stream()
    r = await client.post(url, json=body, headers=headers)
    assert r.status_code == 503 and "without an answer" in r.json()["error"]["message"], r.text

    in_stream(LATE)  # an agent that streams gets the error as sent
    r = await client.post(url, json={**body, "stream": True}, headers=headers)
    assert r.status_code == 200 and "ttft_deadline_exceeded" in r.text

    err, stats = await call(client, "llm_stats", run=run_id)
    assert not err and (stats["calls"], stats["errors"]) == (4, 4), stats
    err, status = await call(client, "run_status", run=run_id)
    assert "4 of 4 model calls failed" in status["hint"] and "ttft_deadline_exceeded" in status["hint"], status["hint"]
