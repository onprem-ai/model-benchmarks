"""The app's own records: endpoints, models and runs, in SQLite. Endpoint keys live in files, never in a row.

A run is one Harbor job of one benchmark for one model; Harbor holds the job's tasks and results, the run
row holds which model and benchmark it was for, and the last state the app saw (so the index shows the
outcome while harbor serve is down).
"""
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
from pydantic import BaseModel, Field, computed_field

SCHEMA = """
CREATE TABLE IF NOT EXISTS endpoints (
    endpoint_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS models (
    model_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    endpoint_id TEXT NOT NULL REFERENCES endpoints(endpoint_id),
    served_model_name TEXT NOT NULL,
    temperature REAL,
    top_p REAL,
    reasoning_effort TEXT,
    context_tokens INTEGER NOT NULL CHECK (context_tokens > 0),
    card TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES models(model_id),
    benchmark_key TEXT NOT NULL,
    agent TEXT NOT NULL,
    harbor_job_id TEXT NOT NULL UNIQUE,
    n_tasks INTEGER NOT NULL,
    state TEXT NOT NULL,
    n_finished INTEGER NOT NULL DEFAULT 0,
    n_errors INTEGER NOT NULL DEFAULT 0,
    score REAL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    task TEXT,
    started_at TEXT NOT NULL,
    ttft_sec REAL,
    first_content_sec REAL,
    duration_sec REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    reasoning_tokens INTEGER,
    cached_tokens INTEGER,
    finish_reason TEXT,
    status INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS llm_calls_run ON llm_calls(run_id, task);
CREATE TABLE IF NOT EXISTS index_runs (
    index_run_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES models(model_id),
    benchmarks TEXT NOT NULL,
    concurrency INTEGER NOT NULL,
    task_limit INTEGER,
    state TEXT NOT NULL,
    skipped TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    finished_at TEXT
);
"""
# columns added after the first release: (table, column, type)
MIGRATIONS = [("runs", "relay_token", "TEXT"), ("runs", "index_run_id", "TEXT"),
              ("runs", "n_benchmark_tasks", "INTEGER"), ("runs", "n_timeouts", "INTEGER NOT NULL DEFAULT 0"),
              ("llm_calls", "filled", "TEXT"),
              ("llm_calls", "sent", "TEXT"),
              ("llm_calls", "unknown", "TEXT"),
              ("llm_calls", "differs", "TEXT"),
              ("llm_calls", "reasoning_chars", "INTEGER")]

# Harbor's error type when the agent ran out of its time: the model's result (scored 0), not a broken setup
TIMEOUT_TYPES = frozenset({"AgentTimeoutError"})


def is_error(error_type: str | None) -> bool:
    """An error proper: something broke and no answer was judged. A timeout is not one."""
    return bool(error_type) and error_type not in TIMEOUT_TYPES


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


class Endpoint(BaseModel):
    endpoint_id: str
    name: str
    base_url: str = Field(description="OpenAI-compatible base URL ending in /v1")
    created_at: str


class Model(BaseModel):
    model_id: str
    name: str = Field(description="the name the index shows, e.g. qwen3.8-flash-next on node A")
    endpoint_id: str
    served_model_name: str = Field(description="the model name the endpoint expects in requests")
    temperature: float | None = None
    top_p: float | None = None
    reasoning_effort: str | None = None
    context_tokens: int = Field(gt=0)
    card: str | None = Field(default=None, description="deploy profile path in the catalog; result files need one")
    created_at: str


def run_outcome(state: str, finished: int, errors: int) -> str | None:
    """How an ended run went: failed (every finished task ended in an error: no result), errors (some did) or
    ok. None while it runs."""
    if state not in ("finished", "cancelled"):
        return None
    if finished and errors >= finished:
        return "failed"
    return "errors" if errors else "ok"


class Run(BaseModel):
    run_id: str
    model_id: str
    benchmark_key: str
    agent: str
    harbor_job_id: str
    n_tasks: int
    state: str = Field(description="Harbor's job state as last seen: queued, running, paused, finished, cancelled")
    n_finished: int
    n_errors: int = Field(description="finished tasks that ended in an error (not counting timeouts)")
    n_timeouts: int = Field(default=0, description="finished tasks whose agent ran out of time: scored 0, not errors")
    score: float | None = Field(description="sum of the rewards over all tasks of the benchmark; a task without a reward counts 0")
    created_at: str
    finished_at: str | None
    index_run_id: str | None = Field(default=None, description="the index run this run belongs to, if any")
    n_benchmark_tasks: int | None = Field(default=None, description="tasks of the whole benchmark")
    # what the run's agents use as API key for the app's model relay; never returned
    relay_token: str | None = Field(default=None, exclude=True)

    @computed_field(description="the run covers only part of the benchmark (limit or tasks): a test run, whose score "
                                "is not an index result")
    @property
    def partial(self) -> bool:
        return self.n_benchmark_tasks is not None and self.n_tasks < self.n_benchmark_tasks

    @computed_field(description="an ended run: ok, errors (some tasks ended in an error) or failed (every finished "
                                "task did: the score is no result); none while it runs")
    @property
    def outcome(self) -> str | None:
        return run_outcome(self.state, self.n_finished, self.n_errors)


