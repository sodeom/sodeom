"""
SearXNG-powered search backend for Sodeom.

Queries a SearXNG instance's JSON API to get web results, images, videos,
spell corrections, suggestions, infoboxes (wiki panels), and instant answers.
Uses only the local SearXNG instance.
"""

import html
import json
import logging
import re
import threading
import time
from urllib.parse import quote, urlparse

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Proxy configuration (for PythonAnywhere whitelist bypass)
# ---------------------------------------------------------------------------
import os

_PROXY_WORKER_URL = os.getenv(
    "PROXY_WORKER_URL", "https://myproxy.abdulhadijunaidahmedkhan.workers.dev"
).rstrip("/")
_USE_PROXY = bool(_PROXY_WORKER_URL)

if _USE_PROXY:
    logger.info("[Proxy] Cloudflare Worker proxy enabled: %s", _PROXY_WORKER_URL)
else:
    logger.info("[Proxy] Direct requests (no proxy configured)")

# ---------------------------------------------------------------------------
# SearXNG instance configuration
# ---------------------------------------------------------------------------
# Local SearXNG instance (started as subprocess by app.py)
_LOCAL_INSTANCE = "http://localhost:8888"

# External fallback (used when local fails or for remote access)
_EXTERNAL_INSTANCE = os.getenv("SEARXNG_URL", "").strip()
if _EXTERNAL_INSTANCE:
    _EXTERNAL_INSTANCE = _EXTERNAL_INSTANCE.rstrip("/")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html",
}

# Adult-content keyword blocklist — pre-compiled regex for fast matching
_ADULT_RE = re.compile(
    r"\b(?:porn|xxx|adult|sex|nude|nsfw|mature)\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Persistent HTTP session with connection pooling
# ---------------------------------------------------------------------------
_session = requests.Session()
_http_adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20)
_session.mount("http://", _http_adapter)
_session.mount("https://", _http_adapter)

# ---------------------------------------------------------------------------
# Outbound host allowlist
# ---------------------------------------------------------------------------
# PythonAnywhere free accounts can only reach allowlisted domains:
# https://www.pythonanywhere.com/whitelist/
# On by default so production never burns time timing out on unreachable hosts.
# Set SEARCH_ALLOWLIST_ONLY=0 to allow any host, or extend the list with
# SEARCH_ALLOWED_DOMAINS="example.com,searx.example.org".
_ALLOWLIST_ONLY = os.getenv("SEARCH_ALLOWLIST_ONLY", "1").strip().lower() in (
    "1", "true", "yes", "on",
)
_PA_ALLOWED_SUFFIXES = (
    "bing.com",
    "mm.bing.net",
    "workers.dev",
    "ytimg.com",
    "wikipedia.org",
    "wikimedia.org",
    "wiktionary.org",
)
_EXTRA_ALLOWED_SUFFIXES = tuple(
    d.strip().lower().lstrip(".")
    for d in os.getenv("SEARCH_ALLOWED_DOMAINS", "").split(",")
    if d.strip()
)
_ALLOWED_SUFFIXES = _PA_ALLOWED_SUFFIXES + _EXTRA_ALLOWED_SUFFIXES


def _host_allowed(url: str) -> bool:
    """True when `url` points at a host reachable from this deployment."""
    if not _ALLOWLIST_ONLY:
        return True
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return any(host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_SUFFIXES)


def _http_get(url: str, **kwargs):
    """requests.get that fails fast for non-allowlisted hosts."""
    if not _host_allowed(url):
        raise RuntimeError(f"host not on allowlist: {urlparse(url).hostname}")
    return _session.get(url, **kwargs)


def host_allowed(url: str) -> bool:
    """Public allowlist check for other modules (MCP fetch_url, etc.)."""
    return _host_allowed(url)


def _local_port_open(timeout: float = 0.3) -> bool:
    """Return True if local SearXNG is listening on localhost:8888."""
    try:
        resp = _http_get(f"{_LOCAL_INSTANCE}/healthz", timeout=timeout)
        return resp.status_code in (200, 404)
    except Exception:
        return False


def _ensure_local_searxng_started() -> None:
    if _local_start_disabled():
        return
    """Try to boot local SearXNG when localhost instance is unavailable.

    This keeps searches working in local/dev environments if the subprocess
    has died. In hosted environments that intentionally disable local start,
    start_searxng() will safely no-op.
    """
    if _local_port_open():
        return
    try:
        from core.services.searxng import start_searxng

        start_searxng()
        # Give the subprocess a short window to boot so this same request
        # can still return results instead of requiring a second refresh.
        for _ in range(6):
            if _local_port_open(timeout=0.5):
                return
            time.sleep(0.5)
    except Exception as e:
        logger.debug("[SearXNG] Local auto-start skipped: %s", e)


# ---------------------------------------------------------------------------
# In-memory TTL result cache (thread-safe, 5-minute TTL, max 300 entries)
# ---------------------------------------------------------------------------
_CACHE_TTL = 600  # seconds
_cache: dict = {}
_cache_lock = threading.Lock()


