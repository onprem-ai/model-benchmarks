"""The model relay: a run's agents call the model through the app, at /relay/{run_id}/v1/..., never directly.

What it gives:
- live text: every chat completion is streamed from the endpoint, so the live view shows what the model writes
  while it writes (also when the agent asked for a complete answer; the relay then assembles that answer);
- numbers per call: time to first token (TTFT), time to the first answer token (after the reasoning), duration,
  output tokens per second, prompt/completion/reasoning/cached tokens; kept in the llm_calls table;
- the endpoint key stays in the app: agents get the run's relay token as their API key.

Which task a call belongs to: terminus-2 and mini-swe-agent send the trial's session id
({trial}__agent..., in the X-Session-ID header or the body's session_id). Aider sends none; its calls are
matched by the task's instruction, which is in the conversation's first user message.
"""
import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

log = logging.getLogger("bench_app.relay")
router = APIRouter()

TAIL_CHARS = 3000          # streamed text kept per call for the live view
THROUGHPUT_WINDOW = 10.0   # seconds over which the run's output tokens per second are counted
NOW_WINDOW = 3.0           # seconds behind "tokens per second now"
BUCKET = 0.25              # seconds per meter bucket
HISTORY_SEC = 600          # seconds the meter keeps
TOKENS_PER_CHAR = 0.27
PROMPT_TOKENS_PER_CHAR = 0.25  # the request JSON (messages, tools) to prompt tokens computed, until a run has its own
PER_REQUEST_SEC = 60        # the per-request summary (what one user feels): calls that ended in the last minute     # first guess for a run, until its first finished calls give the real ratio


class Meter:
    """Output tokens of all runs in quarter-second buckets, for the last ten minutes. While a call streams, its
    tokens are estimated from the text (a chunk can carry several tokens, e.g. with speculative decoding); when
    the call ends, the endpoint's own count (usage) settles the difference."""

    def __init__(self):
        self.buckets: deque[tuple[int, dict[str, float]]] = deque()

    def _at(self, b: int) -> dict[str, float] | None:
        """The bucket with index b, made if missing (in order); None if older than the history."""
        if not self.buckets or self.buckets[-1][0] < b:
            self.buckets.append((b, {}))
            while self.buckets and self.buckets[0][0] < b - HISTORY_SEC / BUCKET:
                self.buckets.popleft()
            return self.buckets[-1][1]
        for i in range(len(self.buckets) - 1, -1, -1):
            idx, runs = self.buckets[i]
            if idx == b:
                return runs
            if idx < b:
                self.buckets.insert(i + 1, (b, {}))
                return self.buckets[i + 1][1]
        if b < self.buckets[-1][0] - HISTORY_SEC / BUCKET:
            return None
        self.buckets.appendleft((b, {}))
        return self.buckets[0][1]

    def add(self, run_id: str, n: float, now: float | None = None) -> None:
        if n == 0:
            return
        runs = self._at(int((time.monotonic() if now is None else now) / BUCKET))
        if runs is not None:
            runs[run_id] = runs.get(run_id, 0) + n

    def add_span(self, run_id: str, n: float, start: float, end: float) -> None:
        """n tokens spread evenly over the buckets from start to end (in the past, e.g. a call's prefill)."""
        first, last = int(start / BUCKET), int(end / BUCKET)
        if n == 0 or last < first:
            return
        share = n / (last - first + 1)
        for b in range(first, last + 1):
            runs = self._at(b)
            if runs is not None:
                runs[run_id] = runs.get(run_id, 0) + share

    def _sum(self, window: float, now: float | None) -> dict[str, float]:
        """Tokens per run over the last `window` seconds of whole buckets (the bucket filling now is left out)."""
        b = int((time.monotonic() if now is None else now) / BUCKET)
        first, out = b - int(window / BUCKET), {}
        for idx, runs in reversed(self.buckets):
            if idx < first:
                break
            if idx < b:
                for r, n in runs.items():
                    out[r] = out.get(r, 0) + n
        return out

    def rate(self, window: float, run_id: str | None = None, now: float | None = None) -> float:
        sums = self._sum(window, now)
        total = sum(sums.values()) if run_id is None else sums.get(run_id, 0)
        return round(max(total, 0) / window, 1)

    def runs(self, window: float, now: float | None = None) -> dict[str, float]:
        return {r: round(max(n, 0) / window, 1) for r, n in self._sum(window, now).items()}

    def history(self, seconds: int, now: float | None = None) -> list[float]:
        """Tokens in each of the last `seconds` whole seconds (= tokens per second), oldest first."""
        now = time.monotonic() if now is None else now
        per = int(1 / BUCKET)
        end = int(now) * per                     # the first bucket of the second filling now
        start = end - seconds * per
        sums = [0.0] * seconds
        for idx, runs in reversed(self.buckets):
            if idx < start:
                break
            if idx < end:
                sums[(idx - start) // per] += sum(runs.values())
        return [round(max(v, 0), 1) for v in sums]
DISCONNECT_CHECK_SEC = 2.0


# the model settings the relay enforces on every call (store.Model fields; sent as the same OpenAI fields)
MODEL_SETTINGS = ("temperature", "top_p", "reasoning_effort")
# the request fields the relay knows: what they do to a result is understood (the model's settings, the output
# limit, the conversation and its tools, streaming). Every other field is passed on unchanged, recorded and warned
# about: it may change the result without anyone seeing it (a seed, stop words, penalties, chat_template_kwargs).
KNOWN_FIELDS = frozenset(MODEL_SETTINGS + ("max_tokens", "max_completion_tokens", "model", "messages", "tools",
                                           "tool_choice", "parallel_tool_calls", "stream", "stream_options"))


def _short(value):
    """A field's value for the record: numbers, booleans and short strings as they are, the rest as cut JSON."""
    if value is None or isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= 80):
        return value
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= 200 else text[:199] + "…"
# a model set to reason whose first calls this many finished calls show no reasoning: the run is paused
REASONING_CHECK_CALLS = 8


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def task_of_session(session: str | None) -> str | None:
    """'1-1_3__AMAcJUG__agent' or '..._agent-summarization-1-summary' -> '1-1_3' (the trial name minus its suffix)."""
    if not session or "__" not in session:
        return None
    trial = session.split("__agent")[0] if "__agent" in session else session
    return trial.rsplit("__", 1)[0] if "__" in trial else None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


