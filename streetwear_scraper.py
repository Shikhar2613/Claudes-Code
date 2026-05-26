#!/usr/bin/env python3
"""
Streetwear drop scraper — aggregates drop news from Hypebeast, YouTube, and TikTok.

Usage:
    python streetwear_scraper.py [--query "jordan drop"] [--sources hypebeast,youtube,tiktok]
                                 [--limit 10] [--json] [--youtube-api-key KEY]
                                 [--proxy http://user:pass@host:port]

Environment variables:
    YOUTUBE_API_KEY   YouTube Data API v3 key (recommended; avoids HTML scraping)
    HTTP_PROXY        Proxy URL for all requests
    HTTPS_PROXY       Proxy URL for HTTPS requests
"""

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional

import requests
from bs4 import BeautifulSoup


DEFAULT_QUERY = "streetwear drop"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}


@dataclass
class Drop:
    source: str
    title: str
    url: str
    description: str = ""
    published: str = ""
    image: str = ""
    author: str = ""

    def display(self) -> str:
        lines = [f"[{self.source.upper()}] {self.title}"]
        lines.append(f"  URL:  {self.url}")
        if self.author:
            lines.append(f"  By:   {self.author}")
        if self.published:
            lines.append(f"  Date: {self.published}")
        if self.description:
            snippet = self.description[:140].replace("\n", " ").strip()
            if len(self.description) > 140:
                snippet += "..."
            lines.append(f"  Desc: {snippet}")
        return "\n".join(lines)


def _make_session(proxy: str = "") -> requests.Session:
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    elif os.getenv("HTTPS_PROXY"):
        session.proxies = {
            "http": os.getenv("HTTP_PROXY", ""),
            "https": os.getenv("HTTPS_PROXY", ""),
        }
    return session


# ---------------------------------------------------------------------------
# Hypebeast
# ---------------------------------------------------------------------------

def scrape_hypebeast(query: str = DEFAULT_QUERY, limit: int = 20, proxy: str = "") -> list[Drop]:
    """
    Scrape Hypebeast via RSS feed (primary) and their drops page (fallback).
    Results are filtered to articles mentioning drops, releases, or collabs.
    """
    results: list[Drop] = []
    session = _make_session(proxy)
    keywords = {w.lower() for w in query.split()} | {"drop", "release", "collab", "collection", "launch"}

    # Primary: RSS feed
    try:
        resp = session.get("https://hypebeast.com/feed", timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.content, "xml")
        for item in soup.find_all("item"):
            title_el = item.find("title")
            link_el = item.find("link")
            desc_el = item.find("description") or item.find("content:encoded")
            pub_el = item.find("pubDate")
            creator_el = item.find("dc:creator") or item.find("author")
            if not (title_el and link_el):
                continue
            title_text = title_el.get_text(strip=True)
            desc_text = BeautifulSoup(
                desc_el.get_text(strip=True) if desc_el else "", "html.parser"
            ).get_text(strip=True)
            if not any(k in (title_text + " " + desc_text).lower() for k in keywords):
                continue
            results.append(Drop(
                source="hypebeast",
                title=title_text,
                url=link_el.get_text(strip=True),
                description=desc_text[:300],
                published=pub_el.get_text(strip=True) if pub_el else "",
                author=creator_el.get_text(strip=True) if creator_el else "",
            ))
            if len(results) >= limit:
                return results
    except requests.HTTPError as e:
        print(f"[hypebeast] RSS feed returned {e.response.status_code}. Trying drops page...",
              file=sys.stderr)
    except Exception as e:
        print(f"[hypebeast] RSS error: {e}", file=sys.stderr)

    # Fallback: drops calendar page
    if len(results) < limit:
        try:
            resp = session.get("https://hypebeast.com/drops", timeout=15)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "lxml")
            for card in soup.select("article, .post-item, [class*='post-card'], [class*='drop']"):
                a_tag = card.find("a", href=True)
                heading = card.find(re.compile(r"^h[1-6]$"))
                if not a_tag:
                    continue
                title_text = (heading or a_tag).get_text(strip=True)
                if not title_text:
                    continue
                href = a_tag["href"]
                if not href.startswith("http"):
                    href = "https://hypebeast.com" + href
                img = card.find("img")
                results.append(Drop(
                    source="hypebeast",
                    title=title_text,
                    url=href,
                    image=img.get("data-src") or img.get("src", "") if img else "",
                ))
                if len(results) >= limit:
                    break
        except requests.HTTPError as e:
            print(f"[hypebeast] Drops page returned {e.response.status_code}.", file=sys.stderr)
            _hint_403(e.response.status_code, "hypebeast")
        except Exception as e:
            print(f"[hypebeast] drops page error: {e}", file=sys.stderr)

    return results[:limit]


# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------

def scrape_youtube(
    query: str = DEFAULT_QUERY,
    limit: int = 20,
    api_key: str = "",
    proxy: str = "",
) -> list[Drop]:
    """
    Fetch YouTube videos.
    With an API key: uses the official YouTube Data API v3 (recommended).
    Without: parses ytInitialData JSON embedded in the search-results page.
    """
    key = api_key or os.getenv("YOUTUBE_API_KEY", "")
    if key:
        return _youtube_api(query, limit, key, proxy)
    return _youtube_scrape(query, limit, proxy)