def _cache_get(key: str) -> "dict | None":
    with _cache_lock:
        entry = _cache.get(key)
    if entry is None:
        return None
    data, ts, ttl = entry
    if time.monotonic() - ts < ttl:
        return data
    with _cache_lock:
        _cache.pop(key, None)
    return None


def _cache_set(key: str, data: dict, ttl: int = _CACHE_TTL) -> None:
    with _cache_lock:
        if len(_cache) > 300:
            now = time.monotonic()
            stale = [k for k, (_, ts, item_ttl) in _cache.items() if now - ts >= item_ttl]
            for k in stale:
                _cache.pop(k, None)
        _cache[key] = (data, time.monotonic(), ttl)



def _local_start_disabled() -> bool:
    """True when running in external-only mode (typical on PythonAnywhere free)."""
    return os.getenv("SEARXNG_DISABLE_LOCAL_START", "").strip().lower() in ("1", "true", "yes", "on")


def _get_instances():
    """Return SearXNG instances to try.
    Tries local first (unless disabled), then external.
    """
    instances = []
    if not _local_start_disabled():
        instances.append(_LOCAL_INSTANCE)
    if (
        _EXTERNAL_INSTANCE
        and _EXTERNAL_INSTANCE != _LOCAL_INSTANCE
        and _host_allowed(_EXTERNAL_INSTANCE)
    ):
        instances.append(_EXTERNAL_INSTANCE)
    # External-only mode with no configured external instance (common on
    # PythonAnywhere free before SEARXNG_URL is set): return no local instance
    # and let callers fall back to the direct proxy search.
    return instances


_MAX_WEB_PAGES = 3
_SEARCH_MAX_PAGES = {
    "general": _MAX_WEB_PAGES,
    "videos": _MAX_WEB_PAGES,
    "images": 3,
    "news": 5,
}


def max_pages(category: str = "general") -> int:
    """Last page worth requesting for a category.

    The direct fallbacks have finite pagination (Brave stops at page 3, 360
    images serves about three pages, DDG images rate-limits after two).  A
    real SearXNG instance can paginate normally, so don't cap it.
    """
    if not (_local_start_disabled() and not _get_instances()):
        return 1000
    return _SEARCH_MAX_PAGES.get(category, _MAX_WEB_PAGES)


def _search_direct_via_proxy(query: str, page: int = 1) -> "dict | None":
    """Direct fallback for web search.

    Brave returns 20 results per page and honours its 0-based ``offset``
    parameter, so pages 1-3 come from Brave. Bing RSS is the page-1 fallback
    when Brave is rate-limited (it ignores ``first`` and always returns 10).
    """
    if not _USE_PROXY or page > _MAX_WEB_PAGES:
        return None

    brave = _search_direct_via_proxy_brave(query, page)
    if brave:
        return brave
    if page > 1:
        return None

    try:
        import requests
        import xml.etree.ElementTree as ET
        from urllib.parse import quote, unquote, urlparse, parse_qs

        url = f"https://www.bing.com/search?q={quote(query, safe='')}&format=rss"
        proxied = f"{_PROXY_WORKER_URL}/?url={quote(url, safe='')}"
        resp = _http_get(proxied, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code == 200:
            root = ET.fromstring(resp.text)
            results = []
            seen = set()
            for item in root.findall(".//item")[:10]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = (item.findtext("description") or "").strip()
                if not title or not link or link in seen:
                    continue
                seen.add(link)
                # Use real destination URL if Bing wraps it.
                try:
                    parsed = urlparse(link)
                    if "bing.com" in (parsed.netloc or "") and "apiclick.aspx" in (parsed.path or ""):
                        qs = parse_qs(parsed.query)
                        if "url" in qs:
                            link = unquote(qs["url"][0])
                except Exception:
                    pass
                results.append(
                    {
                        "title": title[:120],
                        "url": link,
                        "pretty_url": link,
                        "content": desc[:220],
                        "engine": "bing",
                    }
                )
            if results:
                return {
                    "results": results,
                    "answers": [],
                    "suggestions": [],
                    "infoboxes": [],
                }
    except Exception as e:
        logger.debug("[Direct Bing RSS] Fallback failed: %s", e)

    return None


def _search_direct_via_proxy_brave(query: str, page: int = 1) -> "dict | None":
    """Fallback: search directly via proxy using Brave."""
    if not _USE_PROXY:
        return None
    try:
        import requests

        url = f"https://search.brave.com/search?q={quote(query, safe='')}"
        if page > 1:
            # Brave pages are 0-based.
            url += f"&offset={page - 1}"
        proxied = f"{_PROXY_WORKER_URL}/?url={quote(url, safe='')}"
        resp = _http_get(
            proxied,
            timeout=15,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0 Safari/537.36"
                )
            },
        )
        if resp.status_code != 200:
            return None

        results = _parse_brave_results(resp.text)
        if results:
            return {
                "results": results,
                "answers": [],
                "suggestions": [],
                "infoboxes": [],
            }
    except Exception as e:
        logger.debug("[Direct] Fallback failed: %s", e)
    return None


