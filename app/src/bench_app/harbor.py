"""Client for harbor serve (our fork: it adds POST /jobs/{job_id}/concurrency)."""
import httpx

HARBOR_API_VERSION = "2026-10-30"


class HarborError(Exception):
    """harbor serve refused or failed a request; the message carries its status and detail."""

    def __init__(self, status: int | None, detail: str):
        self.status = status
        super().__init__(f"harbor serve: {status or 'unreachable'}: {detail}")


class Harbor:
    def __init__(self, base_url: str, api_key: str | None = None):
        headers = {"Harbor-API-Version": HARBOR_API_VERSION}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.http = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=60)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HarborError(None, f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            try:
                body = response.json()
                detail = body.get("detail") or body.get("title") or response.text
            except ValueError:
                detail = response.text
            raise HarborError(response.status_code, str(detail)[:2000])
        try:
            return response.json()
        except ValueError as exc:
            raise HarborError(response.status_code, f"not JSON: {response.text[:300]!r}") from exc

    async def ping(self) -> None:
        """Raises HarborError when harbor serve cannot be reached or refuses the key."""
        await self._call("GET", "/jobs", params={"page_size": 1})

    async def submit(self, config: dict, idempotency_key: str) -> str:
        body = await self._call("POST", "/jobs/submit", json={"config": config},
                                headers={"Idempotency-Key": idempotency_key})
        return body["job_id"]

    async def job(self, job_id: str) -> dict:
        return (await self._call("GET", f"/jobs/{job_id}"))["job"]

    async def rollouts(self, job_id: str) -> list[dict]:
        items, token = [], ""
        while True:
            params = {"job_ids": job_id, "page_size": 100}
            if token:
                params["page_token"] = token
            page = await self._call("GET", "/rollouts", params=params)
            items += page["items"]
            token = page.get("next_page_token") or ""
            if not token:
                return items

    async def set_concurrency(self, job_id: str, concurrency: int) -> dict:
        return (await self._call("POST", f"/jobs/{job_id}/concurrency", json={"concurrency": concurrency}))["job"]

    async def pause(self, job_id: str) -> dict:
        return (await self._call("POST", f"/jobs/{job_id}/pause"))["job"]

    async def resume(self, job_id: str) -> dict:
        return (await self._call("POST", f"/jobs/{job_id}/resume"))["job"]

    async def cancel(self, job_id: str, force: bool) -> dict:
        return (await self._call("POST", f"/jobs/{job_id}/cancel", json={"force": force}))["job"]

    async def retry(self, rollout_id: str) -> str:
        return (await self._call("POST", f"/rollouts/{rollout_id}/retry"))["rollout_id"]
