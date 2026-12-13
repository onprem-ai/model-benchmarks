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
    )