class Timeline:
    """Per lane and second: what the model calls do, for the last ten minutes. A call takes the lowest lane of
    its run that holds no call in flight, so the lanes busy at a moment are the calls in flight then, whichever
    agent sent them (and whether or not the call could be matched to a task). The phase of a second
    comes from the call's own times (prefill: sent until the first token; thinking: until the first answer token;
    writing: until the end), the intensity from the tokens that arrived in it (estimated from the text)."""

    def __init__(self):
        self.calls: dict[tuple[str, int], deque] = {}
        self.tokens: deque[tuple[int, dict[tuple[str, int], float]]] = deque()
        self.lanes: dict[str, list["Call"]] = {}  # run -> the latest call of each lane

    def add_call(self, call: "Call") -> None:
        lanes = self.lanes.setdefault(call.run_id, [])
        call.lane = next((i for i, c in enumerate(lanes) if c.ended is not None), len(lanes))
        if call.lane == len(lanes):
            lanes.append(call)
        else:
            lanes[call.lane] = call
        self.calls.setdefault((call.run_id, call.lane), deque()).append(call)

    def add_tokens(self, call: "Call", n: float, now: float) -> None:
        sec = int(now)
        if not self.tokens or self.tokens[-1][0] != sec:
            self.tokens.append((sec, {}))
            while self.tokens and self.tokens[0][0] < sec - HISTORY_SEC:
                self.tokens.popleft()
        per = self.tokens[-1][1]
        key = (call.run_id, call.lane)
        per[key] = per.get(key, 0.0) + n

    def rows(self, seconds: int, now: float | None = None) -> list[dict]:
        """One row per lane with a call in the last `seconds`: phases (one character per second, oldest first:
        '.' no call, 'p' prefill, 't' thinking, 'w' writing), output tokens per second, and the calls' tasks as
        [index of the call's first second, task]; the last second is the one filling now."""
        now = time.monotonic() if now is None else now
        end = int(now) + 1
        start = end - seconds
        tokens: dict[tuple, list[int]] = {}
        for sec, per in reversed(self.tokens):
            if sec < start:
                break
            if sec < end:
                for key, n in per.items():
                    tokens.setdefault(key, [0] * seconds)[sec - start] += round(n)
        out = []
        for key, calls in list(self.calls.items()):
            while calls and calls[0].ended is not None and calls[0].ended < now - HISTORY_SEC:
                calls.popleft()
            if not calls:
                del self.calls[key]
                continue
            phases, tasks = ["."] * seconds, []
            for c in calls:
                stop = c.ended if c.ended is not None else now
                if stop < start:
                    continue
                tasks.append({"at": max(int(c.started), start) - start, "task": c.task})
                marks = (("p", c.started, c.first_token or stop), ("t", c.first_token, c.first_content or stop),
                         ("w", c.first_content, stop))
                for mark, a, b in marks:
                    if a is None or b is None or b <= a:
                        continue
                    for sec in range(max(int(a), start), min(int(b), end - 1) + 1):
                        phases[sec - start] = mark
            if any(p != "." for p in phases):
                out.append({"run_id": key[0], "lane": key[1], "phases": "".join(phases),
                            "tokens": tokens.get(key, [0] * seconds), "tasks": tasks})
        out.sort(key=lambda r: (r["run_id"], r["lane"]))
        return out

    def speeds(self, seconds: int, now: float | None = None) -> list[dict]:
        """Calls that ended without an error in the last `seconds`, oldest first: what one user of the endpoint
        would have felt (TTFT and decode speed from the first token to the end)."""
        now = time.monotonic() if now is None else now
        out = []
        for calls in list(self.calls.values()):
            for c in calls:
                if c.ended is None or c.error or c.ended < now - seconds:
                    continue
                tok_s = c.tok_s()
                if tok_s is None:
                    continue
                out.append({"run_id": c.run_id, "ago_sec": round(now - c.ended, 1), "tok_s": tok_s,
                            "ttft_sec": round(c.ttft(), 2), "tokens": c.completion_tokens()})
        out.sort(key=lambda r: -r["ago_sec"])
        return out


