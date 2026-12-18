"""Settings, read once from the environment."""
import os
from pathlib import Path

from pydantic import BaseModel, Field


class Settings(BaseModel):
    harbor_url: str = Field(description="harbor serve base URL")
    harbor_api_key: str | None = Field(default=None, description="HARBOR_API_KEY of harbor serve, if it has one")
    work_dir: Path = Field(description="ACB_WORK_DIR: prepared task sets (office/<set>/) and datasets (datasets/<set>/)")
    repo_dir: Path = Field(description="model-benchmarks checkout: task lists under accuracy/tasks")
    data_dir: Path = Field(description="the app's database and endpoint keys")
    harbor_data_dir: Path | None = Field(default=None, description="harbor serve --data-dir, for the tasks' files; "
                                                                  "default ACB_WORK_DIR/harbor-serve")
    viewer_url: str | None = Field(default=None, description="harbor view, for links to task transcripts")
    stream_interval_sec: float = Field(default=0.15, gt=0, description="live view: how often running tasks are checked")
    index_interval_sec: float = Field(default=10, gt=0, description="how often index runs check for their next benchmark")
    # The model relay (/relay/{run}/v1) as the agents reach it: terminus-2 calls the model from the harbor
    # container (compose network), mini-swe-agent and Aider from inside the task container (through the host).
    relay_url_harbor: str = Field(default="http://app:8400", description="the app as the harbor container reaches it")
    relay_url_tasks: str = Field(default="http://host.docker.internal:8400",
                                 description="the app as task containers reach it (Docker Desktop: "
                                             "host.docker.internal; Linux: the docker bridge address, e.g. "
                                             "http://172.17.0.1:8400, with the port published there)")
    relay_rid_endpoints: list[str] = Field(default_factory=list, description=(
        "endpoints (by name) whose calls carry rid = <run>:<task>:<call> in the request body, SGLang's request id: "
        "an engine that counts per request can then attribute its statistics to tasks. Only for endpoints that "
        "accept the field (SGLang does; the OpenAI API refuses unknown fields)"))


def load_settings() -> Settings:
    def need(name: str) -> str:
        value = os.environ.get(name)
        if not value:
            raise RuntimeError(f"environment variable {name} is not set")
        return value

    return Settings(
        harbor_url=need("BENCH_HARBOR_URL"),
        harbor_api_key=os.environ.get("HARBOR_API_KEY") or None,
        work_dir=Path(need("ACB_WORK_DIR")),
        repo_dir=Path(need("BENCH_REPO_DIR")),
        data_dir=Path(need("BENCH_DATA_DIR")),
        harbor_data_dir=Path(os.environ["BENCH_HARBOR_DATA_DIR"]) if os.environ.get("BENCH_HARBOR_DATA_DIR") else None,
        viewer_url=os.environ.get("BENCH_VIEWER_URL") or None,
        **{k: os.environ[e] for k, e in (("relay_url_harbor", "BENCH_RELAY_URL_HARBOR"),
                                          ("relay_url_tasks", "BENCH_RELAY_URL_TASKS")) if os.environ.get(e)},
        relay_rid_endpoints=[n.strip() for n in os.environ.get("BENCH_RELAY_RID_ENDPOINTS", "").split(",") if n.strip()],
    )
