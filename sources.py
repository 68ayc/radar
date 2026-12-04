"""Free data sources. None of these need a paid API key.

Each fetch_* function returns a list of items:
    {"id", "source", "title", "url", "summary", "published"}
"""
import datetime as dt
import hashlib
import html
import re
import time
import urllib.parse

import feedparser
import httpx

USER_AGENT = "radar-agent/1.0 (personal research bot)"


def _id(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def _clean(text, limit=400):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def fetch_rss(client, url, source_key):
    resp = client.get(url)
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)
    items = []
    for e in feed.entries[:40]:
        link = e.get("link", "")
        items.append({
            "id": _id(source_key, e.get("id") or link or e.get("title", "")),
            "source": source_key,
            "title": _clean(e.get("title", ""), 200),
            "url": link,
            "summary": _clean(e.get("summary", "")),
            "published": e.get("published", ""),
        })
    return items


def fetch_hn(client, query, source_key):
    """Hacker News via the free Algolia API, newest first."""
    url = "https://hn.algolia.com/api/v1/search_by_date?" + urllib.parse.urlencode(
        {"query": query, "tags": "story", "hitsPerPage": 30}
    )
    resp = client.get(url)
    resp.raise_for_status()
    items = []
    for h in resp.json().get("hits", []):
        hn_link = f"https://news.ycombinator.com/item?id={h['objectID']}"
        items.append({
            "id": _id("hn", h["objectID"]),
            "source": source_key,
            "title": _clean(h.get("title", ""), 200),
            "url": h.get("url") or hn_link,
            "summary": f"HN discussion: {hn_link} ({h.get('points', 0)} points)",
            "published": h.get("created_at", ""),
        })
    return items


def google_news_url(query):
    phrase = f'"{query}"' if " " in query else query  # exact phrase for multi-word keywords
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": phrase + " when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"}
    )


def reddit_url(subreddit):
    return f"https://www.reddit.com/r/{subreddit}/new/.rss"


def fetch_github(client, query, source_key, token=None):
    """New GitHub repos from the last 7 days matching the query, by stars."""
    since = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": f"{query} created:>{since}", "sort": "stars", "order": "desc", "per_page": 20}
    )
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = client.get(url, headers=headers)
    resp.raise_for_status()
    items = []
    for r in resp.json().get("items", []):
        items.append({
            "id": _id("gh", str(r["id"])),
            "source": source_key,
            "title": f"{r['full_name']} ({r.get('stargazers_count', 0)} stars)",
            "url": r["html_url"],
            "summary": _clean(r.get("description") or ""),
            "published": r.get("created_at", ""),
        })
    return items


# ---- live prices -----------------------------------------------------------
def fetch_coingecko(client, ids, vs="usd"):
    url = "https://api.coingecko.com/api/v3/simple/price?" + urllib.parse.urlencode(
        {"ids": ",".join(ids), "vs_currencies": vs}
    )
    resp = client.get(url)
    resp.raise_for_status()
    data = resp.json()
    return {f"{i}/{vs}": float(data[i][vs]) for i in ids if i in data and vs in data[i]}


def fetch_finnhub(client, symbols, token):
    out = {}
    for s in symbols:
        resp = client.get("https://finnhub.io/api/v1/quote", params={"symbol": s, "token": token})
        resp.raise_for_status()
        price = resp.json().get("c")
        if price:
            out[s] = float(price)
    return out


# ---- source scheduling -----------------------------------------------------
class Source:
    def __init__(self, kind, every, **params):
        self.kind = kind
        self.every = int(every)
        self.params = params
        self.key = f"{kind}:{params.get('query') or params.get('url') or params.get('subreddit') or ','.join(params.get('ids', params.get('symbols', [])))}"
        self.next_due = 0.0
        self.failures = 0

    def due(self, now):
        return now >= self.next_due

    def done(self, now, ok):
        if ok:
            self.failures = 0
            self.next_due = now + self.every
        else:
            # back off on errors: 2x, 4x ... capped at 1 hour
            self.failures += 1
            self.next_due = now + min(self.every * (2 ** self.failures), 3600)


def build_sources(cfg):
    sources = []
    auto = cfg.get("auto_sources", {})
    seen_queries = set()
    for project in cfg.get("projects", []):
        for kw in project.get("keywords", []):
            if kw.lower() in seen_queries:
                continue
            seen_queries.add(kw.lower())
            if auto.get("hn_every"):
                sources.append(Source("hn", auto["hn_every"], query=kw))
            if auto.get("google_news_every"):
                sources.append(Source("google_news", auto["google_news_every"], query=kw))
    for s in cfg.get("sources", []):
        s = dict(s)
        kind = s.pop("type")
        every = s.pop("every", 300)
        sources.append(Source(kind, every, **s))
    # spread first runs so we don't hit every site in the same second
    for i, src in enumerate(sources):
        src.next_due = time.time() + i * 2
    return sources


def run_source(client, src, env):
    """Fetch one news-type source. Returns a list of items."""
    p = src.params
    if src.kind == "hn":
        return fetch_hn(client, p["query"], src.key)
    if src.kind == "google_news":
        return fetch_rss(client, google_news_url(p["query"]), src.key)
    if src.kind == "reddit":
        return fetch_rss(client, reddit_url(p["subreddit"]), src.key)
    if src.kind == "rss":
        return fetch_rss(client, p["url"], src.key)
    if src.kind == "github":
        return fetch_github(client, p["query"], src.key, env.get("GITHUB_TOKEN"))
    raise ValueError(f"unknown source type {src.kind}")


def make_client():
    return httpx.Client(timeout=20, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
