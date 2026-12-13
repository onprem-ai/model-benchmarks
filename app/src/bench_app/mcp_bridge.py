"""Every API route as an MCP tool, generated from the OpenAPI document (from harbor-bench-api).

A tool call goes through the app's own HTTP API in-process, so agents and the dashboard see the same
answers, errors included: a refused call returns the status and the reason the API gave.
"""
import inspect
import re
from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp import FastMCP


def _tool_name(operation_id: str) -> str:
    return re.sub(r"_api_.*$", "", operation_id)


def _handler(path: str, method: str, app: FastAPI):
    async def handler(**kwargs: Any) -> Any:
        body = kwargs.pop("body", None)
        url = path
        for key in list(kwargs):
            if f"{{{key}}}" in url:
                url = url.replace(f"{{{key}}}", str(kwargs.pop(key)))
        query = {k: v for k, v in kwargs.items() if v is not None}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://mcp-internal") as client:
            response = await client.request(method.upper(), url, json=body, params=query or None)
        try:
            payload = response.json()
        except ValueError:
            payload = response.text
        if response.status_code >= 400:
            return {"status": response.status_code, "error": payload}
        return payload

    return handler


def build_mcp(app: FastAPI) -> FastMCP:
    # host other than localhost: no Host header check, as for the REST API; compose publishes the port on
    # 127.0.0.1 only, so neither is reachable from other machines.
    mcp = FastMCP("bench-app", host="0.0.0.0", streamable_http_path="/", stateless_http=True, json_response=True)
    for path, methods in app.openapi().get("paths", {}).items():
        if not path.startswith("/api/"):
            continue
        for method, operation in methods.items():
            name = _tool_name(operation.get("operationId", ""))
            if not name:
                continue
            summary = operation.get("summary") or f"{method.upper()} {path}"
            description = operation.get("description", "").strip()
            params = [inspect.Parameter(p["name"], inspect.Parameter.KEYWORD_ONLY, annotation=str,
                                        default=inspect.Parameter.empty if p.get("required") else None)
                      for p in operation.get("parameters", [])]
            if "requestBody" in operation:
                params.append(inspect.Parameter("body", inspect.Parameter.KEYWORD_ONLY, annotation=dict, default=None))
            handler = _handler(path, method, app)
            handler.__signature__ = inspect.Signature(params)
            handler.__name__ = name
            handler.__doc__ = f"{summary}. {description}" if description else summary
            mcp.tool(name=name, description=handler.__doc__)(handler)
    return mcp