@dataclass
class Call:
    call_id: str
    run_id: str
    task: str | None
    started: float
    started_at: str
    first_token: float | None = None
    first_content: float | None = None
    ended: float | None = None
    lane: int = 0                   # the timeline's lane of this call (Timeline.add_call)
    chunks: int = 0                 # streamed pieces
    prompt_chars: int = 0           # size of the request's messages and tools (JSON): the prefill estimate
    prefill_metered: float = 0.0    # prompt tokens estimated at the first token; the usage settles them
    metered: float = 0.0            # output tokens estimated from the text while streaming; the usage gives the count
    reasoning: str = ""             # tail of the reasoning text
    content: str = ""               # tail of the answer text
    reasoning_total: int = 0        # characters streamed so far (the live view sends only what is new)
    content_total: int = 0
    usage: dict | None = None
    finish_reason: str | None = None
    status: int | None = None
    error: str | None = None
    filled: str | None = None       # the model's settings the relay put into the call because it lacked them
    sent: str | None = None         # JSON: every field the call carried in the end (messages and streaming left out,
                                    # tools as their count)
    unknown: str | None = None      # JSON: the fields the agent sent that the relay does not know (KNOWN_FIELDS)
    differs: str | None = None      # JSON: the model's settings the agent sent with another value (kept, not replaced)

    @property
    def phase(self) -> str:
        if self.ended is not None:
            return "error" if self.error else "done"
        if self.first_token is None:
            return "waiting"        # prefill or queued at the endpoint
        return "thinking" if self.first_content is None else "writing"

    def ttft(self) -> float | None:
        return None if self.first_token is None else self.first_token - self.started

    def completion_tokens(self) -> int:
        return int((self.usage or {}).get("completion_tokens") or round(self.metered))

    def tok_s(self, now: float | None = None) -> float | None:
        if self.first_token is None:
            return None
        end = self.ended if self.ended is not None else (now or time.monotonic())
        span = end - self.first_token
        return round(self.completion_tokens() / span, 1) if span > 0.2 else None

    def live(self, now: float) -> dict:
        return {"call_id": self.call_id, "phase": self.phase, "elapsed_sec": round((self.ended or now) - self.started, 1),
                "ttft_sec": None if self.ttft() is None else round(self.ttft(), 2), "tokens": self.completion_tokens(),
                "tok_s": self.tok_s(now), "finish_reason": self.finish_reason, "error": self.error}

    def row(self) -> dict:
        usage = self.usage or {}
        details = usage.get("completion_tokens_details") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        return {"call_id": self.call_id, "run_id": self.run_id, "task": self.task, "started_at": self.started_at,
                "ttft_sec": None if self.ttft() is None else round(self.ttft(), 3),
                "first_content_sec": None if self.first_content is None else round(self.first_content - self.started, 3),
                "duration_sec": None if self.ended is None else round(self.ended - self.started, 3),
                "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": self.completion_tokens(),
                "reasoning_tokens": details.get("reasoning_tokens"), "cached_tokens": prompt_details.get("cached_tokens"),
                "reasoning_chars": self.reasoning_total,
                "finish_reason": self.finish_reason, "status": self.status, "error": self.error,
                "filled": self.filled, "sent": self.sent, "unknown": self.unknown, "differs": self.differs}


