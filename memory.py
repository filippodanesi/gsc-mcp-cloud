"""
The two features that need the server to remember things between requests:
notes tied to a property and a date, and the index watch (URL inspection of
sitemap URLs with history).

Data lives in one SQLite file under DATA_DIR (default /data). On Railway that
folder must be a volume, otherwise everything is lost at each deploy.
"""

import asyncio
import gzip
import html
import json
import os
import re
import sqlite3
import threading
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx

import tech_checks

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "gsc-mcp-cloud.sqlite3")

MAX_URLS_PER_RUN = 300
INSPECT_CONCURRENCY = 8
MAX_SITEMAP_FILES = 60
MAX_SITEMAP_BYTES = 30 * 1024 * 1024
MAX_KNOWN_URLS = 100_000
MAX_NOTE_LENGTH = 2000

_lock = threading.Lock()
_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", re.I | re.S)

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_url TEXT NOT NULL, note_date TEXT NOT NULL, text TEXT NOT NULL,
    created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS notes_site ON notes (site_url, note_date);
CREATE TABLE IF NOT EXISTS watch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_url TEXT NOT NULL, started_at TEXT NOT NULL,
    urls_in_sitemaps INTEGER, urls_checked INTEGER, errors INTEGER);
CREATE TABLE IF NOT EXISTS watch_urls (
    site_url TEXT NOT NULL, url TEXT NOT NULL,
    first_seen TEXT NOT NULL, in_sitemap INTEGER NOT NULL DEFAULT 1,
    checked_at TEXT, run_id INTEGER,
    verdict TEXT, coverage TEXT, last_crawl TEXT, robots TEXT, fetch TEXT,
    google_canonical TEXT, user_canonical TEXT,
    PRIMARY KEY (site_url, url));
CREATE TABLE IF NOT EXISTS watch_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL, site_url TEXT NOT NULL, url TEXT NOT NULL,
    changed_at TEXT NOT NULL, old_coverage TEXT, new_coverage TEXT);
CREATE INDEX IF NOT EXISTS changes_site ON watch_changes (site_url, id);
"""


class StorageError(RuntimeError):
    """Storage is missing or unusable; the message is safe to show the caller."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect() -> sqlite3.Connection:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        return conn
    except (OSError, sqlite3.Error) as exc:
        raise StorageError(
            f"Storage is not available at {DATA_DIR}: {exc}. Attach a volume mounted "
            "at that path (on Railway also set RAILWAY_RUN_UID=0)."
        ) from exc


def storage_status() -> str:
    try:
        with _lock, _connect() as conn:
            notes = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            urls = conn.execute("SELECT COUNT(*) FROM watch_urls").fetchone()[0]
        return f"ok at {DATA_DIR}: {notes} notes, {urls} watched URLs"
    except StorageError as exc:
        return f"unavailable: {exc}"


def _json(payload) -> str:
    return json.dumps(payload, indent=2, default=str)


def _error(exc: Exception) -> str:
    return _json({"error": str(exc)})


# --------------------------------------------------------------------- notes

def _parse_date(value: str) -> str:
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise ValueError(f"{value!r} is not a date in YYYY-MM-DD format.") from None


def add_note(site_url: str, note_date: str, text: str) -> str:
    try:
        text = text.strip()
        if not site_url.strip() or not text:
            raise ValueError("site_url and text are required.")
        if len(text) > MAX_NOTE_LENGTH:
            raise ValueError(f"The note is longer than {MAX_NOTE_LENGTH} characters.")
        day = _parse_date(note_date)
        with _lock, _connect() as conn:
            cursor = conn.execute(
                "INSERT INTO notes (site_url, note_date, text, created_at) VALUES (?,?,?,?)",
                (site_url.strip(), day, text, _now()))
            return _json({"saved": {"id": cursor.lastrowid, "site_url": site_url.strip(),
                                    "date": day, "text": text}})
    except (ValueError, StorageError) as exc:
        return _error(exc)


