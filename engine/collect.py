"""Build query list from config and run the collection pipeline."""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from engine import fetch as F
from engine.classify import event_relevant, classify_tone, classify_risk, likely_recent

UTC = timezone.utc


@dataclass
class Item:
    item_hash: str
    source: str
    source_type: str
    query: str
    title: str
    snippet: str
    url: str
    domain: str
    published_at: str | None
    discovered_at: str
    tone: str
    risk: str


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _normalize_title_key(title: str) -> str:
    text = _normalize_ws(title).lower()
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def _compute_hash(title: str) -> str:
    return hashlib.sha256(_normalize_title_key(title).encode()).hexdigest()[:20]


def _is_excluded(url: str, title: str, cfg: dict) -> bool:
    hay = f"{url} {title}".lower()
    return any(re.search(p, hay, re.I) for p in cfg.get("excluded_url_patterns", []))


# ── Query builder ─────────────────────────────────────────────────────────────

def build_queries(cfg: dict) -> list[tuple[str, str]]:
    """Return a flat list of (kind, query_or_url) from the config."""
    sq = cfg.get("search_queries") or {}
    queries: list[tuple[str, str]] = []

    for q in sq.get("news", []):
        queries.append(("news", q))
    for q in sq.get("web", []):
        queries.append(("web", q))
    for q in sq.get("twitter", []):
        queries.append(("twitter", q))
    for q in sq.get("mobilization", []):
        queries.append(("web", q))

    # Generate actor × event cross-queries
    actors = cfg.get("target_actors", [])
    event_terms = cfg.get("event_join_terms", [])
    if actors and event_terms:
        actor_join = " OR ".join(f'"{a}"' for a in actors)
        event_join = " OR ".join(event_terms)
        queries.append(("news", f"({actor_join}) ({event_join})"))
        queries.append(("web",  f"({actor_join}) ({event_join})"))

    social = cfg.get("social_actors", [])
    if social and event_terms:
        social_join = " OR ".join(f'"{a}"' for a in social)
        event_join = " OR ".join(event_terms)
        for platform in ("facebook.com", "instagram.com", "tiktok.com"):
            queries.append(("web", f'site:{platform} ({social_join}) ({event_join})'))

    for url in cfg.get("hostile_rss_feeds", []):
        queries.append(("rss_feed", url))
    for url in cfg.get("news_rss_feeds", []):
        queries.append(("news_rss", url))
    for acct in cfg.get("twitter_accounts", []):
        queries.append(("twitter_timeline", acct))

    return queries


# ── Collector ─────────────────────────────────────────────────────────────────

def collect(session: requests.Session, cfg: dict, env: dict) -> list[Item]:
    """Fetch all sources, filter, deduplicate, and return classified Items."""
    searx_base = env.get("SEARX_BASE", "").strip()
    blipbird = env.get("TOPIC_WATCH_X_PROVIDER", "").strip() == "blipbird"
    twitter_key = env.get("BLIPBIRD_API_KEY" if blipbird else "TWITTERAPIO_KEY", "").strip()
    if blipbird and not twitter_key:
        print("WARN X sources skipped: BLIPBIRD_API_KEY is missing")
    discovered = datetime.now(UTC).isoformat()
    collected: list[Item] = []
    seen: set = set()

    for kind, query in build_queries(cfg):
        raw_items: list[dict] = []
        try:
            if kind == "news":
                raw_items = F.fetch_google_news_rss(query, session)
            elif kind == "web":
                if not searx_base:
                    continue  # SEARX_BASE not configured -- skip silently
                raw_items = F.fetch_searx_json(query, session, searx_base)
            elif kind == "twitter":
                raw_items = F.fetch_twitter_search(query, session, twitter_key, blipbird=blipbird)
            elif kind == "twitter_timeline":
                raw_items = F.fetch_twitter_timeline(query, session, twitter_key, blipbird=blipbird)
            elif kind == "rss_feed":
                raw_items = F.fetch_rss_direct(query, session)
            elif kind == "news_rss":
                raw_items = F.fetch_news_rss_direct(query, session)
        except Exception as exc:
            print(f"WARN {kind} {str(query)[:60]}: {exc}")
            continue

        for raw in raw_items:
            title = _normalize_ws(raw.get("title", ""))
            snippet = _normalize_ws(raw.get("snippet", ""))
            url = F.canonical_url(raw.get("url", ""))
            if not title or not url:
                continue
            if _is_excluded(url, title, cfg):
                continue
            combined = f"{title} {snippet} {url}"
            if not event_relevant(combined, cfg):
                continue
            if not likely_recent(raw.get("source_type", kind), title, snippet, url, raw.get("published_at")):
                continue

            item_hash = _compute_hash(title)
            dedupe_key = (_domain_of(url), _normalize_title_key(title))
            if item_hash in seen or dedupe_key in seen:
                continue
            seen.add(item_hash)
            seen.add(dedupe_key)

            collected.append(Item(
                item_hash=item_hash,
                source=raw.get("source", "unknown"),
                source_type=raw.get("source_type", kind),
                query=query,
                title=title,
                snippet=snippet,
                url=url,
                domain=_domain_of(url),
                published_at=raw.get("published_at"),
                discovered_at=discovered,
                tone=classify_tone(combined, cfg),
                risk=classify_risk(combined, cfg),
            ))

        time.sleep(0.3)

    return collected
