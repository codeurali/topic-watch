"""HTTP fetchers: SearXNG, Google News RSS, Twitter API, direct RSS, DuckDuckGo."""
from __future__ import annotations

import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote_plus, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
    _CFFI_SESSION = cffi_requests.Session(impersonate="chrome124")
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False

UTC = timezone.utc
MAX_PER_QUERY = 8
TIMEOUT = 15

# Module-level state: disable DDG after first block, per-domain RSS cooldowns
_DDG_ENABLED = True
_RSS_BLOCKED_UNTIL: dict[str, datetime] = {}

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}


def _now() -> datetime:
    return datetime.now(UTC)


def canonical_url(url: str) -> str:
    if not url:
        return url
    parsed = urlparse(url)
    if parsed.netloc.endswith("google.com") and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        if "url" in qs:
            return qs["url"][0]
    return url


def strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", BeautifulSoup(text or "", "html.parser").get_text(" ")).strip()


def classify_source_type(url: str) -> str:
    u = (url or "").lower()
    if "x.com/" in u or "twitter.com/" in u:
        return "x_search"
    if "facebook.com/" in u:
        return "facebook_search"
    if "instagram.com/" in u:
        return "instagram_search"
    if "youtube.com/" in u or "youtu.be/" in u:
        return "youtube_search"
    return "web_search"


# ── Google News RSS ──────────────────────────────────────────────────────────

def fetch_google_news_rss(query: str, session: requests.Session) -> list[dict]:
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=fr&gl=FR&ceid=FR:fr"
    resp = session.get(url, timeout=TIMEOUT, headers=REQUEST_HEADERS)
    resp.raise_for_status()
    feed = feedparser.parse(resp.text)
    items: list[dict] = []
    for entry in feed.entries[:MAX_PER_QUERY]:
        src = ""
        if hasattr(entry, "source") and isinstance(entry.source, dict):
            src = entry.source.get("title", "")
        items.append({
            "source": f"google_news:{src or 'rss'}",
            "source_type": "news_rss",
            "query": query,
            "title": strip_tags(entry.get("title", "")),
            "snippet": strip_tags(entry.get("summary", "")),
            "url": canonical_url(entry.get("link", "")),
            "published_at": _parse_feedparser_date(
                entry.get("published_parsed") or entry.get("updated_parsed")
            ),
        })
    return items


# ── SearXNG ──────────────────────────────────────────────────────────────────

def fetch_searx_json(query: str, session: requests.Session, searx_base: str) -> list[dict]:
    resp = session.get(
        f"{searx_base}/search",
        params={"q": query, "format": "json"},
        timeout=TIMEOUT,
        headers=REQUEST_HEADERS,
    )
    resp.raise_for_status()
    data = resp.json()
    items: list[dict] = []
    for result in data.get("results", [])[:MAX_PER_QUERY]:
        final_url = canonical_url(result.get("url", ""))
        if not final_url:
            continue
        items.append({
            "source": f"searx:{result.get('engine') or 'meta'}",
            "source_type": classify_source_type(final_url),
            "query": query,
            "title": strip_tags(result.get("title", "")),
            "snippet": strip_tags(result.get("content", "")),
            "url": final_url,
            "published_at": None,
        })
    return items


# ── DuckDuckGo HTML (fallback) ───────────────────────────────────────────────

def fetch_ddg_html(query: str, session: requests.Session) -> list[dict]:
    global _DDG_ENABLED
    if not _DDG_ENABLED:
        return []
    try:
        resp = session.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers=REQUEST_HEADERS,
            timeout=5,
        )
        resp.raise_for_status()
    except requests.RequestException:
        _DDG_ENABLED = False
        return []
    soup = BeautifulSoup(resp.text, "html.parser")
    items: list[dict] = []
    for result in soup.select(".result")[:MAX_PER_QUERY]:
        a = result.select_one(".result__title a") or result.select_one("a.result__a")
        if not a:
            continue
        title = strip_tags(a.get_text(" "))
        href = canonical_url(a.get("href", ""))
        snippet_el = result.select_one(".result__snippet") or result.select_one(".result__extras__url")
        snippet = strip_tags(snippet_el.get_text(" ")) if snippet_el else ""
        items.append({
            "source": "duckduckgo_html",
            "source_type": classify_source_type(href),
            "query": query,
            "title": title,
            "snippet": snippet,
            "url": href,
            "published_at": None,
        })
    return items


# ── Direct RSS feeds ─────────────────────────────────────────────────────────