def list_notes(site_url: str = "", start_date: str = "", end_date: str = "") -> str:
    try:
        query, args = "SELECT id, site_url, note_date, text, created_at FROM notes WHERE 1=1", []
        if site_url.strip():
            query += " AND site_url = ?"
            args.append(site_url.strip())
        if start_date.strip():
            query += " AND note_date >= ?"
            args.append(_parse_date(start_date))
        if end_date.strip():
            query += " AND note_date <= ?"
            args.append(_parse_date(end_date))
        with _lock, _connect() as conn:
            rows = conn.execute(query + " ORDER BY note_date, id LIMIT 500", args).fetchall()
        return _json({"count": len(rows), "notes": [
            {"id": r["id"], "site_url": r["site_url"], "date": r["note_date"],
             "text": r["text"], "created_at": r["created_at"]} for r in rows]})
    except (ValueError, StorageError) as exc:
        return _error(exc)


def delete_note(note_id: int) -> str:
    try:
        with _lock, _connect() as conn:
            row = conn.execute("SELECT site_url, note_date, text FROM notes WHERE id = ?",
                               (note_id,)).fetchone()
            if row is None:
                raise ValueError(f"There is no note with id {note_id}.")
            conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        return _json({"deleted": {"id": note_id, "site_url": row["site_url"],
                                  "date": row["note_date"], "text": row["text"]}})
    except (ValueError, StorageError) as exc:
        return _error(exc)


# --------------------------------------------------------------- index watch

async def _fetch(client: httpx.AsyncClient, url: str) -> bytes:
    """GET a public URL, following redirects through the public-address guard."""
    current = tech_checks._clean_url(url)
    for _ in range(6):
        await asyncio.to_thread(tech_checks._assert_public, urlsplit(current).hostname)
        async with client.stream("GET", current, follow_redirects=False) as response:
            location = response.headers.get("location")
            if response.is_redirect and location:
                current = tech_checks._clean_url(urljoin(current, location))
                continue
            if response.status_code != 200:
                raise tech_checks.CheckError(f"{current} answered {response.status_code}")
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_SITEMAP_BYTES:
                    raise tech_checks.CheckError(f"{current} is larger than the size limit")
                chunks.append(chunk)
            body = b"".join(chunks)
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return body
    raise tech_checks.CheckError(f"{url} redirects too many times")


async def _collect_sitemap_urls(sitemaps: list[str]) -> tuple[list[str], list[str]]:
    """Read sitemap files (following sitemap indexes) and return (page URLs, problems)."""
    pages, problems, seen, queue = [], [], set(), list(sitemaps)
    async with httpx.AsyncClient(timeout=30.0,
                                 headers={"User-Agent": tech_checks.USER_AGENT}) as client:
        while queue and len(seen) < MAX_SITEMAP_FILES and len(pages) < MAX_KNOWN_URLS:
            sitemap = queue.pop(0)
            if sitemap in seen:
                continue
            seen.add(sitemap)
            try:
                text = (await _fetch(client, sitemap)).decode("utf-8", errors="replace")
            except (tech_checks.CheckError, httpx.HTTPError, OSError) as exc:
                problems.append(f"{sitemap}: {exc}")
                continue
            locations = [html.unescape(m) for m in _LOC.findall(text)]
            if "<sitemapindex" in text[:2000].lower():
                queue.extend(locations)
            else:
                pages.extend(locations)
    if queue:
        problems.append(f"{len(queue)} sitemap files were not read (limit reached)")
    unique = list(dict.fromkeys(pages))[:MAX_KNOWN_URLS]
    return unique, problems


