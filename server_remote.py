#!/usr/bin/env python3
"""
Search Console MCP server - remote (HTTP) entry point for Railway or any container host.

Runs the tools of mcp-gsc (https://github.com/AminForou/mcp-gsc, by Amin Foroutan,
MIT License), installed unmodified from PyPI as `mcp-search-console`, and adds:
    - streamable HTTP under a secret path: https://<host>/<MCP_SECRET>/mcp
    - Google OAuth credentials taken from environment variables, no browser login
    - read-only operation: the tools that change Search Console are not exposed
    - technical checks: redirects, robots.txt, TLS certificate, DNS, PageSpeed
    - notes and an index watch with history, stored in SQLite under DATA_DIR
    - GET /health for deploy health checks

Environment variables:
    MCP_SECRET          required, random string of at least 24 URL-safe characters
    GSC_CLIENT_ID       required, OAuth client ID
    GSC_CLIENT_SECRET   required, OAuth client secret
    GSC_REFRESH_TOKEN   required, refresh token of the Google account to read from
    PAGESPEED_API_KEY   optional, raises the PageSpeed quota
    DATA_DIR            optional, folder for notes and index watch data (default /data)
    PORT                set automatically by Railway (default 8000)
"""

import asyncio
import json
import os
import re
import sys
import tempfile

READONLY_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} must be set.")
    return value


SECRET = os.environ.get("MCP_SECRET", "").strip()
if len(SECRET) < 24 or not re.fullmatch(r"[A-Za-z0-9_-]+", SECRET):
    raise SystemExit(
        "MCP_SECRET must be set to a random string of at least 24 characters "
        "(letters, digits, '-' and '_' only)."
    )
PORT = int(os.environ.get("PORT", "8000"))

# mcp-gsc reads its Google credentials from a token file. Build that file from
# the environment, in a private folder, before the module is imported. It is
# marked as expired so the first request exchanges the refresh token.
CONFIG_DIR = tempfile.mkdtemp(prefix="gsc-")
os.chmod(CONFIG_DIR, 0o700)
_token_path = os.path.join(CONFIG_DIR, "token.json")
_fd = os.open(_token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(_fd, "w") as _token_file:
    json.dump({
        "token": "expired",
        "refresh_token": _require("GSC_REFRESH_TOKEN"),
        "client_id": _require("GSC_CLIENT_ID"),
        "client_secret": _require("GSC_CLIENT_SECRET"),
        "token_uri": "https://oauth2.googleapis.com/token",
        "scopes": [READONLY_SCOPE],
        "expiry": "2000-01-01T00:00:00Z",
    }, _token_file)

os.environ["GSC_CONFIG_DIR"] = CONFIG_DIR
os.environ["GSC_ALLOW_DESTRUCTIVE"] = "false"
os.environ["GSC_ALLOW_WRITE"] = "false"
os.environ.pop("GSC_SKIP_OAUTH", None)

import gsc_server  # noqa: E402  (mcp-gsc; must come after the token file exists)
from starlette.requests import Request  # noqa: E402
from mcp import types as mcp_types  # noqa: E402
from starlette.responses import PlainTextResponse, Response  # noqa: E402

import data_api  # noqa: E402
import memory  # noqa: E402
import tech_checks  # noqa: E402

mcp = gsc_server.mcp

# Not exposed here: tools that change Search Console, and tools that only make
# sense on a computer with a browser.
REMOVED_TOOLS = (
    "add_site", "delete_site", "submit_sitemap", "delete_sitemap", "manage_sitemaps",
    "reauthenticate", "get_capabilities",
)
for _name in REMOVED_TOOLS:
    try:
        mcp.remove_tool(_name)
    except Exception:
        print(f"Notice: tool {_name} not found in mcp-gsc; nothing to remove.", flush=True)

mcp.settings.host = "0.0.0.0"
mcp.settings.port = PORT
mcp.settings.streamable_http_path = f"/{SECRET}/mcp"
mcp.settings.stateless_http = True
mcp.settings.json_response = True
# WARNING keeps the access log, and so the secret path, out of the logs.
mcp.settings.log_level = "WARNING"
# The Host allowlist is for local use; here the secret path is the access control.
mcp.settings.transport_security.enable_dns_rebinding_protection = False


# JSON endpoints for scripts, under the same secret path as the MCP endpoint.
data_api.register(mcp, gsc_server, SECRET)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


# Icon for clients that show one: served as the site favicon and declared in
# the MCP server info. Both are public; neither reveals the secret path.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ICON_FILES = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon.png": ("icon.png", "image/png"),
    "/icon.png": ("icon.png", "image/png"),
}


async def _icon(request: Request) -> Response:
    filename, media_type = _ICON_FILES[request.url.path]
    try:
        with open(os.path.join(_HERE, filename), "rb") as handle:
            return Response(handle.read(), media_type=media_type,
                            headers={"Cache-Control": "public, max-age=86400"})
    except OSError:
        return Response(status_code=404)


for _path in _ICON_FILES:
    mcp.custom_route(_path, methods=["GET"])(_icon)

_public_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
if _public_domain:
    mcp._mcp_server.icons = [mcp_types.Icon(
        src=f"https://{_public_domain}/icon.png", mimeType="image/png", sizes=["128x128"])]