def _brave_destination(pretty: str, fallback: str) -> str:
    """Rebuild a display URL from Brave's pretty URL line.

    Brave wraps result links in ``search.brave.com/go/v1/<token>``.  Its
    ``snippet-url`` element contains the site as text
    (``https:// en.wikipedia.org › wiki › Cat``); this is a shortened
    breadcrumb, so only the host part is guaranteed to be accurate.
    """
    if not pretty:
        return fallback
    text = re.sub(r"\s*›\s*", "/", pretty)
    text = re.sub(r"^(https?):\s*/\s*/\s*", r"\1://", text)
    text = text.replace(" ", "")
    if not text.startswith(("http://", "https://")):
        return fallback
    try:
        host = text.split("/")[2]
    except IndexError:
        return fallback
    if "." not in host or host.endswith("search.brave.com"):
        return fallback
    return text


def _parse_brave_results(html: str, limit: int = 20) -> list[dict]:
    """Extract clean title/url/description from Brave SERP HTML (regex, fast)."""
    import html as _html
    from urllib.parse import urlparse

    def _strip(text: str) -> str:
        text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = _html.unescape(text)
        return " ".join(text.split())

    results = []
    seen_urls = set()
    marker = "<div class=\"snippet"
    pos = 0
    while len(results) < limit:
        start = html.find(marker, pos)
        if start < 0:
            break
        nxt = html.find(marker, start + 1)
        seg = html[start:nxt] if nxt >= 0 else html[start:]
        # Only web result cards carry data-type="web".
        if 'data-type="web"' not in seg:
            pos = start + 1 if nxt < 0 else nxt
            continue

        link_match = re.search(r'<a href="((?:https?://|/go/)[^"]+)"', seg)
        if not link_match:
            pos = start + 1 if nxt < 0 else nxt
            continue

        href = link_match.group(1)
        if href.startswith("/"):
            href = "https://search.brave.com" + href

        title_match = re.search(
            r'class="title search-snippet-title[^"]*"[^>]*>(.*?)</div>', seg, re.S
        )
        title = _strip(title_match.group(1)) if title_match else ""

        pretty_match = re.search(
            r'class="snippet-url[^"]*"[^>]*>(.*?)</cite>', seg, re.S
        )
        pretty = _strip(pretty_match.group(1)) if pretty_match else ""

        content_match = re.search(
            r'class="content[^"]*"[^>]*>(.*?)</div>', seg, re.S
        )
        desc = _strip(content_match.group(1)) if content_match else ""
        desc = " ".join(desc.split())[:220]

        if not title_match and not content_match:
            # Skip empty/nav cards
            pos = start + 1 if nxt < 0 else nxt
            continue

        # Brave wraps clicks in /go/v1/<token>.  The token resolves to the
        # real site, while the pretty line is only a shortened breadcrumb, so
        # keep the redirect as the link and use the breadcrumb for display.
        url = href
        if url in seen_urls:
            pos = start + 1 if nxt < 0 else nxt
            continue
        seen_urls.add(url)

        display_url = _brave_destination(pretty, "") or url
        parsed = urlparse(display_url)
        display = parsed.netloc
        if display.startswith("www."):
            display = display[4:]
        if not display:
            display = urlparse(url).netloc

        if not title:
            title = display or url[:60]

        results.append(
            {
                "title": title[:120],
                "url": url,
                "pretty_url": display[:120],
                "content": desc,
                "engine": "brave",
            }
        )

        pos = start + 1 if nxt < 0 else nxt

    return results


_IMAGES_PER_PAGE = 50