def _inspect(gsc_server, site_url: str, page_url: str) -> dict:
    """Inspect one URL. Builds its own service, so it is safe in a worker thread."""
    try:
        service = gsc_server.get_gsc_service()
        response = service.urlInspection().index().inspect(
            body={"inspectionUrl": page_url, "siteUrl": site_url}).execute()
        status = (response.get("inspectionResult") or {}).get("indexStatusResult") or {}
        return {
            "url": page_url,
            "verdict": status.get("verdict", "UNKNOWN"),
            "coverage": status.get("coverageState", "Unknown"),
            "last_crawl": (status.get("lastCrawlTime") or "")[:10] or None,
            "robots": status.get("robotsTxtState"),
            "fetch": status.get("pageFetchState"),
            "google_canonical": status.get("googleCanonical"),
            "user_canonical": status.get("userCanonical"),
        }
    except Exception as exc:  # one bad URL must not sink the batch
        return {"url": page_url, "error": str(exc)[:300]}


async def index_watch_run(gsc_server, site_url: str, sitemap_url: str = "",
                          max_urls: int = 100) -> str:
    try:
        site_url = site_url.strip()
        max_urls = max(1, min(int(max_urls), MAX_URLS_PER_RUN))
        with _lock, _connect():
            pass  # fail early if storage is missing

        service = gsc_server.get_gsc_service()  # also refreshes the token once
        if sitemap_url.strip():
            sitemaps = [sitemap_url.strip()]
        else:
            listed = await gsc_server._execute(service.sitemaps().list(siteUrl=site_url))
            sitemaps = [s["path"] for s in listed.get("sitemap", []) if s.get("path")]
            if not sitemaps:
                raise ValueError("Search Console lists no sitemap for this property. "
                                 "Pass sitemap_url explicitly.")

        pages, problems = await _collect_sitemap_urls(sitemaps)
        if not pages:
            raise ValueError("No page URLs found in the sitemaps. " + "; ".join(problems[:3]))

        now = _now()
        with _lock, _connect() as conn:
            conn.execute("UPDATE watch_urls SET in_sitemap = 0 WHERE site_url = ?", (site_url,))
            conn.executemany(
                "INSERT INTO watch_urls (site_url, url, first_seen, in_sitemap) VALUES (?,?,?,1) "
                "ON CONFLICT (site_url, url) DO UPDATE SET in_sitemap = 1",
                [(site_url, page, now) for page in pages])
            # Least recently checked first, so repeated runs rotate through the sitemap.
            batch = [r["url"] for r in conn.execute(
                "SELECT url FROM watch_urls WHERE site_url = ? AND in_sitemap = 1 "
                "ORDER BY checked_at IS NOT NULL, checked_at, url LIMIT ?",
                (site_url, max_urls))]
            run_id = conn.execute(
                "INSERT INTO watch_runs (site_url, started_at, urls_in_sitemaps) VALUES (?,?,?)",
                (site_url, now, len(pages))).lastrowid

        semaphore = asyncio.Semaphore(INSPECT_CONCURRENCY)

        async def inspect(page: str) -> dict:
            async with semaphore:
                return await asyncio.to_thread(_inspect, gsc_server, site_url, page)

        results = await asyncio.gather(*[inspect(page) for page in batch])
        good = [r for r in results if "error" not in r]
        failed = [r for r in results if "error" in r]

        changes, by_coverage = [], {}
        with _lock, _connect() as conn:
            for r in good:
                by_coverage[r["coverage"]] = by_coverage.get(r["coverage"], 0) + 1
                old = conn.execute(
                    "SELECT coverage, checked_at FROM watch_urls WHERE site_url = ? AND url = ?",
                    (site_url, r["url"])).fetchone()
                if old and old["checked_at"] and old["coverage"] != r["coverage"]:
                    changes.append({"url": r["url"], "was": old["coverage"],
                                    "now": r["coverage"], "previous_check": old["checked_at"]})
                    conn.execute(
                        "INSERT INTO watch_changes (run_id, site_url, url, changed_at, "
                        "old_coverage, new_coverage) VALUES (?,?,?,?,?,?)",
                        (run_id, site_url, r["url"], now, old["coverage"], r["coverage"]))
                conn.execute(
                    "UPDATE watch_urls SET checked_at = ?, run_id = ?, verdict = ?, coverage = ?, "
                    "last_crawl = ?, robots = ?, fetch = ?, google_canonical = ?, "
                    "user_canonical = ? WHERE site_url = ? AND url = ?",
                    (now, run_id, r["verdict"], r["coverage"], r["last_crawl"], r["robots"],
                     r["fetch"], r["google_canonical"], r["user_canonical"], site_url, r["url"]))
            conn.execute("UPDATE watch_runs SET urls_checked = ?, errors = ? WHERE id = ?",
                         (len(good), len(failed), run_id))
            never = conn.execute(
                "SELECT COUNT(*) FROM watch_urls WHERE site_url = ? AND in_sitemap = 1 "
                "AND checked_at IS NULL", (site_url,)).fetchone()[0]

        payload = {
            "site_url": site_url, "run_id": run_id, "started_at": now,
            "urls_in_sitemaps": len(pages), "checked_this_run": len(good),
            "still_never_checked": never,
            "this_run_by_coverage": dict(sorted(by_coverage.items(), key=lambda kv: -kv[1])),
            "changes_since_previous_check": changes[:100],
            "not_indexed_this_run": [
                {"url": r["url"], "coverage": r["coverage"], "last_crawl": r["last_crawl"]}
                for r in good if r["verdict"] != "PASS"][:100],
        }
        if failed:
            payload["inspection_errors"] = {"count": len(failed), "first": failed[0]["error"]}
        if problems:
            payload["sitemap_problems"] = problems[:10]
        if never:
            payload["note"] = ("Run again to continue: each run takes the URLs checked "
                               "longest ago. Google allows 2,000 inspections a day per property.")
        return _json(payload)
    except (ValueError, StorageError, tech_checks.CheckError) as exc:
        return _error(exc)
    except Exception as exc:
        return _error(RuntimeError(f"{type(exc).__name__}: {exc}"))


