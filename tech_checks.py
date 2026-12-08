"""
Technical SEO checks that do not need Search Console: redirects, robots.txt,
TLS certificate, DNS records and PageSpeed.

Every check that opens a connection first verifies that the host resolves only
to public internet addresses, so the server cannot be used to reach the private
network of the machine it runs on.
"""

import asyncio
import ipaddress
import json
import os
import socket
import ssl
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import dns.resolver
import httpx

USER_AGENT = "gsc-mcp-cloud/1.0 (technical SEO check)"
TIMEOUT = 15.0
MAX_REDIRECTS = 10
MAX_BODY = 512 * 1024


class CheckError(ValueError):
    """A problem with the input or the target that is safe to show the caller."""


def _hostname(value: str) -> str:
    """Accept a hostname or a URL and return the bare hostname."""
    value = value.strip()
    host = urlsplit(value).hostname if "://" in value else value.split("/")[0].split(":")[0]
    if not host:
        raise CheckError(f"Could not read a hostname from {value!r}.")
    return host.lower().rstrip(".")


def _assert_public(host: str) -> None:
    """Refuse hosts that are, or resolve to, anything but public addresses."""
    if host.endswith((".internal", ".local", ".localhost")) or host == "localhost":
        raise CheckError(f"{host} is not a public host.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise CheckError(f"{host} does not resolve: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise CheckError(f"{host} resolves to a non-public address and is not checked.")


def _clean_url(url: str) -> str:
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CheckError("Only http and https URLs are supported.")
    if parts.port not in (None, 80, 443):
        raise CheckError("Only the standard ports 80 and 443 are supported.")
    return url


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    await asyncio.to_thread(_assert_public, urlsplit(url).hostname)
    return await client.get(url, follow_redirects=False)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})


async def check_redirects(url: str) -> dict:
    """Follow a URL hop by hop and report the whole redirect chain."""
    current = _clean_url(url)
    hops, seen = [], set()
    async with _client() as client:
        for _ in range(MAX_REDIRECTS + 1):
            if current in seen:
                return {"start_url": url, "hops": hops, "final_url": current,
                        "problem": "redirect loop"}
            seen.add(current)
            _clean_url(current)
            response = await _get(client, current)
            hop = {"url": current, "status": response.status_code}
            location = response.headers.get("location")
            if response.is_redirect and location:
                hop["redirects_to"] = urljoin(current, location)
                hops.append(hop)
                current = hop["redirects_to"]
                continue
            hops.append(hop)
            break
        else:
            return {"start_url": url, "hops": hops, "final_url": current,
                    "problem": f"more than {MAX_REDIRECTS} redirects"}

    redirects = len(hops) - 1
    notes = []
    if redirects > 1:
        notes.append(f"chain of {redirects} redirects; one hop is better")
    if any(h["status"] in (302, 303, 307) for h in hops[:-1]):
        notes.append("temporary redirect in the chain; use 301 or 308 for permanent moves")
    if urlsplit(hops[-1]["url"]).scheme != "https":
        notes.append("final URL is not https")
    if hops[-1]["status"] >= 400:
        notes.append(f"final URL answers {hops[-1]['status']}")
    return {"start_url": url, "final_url": hops[-1]["url"], "final_status": hops[-1]["status"],
            "redirect_count": redirects, "hops": hops, "notes": notes}


async def check_robots(url: str, user_agent: str = "Googlebot") -> dict:
    """Read the site's robots.txt and say whether the URL may be crawled."""
    target = _clean_url(url)
    parts = urlsplit(target)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    async with _client() as client:
        chain = await check_redirects(robots_url)
        response = await _get(client, chain.get("final_url", robots_url))
    result = {"url": target, "robots_url": robots_url, "robots_status": response.status_code,
              "user_agent": user_agent}
    if chain.get("redirect_count"):
        result["robots_redirects_to"] = chain["final_url"]
    if response.status_code >= 500:
        result.update(allowed=False, note="robots.txt returns a server error; Google treats "
                      "the whole site as disallowed until it is reachable again")
        return result
    if response.status_code >= 400:
        result.update(allowed=True, note="no robots.txt; everything may be crawled")
        return result

    body = response.text[:MAX_BODY]
    parser = RobotFileParser()
    parser.parse(body.splitlines())
    lines = [line.strip() for line in body.splitlines()]
    result.update(
        allowed=parser.can_fetch(user_agent, target),
        sitemaps=[line.split(":", 1)[1].strip() for line in lines
                  if line.lower().startswith("sitemap:")],
        rule_lines=sum(1 for line in lines
                       if line.lower().startswith(("allow:", "disallow:"))),
        size_bytes=len(response.content),
    )
    return result