class IndexRun(BaseModel):
    index_run_id: str
    model_id: str
    benchmarks: list[str] = Field(description="benchmark keys in the order they run")
    concurrency: int
    task_limit: int | None = Field(description="only the first N tasks of each benchmark (a test of the whole index)")
    state: str = Field(description="running, finished or cancelled")
    skipped: dict[str, str] = Field(description="benchmark key: why it did not run")
    created_at: str
    finished_at: str | None


# A call thought: the endpoint counted reasoning tokens, or reasoning text streamed (engines such as SGLang with
# DeepSeek V4.1 send reasoning_content but count no reasoning tokens). Calls stored before reasoning_chars existed:
# the first token came before the first answer text.
THOUGHT = ("(COALESCE(reasoning_tokens, 0) > 0 OR COALESCE(reasoning_chars, 0) > 0 OR (reasoning_chars IS NULL "
           "AND first_content_sec > ttft_sec))")


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.keys_dir = data_dir / "keys"
        self.db_path = data_dir / "bench-app.sqlite"

    async def open(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.keys_dir.mkdir(mode=0o700, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            # WAL: readers never wait for a writer, and a commit needs one sync instead of several (the relay
            # writes a row per model call; on a busy ZFS pool the default journal took seconds per write)
            await db.execute("PRAGMA journal_mode = WAL")
            await db.executescript(SCHEMA)
            for table, column, kind in MIGRATIONS:
                columns = [r[1] for r in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()]
                if column not in columns:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            await db.commit()

    @staticmethod
    async def _tune(db: aiosqlite.Connection) -> None:
        await db.execute("PRAGMA busy_timeout = 10000")
        await db.execute("PRAGMA synchronous = NORMAL")  # with WAL: durable except the last commits on power loss

    async def _rows(self, query: str, params: tuple = ()) -> list[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            await self._tune(db)
            db.row_factory = aiosqlite.Row
            return [dict(r) for r in await (await db.execute(query, params)).fetchall()]

    async def _write(self, query: str, params: tuple) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await self._tune(db)
            await db.execute("PRAGMA foreign_keys = ON")
            await db.execute(query, params)
            await db.commit()

    # endpoints
    def _key_file(self, endpoint_id: str) -> Path:
        return self.keys_dir / f"{endpoint_id}.key"

    async def add_endpoint(self, name: str, base_url: str, api_key: str) -> Endpoint:
        endpoint = Endpoint(endpoint_id=new_id("ep"), name=name, base_url=base_url.rstrip("/"), created_at=now())
        self._write_key(endpoint.endpoint_id, api_key)
        await self._write("INSERT INTO endpoints VALUES (?, ?, ?, ?)",
                          (endpoint.endpoint_id, endpoint.name, endpoint.base_url, endpoint.created_at))
        return endpoint

    async def endpoints(self) -> list[Endpoint]:
        return [Endpoint(**r) for r in await self._rows("SELECT * FROM endpoints ORDER BY name")]

    async def endpoint(self, endpoint_id: str) -> Endpoint | None:
        rows = await self._rows("SELECT * FROM endpoints WHERE endpoint_id = ?", (endpoint_id,))
        return Endpoint(**rows[0]) if rows else None

    async def set_base_url(self, endpoint_id: str, base_url: str) -> None:
        await self._write("UPDATE endpoints SET base_url = ? WHERE endpoint_id = ?", (base_url, endpoint_id))

    async def update_endpoint(self, endpoint_id: str, *, name: str, base_url: str, api_key: str | None) -> None:
        if api_key is not None:
            self._write_key(endpoint_id, api_key)
        await self._write("UPDATE endpoints SET name = ?, base_url = ? WHERE endpoint_id = ?",
                          (name, base_url.rstrip("/"), endpoint_id))

    def _write_key(self, endpoint_id: str, api_key: str) -> None:
        fd = os.open(self._key_file(endpoint_id), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(api_key)

    async def remove_model(self, model_id: str) -> None:
        await self._write("DELETE FROM models WHERE model_id = ?", (model_id,))

    async def remove_endpoint(self, endpoint_id: str) -> None:
        await self._write("DELETE FROM endpoints WHERE endpoint_id = ?", (endpoint_id,))
        self._key_file(endpoint_id).unlink(missing_ok=True)

    def api_key(self, endpoint_id: str) -> str:
        return self._key_file(endpoint_id).read_text().strip()

    # models
    async def add_model(self, **fields) -> Model:
        model = Model(model_id=new_id("m"), created_at=now(), **fields)
        await self._write(
            "INSERT INTO models VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (model.model_id, model.name, model.endpoint_id, model.served_model_name, model.temperature, model.top_p,
             model.reasoning_effort, model.context_tokens, model.card, model.created_at))
        return model

    async def update_model(self, model: Model) -> None:
        await self._write(
            "UPDATE models SET name = ?, endpoint_id = ?, served_model_name = ?, temperature = ?, top_p = ?, "
            "reasoning_effort = ?, context_tokens = ?, card = ? WHERE model_id = ?",
            (model.name, model.endpoint_id, model.served_model_name, model.temperature, model.top_p,
             model.reasoning_effort, model.context_tokens, model.card, model.model_id))

    async def models(self) -> list[Model]:
        return [Model(**r) for r in await self._rows("SELECT * FROM models ORDER BY name")]

    async def model(self, model_id: str) -> Model | None:
        rows = await self._rows("SELECT * FROM models WHERE model_id = ?", (model_id,))
        return Model(**rows[0]) if rows else None

    # runs
    async def add_run(self, run: Run) -> None:
        fields = {**run.model_dump(exclude={"partial", "outcome"}), "relay_token": run.relay_token}
        await self._write(f"INSERT INTO runs ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                          tuple(fields.values()))

    # index runs: one benchmark after the other for one model
    async def add_index_run(self, ir: IndexRun) -> None:
        await self._write("INSERT INTO index_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (ir.index_run_id, ir.model_id, json.dumps(ir.benchmarks), ir.concurrency, ir.task_limit,
                           ir.state, json.dumps(ir.skipped), ir.created_at, ir.finished_at))

    async def index_runs(self) -> list[IndexRun]:
        rows = await self._rows("SELECT * FROM index_runs ORDER BY created_at DESC")
        return [IndexRun(**{**r, "benchmarks": json.loads(r["benchmarks"]), "skipped": json.loads(r["skipped"])})
                for r in rows]

    async def set_benchmark_tasks(self, run_id: str, n: int) -> None:
        await self._write("UPDATE runs SET n_benchmark_tasks = ? WHERE run_id = ?", (n, run_id))

    async def update_index_run(self, ir: IndexRun) -> None:
        await self._write("UPDATE index_runs SET state = ?, skipped = ?, finished_at = ? WHERE index_run_id = ?",
                          (ir.state, json.dumps(ir.skipped), ir.finished_at, ir.index_run_id))

    async def runs_of_index_run(self, index_run_id: str) -> list[Run]:
        rows = await self._rows("SELECT * FROM runs WHERE index_run_id = ? ORDER BY created_at", (index_run_id,))
        return [Run(**r) for r in rows]

    # model calls through the relay
    async def add_llm_call(self, row: dict) -> None:
        await self._write(f"INSERT INTO llm_calls ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                          tuple(row.values()))

    async def calls_by_run(self) -> dict[str, tuple[int, int, int]]:
        """run_id -> (calls, calls that thought, calls with unexpected fields) of the relay's recorded calls."""
        rows = await self._rows("SELECT run_id, COUNT(*) AS calls, SUM(CASE WHEN " + THOUGHT + " THEN 1 ELSE 0 END) "
                                "AS thought, SUM(CASE WHEN unknown IS NOT NULL OR differs IS NOT NULL THEN 1 ELSE 0 END) "
                                "AS odd FROM llm_calls GROUP BY run_id", ())
        return {r["run_id"]: (r["calls"], r["thought"] or 0, r["odd"] or 0) for r in rows}

    async def llm_calls(self, run_id: str, task: str | None = None) -> list[dict]:
        if task is None:
            return await self._rows("SELECT * FROM llm_calls WHERE run_id = ? ORDER BY started_at", (run_id,))
        return await self._rows("SELECT * FROM llm_calls WHERE run_id = ? AND task = ? ORDER BY started_at",
                                (run_id, task))

    async def runs(self, model_id: str | None = None) -> list[Run]:
        if model_id is None:
            rows = await self._rows("SELECT * FROM runs ORDER BY created_at DESC")
        else:
            rows = await self._rows("SELECT * FROM runs WHERE model_id = ? ORDER BY created_at DESC", (model_id,))
        return [Run(**r) for r in rows]

    async def run(self, run_id: str) -> Run | None:
        rows = await self._rows("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return Run(**rows[0]) if rows else None

    async def update_run(self, run_id: str, *, state: str, n_finished: int, n_errors: int, n_timeouts: int,
                         score: float | None, finished_at: str | None) -> None:
        await self._write(
            "UPDATE runs SET state = ?, n_finished = ?, n_errors = ?, n_timeouts = ?, score = ?, finished_at = ? "
            "WHERE run_id = ?", (state, n_finished, n_errors, n_timeouts, score, finished_at, run_id))