def _youtube_api(query: str, limit: int, api_key: str, proxy: str) -> list[Drop]:
    session = _make_session(proxy)
    params = {
        "q": query,
        "part": "snippet",
        "type": "video",
        "maxResults": min(limit, 50),
        "relevanceLanguage": "en",
        "key": api_key,
    }
    try:
        resp = session.get(
            "https://www.googleapis.com/youtube/v3/search",
            params=params, timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in data.get("items", []):
            snippet = item.get("snippet", {})
            vid_id = item.get("id", {}).get("videoId", "")
            if not vid_id:
                continue
            results.append(Drop(
                source="youtube",
                title=snippet.get("title", ""),
                url=f"https://www.youtube.com/watch?v={vid_id}",
                description=snippet.get("description", "")[:300],
                published=snippet.get("publishedAt", "")[:10],
                author=snippet.get("channelTitle", ""),
                image=(
                    snippet.get("thumbnails", {}).get("high", {}).get("url", "")
                ),
            ))
        return results
    except Exception as e:
        print(f"[youtube] API error: {e}", file=sys.stderr)
        return []


def _youtube_scrape(query: str, limit: int, proxy: str) -> list[Drop]:
    """Parse ytInitialData JSON from YouTube search HTML (no API key needed)."""
    session = _make_session(proxy)
    try:
        resp = session.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            timeout=20,
        )
        resp.raise_for_status()

        # YouTube embeds search data as `var ytInitialData = {...};`
        patterns = [
            r'var ytInitialData\s*=\s*(\{.+?\});\s*</script>',
            r'ytInitialData\s*=\s*(\{.+?\});\s*(?:var\s|window\[|</script>)',
        ]
        data = None
        for pat in patterns:
            m = re.search(pat, resp.text, re.DOTALL)
            if m:
                try:
                    data = json.loads(m.group(1))
                    break
                except json.JSONDecodeError:
                    continue

        if not data:
            print("[youtube] Could not extract ytInitialData from search page.", file=sys.stderr)
            _hint_403(resp.status_code, "youtube")
            return []

        results = []
        # Walk: contents > twoColumnSearchResultsRenderer > primaryContents > sectionListRenderer > contents
        sections = (
            data.get("contents", {})
            .get("twoColumnSearchResultsRenderer", {})
            .get("primaryContents", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )
        for section in sections:
            for item in section.get("itemSectionRenderer", {}).get("contents", []):
                vr = item.get("videoRenderer", {})
                if not vr:
                    continue
                vid_id = vr.get("videoId", "")
                title = "".join(
                    r.get("text", "") for r in vr.get("title", {}).get("runs", [])
                )
                desc_runs = (
                    vr.get("detailedMetadataSnippets", [{}])[0]
                    .get("snippetText", {})
                    .get("runs", [])
                    if vr.get("detailedMetadataSnippets") else []
                )
                desc = "".join(r.get("text", "") for r in desc_runs)
                channel = (
                    vr.get("ownerText", {}).get("runs", [{}])[0].get("text", "")
                )
                published = vr.get("publishedTimeText", {}).get("simpleText", "")
                thumb = (
                    vr.get("thumbnail", {}).get("thumbnails", [{}])[-1].get("url", "")
                )
                if not title:
                    continue
                results.append(Drop(
                    source="youtube",
                    title=title,
                    url=f"https://www.youtube.com/watch?v={vid_id}",
                    description=desc[:300],
                    published=published,
                    author=channel,
                    image=thumb,
                ))
                if len(results) >= limit:
                    return results
        return results

    except requests.HTTPError as e:
        _hint_403(e.response.status_code, "youtube")
        return []
    except Exception as e:
        print(f"[youtube] scrape error: {e}", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# TikTok
# ---------------------------------------------------------------------------

def scrape_tiktok(query: str = DEFAULT_QUERY, limit: int = 20, proxy: str = "") -> list[Drop]:
    """
    Search TikTok for streetwear drop videos.

    TikTok is heavily JS-rendered and uses rotating tokens. This tries two
    approaches in order:
      1. Internal search API endpoint (works when tokens can be seeded from
         the homepage cookie).
      2. SIGI_STATE JSON embedded in the search HTML.

    If both fail, consider using Playwright for full browser automation.
    """
    session = _make_session(proxy)
    session.headers.update({
        "Referer": "https://www.tiktok.com/",
        "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124"',
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-site": "same-origin",
    })

    # Seed session cookies
    try:
        session.get("https://www.tiktok.com/", timeout=15)
        time.sleep(0.8)
    except Exception:
        pass

    results = _tiktok_internal_api(session, query, limit)
    if not results:
        results = _tiktok_html(session, query, limit)
    return results[:limit]


def _tiktok_internal_api(session: requests.Session, query: str, limit: int) -> list[Drop]:
    params = {
        "keyword": query,
        "offset": 0,
        "count": min(limit, 20),
        "from_page": "search",
    }
    try:
        resp = session.get(
            "https://www.tiktok.com/api/search/general/full/",
            params=params,
            timeout=20,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        items = data.get("data") or data.get("item_list") or []
        results = []
        for item in items:
            info = item.get("item", item)
            desc = info.get("desc", "")
            vid_id = info.get("id", "")
            author = info.get("author", {})
            if isinstance(author, dict):
                author = author.get("uniqueId", "")
            if not (desc and vid_id):
                continue
            ct = info.get("createTime", 0)
            results.append(Drop(
                source="tiktok",
                title=desc[:120],
                url=f"https://www.tiktok.com/@{author}/video/{vid_id}",
                description=desc[:300],
                author=f"@{author}" if author else "",
                published=str(datetime.fromtimestamp(ct).date()) if ct else "",
            ))
        return results
    except Exception as e:
        print(f"[tiktok] internal API error: {e}", file=sys.stderr)
        return []


def _tiktok_html(session: requests.Session, query: str, limit: int) -> list[Drop]:
    """Parse SIGI_STATE JSON embedded in TikTok search HTML."""
    try:
        resp = session.get(
            f"https://www.tiktok.com/search?q={requests.utils.quote(query)}",
            timeout=20,
        )
        match = re.search(
            r'<script id="SIGI_STATE"[^>]*>(\{.+?\})</script>',
            resp.text, re.DOTALL,
        )
        if not match:
            print(
                "[tiktok] Could not parse embedded page data. "
                "For reliable TikTok scraping, use Playwright: pip install playwright && playwright install chromium",
                file=sys.stderr,
            )
            _hint_403(resp.status_code, "tiktok")
            return []
        data = json.loads(match.group(1))
        items = data.get("ItemModule") or data.get("itemList") or {}
        if isinstance(items, dict):
            items = list(items.values())
        results = []
        for info in items[:limit]:
            desc = info.get("desc", "")
            vid_id = info.get("id", "")
            author = info.get("author", "")
            if isinstance(author, dict):
                author = author.get("uniqueId", "")
            if not (desc and vid_id):
                continue
            results.append(Drop(
                source="tiktok",
                title=desc[:120],
                url=f"https://www.tiktok.com/@{author}/video/{vid_id}",
                description=desc[:300],
                author=f"@{author}" if author else "",
            ))
        return results
    except Exception as e:
        print(f"[tiktok] HTML parse error: {e}", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hint_403(status: int, source: str) -> None:
    if status == 403:
        print(
            f"[{source}] 403 Forbidden — this usually means the request was made from "
            "a datacenter/cloud IP. Run the scraper from your local machine or "
            "provide a residential proxy with --proxy.",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Aggregator
# ---------------------------------------------------------------------------

def run(
    query: str = DEFAULT_QUERY,
    sources: Optional[list] = None,
    limit: int = 10,
    youtube_api_key: str = "",
    proxy: str = "",
) -> list[Drop]:
    if sources is None:
        sources = ["hypebeast", "youtube", "tiktok"]

    all_drops: list[Drop] = []

    if "hypebeast" in sources:
        print("Scraping Hypebeast...", file=sys.stderr)
        all_drops.extend(scrape_hypebeast(query, limit, proxy))

    if "youtube" in sources:
        print("Scraping YouTube...", file=sys.stderr)
        all_drops.extend(scrape_youtube(query, limit, youtube_api_key, proxy))

    if "tiktok" in sources:
        print("Scraping TikTok...", file=sys.stderr)
        all_drops.extend(scrape_tiktok(query, limit, proxy))

    return all_drops


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Streetwear drop scraper — Hypebeast, YouTube, TikTok",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--query", "-q", default=DEFAULT_QUERY,
                        help='Search query (default: "%(default)s")')
    parser.add_argument("--sources", "-s", default="hypebeast,youtube,tiktok",
                        help="Comma-separated list of sources (default: %(default)s)")
    parser.add_argument("--limit", "-l", type=int, default=10,
                        help="Results per source (default: %(default)s)")
    parser.add_argument("--youtube-api-key", default="",
                        help="YouTube Data API v3 key (or set YOUTUBE_API_KEY env var)")
    parser.add_argument("--proxy", default="",
                        help="Proxy URL, e.g. http://user:pass@host:port")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="Output as JSON array")
    args = parser.parse_args()

    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    drops = run(
        query=args.query,
        sources=sources,
        limit=args.limit,
        youtube_api_key=args.youtube_api_key,
        proxy=args.proxy,
    )

    if args.as_json:
        print(json.dumps([asdict(d) for d in drops], indent=2, ensure_ascii=False))
        return

    if not drops:
        print("No results found.")
        return

    print(f"\n{'='*62}")
    print(f"  STREETWEAR DROPS  |  query: \"{args.query}\"  |  {len(drops)} results")
    print(f"{'='*62}\n")
    for i, drop in enumerate(drops, 1):
        print(f"{i:>3}. {drop.display()}")
        print()


if __name__ == "__main__":
    main()