def _search_images_ddg(query: str, page: int = 1) -> "dict | None":
    """DuckDuckGo image JSON via the worker proxy (real pagination via ``s``)."""
    if not _USE_PROXY:
        return None
    cache_key = f"ddg-images:{query.strip().lower()}:{page}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        from urllib.parse import quote

        ddg_headers = {
            "User-Agent": HEADERS["User-Agent"],
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": "https://duckduckgo.com/",
        }
        offset = max(0, (page - 1) * _IMAGES_PER_PAGE)

        # 1. Get a vqd token from the image search page.
        token_url = (
            "https://duckduckgo.com/?q="
            f"{quote(query, safe='')}&iar=images&iax=images&ia=images"
        )
        resp = _http_get(
            _proxy_url(token_url), timeout=12, headers=ddg_headers
        )
        if resp.status_code != 200:
            return None
        token_match = re.search(r'vqd=["\']?([\d-]+)', resp.text)
        if not token_match:
            return None
        vqd = token_match.group(1)

        # 2. Fetch the JSON result page. DDG sometimes answers 403/202 under
        # load, so retry a few times with a short backoff before giving up.
        json_url = (
            "https://duckduckgo.com/i.js?l=us-en&o=json&q="
            f"{quote(query, safe='')}&vqd={vqd}&f=,,,&p=1&s={offset}"
        )
        payload = None
        for attempt in range(3):
            resp = _http_get(
                _proxy_url(json_url), timeout=12, headers=ddg_headers
            )
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except ValueError:
                    payload = None
                if payload:
                    break
            if attempt < 2:
                time.sleep(0.5 + attempt * 0.5)
        if not payload:
            return None

        results = []
        seen = set()
        for item in payload.get("results", []):
            img_url = _image_url(
                item.get("image") or item.get("thumbnail") or ""
            )
            if not img_url or img_url in seen:
                continue
            seen.add(img_url)
            width, height = item.get("width"), item.get("height")
            results.append(
                {
                    "title": (item.get("title") or "").strip()[:120] or query,
                    "url": item.get("url") or img_url,
                    "img_src": img_url,
                    "thumbnail": _image_url(
                        item.get("thumbnail") or img_url
                    ),
                    "source": item.get("source") or "duckduckgo",
                    "resolution": f"{width}x{height}" if width and height else "",
                    "engine": "duckduckgo",
                }
            )
            if len(results) >= _IMAGES_PER_PAGE:
                break

        if results:
            data = {
                "results": results,
                "answers": [],
                "suggestions": [],
                "infoboxes": [],
            }
            _cache_set(cache_key, data, ttl=300)
            return data
    except Exception as e:
        logger.debug("[Direct Images/DDG] Fallback failed: %s", e)
    return None


