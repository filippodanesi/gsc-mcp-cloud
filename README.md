# gsc-mcp-cloud

A remote (HTTP) deployment of a Google Search Console MCP server, so that Search Console data can be used from Claude on the web, desktop and mobile as a custom connector, hosted by you.

## Based on mcp-gsc

This repository is a thin hosting wrapper around **[mcp-gsc](https://github.com/AminForou/mcp-gsc)** by **Amin Foroutan**, licensed under the MIT License.

- mcp-gsc is installed unmodified from PyPI (`mcp-search-console`, version pinned in `requirements.txt`). None of its code is copied here.
- All Search Console tools, their names and their descriptions come from that project. For what each one does, see the original README.

To run Search Console tools locally in Claude Desktop, use the original project. This repository only adds what is needed to host it. It is an independent wrapper, not affiliated with or endorsed by the original author.

## What this repository adds

| File | Purpose |
|---|---|
| `server_remote.py` | Streamable HTTP entry point. Loads mcp-gsc, feeds it Google credentials from environment variables, hides the tools that write, and registers the extra tools. |
| `tech_checks.py` | Technical checks that are not Search Console data: redirects, robots.txt, TLS certificate, DNS, PageSpeed. |
| `memory.py` | Notes and the index watch, the two features that keep data between requests (SQLite). |
| `get_refresh_token.py` | One-time helper, run on your own computer, to obtain the Google refresh token. |
| `Dockerfile`, `requirements.txt` | Container image (Python 3.12, non-root user) and pinned versions. |

## Differences from the original

| | Original (mcp-gsc) | This deployment |
|---|---|---|
| Transport | stdio, or SSE | Streamable HTTP |
| Where it runs | Your computer | A container you host, for example on Railway |
| Google sign-in | Browser login, token saved to a file | Refresh token passed as an environment variable |
| Access control | None needed (local process) | Secret path in the URL |
| Writing to Search Console | Off by default, can be enabled | Not available: the write tools are not exposed and the token is read-only |
| Extra tools | None | `server_status`, five technical checks, notes and an index watch with history |

## Tools

From mcp-gsc (read-only):

- Properties: `list_properties`, `get_site_details`
- Performance: `get_search_analytics`, `get_performance_overview`, `get_advanced_search_analytics`, `compare_search_periods`, `get_search_by_page_query`
- AI features (AI Overviews, AI Mode, Discover): `get_ai_performance`, or `scope="generative_ai"` in `get_advanced_search_analytics` and `compare_search_periods`. Google provides clicks, impressions and CTR by page, country, device and date, from 2026-05-18, without queries or average position.
- Diagnosis: `diagnose_traffic_drop`
- Indexing: `inspect_url_enhanced`, `batch_url_inspection`, `check_indexing_issues`
- Sitemaps: `get_sitemaps`, `list_sitemaps_enhanced`, `get_sitemap_details`
- `get_creator_info`

Not exposed here: `add_site`, `delete_site`, `submit_sitemap`, `delete_sitemap`, `manage_sitemaps`, `reauthenticate`, `get_capabilities`.

Added by this repository:

- `server_status`: checks the Google connection and lists the tools.
- `check_redirects(url)`: the redirect chain hop by hop, with loops, temporary redirects and long chains flagged.
- `check_robots(url, user_agent="Googlebot")`: whether robots.txt allows the URL, plus the sitemaps it declares.
- `check_tls(host_or_url)`: certificate validity, issuer, expiry and days left.
- `check_dns(host_or_url)`: A, AAAA, CNAME, MX, NS, TXT and CAA records.
- `page_speed(url, strategy="mobile")`: PageSpeed Insights score, lab metrics and Core Web Vitals field data.

- `add_note(site_url, date, text)`, `list_notes(site_url, start_date, end_date)`, `delete_note(note_id)`: notes tied to a property and a day, such as a migration or a campaign.
- `index_watch_run(site_url, sitemap_url, max_urls=100)`: reads the property's sitemaps, inspects a batch of URLs, saves the result and reports what changed since each URL was last checked. Each run takes the URLs checked longest ago, so repeated runs rotate through the sitemap. Google allows 2,000 inspections a day per property.
- `index_watch_report(site_url)`: the saved state by coverage reason, the URLs not indexed, the recorded changes and the list of runs.

The technical checks and the sitemap reader connect only to public addresses on ports 80 and 443.

## Endpoints

- `GET /health` returns `ok`. It needs no secret; use it as the deploy health check.
- `https://<host>/<MCP_SECRET>/mcp` is the MCP endpoint. Apart from the JSON endpoints below, every other path returns 404.

## JSON endpoints for scripts

A scheduled script cannot use an MCP connector, but it can call these two
endpoints, which sit under the same secret path and return Google's own
response objects. The script then needs no Google credential of its own.

| Method and path | Body | Returns |
|---|---|---|
| `POST /<MCP_SECRET>/data/search-analytics` | `{"site_url": "...", "request": {...}}`, where `request` is a `searchanalytics.query` body (`rowLimit` up to 25,000) | Google's response, `{"rows": [...]}`. Add `"scope": "generativeAi"` to `request` for AI features only |
| `POST /<MCP_SECRET>/data/inspect` | `{"site_url": "...", "urls": [...]}`, at most 50 URLs per call | `{"results": [{"url", "ok", "inspectionResult"}]}` |

Both are read-only. Errors come back as `{"error": "..."}` with a 4xx or 5xx
status, so a script can stop instead of saving empty data. `client/gsc_remote.py`
is a small Python client for them: it reads the address from the `GSC_DATA_URL`
environment variable, batches inspections and stops when too many fail.

## Configuration

| Variable | Required | Description |
|---|---|---|
| `MCP_SECRET` | yes | Random string of at least 24 characters, using only letters, digits, `-` and `_`. |
| `GSC_CLIENT_ID` | yes | OAuth client ID. |
| `GSC_CLIENT_SECRET` | yes | OAuth client secret. |
| `GSC_REFRESH_TOKEN` | yes | Refresh token of the Google account whose properties the server reads. |
| `PAGESPEED_API_KEY` | no | Google API key for PageSpeed Insights. Without it the shared quota is small. |
| `DATA_DIR` | no | Folder for notes and index watch data. Default `/data`. |
| `PORT` | no | Port to listen on. Railway sets it automatically. Default `8000`. |

The server refuses to start if a required variable is missing.

## Google setup (once)

1. In Google Cloud, pick a project and enable the **Google Search Console API**.
2. Configure the OAuth consent screen. If your account belongs to a Google Workspace organisation, choose **Internal**. With **External** in testing mode, Google expires refresh tokens after 7 days.
3. Create an OAuth client of type **Desktop app** and download its JSON file.
4. On your own computer:

   ```
   pip install google-auth-oauthlib
   python get_refresh_token.py path/to/client_secret.json
   ```

   Sign in with the Google account that can see your Search Console properties. The script prints `GSC_CLIENT_ID`, `GSC_CLIENT_SECRET` and `GSC_REFRESH_TOKEN`.

The token is requested with the `webmasters.readonly` scope only.

## Deploy on Railway

1. Create a service from this repository. Railway detects the `Dockerfile`.
2. Add `MCP_SECRET` and the three `GSC_` variables, then deploy.
3. Generate a public domain for the service.
4. For notes and the index watch, attach a volume mounted at `/data` and set `RAILWAY_RUN_UID=0`, because Railway mounts volumes as root. Without a volume those tools answer with a clear error and everything else works.
5. Optional: set the healthcheck path to `/health`.

## Add to Claude

In Claude, open **Customize > Connectors**, add a custom connector with the URL `https://<your-domain>/<MCP_SECRET>/mcp`, and choose **No sign-in** as the sign-in method.

## Security

- The secret path is the only access control. Anyone who knows the full URL can read the Search Console data of every property your Google account can see. Treat it as a password and never commit it.
- To rotate it, change `MCP_SECRET`, redeploy, and add the connector again with the new URL.
- The refresh token gives read-only access to Search Console. To revoke it, remove the app's access in your Google account, or delete the OAuth client.
- Inside the container the credentials are written to a private temporary file, because mcp-gsc reads them from a file. It is gone when the container stops.
- Notes and index watch results (URLs and their index state) are stored in a SQLite file on the volume. Search Console performance data is never stored.
- The server's own log does not record request paths. Your hosting provider's HTTP logs may.

## Tested with

Python 3.12, mcp-search-console 0.6.0, mcp 1.30.0, dnspython 2.8.0.

`mcp` must stay below 2.0, because mcp-gsc uses the 1.x `FastMCP` API.

## License

mcp-gsc is Copyright (c) 2025 Amin Foroutan and MIT licensed; see the original repository for its license text.
