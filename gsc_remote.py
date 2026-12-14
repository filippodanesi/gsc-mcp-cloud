"""
Read Search Console through the gsc-mcp-cloud server instead of a local Google
credential. The server holds the credential; this module only needs its address.

Set the environment variable GSC_DATA_URL to
    https://<your-domain>/<MCP_SECRET>/data
That address works like a password: keep it out of scripts and repositories.

    import gsc_remote
    rows = gsc_remote.query("https://jp.triumph.com/", {
        "startDate": "2026-12-02", "endDate": "2026-12-08",
        "dimensions": ["page"], "rowLimit": 25000,
    }).get("rows", [])
    results = gsc_remote.inspect("https://jp.triumph.com/", list_of_urls)
"""

import os
import time

import requests

BATCH_SIZE = 25          # URLs per inspect call (the server accepts up to 50)
TIMEOUT_SECONDS = 180
RETRIES = 3
_RETRY_STATUS = {429, 500, 502, 503, 504}


class GscRemoteError(RuntimeError):
    """The server or Google refused the request. Never contains the address."""


def _base() -> str:
    base = os.environ.get("GSC_DATA_URL", "").strip().rstrip("/")
    if not base:
        raise GscRemoteError("GSC_DATA_URL is not set.")
    return base


def _post(path: str, payload: dict) -> dict:
    last = "no response"
    for attempt in range(1, RETRIES + 1):
        try:
            response = requests.post(f"{_base()}/{path}", json=payload, timeout=TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            last = type(exc).__name__          # the message may contain the address
        else:
            if response.ok:
                return response.json()
            try:
                detail = response.json().get("error", "")
            except ValueError:
                detail = ""
            last = f"HTTP {response.status_code}: {detail[:300]}"
            if response.status_code not in _RETRY_STATUS:
                break
        if attempt < RETRIES:
            time.sleep(5 * attempt)
    raise GscRemoteError(f"{path} failed ({last})")


def query(site_url: str, request: dict) -> dict:
    """searchanalytics.query: returns Google's response ({"rows": [...]} or {})."""
    return _post("search-analytics", {"site_url": site_url, "request": request})


def inspect(site_url: str, urls, max_failures: int = 20) -> list:
    """
    URL Inspection for many URLs. Returns one dict per URL, in order:
    {"url", "ok": True, "inspectionResult": {...}} or {"url", "ok": False, "error"}.
    Stops with GscRemoteError once more than max_failures URLs have failed, so a
    dead credential or an exhausted quota cannot pass as a finished run.
    """
    urls = list(urls)
    results, failures = [], 0
    for start in range(0, len(urls), BATCH_SIZE):
        batch = urls[start:start + BATCH_SIZE]
        results.extend(_post("inspect", {"site_url": site_url, "urls": batch})["results"])
        failures = sum(1 for item in results if not item.get("ok"))
        if failures > max_failures:
            raise GscRemoteError(
                f"inspect stopped: {failures} of {len(results)} URLs failed "
                f"(last error: {[r for r in results if not r.get('ok')][-1].get('error', '')[:200]})")
    return results