@mcp.tool()
async def server_status() -> str:
    """
    Check that this server can reach Search Console, and list what it offers.
    Call this first if another tool reports an authentication problem.
    """
    try:
        service = gsc_server.get_gsc_service()
        sites = await gsc_server._execute(service.sites().list())
        auth = f"ok, {len(sites.get('siteEntry', []))} properties visible"
    except Exception as exc:
        auth = (f"failed: {type(exc).__name__}: {exc}. Check GSC_CLIENT_ID, "
                "GSC_CLIENT_SECRET and GSC_REFRESH_TOKEN on the host.")
    tools = sorted(tool.name for tool in await mcp.list_tools())
    return json.dumps({"google_auth": auth, "access": "read-only",
                       "storage": await asyncio.to_thread(memory.storage_status),
                       "tools": tools}, indent=2)


@mcp.tool()
async def add_note(site_url: str, date: str, text: str) -> str:
    """
    Save a note about a property on a date, e.g. a migration, a release, a
    campaign or a tracking problem. Notes are kept on this server, not in
    Search Console. Read them with list_notes before analysing a period.

    Args:
        site_url: The property the note is about, as in list_properties
        date: The day the note refers to, YYYY-MM-DD
        text: What happened
    """
    return await asyncio.to_thread(memory.add_note, site_url, date, text)


@mcp.tool()
async def list_notes(site_url: str = "", start_date: str = "", end_date: str = "") -> str:
    """
    List saved notes, oldest first. Call this before explaining a change in
    traffic, so known events (migrations, releases, campaigns) are considered.

    Args:
        site_url: Only notes for this property (default: all properties)
        start_date: Only notes on or after this day, YYYY-MM-DD
        end_date: Only notes on or before this day, YYYY-MM-DD
    """
    return await asyncio.to_thread(memory.list_notes, site_url, start_date, end_date)


@mcp.tool()
async def delete_note(note_id: int) -> str:
    """
    Delete one saved note. This cannot be undone; confirm with the user first.

    Args:
        note_id: The id shown by list_notes
    """
    return await asyncio.to_thread(memory.delete_note, note_id)


@mcp.tool()
async def index_watch_run(site_url: str, sitemap_url: str = "", max_urls: int = 100) -> str:
    """
    Index watch: read the property's sitemaps, inspect a batch of their URLs
    with Google's URL Inspection API, save the result and report what changed
    since each URL was last checked. Each run takes the URLs checked longest
    ago, so repeated runs rotate through the whole sitemap. Can take a minute.
    Google allows 2,000 inspections a day per property.

    Args:
        site_url: Exact property from list_properties
        sitemap_url: One sitemap or sitemap index to use (default: the sitemaps
                     Search Console lists for the property)
        max_urls: URLs to inspect in this run (default 100, at most 300)
    """
    return await memory.index_watch_run(gsc_server, site_url, sitemap_url, max_urls)


@mcp.tool()
async def index_watch_report(site_url: str) -> str:
    """
    Index watch report from saved data, without calling Google: latest state
    of the checked URLs by coverage reason, the URLs not indexed, the changes
    recorded between runs and the list of runs.

    Args:
        site_url: Exact property from list_properties
    """
    return await asyncio.to_thread(memory.index_watch_report, site_url)


@mcp.tool()
async def check_redirects(url: str) -> str:
    """
    Follow a URL hop by hop and report the redirect chain: every status code,
    loops, temporary redirects, long chains and whether the final URL is https.
    Not Search Console data; the request is made from this server.

    Args:
        url: The URL to start from, e.g. "http://example.com/old-page"
    """
    return await tech_checks.run(tech_checks.check_redirects, url)


@mcp.tool()
async def check_robots(url: str, user_agent: str = "Googlebot") -> str:
    """
    Fetch the site's robots.txt and say whether the given URL may be crawled by
    the given user agent. Also lists the sitemaps declared in robots.txt.

    Args:
        url: The page to test, e.g. "https://example.com/category/page"
        user_agent: Crawler name to test (default "Googlebot")
    """
    return await tech_checks.run(tech_checks.check_robots, url, user_agent)


@mcp.tool()
async def check_tls(host_or_url: str) -> str:
    """
    Validate the TLS certificate of a host on port 443: validity, issuer,
    expiry date, days left and the names it covers.

    Args:
        host_or_url: A hostname or URL, e.g. "example.com"
    """
    return await tech_checks.run(tech_checks.check_tls, host_or_url)


@mcp.tool()
async def check_dns(host_or_url: str) -> str:
    """
    List the public DNS records of a hostname: A, AAAA, CNAME, MX, NS, TXT, CAA,
    and any google-site-verification TXT records.

    Args:
        host_or_url: A hostname or URL, e.g. "example.com"
    """
    return await tech_checks.run(tech_checks.check_dns, host_or_url)


@mcp.tool()
async def page_speed(url: str, strategy: str = "mobile") -> str:
    """
    Run PageSpeed Insights on a URL: performance score, lab metrics (LCP, CLS,
    TBT, FCP, Speed Index) and Core Web Vitals field data for the URL and its
    origin when Google has it. Can take up to a minute.

    Args:
        url: The page to test
        strategy: "mobile" (default) or "desktop"
    """
    return await tech_checks.run(tech_checks.page_speed, url, strategy)


if __name__ == "__main__":
    print(f"Search Console MCP remote server listening on 0.0.0.0:{PORT}", flush=True)
    sys.stdout.flush()
    mcp.run(transport="streamable-http")