def fetch_rss_direct(url: str, session: requests.Session) -> list[dict]:
    """Fetch a RSS/Atom feed directly, with 1-hour cooldown on 429/403."""
    global _RSS_BLOCKED_UNTIL
    domain = urlparse(url).netloc
    blocked_until = _RSS_BLOCKED_UNTIL.get(domain)
    if blocked_until and _now() < blocked_until:
        print(
            f"WARN rss {domain}: cooldown until {blocked_until.strftime('%H:%M')} UTC",
            file=sys.stderr,
        )
        return []
    try:
        if CURL_CFFI_AVAILABLE:
            resp = _CFFI_SESSION.get(url, timeout=TIMEOUT)
        else:
            resp = session.get(url, timeout=TIMEOUT, headers=REQUEST_HEADERS)
        if resp.status_code == 429:
            _RSS_BLOCKED_UNTIL[domain] = _now() + timedelta(hours=1)
            print(f"WARN rss {domain}: 429 — cooldown 1h", file=sys.stderr)
            return []
        resp.raise_for_status()
    except Exception as exc:
        exc_str = str(exc)
        if "429" in exc_str or "Too Many" in exc_str or "403" in exc_str:
            _RSS_BLOCKED_UNTIL[domain] = _now() + timedelta(hours=1)
        print(f"WARN rss {domain}: {exc_str[:80]}", file=sys.stderr)
        return []

    feed = feedparser.parse(resp.text)
    items: list[dict] = []
    for entry in feed.entries[:MAX_PER_QUERY]:
        pub = _parse_feedparser_date(
            getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        )
        final_url = canonical_url(entry.get("link", ""))
        if not final_url:
            continue
        items.append({
            "source": f"rss:{domain.replace('www.', '')}",
            "source_type": "rss_feed",
            "query": url,
            "title": strip_tags(entry.get("title", "")),
            "snippet": strip_tags(entry.get("summary", "") or entry.get("description", "")),
            "url": final_url,
            "published_at": pub,
        })
    return items


def fetch_news_rss_direct(url: str, session: requests.Session) -> list[dict]:
    """Same as fetch_rss_direct but tags source_type as news_rss."""
    items = fetch_rss_direct(url, session)
    domain = urlparse(url).netloc.replace("www.", "")
    for i in items:
        i["source_type"] = "news_rss"
        i["source"] = f"news_rss:{domain}"
    return items


# ── Twitter / X ────────────────────────────────────────────

def fetch_twitter_search(query: str, session: requests.Session, api_key: str, *, blipbird: bool = False) -> list[dict]:
    """Read one Latest search page."""
    if not api_key:
        return []
    host = "api.blipbird.com" if blipbird else "api.twitterapi.io"
    try:
        resp = requests.get(
            f"https://{host}/twitter/tweet/advanced_search",
            params={"query": query, "queryType": "Latest"},
            headers={"x-api-key": api_key},
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            print(f"WARN {host}: HTTP {resp.status_code}", file=sys.stderr)
            return []
        resp.raise_for_status()
        cutoff = _now() - timedelta(days=2)
        results: list[dict] = []
        for t in resp.json().get("tweets", []):
            author = t.get("author") or {}
            username = author.get("userName", "unknown")
            tweet_id = t.get("id", "")
            text = t.get("text", "")
            pub = _parse_twitter_date(t.get("createdAt", ""))
            if pub < cutoff:
                continue
            results.append({
                "source": f"x:{username}",
                "source_type": "x_native",
                "query": query,
                "title": text[:120],
                "snippet": text,
                "url": t.get("url") or f"https://x.com/{username}/status/{tweet_id}",
                "published_at": pub.isoformat(),
            })
        return results
    except Exception as exc:
        print(f"WARN {host} search [{query[:60]}]: {exc}", file=sys.stderr)
        return []


def fetch_twitter_timeline(account: str, session: requests.Session, api_key: str, *, blipbird: bool = False) -> list[dict]:
    """Read one account timeline page."""
    if not api_key:
        return []
    host = "api.blipbird.com" if blipbird else "api.twitterapi.io"
    try:
        resp = requests.get(
            f"https://{host}/twitter/user/last_tweets",
            params={"userName": account},
            headers={"x-api-key": api_key},
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            print(f"WARN {host}: HTTP {resp.status_code}", file=sys.stderr)
            return []
        resp.raise_for_status()
        cutoff = _now() - timedelta(days=2)
        results: list[dict] = []
        page = resp.json()
        for t in page.get("tweets") or (page.get("data") or {}).get("tweets", []):
            author = t.get("author") or {}
            username = author.get("userName", account)
            tweet_id = t.get("id", "")
            text = t.get("text", "")
            pub = _parse_twitter_date(t.get("createdAt", ""))
            if pub < cutoff:
                continue
            results.append({
                "source": f"x:{username}",
                "source_type": "x_timeline",
                "query": f"timeline:{account}",
                "title": text[:120],
                "snippet": text,
                "url": t.get("url") or f"https://x.com/{username}/status/{tweet_id}",
                "published_at": pub.isoformat(),
            })
        return results
    except Exception as exc:
        print(f"WARN {host} timeline [{account}]: {exc}", file=sys.stderr)
        return []


# ── Helpers ──────────────────────────────────────────────────────────────────

def _parse_feedparser_date(value) -> str | None:
    if value is None:
        return None
    try:
        if hasattr(value, "tm_year"):
            return datetime(*value[:6], tzinfo=UTC).isoformat()
    except Exception:
        pass
    return None


def _parse_twitter_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%a %b %d %H:%M:%S +0000 %Y").replace(tzinfo=UTC)
    except Exception:
        return _now()
