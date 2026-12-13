"""The app: MCP tools at /mcp (the primary interface, for agents), the dashboard's REST API under /api,
the live view WebSocket and the dashboard."""
import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from bench_app import api, stream
from bench_app.config import Settings, load_settings
from bench_app.harbor import Harbor
from bench_app.service import Bench, BenchError
from bench_app.store import Store
from bench_app.tools import build_tools

STATIC = Path(__file__).parent / "static"
logging.basicConfig(level=logging.INFO)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    holder: dict = {}
    mcp = build_tools(lambda: holder["bench"])

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(settings.data_dir)
        await store.open()
        harbor = Harbor(settings.harbor_url, settings.harbor_api_key)
        app.state.settings, app.state.store, app.state.harbor = settings, store, harbor
        app.state.bench = holder["bench"] = Bench(settings, store, harbor)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await harbor.aclose()

    app = FastAPI(title="bench-app", version="0.2.0", lifespan=lifespan,
                  description="Runs the accuracy index benchmarks against any OpenAI-compatible API through harbor "
                              "serve. Agents: use the MCP tools at /mcp.")

    @app.exception_handler(BenchError)
    async def bench_error(_: Request, exc: BenchError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    app.include_router(api.router)
    app.include_router(stream.router)

    @app.get("/api/config", summary="Read the app's configuration")
    async def config() -> dict:
        return {"harbor_url": settings.harbor_url, "viewer_url": settings.viewer_url, "work_dir": str(settings.work_dir),
                "mcp": "/mcp/"}

    app.mount("/mcp", mcp.streamable_http_app())
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app
