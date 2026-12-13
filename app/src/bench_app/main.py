"""The app: API, MCP endpoint, live view and the dashboard."""
import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from bench_app import api, stream
from bench_app.config import Settings, load_settings
from bench_app.harbor import Harbor
from bench_app.mcp_bridge import build_mcp
from bench_app.store import Store

STATIC = Path(__file__).parent / "static"
logging.basicConfig(level=logging.INFO)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    holder: dict = {}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.store = Store(settings.data_dir)
        await app.state.store.open()
        app.state.harbor = Harbor(settings.harbor_url, settings.harbor_api_key)
        try:
            async with holder["mcp"].session_manager.run():
                yield
        finally:
            await app.state.harbor.aclose()

    app = FastAPI(title="bench-app", version="0.1.0", lifespan=lifespan,
                  description="Runs the accuracy index benchmarks against any OpenAI-compatible API through harbor serve.")
    app.include_router(api.router)
    app.include_router(stream.router)

    @app.get("/api/config", summary="Read the app's configuration")
    async def config() -> dict:
        """Where harbor serve, the transcript viewer and the prepared task sets are."""
        return {"harbor_url": settings.harbor_url, "viewer_url": settings.viewer_url,
                "work_dir": str(settings.work_dir)}

    holder["mcp"] = build_mcp(app)
    app.mount("/mcp", holder["mcp"].streamable_http_app())
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app