def _tls_blocking(host: str) -> dict:
    _assert_public(host)
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=TIMEOUT) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                version = tls.version()
    except ssl.SSLCertVerificationError as exc:
        return {"host": host, "valid": False, "problem": exc.verify_message or str(exc)}
    except (OSError, ssl.SSLError) as exc:
        return {"host": host, "valid": False, "problem": f"could not connect on 443: {exc}"}

    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
    days_left = (expires - datetime.now(timezone.utc)).days
    issuer = dict(item[0] for item in cert.get("issuer", ()))
    result = {
        "host": host, "valid": True, "protocol": version,
        "issuer": issuer.get("organizationName") or issuer.get("commonName"),
        "expires": expires.strftime("%Y-%m-%d"), "days_left": days_left,
        "names": [value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"][:20],
    }
    if days_left < 21:
        result["note"] = "certificate expires in less than three weeks"
    return result


async def check_tls(host_or_url: str) -> dict:
    """Validate the TLS certificate on port 443 and report when it expires."""
    return await asyncio.to_thread(_tls_blocking, _hostname(host_or_url))


def _dns_blocking(host: str) -> dict:
    resolver = dns.resolver.Resolver()
    resolver.lifetime = TIMEOUT
    records = {}
    for kind in ("A", "AAAA", "CNAME", "MX", "NS", "TXT", "CAA"):
        try:
            answer = resolver.resolve(host, kind)
            records[kind] = sorted(r.to_text().strip('"') for r in answer)[:25]
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN, dns.resolver.NoNameservers):
            continue
        except dns.exception.DNSException as exc:
            records[kind] = [f"lookup failed: {exc}"]
    result = {"host": host, "records": records}
    if not records:
        result["note"] = "no DNS records found; the name may not exist"
    verification = [t for t in records.get("TXT", []) if t.startswith("google-site-verification")]
    if verification:
        result["google_site_verification"] = verification
    return result


async def check_dns(host_or_url: str) -> dict:
    """List the public DNS records of a hostname."""
    return await asyncio.to_thread(_dns_blocking, _hostname(host_or_url))


async def page_speed(url: str, strategy: str = "mobile") -> dict:
    """PageSpeed Insights: lab score and Core Web Vitals field data for a URL."""
    target = _clean_url(url)
    strategy = strategy.lower()
    if strategy not in ("mobile", "desktop"):
        raise CheckError("strategy must be 'mobile' or 'desktop'.")
    params = {"url": target, "strategy": strategy, "category": "performance"}
    key = os.environ.get("PAGESPEED_API_KEY", "").strip()
    if key:
        params["key"] = key
    async with httpx.AsyncClient(timeout=90.0) as client:
        response = await client.get(
            "https://www.googleapis.com/pagespeedonline/v5/runPagespeed", params=params)
    if response.status_code != 200:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError):
            message = response.text[:300]
        hint = "" if key else " Without PAGESPEED_API_KEY the shared quota is small."
        raise CheckError(f"PageSpeed API answered {response.status_code}: {message}.{hint}")

    data = response.json()
    lighthouse = data.get("lighthouseResult", {})
    audits = lighthouse.get("audits", {})
    score = lighthouse.get("categories", {}).get("performance", {}).get("score")

    def lab(name):
        return audits.get(name, {}).get("displayValue")

    def field(source):
        metrics = (data.get(source) or {}).get("metrics") or {}
        return {name: {"p75": m.get("percentile"), "rating": m.get("category")}
                for name, m in metrics.items()} or None

    return {
        "url": lighthouse.get("finalDisplayedUrl", target), "strategy": strategy,
        "performance_score": round(score * 100) if score is not None else None,
        "lab": {"LCP": lab("largest-contentful-paint"), "CLS": lab("cumulative-layout-shift"),
                "TBT": lab("total-blocking-time"), "FCP": lab("first-contentful-paint"),
                "speed_index": lab("speed-index")},
        "field_data_url": field("loadingExperience"),
        "field_data_origin": field("originLoadingExperience"),
    }


async def run(check, *args) -> str:
    """Run a check and return JSON, turning expected failures into a clear error."""
    try:
        return json.dumps(await check(*args), indent=2, default=str)
    except CheckError as exc:
        return json.dumps({"error": str(exc)})
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"Request failed: {type(exc).__name__}: {exc}"})
