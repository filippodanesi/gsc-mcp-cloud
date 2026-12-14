"""
Plain JSON endpoints for scripts, next to the MCP endpoint and under the same
secret path. They return Google's own response objects, so a scheduled script
can read Search Console through this server instead of holding a credential.

    POST /<MCP_SECRET>/data/search-analytics
        {"site_url": "...", "request": {<searchanalytics.query body>}}
    POST /<MCP_SECRET>/data/inspect
        {"site_url": "...", "urls": ["...", ...]}        (at most 50 per call)

Read-only: both map to read methods of the Search Console API.
"""

import asyncio
import json

from starlette.requests import Request
from starlette.responses import JSONResponse

MAX_BODY_BYTES = 256 * 1024
MAX_INSPECT_URLS = 50
INSPECT_CONCURRENCY = 8
MAX_ROW_LIMIT = 25000


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _google_error(exc: Exception) -> tuple[int, str]:
    """Status and short message for an exception raised by the Google client."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 502
    if not 400 <= status <= 599:
        status = 502
    return status, str(exc)[:500]


async def _read_body(request: Request):
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return None, _error(413, "Request body too large.")
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return None, _error(400, "Body must be JSON.")
    if not isinstance(body, dict):
        return None, _error(400, "Body must be a JSON object.")
    site_url = body.get("site_url")
    if not isinstance(site_url, str) or not site_url.strip():
        return None, _error(400, "site_url is required.")
    return body, None


def _query(gsc_server, site_url: str, request_body: dict) -> dict:
    service = gsc_server.get_gsc_service()
    return service.searchanalytics().query(siteUrl=site_url, body=request_body).execute()


def _inspect_one(gsc_server, site_url: str, page_url: str) -> dict:
    """Builds its own service, so it is safe in a worker thread."""
    try:
        service = gsc_server.get_gsc_service()
        response = service.urlInspection().index().inspect(
            body={"inspectionUrl": page_url, "siteUrl": site_url}).execute()
        return {"url": page_url, "ok": True,
                "inspectionResult": response.get("inspectionResult") or {}}
    except Exception as exc:  # report per URL; the caller decides when to stop
        status, message = _google_error(exc)
        return {"url": page_url, "ok": False, "status": status, "error": message}


def register(mcp, gsc_server, secret: str) -> None:
    base = f"/{secret}/data"

    @mcp.custom_route(f"{base}/search-analytics", methods=["POST"])
    async def search_analytics(request: Request) -> JSONResponse:
        body, problem = await _read_body(request)
        if problem:
            return problem
        request_body = body.get("request")
        if not isinstance(request_body, dict):
            return _error(400, "request must be the searchanalytics.query body (an object).")
        row_limit = request_body.get("rowLimit", 1000)
        if not isinstance(row_limit, int) or not 1 <= row_limit <= MAX_ROW_LIMIT:
            return _error(400, f"rowLimit must be between 1 and {MAX_ROW_LIMIT}.")
        try:
            result = await asyncio.to_thread(_query, gsc_server, body["site_url"], request_body)
        except Exception as exc:
            status, message = _google_error(exc)
            return _error(status, message)
        return JSONResponse(result)

    @mcp.custom_route(f"{base}/inspect", methods=["POST"])
    async def inspect(request: Request) -> JSONResponse:
        body, problem = await _read_body(request)
        if problem:
            return problem
        urls = body.get("urls")
        if (not isinstance(urls, list) or not urls
                or not all(isinstance(u, str) and u.strip() for u in urls)):
            return _error(400, "urls must be a non-empty list of strings.")
        if len(urls) > MAX_INSPECT_URLS:
            return _error(400, f"At most {MAX_INSPECT_URLS} urls per call.")
        try:
            # One call up front refreshes the token once and surfaces a dead
            # credential as an error instead of a batch of failed URLs.
            await asyncio.to_thread(gsc_server.get_gsc_service)
        except Exception as exc:
            status, message = _google_error(exc)
            return _error(status, message)

        semaphore = asyncio.Semaphore(INSPECT_CONCURRENCY)

        async def run(page_url: str) -> dict:
            async with semaphore:
                return await asyncio.to_thread(_inspect_one, gsc_server, body["site_url"], page_url)

        results = await asyncio.gather(*[run(u.strip()) for u in urls])
        return JSONResponse({"results": results})