def index_watch_report(site_url: str) -> str:
    try:
        site_url = site_url.strip()
        with _lock, _connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*), SUM(checked_at IS NOT NULL) FROM watch_urls "
                "WHERE site_url = ? AND in_sitemap = 1", (site_url,)).fetchone()
            if not total[0]:
                sites = [r[0] for r in conn.execute("SELECT DISTINCT site_url FROM watch_urls")]
                raise ValueError("No index watch data for this property yet; run "
                                 f"index_watch_run first. Properties with data: {sites or 'none'}.")
            coverage = conn.execute(
                "SELECT coverage, COUNT(*) AS n FROM watch_urls WHERE site_url = ? "
                "AND in_sitemap = 1 AND checked_at IS NOT NULL GROUP BY coverage ORDER BY n DESC",
                (site_url,)).fetchall()
            not_indexed = conn.execute(
                "SELECT url, coverage, last_crawl, checked_at FROM watch_urls WHERE site_url = ? "
                "AND in_sitemap = 1 AND checked_at IS NOT NULL AND verdict != 'PASS' "
                "ORDER BY checked_at DESC LIMIT 100", (site_url,)).fetchall()
            changes = conn.execute(
                "SELECT url, changed_at, old_coverage, new_coverage FROM watch_changes "
                "WHERE site_url = ? ORDER BY id DESC LIMIT 100", (site_url,)).fetchall()
            runs = conn.execute(
                "SELECT id, started_at, urls_in_sitemaps, urls_checked, errors FROM watch_runs "
                "WHERE site_url = ? ORDER BY id DESC LIMIT 15", (site_url,)).fetchall()
            dropped = conn.execute(
                "SELECT COUNT(*) FROM watch_urls WHERE site_url = ? AND in_sitemap = 0",
                (site_url,)).fetchone()[0]
        return _json({
            "site_url": site_url,
            "urls_in_sitemaps": total[0], "urls_checked_at_least_once": total[1] or 0,
            "urls_no_longer_in_sitemaps": dropped,
            "latest_state_by_coverage": {r["coverage"]: r["n"] for r in coverage},
            "not_indexed": [dict(r) for r in not_indexed],
            "recent_changes": [dict(r) for r in changes],
            "runs": [dict(r) for r in runs],
        })
    except (ValueError, StorageError) as exc:
        return _error(exc)
