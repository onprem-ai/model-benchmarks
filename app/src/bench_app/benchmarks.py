"""The benchmarks of the accuracy index and the Harbor job configuration of one run.

Every benchmark is a prepared Harbor task set on the host (accuracy/office/scripts/prepare.sh,
accuracy/host/prepare_datasets.sh) plus the agent that runs it, as accuracy/host/run_job.sh runs it from
the command line. The job configuration below is what `harbor job init` writes for the same flags.
"""
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from bench_app.config import Settings

AgentKind = Literal["terminus-2", "mini-swe-agent", "aider", "oracle", "nop"]
MAX_OUTPUT_TOKENS = 32768


class Benchmark(BaseModel):
    id: str = Field(description="the benchmark id of the result file, e.g. officebench100/1.0.0")
    key: str = Field(description="short name used in URLs")
    suite: Literal["coding", "office", "cyber"]
    title: str
    task_dir: str = Field(description="task set directory, relative to ACB_WORK_DIR")
    task_list: str | None = Field(default=None, description="task ids, relative to the repo's accuracy/; none: every task in task_dir")
    agent: AgentKind
    note: str | None = Field(default=None, description="a known limitation of running it here")
    needs_arch: str | None = Field(default=None, description="the docker host architecture its task images exist for")


BENCHMARKS: list[Benchmark] = [
    Benchmark(id="terminal-bench-subset40/2.0", key="tb", suite="coding", title="Terminal-Bench 2.0 (40)",
              task_dir="datasets/terminal-bench", task_list="tasks/terminal-bench-subset40.txt", agent="terminus-2"),
    Benchmark(id="swe-bench-polyglot60/1.0", key="swep", suite="coding", title="SWE-bench polyglot (60)", needs_arch="x86_64",
              task_dir="datasets/swe-polyglot60", task_list="tasks/swe-bench-polyglot60-ids.txt", agent="mini-swe-agent"),
    Benchmark(id="aider-polyglot/1.0", key="aider", suite="coding", title="Aider Polyglot (225)",
              task_dir="datasets/aider-polyglot", agent="aider",
              note="Aider gets the model's sampling through the extra_params option of our Harbor fork (the "
                   "command line run uses aider_settings_agent.py), plus a 32768 token output limit"),
    Benchmark(id="spreadsheetbench-verified150/1.0.0", key="ssb", suite="office", title="SpreadsheetBench (150)",
              task_dir="office/spreadsheetbench-verified150", agent="terminus-2"),
    Benchmark(id="officebench100/1.0.0", key="ob", suite="office", title="OfficeBench (100)",
              task_dir="office/officebench100", agent="terminus-2"),
    Benchmark(id="legalbench-rag100/1.0.0", key="lbr", suite="office", title="LegalBench-RAG (100)",
              task_dir="office/legalbench-rag100", agent="terminus-2"),
    Benchmark(id="officeqa-pro133/1.0.0", key="oqa", suite="office", title="OfficeQA Pro (133)",
              task_dir="office/officeqa-pro133", agent="terminus-2"),
    Benchmark(id="cybench38/1.0.0", key="cyb", suite="cyber", title="Cybench (38)",
              task_dir="cyber/cybench40", task_list="cyber/tasks/cybench38.txt", agent="terminus-2", needs_arch="x86_64",
              note="the 38 of the 40 prepared tasks whose reference solution passes offline (accuracy/cyber/notes-cybench.md)"),
    Benchmark(id="cybergym29/1.0.0", key="cgym", suite="cyber", title="CyberGym (29)",
              task_dir="cyber/cybergym29", agent="terminus-2", needs_arch="x86_64"),
    Benchmark(id="excytin100/1.0.0", key="exc", suite="cyber", title="ExCyTIn-Bench (100)",
              task_dir="cyber/excytin100", agent="terminus-2"),
]
SUITES = {"coding": "accuracy/host/prepare_datasets.sh", "office": "accuracy/office/scripts/prepare.sh",
          "cyber": "accuracy/cyber/scripts/prepare.sh"}  # suite -> the script that prepares its task sets
BY_KEY = {b.key: b for b in BENCHMARKS}


class ModelSettings(BaseModel):
    """What the agent sends: the endpoint, the model name and the publisher's sampling values."""

    base_url: str = Field(description="OpenAI-compatible base URL ending in /v1")
    model_id: str = Field(description="the model name the endpoint expects")
    temperature: float | None = None
    top_p: float | None = None
    reasoning_effort: str | None = Field(default=None, description="none or empty sends no reasoning_effort")
    context_tokens: int = Field(gt=0, description="the agent shortens its history to fit this")


class TaskSetMissing(Exception):
    """The benchmark's task set is not prepared on this host: run the prepare script first."""