def _search_images_bing(query: str) -> "dict | None":
    """Bing Images fallback (first page only: Bing ignores ``first`` for bots)."""
    cache_key = f"bing-images:{query.strip().lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        import requests
        from urllib.parse import quote
        # Ask for a bigger batch than the default 10.
        url = f"https://www.bing.com/images/search?q={quote(query, safe='')}&count=35"
        sources = []
        # bing.com is on the PythonAnywhere allowlist, so try it directly first.
        try:
            resp = _http_get(
                url,
                timeout=12,
                headers={
                    "User-Agent": HEADERS["User-Agent"],
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            if resp.status_code == 200:
                sources.append(resp.text)
        except Exception as e:
            logger.debug("[Direct Images/Bing] Direct failed: %s", e)

        if _USE_PROXY:
            try:
                proxied = f"{_PROXY_WORKER_URL}/?url={quote(url, safe='')}"
                resp = _http_get(
                    proxied,
                    timeout=15,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                )
                if resp.status_code == 200:
                    sources.append(resp.text)
            except Exception as e:
                logger.debug("[Direct Images/Bing] Proxy failed: %s", e)

        results = []
        seen = set()
        for text in sources:
            for raw_m in re.findall(r'm="(\{[^"]*\})"', text):
                m_data = raw_m.replace("&quot;", "\"").replace("&#39;", "'")
                try:
                    data = json.loads(m_data)
                except Exception:
                    continue

                purl = html.unescape(data.get("purl", "") or "")
                img_url = html.unescape(
                    data.get("turl", "") or data.get("iurl", "") or data.get("murl", "") or ""
                )
                if not img_url or img_url in seen:
                    continue
                seen.add(img_url)

                title = purl.split("/")[-1] if purl else query
                title = title.replace("-", " ").replace("_", " ").title()[:50]

                results.append(
                    {
                        "title": title,
                        "url": purl,
                        "img_src": img_url,
                        "thumbnail": img_url,
                        "source": "bing_images",
                        "resolution": "",
                        "engine": "bing_images",
                    }
                )
                if len(results) >= 35:
                    break
            if results:
                break

        if results:
            data = {"results": results, "answers": [], "suggestions": [], "infoboxes": []}
            _cache_set(cache_key, data, ttl=600)
            return data
    except Exception as e:
        logger.debug("[Direct Images/Bing] Fallback failed: %s", e)
    return None


def _search_images_so(query: str, page: int = 1) -> "dict | None":
    """360 image search via the worker: one request returns ~110 images.

    The endpoint returns a large first batch and ignores ``pn``, so cache the
    whole batch once and slice it for subsequent pages.
    """
    if not _USE_PROXY:
        return None
    cache_key = f"so-images:{query.strip().lower()}"
    cached = _cache_get(cache_key)
    if cached is None:
        try:
            from urllib.parse import urlencode

            url = "https://image.so.com/j?" + urlencode(
                {"q": query, "src": "srp", "sn": 0, "pn": _IMAGES_PER_PAGE}
            )
            resp = _http_get(
                _proxy_url(url),
                timeout=15,
                headers={
                    "User-Agent": HEADERS["User-Agent"],
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            results = []
            seen = set()
            for item in payload.get("list") or []:
                thumb = _image_url(item.get("thumb") or "")
                img = _image_url(item.get("img") or "")
                img_url = thumb or img
                if not img_url or img_url in seen:
                    continue
                seen.add(img_url)
                link = (item.get("link") or "").strip()
                if not link.startswith(("http://", "https://")):
                    link = img_url
                width, height = item.get("width"), item.get("height")
                results.append(
                    {
                        "title": (item.get("title") or "").strip()[:120] or query,
                        "url": link,
                        "img_src": img_url,
                        "thumbnail": thumb or img_url,
                        "source": item.get("site") or "image.so.com",
                        "resolution": f"{width}x{height}" if width and height else "",
                        "engine": "360",
                    }
                )
            if results:
                cached = results
                _cache_set(cache_key, cached, ttl=600)
        except Exception as e:
            logger.debug("[Direct Images/360] Fallback failed: %s", e)
            return None

    if not cached:
        return None
    start = max(0, (page - 1) * _IMAGES_PER_PAGE)
    chunk = cached[start : start + _IMAGES_PER_PAGE]
    if not chunk:
        return None
    return {
        "results": chunk,
        "answers": [],
        "suggestions": [],
        "infoboxes": [],
    }


def _search_images_direct(query: str, page: int = 1) -> "dict | None":
    """Fallback: 360 (paginated from a cached batch), then DDG/Bing."""
    data = _search_images_so(query, page)
    if data and data.get("results"):
        return data

    if page == 1:
        # Bing ignores ``first`` for anonymous requests, so it only serves page 1.
        return _search_images_bing(query) or _search_images_ddg(query, page)
    return _search_images_ddg(query, page)


# ---------------------------------------------------------------------------
# Low-level query helpers
# ---------------------------------------------------------------------------


def _proxy_url(url: str) -> str:
    """Convert URL to proxied URL if proxy is configured."""
    if not _USE_PROXY:
        return url
    return f"{_PROXY_WORKER_URL}?url={quote(url, safe='')}"


def _fetch_instance(base_url: str, params: dict, timeout: int) -> "dict | None":
    """Fetch one SearXNG instance. Returns parsed dict or None on failure."""
    try:
        # Build the search URL
        search_url = f"{base_url}/search"

        # Use proxy if configured (except for localhost)
        if _USE_PROXY and not base_url.startswith("http://localhost"):
            # Proxy the entire URL with query parameters
            from urllib.parse import urlencode

            full_url = f"{search_url}?{urlencode(params)}"
            proxied_url = _proxy_url(full_url)
            resp = _http_get(
                proxied_url,
                headers=HEADERS,
                timeout=timeout,
            )
        else:
            # Direct request (localhost or no proxy)
            resp = _http_get(
                search_url,
                params=params,
                headers=HEADERS,
                timeout=timeout,
            )

        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return data
    except Exception as e:
        logger.debug("[SearXNG] %s failed: %s", base_url, e)
    return None


# How long to wait before retrying when SearXNG returns no results
_RETRY_DELAY = 0.3  # seconds
_MAX_RETRIES = 1


def _query_searxng(params: dict, timeout: int = 6) -> "dict | None":
    """
    Query SearXNG instances with automatic retry.
    Local-only mode retries the localhost instance up to _MAX_RETRIES times.
    Only responses with actual results are cached.
    """
    params = {**params, "format": "json"}
    params.setdefault("safesearch", "1")

    if _local_start_disabled():
        timeout = min(timeout, 6)

    # If local instance is part of the fallback chain and currently down,
    # attempt to start it in the background before querying.
    _ensure_local_searxng_started()

    # --- Cache check ---
    cache_key = json.dumps(params, sort_keys=True)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    retries = 1 if _local_start_disabled() else _MAX_RETRIES

    last: "dict | None" = None
    last_instance = None
    for instance in _get_instances():
        logger.debug("[SearXNG] Trying instance: %s", instance)
        for attempt in range(retries):
            data = _fetch_instance(instance, params, timeout=timeout)
            # If we got results, cache and return
            if data is not None and data.get("results"):
                _cache_set(cache_key, data)
                return data
            # Track last valid response
            if data is not None:
                last = data
                last_instance = instance
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_DELAY)

        # If local failed/empty and we have external, continue to next
        if instance == _LOCAL_INSTANCE and _EXTERNAL_INSTANCE:
            logger.debug("[SearXNG] Local empty, trying external...")
            continue

    # If no results, try direct web search via proxy. Only for the web/general
    # vertical: image/video/news callers have their own dedicated fallbacks and
    # must never receive web results (they have no image/thumbnail fields).
    if not last or not last.get("results"):
        category = (params.get("categories") or "general").split(",")[0].strip().lower()
        if category in ("", "general"):
            query = params.get("q", "")
            logger.debug("[SearXNG] Trying direct search for: %s", query)
            direct = _search_direct_via_proxy(query, params.get("pageno", 1))
            if direct and direct.get("results"):
                _cache_set(cache_key, direct)
                return direct

    # Cache empty/error responses briefly to reduce repeated slow upstream calls.
    if last is not None and not last.get("results"):
        _cache_set(cache_key, last, ttl=60)

    # Return empty-but-structured response rather than None so callers can
    # distinguish "SearXNG reachable but no results" from "SearXNG down".
    return last


# ---------------------------------------------------------------------------
# Content filter
# ---------------------------------------------------------------------------


def _is_safe(text: str) -> bool:
    """Return False if text contains adult keywords."""
    return not _ADULT_RE.search(text)


def _filter_results(results: list[dict]) -> list[dict]:
    """Remove results whose title, URL or description contain adult keywords."""
    safe = []
    for r in results:
        combined = " ".join(str(r.get(k, "")) for k in ("title", "url", "content"))
        if _is_safe(combined):
            safe.append(r)
    return safe


def _search_videos_direct(query: str, page: int = 1) -> "dict | None":
    """Direct fallback for videos (free-plan): reuse Brave results for video-friendly links."""
    if not _USE_PROXY:
        return None
    try:
        data = _search_direct_via_proxy(f"{query} site:youtube.com", page)
        if not (data and data.get("results")):
            data = _search_direct_via_proxy(query, page)
        if not (data and data.get("results")):
            return None
        def _yt_thumb(url: str) -> str:
            m = re.search(r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/embed/)([A-Za-z0-9_-]{11})", url or "")
            return f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg" if m else ""

        results = [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "thumbnail": _yt_thumb(r.get("url", "")),
                "length": "",
                "author": "",
                "source": "brave",
                "engine": "brave",
                "publishedDate": "",
                "content": r.get("content", ""),
                "iframe_src": "",
            }
            for r in data["results"]
        ]
        return {"results": results, "answers": [], "suggestions": [], "infoboxes": []}
    except Exception as e:
        logger.debug("[Direct Videos] Fallback failed: %s", e)
    return None


def _search_news_direct(query: str, page: int = 1) -> "dict | None":
    """Direct fallback for news via Bing News RSS (paginated with ``first``)."""
    if not _USE_PROXY:
        return None
    try:
        import xml.etree.ElementTree as ET
        from urllib.parse import quote, unquote, urlparse, parse_qs

        first = max(0, (page - 1) * 10) + 1
        url = (
            f"https://www.bing.com/news/search?q={quote(query, safe='')}"
            f"&format=rss&first={first}&count=20"
        )
        proxied = f"{_PROXY_WORKER_URL}/?url={quote(url, safe='')}"
        import requests

        resp = _http_get(
            proxied, timeout=12, headers={"User-Agent": "Mozilla/5.0"}
        )
        if resp.status_code != 200:
            return None

        root = ET.fromstring(resp.text)
        results = []
        for item in root.findall(".//item")[:20]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = (item.findtext("description") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            # Elements live in a namespace equal to the request URL, so match by local name.
            source = ""
            thumb = ""
            for el in item:
                local = el.tag.split("}")[-1]
                if local == "Source" and (el.text or "").strip():
                    source = el.text.strip()
                elif local == "Image" and (el.text or "").strip():
                    thumb = el.text.strip()
            # Extract real article URL from Bing redirect (optional)
            try:
                parsed = urlparse(link)
                if "apiclick.aspx" in (parsed.path or ""):
                    qs = parse_qs(parsed.query)
                    if "url" in qs:
                        link = unquote(qs["url"][0])
            except Exception:
                pass
            # Upgrade http thumbnails to https to avoid mixed-content blocking.
            if thumb.startswith("http://"):
                thumb = "https://" + thumb[len("http://"):]
            results.append(
                {
                    "title": title,
                    "url": link,
                    "content": desc,
                    "publishedDate": pub,
                    "source": source or "bing_news",
                    "engine": "bing_news",
                    "thumbnail": thumb,
                    "img_src": thumb,
                }
            )
        if not results:
            return None
        return {"results": results, "answers": [], "suggestions": [], "infoboxes": []}
    except Exception as e:
        logger.debug("[Direct News] Fallback failed: %s", e)
    return None


def _search_wiki_direct(query: str) -> "dict | None":
    """Direct fallback for wiki via Wikipedia opensearch (fast JSON)."""
    if not _USE_PROXY:
        return None
    try:
        import requests

        url = "https://en.wikipedia.org/w/api.php?" + "action=opensearch&format=json&limit=5&search=" + quote(query, safe="")
        proxied = f"{_PROXY_WORKER_URL}/?url={quote(url, safe='')}"
        resp = _http_get(proxied, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, list) or len(data) < 4:
            return None
        titles, descs, urls = data[1], data[2], data[3]
        results = []
        for t, d, u in zip(titles, descs, urls):
            results.append({"title": t, "url": u, "content": d})
        if not results:
            return None
        return {"results": results, "answers": [], "suggestions": [], "infoboxes": []}
    except Exception as e:
        logger.debug("[Direct Wiki] Fallback failed: %s", e)
    return None


# ---------------------------------------------------------------------------
# Public API – Web search
# ---------------------------------------------------------------------------


def search_web(query: str, page: int = 1, language: str = "en") -> dict:
    params = {
        "q": query,
        "categories": "general",
        "pageno": page,
        "language": language,
        # No engine restriction — let SearXNG use whatever is enabled in
        # settings_local.yml so the query works on any deployment
    }
    data = _query_searxng(params, timeout=6)

    if data is None:
        return _empty_response(query, page)

    # Normalise result keys to what the templates expect
    results = []
    for r in data.get("results", []):
        link = r.get("url", "") or r.get("link", "")
        pretty = r.get("pretty_url", "") or r.get("prettyUrl", "")
        if not pretty and link:
            from urllib.parse import urlparse

            parsed = urlparse(link)
            pretty = parsed.netloc + parsed.path
            if pretty.endswith("/"):
                pretty = pretty[:-1]
            if pretty.startswith("www."):
                pretty = pretty[4:]
        results.append(
            {
                "title": r.get("title", ""),
                "link": link,
                "description": r.get("content", "") or r.get("description", ""),
                "engine": r.get("engine", ""),
                "engines": r.get("engines", []),
                "score": r.get("score", 0),
                "category": r.get("category", "general"),
                "pretty_url": pretty,
                "parsed_url": r.get("parsed_url", []),
                "thumbnail": r.get("thumbnail", ""),
                "img_src": r.get("img_src", ""),
            }
        )

    results = _filter_results_normalised(results)

    return {
        "results": results,
        "suggestions": list(data.get("suggestions", [])),
        "corrections": list(data.get("corrections", [])),
        "infoboxes": list(data.get("infoboxes", [])),
        "answers": list(data.get("answers", [])),
        "query": query,
        "page": page,
        "number_of_results": data.get("number_of_results", len(results)),
    }


# ---------------------------------------------------------------------------
# Public API – Image search
# ---------------------------------------------------------------------------


def _image_url(value: str) -> str:
    """Make an image URL absolute and https where possible."""
    u = (value or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        base = _EXTERNAL_INSTANCE or _LOCAL_INSTANCE
        u = base.rstrip("/") + u
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    return u


def _normalize_images(data: dict) -> list:
    """Keep only results that carry a real image URL (never a page URL)."""
    images = []
    for r in data.get("results", []):
        img_url = _image_url(
            r.get("img_src")
            or r.get("thumbnail_src")
            or r.get("thumbnail")
            or ""
        )
        if not img_url:
            continue
        thumb = _image_url(
            r.get("thumbnail_src") or r.get("thumbnail") or img_url
        )
        combined = f"{r.get('title', '')} {img_url}"
        if not _is_safe(combined):
            continue
        images.append(
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),  # page URL
                "img_src": img_url,  # full-size image
                "thumbnail": thumb,  # thumbnail
                "source": r.get("source", r.get("engine", "")),
                "resolution": r.get("resolution", ""),
                "engine": r.get("engine", ""),
            }
        )
    return images


def search_images(query: str, page: int = 1, language: str = "en") -> dict:
    params = {
        "q": query,
        "categories": "images",
        "pageno": page,
        "language": language,
    }
    if _local_start_disabled() and not _EXTERNAL_INSTANCE:
        data = None
    else:
        data = _query_searxng(params, timeout=6)

    images = _normalize_images(data) if data else []

    # If SearXNG returned no usable image URLs (e.g. a web-results fallback),
    # use the direct paginated image fallback instead.
    if not images:
        direct = _search_images_direct(query, page)
        if direct and direct.get("results"):
            data = direct
            images = _normalize_images(direct)

    if data is None:
        return _empty_response(query, page)

    return {
        "results": images,
        "suggestions": list(data.get("suggestions", [])),
        "corrections": list(data.get("corrections", [])),
        "query": query,
        "page": page,
        "number_of_results": data.get("number_of_results", len(images)),
    }


# ---------------------------------------------------------------------------
# Public API – Single image URL (for /placeholder)
# ---------------------------------------------------------------------------


def search_first_image_url(query: str, count: int = 3) -> list[str]:
    """
    Fetch the first `count` image URLs for a query.
    Returns a list of img_src strings.
    """
    params = {
        "q": query,
        "categories": "images",
        "pageno": 1,
    }
    if _local_start_disabled() and not _EXTERNAL_INSTANCE:
        data = None
    else:
        data = _query_searxng(params, timeout=6)
    if data is None or not data.get("results"):
        direct = _search_images_direct(query)
        if direct and direct.get("results"):
            data = direct
    if data is None:
        return []
    urls = []
    for r in data.get("results", []):
        img = _image_url(r.get("img_src") or r.get("thumbnail_src") or r.get("thumbnail") or "")
        if img and _is_safe(f"{r.get('title', '')} {img}"):
            urls.append(img)
            if len(urls) >= count:
                break
    return urls


# ---------------------------------------------------------------------------
# Public API – Video search
# ---------------------------------------------------------------------------


def search_videos(query: str, page: int = 1, language: str = "en") -> dict:
    params = {
        "q": query,
        "categories": "videos",
        "pageno": page,
        "language": language,
    }
    if _local_start_disabled() and not _EXTERNAL_INSTANCE:
        data = None
    else:
        data = _query_searxng(params, timeout=6)

    if data is None or not data.get("results"):
        direct = _search_videos_direct(query, page)
        if direct and direct.get("results"):
            data = direct

    if data is None:
        return _empty_response(query, page)

    videos = []
    for r in data.get("results", []):
        combined = f"{r.get('title', '')} {r.get('url', '')}"
        if not _is_safe(combined):
            continue
        videos.append(
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "thumbnail": (
                    r.get("thumbnail", "")
                    or r.get("img_src", "")
                    or r.get("thumbnail_src", "")
                ),
                "length": r.get("length", ""),
                "author": r.get("author", ""),
                "source": r.get("source", r.get("engine", "")),
                "engine": r.get("engine", ""),
                "publishedDate": r.get("publishedDate", ""),
                "content": r.get("content", ""),
                "iframe_src": r.get("iframe_src", ""),
            }
        )

    return {
        "results": videos,
        "suggestions": list(data.get("suggestions", [])),
        "corrections": list(data.get("corrections", [])),
        "query": query,
        "page": page,
        "number_of_results": data.get("number_of_results", len(videos)),
    }


# ---------------------------------------------------------------------------
# Public API – News search
# ---------------------------------------------------------------------------


def search_news(query: str, page: int = 1, language: str = "en") -> dict:
    """News search via SearXNG."""
    params = {
        "q": query,
        "categories": "news",
        "pageno": page,
        "language": language,
    }
    if _local_start_disabled() and not _EXTERNAL_INSTANCE:
        data = None
    else:
        data = _query_searxng(params, timeout=6)

    if data is None or not data.get("results"):
        direct = _search_news_direct(query, page)
        if direct and direct.get("results"):
            data = direct

    if data is None:
        return _empty_response(query, page)

    news = []
    for r in data.get("results", []):
        combined = f"{r.get('title', '')} {r.get('url', '')}"
        if not _is_safe(combined):
            continue
        news.append(
            {
                "title": r.get("title", ""),
                "link": r.get("url", ""),
                "description": r.get("content", ""),
                "source": r.get("source", r.get("engine", "")),
                "engine": r.get("engine", ""),
                "publishedDate": r.get("publishedDate", ""),
                "thumbnail": (r.get("thumbnail", "") or r.get("img_src", "")).replace("http://", "https://", 1),
            }
        )

    return {
        "results": news,
        "suggestions": list(data.get("suggestions", [])),
        "corrections": list(data.get("corrections", [])),
        "query": query,
        "page": page,
        "number_of_results": data.get("number_of_results", len(news)),
    }


# ---------------------------------------------------------------------------
# Public API – Wiki / Infobox lookup
# ---------------------------------------------------------------------------


def search_wiki(query: str, language: str = "en") -> dict:
    """
    Fetch infoboxes and answers for a query (used by the /wiki route).
    Queries the 'general' category and extracts infoboxes + answers.
    Also queries Wikipedia engine specifically.
    """
    params = {
        "q": query,
        "categories": "general",
        "pageno": 1,
        "language": language,
        "engines": "wikipedia,wikidata,duckduckgo",
    }

    if _local_start_disabled() and not _EXTERNAL_INSTANCE:
        data = None
    else:
        data = _query_searxng(params, timeout=6)

    if data is None or not data.get("results"):
        direct = _search_wiki_direct(query)
        if direct and direct.get("results"):
            data = direct

    if data is None:
        return {
            "infoboxes": [],
            "answers": [],
            "results": [],
            "suggestions": [],
            "query": query,
        }

    return {
        "infoboxes": list(data.get("infoboxes", [])),
        "answers": list(data.get("answers", [])),
        "results": [
            {
                "title": r.get("title", ""),
                "link": r.get("url", ""),
                "description": r.get("content", ""),
                "engine": r.get("engine", ""),
            }
            for r in data.get("results", [])[:5]
        ],
        "suggestions": list(data.get("suggestions", [])),
        "query": query,
    }


# ---------------------------------------------------------------------------
# Backward-compatible main() for existing code
# ---------------------------------------------------------------------------


def main(query: str, page: int = 1) -> list[dict]:
    """
    Backward-compatible entry point.
    Returns a flat list of result dicts with {title, link, description}.
    """
    data = search_web(query, page)
    return data.get("results", [])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _empty_response(query: str, page: int) -> dict:
    return {
        "results": [],
        "suggestions": [],
        "corrections": [],
        "infoboxes": [],
        "answers": [],
        "query": query,
        "page": page,
        "number_of_results": 0,
    }


def _filter_results_normalised(results: list[dict]) -> list[dict]:
    """Filter normalised results (with 'link' key instead of 'url')."""
    safe = []
    for r in results:
        combined = " ".join(str(r.get(k, "")) for k in ("title", "link", "description"))
        if _is_safe(combined):
            safe.append(r)
    return safe
