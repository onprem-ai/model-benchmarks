"""Live view: the terminals of a run's running tasks, streamed to the browser over a WebSocket.

From harbor-bench-live (onprem-ai/harbor-bench-api, branch harbor-bench-live). Every interval it asks
Harbor which tasks of the run are running, finds their containers, checks the size of the agent's terminal
file (stat, cheap) and reads only the new bytes of the ones that grew; all changes of one cycle go out as
one message. Reading happens with `docker exec`, so Harbor itself is not changed.

Only terminus-2 writes a terminal file (/logs/agent/terminus_2.pane); other agents show their phase only.
"""
import asyncio
import json
import logging
import re
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from bench_app.harbor import HarborError

log = logging.getLogger(__name__)
router = APIRouter()

PANE = "/logs/agent/terminus_2.pane"
TRAJECTORY = "/logs/agent/trajectory.json"
FIRST_READ_BYTES = 6000
EXEC_TIMEOUT_SEC = 8


async def _run(*args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=EXEC_TIMEOUT_SEC)
    except TimeoutError:
        proc.kill()
        return 124, "", f"timed out after {EXEC_TIMEOUT_SEC} s"
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def _exec(container: str, command: str) -> str | None:
    code, out, _ = await _run("docker", "exec", container, "sh", "-c", command)
    return out if code == 0 else None


def compose_project(trial: str) -> str:
    """The compose project Harbor runs a trial in (its _sanitize_docker_compose_project_name): lowercase."""
    name = f"{trial}__env".lower()
    if not re.match(r"^[a-z0-9]", name):
        name = "0" + name
    return re.sub(r"[^a-z0-9_-]", "-", name)


async def _containers() -> dict[str, str]:
    """Running task containers: compose project -> name of its main container (where the agent works)."""
    fmt = '{{.Names}}\t{{.Label "com.docker.compose.project"}}'
    code, out, err = await _run("docker", "ps", "--filter", "label=com.docker.compose.service=main", "--format", fmt)
    if code != 0:
        raise RuntimeError(f"docker ps failed ({code}): {err.strip()[:300]}")
    found = {}
    for line in out.splitlines():
        name, _, project = line.partition("\t")
        if project:
            found[project] = name
    return found


def _summary(trajectory_text: str) -> dict | None:
    try:
        steps = json.loads(trajectory_text).get("steps") or []
    except ValueError:
        return None
    if not steps:
        return None
    last = steps[-1]
    message = (last.get("message") or "").strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    text = message
    if message.startswith("{"):
        try:
            parsed = json.loads(message)
            text = parsed.get("analysis") or parsed.get("plan") or message
        except ValueError:
            pass
    return {"step": last.get("step_id", len(steps)), "source": last.get("source", ""), "summary": text[:300]}


class Viewer:
    """One browser connection: its own read positions, so every viewer gets the full picture."""

    def __init__(self, task: str | None = None):
        self.task = task  # only this task (a viewer of one terminal)
        self.first_read = FIRST_READ_BYTES * 4 if task else FIRST_READ_BYTES
        self.pane_size: dict[str, int] = {}
        self.trajectory_mtime: dict[str, int] = {}
        self.model_sent: dict[str, tuple[str, int, int]] = {}  # task -> (call, reasoning sent, content sent)

    def model_updates(self, live: dict) -> tuple[dict, dict]:
        """The run's model figures, and per task its latest call with only the text this viewer has not seen."""
        per_task = {}
        for task, info in live["tasks"].items():
            if self.task is not None and task != self.task:
                continue
            call = info["call"]
            sent_call, sent_r, sent_c = self.model_sent.get(task, ("", 0, 0))
            out = {k: v for k, v in info.items() if k != "call"}
            if sent_call != call.call_id:
                out["reset"] = True
                sent_r = max(0, call.reasoning_total - len(call.reasoning))
                sent_c = max(0, call.content_total - len(call.content))
            new_r, new_c = call.reasoning_total - sent_r, call.content_total - sent_c
            if new_r:
                out["reasoning"] = call.reasoning[-new_r:] if new_r <= len(call.reasoning) else call.reasoning
            if new_c:
                out["content"] = call.content[-new_c:] if new_c <= len(call.content) else call.content
            self.model_sent[task] = (call.call_id, call.reasoning_total, call.content_total)
            per_task[task] = out
        figures = {k: live[k] for k in ("in_flight", "thinking", "waiting", "tok_s")}
        return figures, per_task

    async def tick(self, harbor, job_id: str) -> dict:
        rollouts = await harbor.rollouts(job_id)
        running = [r for r in rollouts if r["state"] in ("running", "cancelling")
                   and (self.task is None or r["task"]["name"] == self.task)]
        containers = await _containers()
        tiles, fetch = [], []
        for r in running:
            trial = r["name"]
            container = containers.get(compose_project(trial))
            tiles.append({"task": r["task"]["name"], "trial": trial, "phase": r.get("phase"),
                          "startedAt": r.get("started_at"), "container": container})
            if container:
                fetch.append((r["task"]["name"], container))

        async def read(task: str, container: str) -> dict | None:
            stat = await _exec(container, f"stat -c '%s %Y' {PANE} {TRAJECTORY} 2>/dev/null; true")
            sizes = [line.split() for line in (stat or "").splitlines() if line.strip()]
            pane_size = int(sizes[0][0]) if sizes else 0
            traj_mtime = int(sizes[1][1]) if len(sizes) > 1 else 0
            update: dict = {"task": task}
            seen = self.pane_size.get(container)
            if pane_size and (seen is None or pane_size > seen):
                start = 0 if seen is None else seen
                command = (f"tail -c {self.first_read} {PANE}" if seen is None
                           else f"tail -c +{start + 1} {PANE}")
                chunk = await _exec(container, command)
                if chunk:
                    update["pane"] = chunk
                    update["reset"] = seen is None
                self.pane_size[container] = pane_size
            if traj_mtime and traj_mtime > self.trajectory_mtime.get(container, 0):
                self.trajectory_mtime[container] = traj_mtime
                text = await _exec(container, f"cat {TRAJECTORY}")
                if text and (summary := _summary(text)):
                    update["trajectory"] = summary
            return update if len(update) > 1 else None

        updates = [u for u in await asyncio.gather(*(read(t, c) for t, c in fetch)) if u]
        return {"type": "tick", "tiles": tiles, "updates": updates}