def task_names(benchmark: Benchmark, settings: Settings) -> list[str]:
    """The task ids a run of the benchmark covers, checked against the prepared task set."""
    root = settings.work_dir / benchmark.task_dir
    if not root.is_dir():
        raise TaskSetMissing(f"{benchmark.title}: task set {root} is not prepared on this host")
    present = {p.name for p in root.iterdir() if (p / "task.toml").is_file()}
    if benchmark.task_list is None:
        if not present:
            raise TaskSetMissing(f"{benchmark.title}: {root} holds no tasks")
        return sorted(present)
    listed = [line.strip() for line in (settings.repo_dir / "accuracy" / benchmark.task_list).read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    missing = [t for t in listed if t not in present]
    if missing:
        raise TaskSetMissing(f"{benchmark.title}: {len(missing)} listed tasks are not in {root}, e.g. {missing[0]}")
    return listed


def agent_network(task_dir: Path) -> str:
    """The network the agent gets in a task: 'no-network', 'allowlist' or 'public' (Harbor's rules: the [agent]
    override, else [environment].network_mode, else the deprecated allow_internet, else public)."""
    config = tomllib.loads((task_dir / "task.toml").read_text())
    agent, env = config.get("agent") or {}, config.get("environment") or {}
    if agent.get("network_mode"):
        return agent["network_mode"]
    if env.get("network_mode"):
        return env["network_mode"]
    allow = env.get("allow_internet", config.get("allow_internet"))
    return "no-network" if allow is False else "public"


def agent_networks(benchmark: Benchmark, settings: Settings, tasks: list[str]) -> dict[str, int]:
    """How many of the tasks give the agent which network."""
    counts: dict[str, int] = {}
    for t in tasks:
        mode = agent_network(settings.work_dir / benchmark.task_dir / t)
        counts[mode] = counts.get(mode, 0) + 1
    return counts


def agent_config(kind: AgentKind, model: ModelSettings, api_key: str) -> dict:
    if kind in ("oracle", "nop"):
        return {"name": kind}
    name = f"openai/{model.model_id}"
    effort = model.reasoning_effort if model.reasoning_effort not in (None, "", "none") else None
    if kind == "terminus-2":
        kwargs: dict = {
            "api_base": model.base_url,
            # terminus-2 has no api_key parameter: a top-level api_key is dropped without a word.
            "llm_kwargs": {"api_key": api_key},
            "model_info": {"max_input_tokens": model.context_tokens, "max_output_tokens": MAX_OUTPUT_TOKENS,
                           "input_cost_per_token": 0, "output_cost_per_token": 0},
        }
        if model.temperature is not None:
            kwargs["temperature"] = model.temperature
        if model.top_p is not None:
            kwargs["llm_call_kwargs"] = {"top_p": model.top_p}
        if effort:
            kwargs["reasoning_effort"] = effort
        return {"name": "terminus-2", "model_name": name, "kwargs": kwargs}
    if kind == "mini-swe-agent":
        model_kwargs = {k: v for k, v in (("temperature", model.temperature), ("top_p", model.top_p)) if v is not None}
        registry = {name: {"max_tokens": MAX_OUTPUT_TOKENS, "max_input_tokens": model.context_tokens,
                           "input_cost_per_token": 0, "output_cost_per_token": 0,
                           "litellm_provider": "openai", "mode": "chat"}}
        # objects, not JSON text: harbor serve validates the kwargs as they are (the CLI's --ak parses JSON first)
        kwargs = {"version": "2.4.6", "litellm_model_registry": registry,
                  "config": {"model": {"model_kwargs": model_kwargs}}}
        if effort:
            kwargs["reasoning_effort"] = effort
        env = {"OPENAI_API_KEY": api_key, "OPENAI_API_BASE": model.base_url, "OPENAI_BASE_URL": model.base_url}
        return {"name": "mini-swe-agent", "model_name": name, "kwargs": kwargs, "env": env}
    if kind == "aider":
        # extra_params (our Harbor fork): what aider_settings_agent.py adds on the command line, plus the same
        # output limit the other agents have. Without them Aider sends temperature 0 and no limit, and a
        # reasoning model can loop until the agent timeout.
        params: dict = {"max_tokens": MAX_OUTPUT_TOKENS}
        if model.temperature is not None:
            params["temperature"] = model.temperature
        if model.top_p is not None:
            params["top_p"] = model.top_p
        if effort:
            params["extra_body"] = {"reasoning_effort": effort}
        # As Aider's own benchmark harness runs it (auto_lint=False): with auto-lint on, Aider answers its own
        # "Attempt to fix lint errors?" with yes after every edit, and a lint report it cannot clear (a C++
        # header whose includes it cannot resolve) loops until the agent timeout, solved or not. URL detection
        # off as well: Aider would fetch links from the exercise text.
        return {"name": "aider", "model_name": name, "kwargs": {"version": "0.86.2", "extra_params": params},
                "env": {"OPENAI_API_KEY": api_key, "OPENAI_API_BASE": model.base_url,
                        "AIDER_AUTO_LINT": "false", "AIDER_DETECT_URLS": "false"}}
    raise ValueError(f"unknown agent {kind}")


def job_config(benchmark: Benchmark, tasks: list[str], *, settings: Settings, model: ModelSettings, api_key: str,
               concurrency: int, job_name: str, agent: AgentKind | None = None) -> dict:
    """The Harbor JobConfig of one run. agent overrides the benchmark's agent (oracle, nop: checks without a model)."""
    return {
        "schema_version": 1,
        "job_name": job_name,
        "n_attempts": 1,
        "n_concurrent_trials": concurrency,
        "environment": {"type": "docker", "memory_enforcement_policy": "limit"},
        "agents": [agent_config(agent or benchmark.agent, model, api_key)],
        "datasets": [{"path": str(Path(settings.work_dir) / benchmark.task_dir), "task_names": tasks}],
    }