@dataclass
class Target:
    base_url: str
    api_key: str
    token: str
    send_rid: bool = False                                       # the endpoint takes SGLang's rid (settings)
    settings: dict = field(default_factory=dict)                 # the model's sampling settings that are set
    instructions: dict[str, str] = field(default_factory=dict)   # task -> normalized instruction
    by_conversation: dict[str, str | None] = field(default_factory=dict)  # hash of the first user message -> task
    by_session: dict[str, str] = field(default_factory=dict)     # session id -> task, once matched


class Relay:
    def __init__(self, bench):
        self.bench = bench
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(connect=20, read=900, write=60, pool=None),
                                      limits=httpx.Limits(max_connections=1024, max_keepalive_connections=256))
        self.targets: dict[str, Target] = {}
        self.inflight: dict[str, Call] = {}
        self.last: dict[tuple[str, str], Call] = {}           # (run, task) -> latest call
        self.meter = Meter()                                   # output tokens of all runs, for throughput
        self.prefill_meter = Meter()                           # prompt tokens computed (prefill), for throughput
        self.prompt_tokens_per_char: dict[str, float] = {}     # per run: request size to prompt tokens computed
        self.timeline = Timeline()                             # per agent and second: phase and tokens
        self.tokens_per_char: dict[str, float] = {}           # run -> learnt from its finished calls' usage
        self.reasoning_watch: dict[str, list[int]] = {}       # run -> [answered calls, calls with reasoning]
        self.no_reasoning: dict[str, str] = {}                # run -> why it was paused (model set to reason, none came)
        self._tasks: set[asyncio.Task] = set()

    async def aclose(self) -> None:
        await self.http.aclose()

    # ------------------------------------------------ routing a call
    async def _target(self, run_id: str) -> Target | None:
        target = self.targets.get(run_id)
        if target is None:
            run = await self.bench.store.run(run_id)
            if run is None or not run.relay_token:
                return None
            model = await self.bench.store.model(run.model_id)
            endpoint = await self.bench.store.endpoint(model.endpoint_id)
            target = self.targets[run_id] = Target(base_url=endpoint.base_url,
                                                   api_key=self.bench.store.api_key(endpoint.endpoint_id),
                                                   token=run.relay_token,
                                                   send_rid=endpoint.name in self.bench.settings.relay_rid_endpoints,
                                                   settings={k: getattr(model, k) for k in MODEL_SETTINGS
                                                             if getattr(model, k) is not None})
            target.instructions = self._instructions(run)
        return target

    def _instructions(self, run) -> dict[str, str]:
        from bench_app.benchmarks import BY_KEY
        root = Path(self.bench.settings.work_dir) / BY_KEY[run.benchmark_key].task_dir
        out = {}
        for d in root.iterdir() if root.is_dir() else []:
            f = d / "instruction.md"
            if f.is_file():
                out[d.name] = _norm(f.read_text(errors="replace"))[:20000]
        return out

    def _task(self, target: Target, request: Request, body: dict) -> str | None:
        """The task of a call: from a session id named after the trial, else from the task's instruction in the
        conversation's first user message (Aider sends no session id; terminus-2 sends a random one)."""
        session = request.headers.get("x-session-id") or body.get("session_id")
        task = task_of_session(session)
        if task:
            return task
        if session and session in target.by_session:
            return target.by_session[session]
        task = self._task_by_instruction(target, body)
        if task and session:
            target.by_session[session] = task
        return task

    @staticmethod
    def _task_by_instruction(target: Target, body: dict) -> str | None:
        first = next((m for m in body.get("messages") or [] if m.get("role") == "user"), None)
        text = first.get("content") if first else None
        if isinstance(text, list):
            text = " ".join(p.get("text", "") for p in text if isinstance(p, dict))
        if not isinstance(text, str):
            return None
        key = hashlib.sha1(text.encode()).hexdigest()
        if key not in target.by_conversation:
            norm = _norm(text)
            hits = [t for t, ins in target.instructions.items() if len(ins) > 40 and ins in norm]
            target.by_conversation[key] = max(hits, key=lambda t: len(target.instructions[t])) if hits else None
        return target.by_conversation[key]

    # ------------------------------------------------ the call
    async def handle(self, run_id: str, path: str, request: Request) -> Response:
        target = await self._target(run_id)
        if target is None:
            return JSONResponse({"error": {"message": f"no run {run_id} with a model relay"}}, status_code=404)
        auth = request.headers.get("authorization", "")
        if not secrets.compare_digest(auth.removeprefix("Bearer ").strip(), target.token):
            return JSONResponse({"error": {"message": "wrong relay token for this run"}}, status_code=401)
        url = f"{target.base_url}/{path}"
        headers = {"Authorization": f"Bearer {target.api_key}", "Content-Type": "application/json"}
        if request.method != "POST" or path.rstrip("/") != "chat/completions":
            upstream = await self.http.request(request.method, url, headers=headers, content=await request.body(),
                                               params=request.query_params)
            return Response(upstream.content, status_code=upstream.status_code,
                            media_type=upstream.headers.get("content-type"))
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": {"message": "the request body is not JSON"}}, status_code=400)
        # The model's own settings reach the engine whatever the agent sends: an agent (or its client library,
        # e.g. LiteLLM for an openai/<name> model it does not know) may drop reasoning_effort or leave out
        # temperature and top_p. Only fields the call lacks are filled; the call records which.
        unknown = {k: _short(v) for k, v in body.items() if k not in KNOWN_FIELDS}
        differs = {k: body[k] for k, v in target.settings.items() if body.get(k) is not None and body[k] != v}
        filled = [k for k, v in target.settings.items() if body.get(k) is None]
        for k in filled:
            body[k] = target.settings[k]
        client_stream = bool(body.get("stream"))
        body["stream"] = True
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        call = Call(call_id=secrets.token_hex(8), run_id=run_id, task=self._task(target, request, body),
                    started=time.monotonic(), started_at=_now(),
                    prompt_chars=len(json.dumps(body.get("messages") or [])) + len(json.dumps(body.get("tools") or [])))
        call.filled = ",".join(filled) or None
        call.sent = json.dumps({**{k: _short(v) for k, v in body.items()
                                   if k not in ("messages", "tools", "stream", "stream_options")},
                                "tools": len(body.get("tools") or [])}, sort_keys=True)
        call.unknown = json.dumps(unknown, sort_keys=True) if unknown else None
        call.differs = json.dumps(differs, sort_keys=True) if differs else None
        if target.send_rid:  # the engine's request id names run, task and call (see Settings.relay_rid_endpoints)
            body["rid"] = f"{run_id}:{call.task or '-'}:{call.call_id}"
        self.inflight[call.call_id] = call
        self.timeline.add_call(call)
        if call.task:
            self.last[(run_id, call.task)] = call
        try:
            upstream = await self.http.send(self.http.build_request("POST", url, json=body, headers=headers), stream=True)
        except httpx.HTTPError as exc:
            await self._finish(call, status=502, error=f"{type(exc).__name__}: {exc}")
            return JSONResponse({"error": {"message": f"model relay: endpoint not reachable: {exc}"}}, status_code=502)
        call.status = upstream.status_code
        if upstream.status_code >= 400 or "text/event-stream" not in upstream.headers.get("content-type", ""):
            data = await upstream.aread()
            await upstream.aclose()
            if upstream.status_code >= 400:
                await self._finish(call, status=upstream.status_code, error=data[:500].decode(errors="replace"))
            else:  # the endpoint answered without streaming: take its usage, no live text
                try:
                    whole = json.loads(data)
                    call.usage = whole.get("usage")
                    call.first_token = call.first_content = time.monotonic()
                    self._prefilled(call)
                    choice = (whole.get("choices") or [{}])[0]
                    call.finish_reason = choice.get("finish_reason")
                    text = (choice.get("message") or {}).get("content") or ""
                    call.content, call.content_total = text[-TAIL_CHARS:], len(text)
                except ValueError:
                    pass
                await self._finish(call, status=upstream.status_code)
            return Response(data, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"))
        if client_stream:
            return StreamingResponse(self._pass_through(call, upstream), media_type="text/event-stream")
        return await self._assemble(call, upstream, request)

    def _take(self, call: Call, chunk: dict, acc: dict | None) -> None:
        """One streamed chunk: timing, live text, usage; acc collects the whole answer when the agent wants it."""
        if problem := chunk.get("error"):
            # An endpoint that opened the stream before it knew the outcome can only report a failure inside it.
            problem = problem if isinstance(problem, dict) else {"message": str(problem)}
            code = problem.get("code")
            call.status = code if isinstance(code, int) and 400 <= code < 600 else 503
            call.error = f"{code or problem.get('type') or 'error'}: {problem.get('message')}"[:500]
        if chunk.get("usage"):
            call.usage = chunk["usage"]
        if acc is not None:
            for k in ("id", "model", "created", "system_fingerprint"):
                if chunk.get(k) is not None:
                    acc.setdefault(k, chunk[k])
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            content = delta.get("content")
            tool_calls = delta.get("tool_calls")
            now = time.monotonic()
            if reasoning or content or tool_calls:
                call.chunks += 1
                if call.first_token is None:
                    call.first_token = now
                    self._prefilled(call)
                chars = len(reasoning or "") + len(content or "") + sum(
                    len((t.get("function") or {}).get("arguments") or "") + len((t.get("function") or {}).get("name") or "")
                    for t in tool_calls or [])
                est = max(chars, 1) * self.tokens_per_char.get(call.run_id, TOKENS_PER_CHAR)
                call.metered += est
                self.meter.add(call.run_id, est, now)
                self.timeline.add_tokens(call, est, now)
            if reasoning:
                call.reasoning = (call.reasoning + reasoning)[-TAIL_CHARS:]
                call.reasoning_total += len(reasoning)
            if content or tool_calls:
                if call.first_content is None:
                    call.first_content = now
                text = (content or "") + "".join((t.get("function") or {}).get("arguments") or ""
                                                 for t in tool_calls or [])
                call.content = (call.content + text)[-TAIL_CHARS:]
                call.content_total += len(text)
            if choice.get("finish_reason"):
                call.finish_reason = choice["finish_reason"]
            if acc is not None:
                slot = acc.setdefault("choices", {}).setdefault(choice.get("index", 0), {
                    "role": "assistant", "content": [], "reasoning": [], "tool_calls": {}, "finish_reason": None})
                if delta.get("role"):
                    slot["role"] = delta["role"]
                if content:
                    slot["content"].append(content)
                if reasoning:
                    slot["reasoning"].append(reasoning)
                for t in tool_calls or []:
                    tc = slot["tool_calls"].setdefault(t.get("index", 0), {"id": None, "type": "function",
                                                                          "function": {"name": "", "arguments": ""}})
                    if t.get("id"):
                        tc["id"] = t["id"]
                    fn = t.get("function") or {}
                    tc["function"]["name"] += fn.get("name") or ""
                    tc["function"]["arguments"] += fn.get("arguments") or ""
                if choice.get("finish_reason"):
                    slot["finish_reason"] = choice["finish_reason"]

    @staticmethod
    def _unanswered(call: Call) -> None:
        """A stream that ended without text, tool call and finish reason is a failure, not an empty answer."""
        if not call.error and not call.chunks and call.finish_reason is None:
            call.status, call.error = 503, "the stream ended without an answer"

    @staticmethod
    def _chunks(line: str):
        if not line.startswith("data:"):
            return None
        data = line[5:].strip()
        if not data or data == "[DONE]":
            return None
        try:
            return json.loads(data)
        except ValueError:
            return None

    async def _pass_through(self, call: Call, upstream: httpx.Response):
        error = None
        try:
            async for line in upstream.aiter_lines():
                if (chunk := self._chunks(line)) is not None:
                    self._take(call, chunk, None)
                yield line + "\n"
            self._unanswered(call)
        except httpx.HTTPError as exc:
            error = f"stream broke: {type(exc).__name__}: {exc}"
        except asyncio.CancelledError:
            error = "the agent closed the connection"
            raise
        finally:
            await upstream.aclose()
            await self._finish(call, error=error)

    async def _assemble(self, call: Call, upstream: httpx.Response, request: Request) -> Response:
        acc: dict = {}
        error, checked = None, time.monotonic()
        try:
            async for line in upstream.aiter_lines():
                if (chunk := self._chunks(line)) is not None:
                    self._take(call, chunk, acc)
                if time.monotonic() - checked > DISCONNECT_CHECK_SEC:
                    checked = time.monotonic()
                    if await request.is_disconnected():  # the agent gave up (its timeout): stop the generation too
                        error = "the agent closed the connection"
                        break
            else:
                self._unanswered(call)
        except httpx.HTTPError as exc:
            error = f"stream broke: {type(exc).__name__}: {exc}"
        finally:
            await upstream.aclose()
        await self._finish(call, error=error)
        if error:
            return JSONResponse({"error": {"message": f"model relay: {error}"}}, status_code=502)
        if call.error:  # an error status, so that the agent tries again as it does for any failed call
            return JSONResponse({"error": {"message": call.error}}, status_code=call.status)
        choices = []
        for index, slot in sorted((acc.get("choices") or {0: {"role": "assistant", "content": [], "reasoning": [],
                                                              "tool_calls": {}, "finish_reason": "stop"}}).items()):
            message: dict = {"role": slot["role"], "content": "".join(slot["content"]) or None}
            if slot["reasoning"]:
                message["reasoning_content"] = "".join(slot["reasoning"])
            if slot["tool_calls"]:
                message["tool_calls"] = [tc for _, tc in sorted(slot["tool_calls"].items())]
            choices.append({"index": index, "message": message, "finish_reason": slot["finish_reason"]})
        whole = {"id": acc.get("id") or f"relay-{call.call_id}", "object": "chat.completion",
                 "created": acc.get("created") or int(time.time()), "model": acc.get("model"), "choices": choices,
                 "usage": call.usage}
        if acc.get("system_fingerprint"):
            whole["system_fingerprint"] = acc["system_fingerprint"]
        return JSONResponse(whole)

    def _prefilled(self, call: Call) -> None:
        """The first token: the prompt is processed. Its tokens, estimated from the request's size, go over the
        time the call waited (queue and prefill), as the endpoint's prefill throughput."""
        call.prefill_metered = call.prompt_chars * self.prompt_tokens_per_char.get(call.run_id, PROMPT_TOKENS_PER_CHAR)
        self.prefill_meter.add_span(call.run_id, call.prefill_metered, call.started, call.first_token)

    def _settle_prefill(self, call: Call) -> None:
        """The usage: prompt tokens minus those the endpoint took from its prefix cache (when it says so)."""
        usage = call.usage or {}
        prompt = usage.get("prompt_tokens")
        if not prompt or call.first_token is None:
            return
        computed = prompt - ((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        self.prefill_meter.add_span(call.run_id, computed - call.prefill_metered, call.started, call.first_token)
        if call.prompt_chars >= 1000:
            ratio = computed / call.prompt_chars
            old = self.prompt_tokens_per_char.get(call.run_id)
            self.prompt_tokens_per_char[call.run_id] = ratio if old is None else 0.8 * old + 0.2 * ratio

    async def _finish(self, call: Call, status: int | None = None, error: str | None = None) -> None:
        call.ended = time.monotonic()
        if status is not None:
            call.status = status
        call.error = error or call.error
        self.inflight.pop(call.call_id, None)
        self._settle_prefill(call)
        counted = (call.usage or {}).get("completion_tokens") or 0
        if counted:
            self.meter.add(call.run_id, counted - call.metered)  # settle the estimate with the endpoint's count
            chars = call.reasoning_total + call.content_total
            if chars >= 200:  # learn the run's ratio, so the next calls' live figure is closer
                ratio = counted / chars
                old = self.tokens_per_char.get(call.run_id)
                self.tokens_per_char[call.run_id] = ratio if old is None else 0.8 * old + 0.2 * ratio
        try:
            await self.bench.store.add_llm_call(call.row())
        except Exception:  # the numbers are a view; a failed write must not fail the agent's call
            log.exception("could not store model call %s", call.call_id)
        self._watch_reasoning(call)

    def _watch_reasoning(self, call: Call) -> None:
        """A model set to reason whose first answered calls carry no reasoning runs with the wrong setup (the
        setting got lost on the way, or the engine ignores it): pause the run at once rather than spend a night."""
        target = self.targets.get(call.run_id)
        if (target is None or "reasoning_effort" not in target.settings or call.error
                or call.run_id in self.no_reasoning or not call.completion_tokens()):
            return
        watch = self.reasoning_watch.setdefault(call.run_id, [0, 0])
        if watch[1]:
            return  # reasoning seen: the setup works
        watch[0] += 1
        reasoned = call.reasoning_total > 0 or ((call.usage or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
        if reasoned:
            watch[1] += 1
            return
        if watch[0] >= REASONING_CHECK_CALLS:
            why = (f"the model is set to reasoning_effort {target.settings['reasoning_effort']}, but its first "
                   f"{watch[0]} answered calls carried no reasoning: the run was paused. Check the endpoint with "
                   "check_model; resume_run if the model does not reason by design")
            self.no_reasoning[call.run_id] = why
            log.warning("run %s: %s", call.run_id, why)
            task = asyncio.create_task(self._pause(call.run_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _pause(self, run_id: str) -> None:
        try:
            await self.bench.pause(run_id)
        except Exception:
            log.exception("could not pause run %s", run_id)

    # ------------------------------------------------ what the views read
    def throughput(self, run_id: str) -> float:
        return self.meter.rate(THROUGHPUT_WINDOW, run_id)

    def overall(self, history_seconds: int = 0, timeline_seconds: int = 0, calls_seconds: int = 0) -> dict:
        """All runs: tokens per second now (3 s) and smoothed (10 s), calls in flight, per run, and a history."""
        now = time.monotonic()
        inflight = list(self.inflight.values())
        per_run = self.meter.runs(THROUGHPUT_WINDOW, now)
        for c in inflight:
            per_run.setdefault(c.run_id, 0.0)
        hist = self.meter.history(HISTORY_SEC, now)
        prefill = [round(v) for v in self.prefill_meter.history(HISTORY_SEC, now)]
        return {"tok_s": self.meter.rate(NOW_WINDOW, None, now),
                "tok_s_10s": self.meter.rate(THROUGHPUT_WINDOW, None, now),
                "peak_tok_s": max(hist), "tokens_last_min": round(sum(hist[-60:])),
                "prefill_tok_s": self.prefill_meter.rate(THROUGHPUT_WINDOW, None, now),
                "prefill_peak_tok_s": max(prefill), "prefill_history": prefill[-history_seconds:] if history_seconds else [],
                "in_flight": len(inflight), "thinking": sum(c.phase == "thinking" for c in inflight),
                "writing": sum(c.phase == "writing" for c in inflight),
                "waiting": sum(c.phase == "waiting" for c in inflight),
                "runs": {r: {"tok_s": v, "in_flight": sum(c.run_id == r for c in inflight)}
                         for r, v in per_run.items()},
                "history": hist[-history_seconds:] if history_seconds else [],
                "timeline": self.timeline.rows(timeline_seconds, now) if timeline_seconds else [],
                "per_request": self.timeline.speeds(PER_REQUEST_SEC, now),
                "calls": self.timeline.speeds(calls_seconds, now) if calls_seconds else []}

    def live(self, run_id: str) -> dict:
        """Calls in flight, output tokens per second over the last seconds, and the latest call per task."""
        now = time.monotonic()
        inflight = [c for c in self.inflight.values() if c.run_id == run_id]
        tasks = {}
        for (run, task), call in self.last.items():
            if run == run_id:
                tasks[task] = {**call.live(now), "call": call}
        return {"in_flight": len(inflight), "thinking": sum(c.phase == "thinking" for c in inflight),
                "waiting": sum(c.phase == "waiting" for c in inflight), "tok_s": self.throughput(run_id),
                "tasks": tasks}


@router.api_route("/relay/{run_id}/v1/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def relay_route(run_id: str, path: str, request: Request) -> Response:
    return await request.app.state.relay.handle(run_id, path, request)