@router.websocket("/api/runs/{run_id}/live")
async def live(ws: WebSocket, run_id: str):
    state = ws.app.state
    run = await state.store.run(run_id)
    await ws.accept()
    if run is None:
        await ws.send_text(json.dumps({"type": "error", "message": f"run {run_id} does not exist"}))
        await ws.close()
        return
    viewer, last_error = Viewer(ws.query_params.get("task") or None), None
    try:
        while True:
            try:
                message = await viewer.tick(state.harbor, run.harbor_job_id)
                if run.relay_token:
                    message["llm"], message["model"] = viewer.model_updates(state.relay.live(run.run_id))
                await ws.send_text(json.dumps(message))
                last_error = None
                await asyncio.sleep(state.settings.stream_interval_sec)
            except (HarborError, RuntimeError) as exc:
                message = str(exc)
                if message != last_error:  # say it once per streak, not every cycle
                    log.warning("live view of run %s: %s", run_id, message)
                    await ws.send_text(json.dumps({"type": "error", "message": message}))
                last_error = message
                await asyncio.sleep(3)
    except WebSocketDisconnect:
        return


THROUGHPUT_TICK_SEC = 0.25
TIMELINE_SEC = 300          # the throughput page's per-agent timeline: the last five minutes, sent once a second


@router.websocket("/api/throughput/live")
async def throughput_live(ws: WebSocket):
    """All runs' output tokens per second, four times a second. The first message carries ten minutes of history
    (one value per second); later ones carry `second`, the value of the second that has just closed. Once a second
    a message also carries `timeline`: per agent the last five minutes (see relay.Timeline), and `calls`: the calls
    that ended in that time as [seconds ago, decode tok/s, TTFT, tokens]."""
    bench = ws.app.state.bench
    await ws.accept()
    last_second, failing = None, False
    try:
        while True:
            first = last_second is None
            second = int(time.monotonic())
            new_second = first or second != last_second  # the timeline and the history point: once a second
            try:
                t = await bench.throughput(history_seconds=600 if first or new_second else 1,
                                           timeline_seconds=TIMELINE_SEC if new_second else 0,
                                           calls_seconds=TIMELINE_SEC if new_second else 0)
            except Exception:  # one bad tick must not close the page's stream: log it once, try again
                if not failing:
                    log.exception("throughput stream: a tick failed")
                failing = True
                await asyncio.sleep(1)
                continue
            failing = False
            message = {"type": "throughput", **t.model_dump(exclude={"history", "changed", "timeline", "calls", "prefill_history"})}
            if new_second:
                message["timeline"] = [r.model_dump() for r in t.timeline]
                message["prefill_history"] = t.prefill_history  # whole: a call's prefill is settled afterwards
                message["calls"] = [[c.ago_sec, c.tok_s, c.ttft_sec, c.tokens] for c in t.calls]  # compact
                if first:
                    message["history"] = t.history
                else:
                    message["second"] = t.history[-1]
            last_second = second
            await ws.send_text(json.dumps(message))
            await asyncio.sleep(THROUGHPUT_TICK_SEC)
    except WebSocketDisconnect:
        return
