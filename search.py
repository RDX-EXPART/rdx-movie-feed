import asyncio
import html as html_lib
import json
import logging
import re
from typing import Callable, List, Optional
from urllib.parse import quote_plus, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from config import (
    ENABLE_BOLLYFLIX,
    ENABLE_CINEVOOD,
    ENABLE_CLOUDMOVIEZ,
    ENABLE_DOTMOVIES,
    ENABLE_DRAMASMOOD,
    ENABLE_EXTRAFLIX,
    ENABLE_FILMYCAB,
    ENABLE_FOURKHDHUB,
    ENABLE_HDHUB4U,
    ENABLE_KATDRAMA,
    ENABLE_KATMOVIEHD,
    ENABLE_MKVDRAMA,
    ENABLE_MLSBD,
    ENABLE_MOVIESMOD,
    ENABLE_TAMILMV,
    ENABLE_TOONWORLD,
    ENABLE_VEGAMOVIES,
    FOURKHDHUB_URL,
)
from database import db
from scrapers.base import DEFAULT_HEADERS, MovieItem, fetch_html
from scrapers.bollyflix import extract_qualities as bf_qualities, resolve_active_bollyflix_domain
from scrapers.cinevood import parse_cinevood_html, resolve_active_cinevood_domain
from scrapers.cloudmoviez import search_cloudmoviez
from scrapers.dotmovies import extract_qualities as dm_qualities, resolve_active_dotmovies_domain
from scrapers.dramasmood import parse_dramasmood_html, resolve_active_dramasmood_domain
from scrapers.extraflix import extract_qualities as ef_qualities, resolve_active_extraflix_domain
from scrapers.filmycab import extract_qualities as fc_qualities, resolve_active_filmycab_domain
from scrapers.hdhub4u import extract_qualities as hd_qualities, resolve_active_hdhub4u_domain
from scrapers.katdrama import (
    _parse_items_from_svelte as kd_parse_svelte,
    extract_qualities as kd_qualities,
    resolve_active_katdrama_domain,
)
from scrapers.katmoviehd import (
    _parse_items_from_svelte as km_parse_svelte,
    extract_qualities as km_qualities,
    resolve_active_katmoviehd_domain,
)
from scrapers.mkvdrama import parse_mkvdrama_cards, resolve_active_mkvdrama_domain
from scrapers.mlsbd import extract_qualities as mlsbd_qualities
from scrapers.moviesmod import extract_qualities as mm_qualities, resolve_active_moviesmod_domain
from scrapers.tamilmv import search_tamilmv
from scrapers.toonworld import extract_qualities as tw_qualities, resolve_active_toonworld_domain
from scrapers.vegamovies import extract_qualities as vg_qualities, resolve_active_vega_domain

LOGGER = logging.getLogger("SearchEngine")

_STOP_WORDS = {
    "the", "a", "an", "of", "in", "on", "at", "to", "for", "and", "or",
    "movie", "movies", "series", "season", "episode", "full", "download",
    "hindi", "english", "dubbed", "dual", "audio", "hd", "480p", "720p", "1080p", "2160p", "4k",
}

_HDHUB4U_PINGORA_API = "https://search.pingora.fyi/collections/post/documents/search"


def _clean_post_title(title: str) -> str:
    title = html_lib.unescape(title or "")
    title = re.sub(
        r"^(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s*\d{4}\s*",
        "",
        title,
        flags=re.I,
    ).strip()
    title = re.sub(r"^\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\s*", "", title, flags=re.I).strip()
    title = re.sub(r"^(?:download|watch)\s+", "", title, flags=re.I).strip()
    return " ".join(title.split())


def _tokenize(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 2 or t.isdigit()]


def _normalize_query_variants(query: str) -> List[str]:
    """Generate cleaned fallback query variants when exact raw query returns 0 hits."""
    raw = " ".join((query or "").split()).strip()
    if not raw:
        return []

    variants: List[str] = [raw]

    # 1. Strip punctuation (: - – ( ) [ ] ' ")
    no_punct = " ".join(re.sub(r"[:\-–—()\[\]'\".,!?/]+", " ", raw).split()).strip()
    if no_punct and no_punct.lower() not in {v.lower() for v in variants}:
        variants.append(no_punct)

    # 2. Strip trailing year / season / quality noise (e.g. "Pushpa 2 2024 Hindi" -> "Pushpa 2")
    no_noise = re.sub(
        r"\b(?:19\d{2}|20\d{2}|s\d{1,2}(?:e\d{1,2})?|season\s*\d+|480p|720p|1080p|2160p|4k|hindi|english|dubbed|movie|series)\b",
        " ",
        no_punct,
        flags=re.I,
    )
    no_noise = " ".join(no_noise.split()).strip()
    if no_noise and len(no_noise) >= 2 and no_noise.lower() not in {v.lower() for v in variants}:
        variants.append(no_noise)

    # 3. Core significant words (first 2-3 non-stop tokens) for long titles like "Pushpa The Rule Part 2"
    core_tokens = [t for t in _tokenize(no_noise or no_punct) if t not in _STOP_WORDS]
    if len(core_tokens) > 2:
        core_q = " ".join(core_tokens[:2])
        if core_q.lower() not in {v.lower() for v in variants}:
            variants.append(core_q)

    return variants[:3]


def _score_relevance(query: str, title: str, url: str = "") -> float:
    """Return relevance score >= 0. Returns 0.0 if NO query token matches title or URL."""
    q_norm = " ".join(_tokenize(query))
    if not q_norm:
        return 1.0

    t_tokens = _tokenize(title)
    u_tokens = _tokenize(urlparse(url).path) if url else []
    t_norm = " ".join(t_tokens)
    u_norm = " ".join(u_tokens)
    combined_norm = f"{t_norm} {u_norm}".strip()

    q_tokens = _tokenize(query)
    sig_tokens = [t for t in q_tokens if t not in _STOP_WORDS] or q_tokens

    score = 0.0

    # Exact normalized phrase match in title / URL
    if q_norm in t_norm:
        score += 120.0
        if t_norm.startswith(q_norm):
            score += 25.0
    elif q_norm in u_norm:
        score += 80.0

    # Token-level matching
    title_exact_hits = 0
    title_prefix_hits = 0
    url_hits = 0
    for tok in sig_tokens:
        if tok in t_tokens:
            title_exact_hits += 1
        elif any(tt.startswith(tok) or (len(tok) >= 4 and tok in tt) for tt in t_tokens):
            title_prefix_hits += 1
        elif tok in u_tokens or (len(tok) >= 4 and tok in u_norm):
            url_hits += 1

    matched_total = title_exact_hits + title_prefix_hits + url_hits
    if matched_total == 0:
        # Check compact alphanumeric match (e.g., "spiderman" vs "spider man")
        q_compact = "".join(sig_tokens)
        if len(q_compact) >= 4 and q_compact in combined_norm.replace(" ", ""):
            return 60.0
        return 0.0

    ratio = matched_total / len(sig_tokens)
    score += title_exact_hits * 30.0 + title_prefix_hits * 18.0 + url_hits * 12.0 + ratio * 40.0
    if matched_total == len(sig_tokens):
        score += 45.0

    # Require at least one non-numeric significant word if query contains words
    alpha_tokens = [t for t in sig_tokens if any(c.isalpha() for c in t)]
    if alpha_tokens:
        has_alpha_hit = any(
            (tok in t_tokens)
            or any(tt.startswith(tok) or (len(tok) >= 4 and tok in tt) for tt in t_tokens)
            or (tok in u_tokens)
            or (len(tok) >= 4 and tok in u_norm)
            for tok in alpha_tokens
        )
        if not has_alpha_hit:
            return 0.0

    return score


def _filter_and_rank(query: str, items: List[MovieItem], limit: int) -> List[MovieItem]:
    """Drop unrelated homepage/sidebar junk (score == 0) and rank best matches first."""
    if not items:
        return []
    scored = []
    seen = set()
    for idx, it in enumerate(items):
        norm_u = it.url.strip().rstrip("/")
        if norm_u in seen:
            continue
        seen.add(norm_u)
        sc = _score_relevance(query, it.title, it.url)
        if sc > 0:
            scored.append((sc, -idx, it))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored[:limit]]


def _extract_card_items(
    html: str,
    base_url: str,
    site_name: str,
    quality_fn: Callable[[str], str],
    selectors: str = "article, div.post, .post-item, div.latest-post, .result-item, .item, li.thumb, li.recent-posts",
    skip_paths: tuple = ("/category/", "/tag/", "/page/", "/cdn-cgi/", "/author/"),
) -> List[MovieItem]:
    """Generic resilient card parser with heading -> a[title] -> img[alt] -> a.text fallback."""
    items: List[MovieItem] = []
    seen = set()
    try:
        soup = BeautifulSoup(html, "html.parser")
        posts = soup.select(selectors)
        for p in posts:
            a = p if p.name == "a" else p.find("a", href=True)
            if not a or not a.get("href"):
                continue
            href = a["href"].strip()
            url = urljoin(base_url, href)
            if (
                url in seen
                or url.endswith("#")
                or url.rstrip("/") == base_url.rstrip("/")
                or any(x in url for x in skip_paths)
            ):
                continue
            seen.add(url)

            img = p.find("img")
            poster = None
            if img:
                raw_poster = img.get("data-src") or img.get("data-lazy-src") or img.get("src")
                if raw_poster and not raw_poster.startswith("data:"):
                    poster = urljoin(base_url, raw_poster)

            _bad = {"featured image", "image", "poster", "thumbnail", "cover", "logo", "read more", "watch now", "download"}
            heading = p.select_one("h1, h2, h3, h4, .entry-title, .title, .story-title, .post-title") if p.name != "a" else None
            title = ""
            if heading:
                ht = heading.get_text(" ", strip=True)
                if ht.lower() not in _bad:
                    title = ht
            if not title and a.get("title"):
                at = a["title"].strip()
                if at.lower() not in _bad:
                    title = at
            if not title and img and img.get("alt"):
                alt_val = img["alt"].strip()
                if alt_val.lower() not in _bad:
                    title = alt_val
            if not title:
                t_a = a.get_text(" ", strip=True)
                if t_a.lower() not in _bad:
                    title = t_a
            if not title:
                for sub_a in (p.find_all("a") if p.name != "a" else []):
                    st = sub_a.get_text(" ", strip=True)
                    if st and len(st) > 4 and st.lower() not in _bad:
                        title = st
                        break
            if not title:
                slug = urlparse(url).path.rstrip("/").split("/")[-1]
                title = slug.replace("-", " ").replace("_", " ").title()

            title = _clean_post_title(title)
            if title and len(title) > 3:
                items.append(
                    MovieItem(
                        site=site_name,
                        title=title,
                        url=url,
                        poster=poster,
                        quality=quality_fn(title),
                    )
                )
    except Exception as e:
        LOGGER.debug(f"{site_name} HTML parse error: {e}")
    return items


async def _fetch_json(url: str, params: Optional[dict] = None, headers: Optional[dict] = None, timeout: int = 10):
    hdrs = dict(DEFAULT_HEADERS)
    hdrs["Accept"] = "application/json, text/plain, */*"
    if headers:
        hdrs.update(headers)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(url, params=params, headers=hdrs) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
    except Exception as e:
        LOGGER.debug(f"JSON fetch failed for {url}: {e}")
    return None


def _rewrite_host(url: str, base_url: str) -> str:
    """Keep the path/query from a stale mirror permalink while pointing to the active base_url."""
    if not url:
        return base_url
    if url.startswith("/"):
        return urljoin(base_url, url)
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


# ---------------------------------------------------------------------------
# Site Searchers
# ---------------------------------------------------------------------------


async def search_dotmovies(query: str, limit: int = 6) -> List[MovieItem]:
    """Search DotMovies using DLE POST search (title-only first, then full-text)."""
    base_url = await resolve_active_dotmovies_domain()
    post_url = f"{base_url}/index.php?do=search"
    post_headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": f"{base_url}/",
    }

    # 1. Try DLE POST with titleonly=3 (exact title search) first, then titleonly=0
    for titleonly in ("3", "0"):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                payload = {
                    "do": "search",
                    "subaction": "search",
                    "story": query,
                    "titleonly": titleonly,
                    "full_search": "1",
                    "search_start": "0",
                    "result_from": "1",
                }
                async with session.post(post_url, data=payload, headers=post_headers) as resp:
                    if resp.status == 200:
                        html = await resp.text(errors="ignore")
                        raw_items = _extract_card_items(
                            html,
                            base_url,
                            "DotMovies",
                            dm_qualities,
                            selectors="article.post-item, article, div.post, .post-item, .story-item",
                        )
                        ranked = _filter_and_rank(query, raw_items, limit)
                        if ranked:
                            return ranked
        except Exception as e:
            LOGGER.debug(f"DotMovies POST (titleonly={titleonly}) error: {e}")

    # 2. Fallback GET search
    search_url = f"{base_url}/index.php?do=search&subaction=search&story={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    raw_items = _extract_card_items(
        html,
        base_url,
        "DotMovies",
        dm_qualities,
        selectors="article.post-item, article, div.post, .post-item, .story-item",
    )
    return _filter_and_rank(query, raw_items, limit)


async def search_bollyflix(query: str, limit: int = 6) -> List[MovieItem]:
    """Search BollyFlix (HTML + WordPress REST API fallback)."""
    base_url = await resolve_active_bollyflix_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if html:
        raw_items = _extract_card_items(html, base_url, "BollyFlix", bf_qualities)
        ranked = _filter_and_rank(query, raw_items, limit)
        if ranked:
            return ranked

    # WordPress REST API fallback
    wp_data = await _fetch_json(
        f"{base_url}/wp-json/wp/v2/posts",
        params={"search": query, "per_page": str(max(limit * 2, 10))},
        timeout=10,
    )
    if isinstance(wp_data, list):
        items: List[MovieItem] = []
        for post in wp_data:
            raw_title = (post.get("title") or {}).get("rendered", "")
            title = _clean_post_title(BeautifulSoup(raw_title, "html.parser").get_text(" ", strip=True))
            link = post.get("link") or ""
            if title and link:
                items.append(
                    MovieItem(
                        site="BollyFlix",
                        title=title,
                        url=_rewrite_host(link, base_url),
                        poster=None,
                        quality=bf_qualities(title),
                    )
                )
        return _filter_and_rank(query, items, limit)
    return []


async def search_cinevood(query: str, limit: int = 6) -> List[MovieItem]:
    """Search CineVood (cinevood.plus) for movies and series."""
    base_url = await resolve_active_cinevood_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    try:
        raw_items = parse_cinevood_html(html, base_url)
        return _filter_and_rank(query, raw_items, limit)
    except Exception as e:
        LOGGER.debug(f"CineVood search error: {e}")
        return []


async def search_dramasmood(query: str, limit: int = 6) -> List[MovieItem]:
    """Search DramasMood (dramasmood.cyou) for Asian dramas and series."""
    base_url = await resolve_active_dramasmood_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    try:
        raw_items = parse_dramasmood_html(html, base_url)
        return _filter_and_rank(query, raw_items, limit)
    except Exception as e:
        LOGGER.debug(f"DramasMood search error: {e}")
        return []


async def search_toonworld(query: str, limit: int = 6) -> List[MovieItem]:
    """Search ToonWorld4All for anime and cartoons."""
    base_url = await resolve_active_toonworld_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    raw_items = _extract_card_items(html, base_url, "ToonWorld4All", tw_qualities)
    return _filter_and_rank(query, raw_items, limit)


async def search_katdrama(query: str, limit: int = 6) -> List[MovieItem]:
    """Search KatDrama via its real SvelteKit /?q= endpoint."""
    base_url = await resolve_active_katdrama_domain()
    search_url = f"{base_url}/?q={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []

    svelte_items = kd_parse_svelte(html, base_url)
    if svelte_items:
        return _filter_and_rank(query, svelte_items, limit)

    raw_items = _extract_card_items(html, base_url, "KatDrama", kd_qualities)
    return _filter_and_rank(query, raw_items, limit)


async def search_katmoviehd(query: str, limit: int = 6) -> List[MovieItem]:
    """Search KatMovieHD via its real SvelteKit /?q= endpoint."""
    base_url = await resolve_active_katmoviehd_domain()
    search_url = f"{base_url}/?q={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=12)
    if not html:
        return []

    svelte_items = km_parse_svelte(html, base_url)
    if svelte_items:
        filtered = [
            it for it in svelte_items
            if "katdrama" not in it.url.lower() and "new show updated" not in it.title.lower()
        ]
        ranked = _filter_and_rank(query, filtered, limit)
        if ranked:
            return ranked

    raw_items = _extract_card_items(html, base_url, "KatMovieHD", km_qualities)
    return _filter_and_rank(query, raw_items, limit)


async def search_moviesmod(query: str, limit: int = 6) -> List[MovieItem]:
    """Search MoviesMod."""
    base_url = await resolve_active_moviesmod_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=12)
    if not html:
        return []
    raw_items = _extract_card_items(html, base_url, "MoviesMod", mm_qualities)
    return _filter_and_rank(query, raw_items, limit)


async def search_extraflix(query: str, limit: int = 6) -> List[MovieItem]:
    """Search ExtraFlix via its official /api/search.php Typesense JSON API (HTML fallback)."""
    base_url = await resolve_active_extraflix_domain()

    # 1. Official Typesense JSON API
    data = await _fetch_json(
        f"{base_url}/api/search.php",
        params={"q": query},
        headers={"Referer": f"{base_url}/search.html"},
        timeout=10,
    )
    if isinstance(data, dict) and data.get("hits"):
        items: List[MovieItem] = []
        for hit in data.get("hits", []):
            doc = hit.get("document") or {}
            title = _clean_post_title(doc.get("t") or doc.get("title") or "")
            rel_url = doc.get("u") or doc.get("url") or ""
            poster = doc.get("i") or doc.get("poster") or None
            if not title or not rel_url:
                continue
            url = urljoin(base_url, rel_url)
            if poster and not poster.startswith("http"):
                poster = urljoin(base_url, poster)
            items.append(
                MovieItem(
                    site="ExtraFlix",
                    title=title,
                    url=url,
                    poster=poster,
                    quality=ef_qualities(title),
                )
            )
        ranked = _filter_and_rank(query, items, limit)
        if ranked:
            return ranked

    # 2. HTML fallback
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    raw_items = _extract_card_items(html, base_url, "ExtraFlix", ef_qualities)
    return _filter_and_rank(query, raw_items, limit)


async def search_hdhub4u(query: str, limit: int = 6) -> List[MovieItem]:
    """Search HDHub4u via its official Pingora Typesense API (rewriting links to active mirror)."""
    base_url = await resolve_active_hdhub4u_domain()

    # 1. Official Pingora Typesense API used by HDHub4u's search.html
    data = await _fetch_json(
        _HDHUB4U_PINGORA_API,
        params={
            "q": query,
            "query_by": "post_title,category,stars,director,imdb_id",
            "query_by_weights": "4,2,2,2,4",
            "limit": str(max(limit * 2, 12)),
            "highlight_fields": "none",
            "use_cache": "true",
            "page": "1",
        },
        headers={
            "Origin": base_url,
            "Referer": f"{base_url}/search.html",
        },
        timeout=10,
    )
    if isinstance(data, dict) and data.get("hits"):
        items: List[MovieItem] = []
        for hit in data.get("hits", []):
            doc = hit.get("document") or {}
            title = _clean_post_title(doc.get("post_title") or doc.get("title") or "")
            permalink = doc.get("permalink") or ""
            poster = doc.get("post_thumbnail") or None
            if not title or not permalink:
                continue
            url = _rewrite_host(permalink, base_url)
            items.append(
                MovieItem(
                    site="HDHub4u",
                    title=title,
                    url=url,
                    poster=poster,
                    quality=hd_qualities(title),
                )
            )
        ranked = _filter_and_rank(query, items, limit)
        if ranked:
            return ranked

    # 2. HTML fallback (supports li.thumb cards)
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    raw_items = _extract_card_items(
        html,
        base_url,
        "HDHub4u",
        hd_qualities,
        selectors="li.thumb, li.recent-posts, article, div.post, .post-item",
    )
    return _filter_and_rank(query, raw_items, limit)


async def search_vegamovies(query: str, limit: int = 6) -> List[MovieItem]:
    """Search VegaMovies / RogMovies via /ts-search.php Typesense API (HTML fallback)."""
    base_url = await resolve_active_vega_domain()

    # 1. Official /ts-search.php Typesense JSON API (used by RogMovies / VegaMovies mirrors)
    data = await _fetch_json(
        f"{base_url}/ts-search.php",
        params={
            "q": query,
            "query_by": "post_title,category,stars,director,imdb_id",
            "per_page": str(max(limit * 2, 12)),
        },
        headers={"Referer": f"{base_url}/"},
        timeout=10,
    )
    if isinstance(data, dict) and data.get("hits"):
        items: List[MovieItem] = []
        for hit in data.get("hits", []):
            doc = hit.get("document") or {}
            title = _clean_post_title(doc.get("post_title") or doc.get("title") or "")
            permalink = doc.get("permalink") or ""
            poster = doc.get("post_thumbnail") or None
            if not title or not permalink:
                continue
            url = _rewrite_host(permalink, base_url)
            if poster and not poster.startswith("http"):
                poster = urljoin(base_url, poster)
            items.append(
                MovieItem(
                    site="VegaMovies",
                    title=title,
                    url=url,
                    poster=poster,
                    quality=vg_qualities(title),
                )
            )
        ranked = _filter_and_rank(query, items, limit)
        if ranked:
            return ranked

    # 2. HTML fallback
    html = await fetch_html(f"{base_url}/?s={quote_plus(query)}", timeout=12)
    if not html:
        html = await fetch_html(f"{base_url}/search/{quote_plus(query)}", timeout=12)
    if not html:
        return []
    raw_items = _extract_card_items(
        html,
        base_url,
        "VegaMovies",
        vg_qualities,
        selectors="div.movies-grid a, .content-section a, article, div.post, .post-item, div.blog-post, .item",
    )
    return _filter_and_rank(query, raw_items, limit)


async def search_filmycab(query: str, limit: int = 6) -> List[MovieItem]:
    """Search FilmyCab for movies and series."""
    base_url = await resolve_active_filmycab_domain()
    items: List[MovieItem] = []
    seen = set()

    # 1. Modern GET /?s= search
    try:
        search_url = f"{base_url}/?s={quote_plus(query)}"
        html = await fetch_html(search_url, timeout=12)
        if html:
            soup = BeautifulSoup(html, "html.parser")
            cards = soup.select("a.fch-card, article.fch-slide, article, div.post")
            if not cards:
                cards = soup.find_all("a", href=lambda h: h and re.search(r"/\d{4}/\d{2}/\d{2}/[^/]+/?$", h))

            for c in cards:
                a = c if c.name == "a" else c.find("a", href=True)
                if not a or not a.get("href"):
                    continue
                url = urljoin(base_url, a["href"])
                if url in seen or any(x in url for x in ("/category/", "/tag/", "/page/")):
                    continue
                seen.add(url)

                img = c.find("img")
                poster = None
                if img:
                    poster = img.get("data-src") or img.get("src")
                    if poster and not poster.startswith("data:"):
                        poster = urljoin(base_url, poster)

                h = c.find(["h2", "h3", "h4"])
                raw_title = h.get_text(" ", strip=True) if h else (img.get("alt", "").strip() if img and img.get("alt") else a.get_text(" ", strip=True))
                raw_title = re.sub(r"^[#\s]+", "", raw_title).strip()
                raw_title = _clean_post_title(raw_title)
                if not raw_title:
                    raw_title = url.rstrip("/").split("/")[-1].replace("-", " ")

                if raw_title and len(raw_title) > 3:
                    items.append(
                        MovieItem(
                            site="FilmyCab",
                            title=raw_title,
                            url=url,
                            poster=poster,
                            quality=fc_qualities(raw_title),
                        )
                    )
            ranked = _filter_and_rank(query, items, limit)
            if ranked:
                return ranked
    except Exception as e:
        LOGGER.debug(f"FilmyCab GET search error: {e}")

    # 2. Classic POST /site-search.html fallback
    try:
        search_url = f"{base_url}/site-search.html"
        h = dict(DEFAULT_HEADERS)
        h["Content-Type"] = "application/x-www-form-urlencoded"
        h["Referer"] = base_url
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(search_url, data={"to-search": query}, headers=h) as resp:
                if resp.status == 200:
                    html = await resp.text(errors="ignore")
                    soup = BeautifulSoup(html, "html.parser")
                    thumbs = soup.select("div.thumb, div.rsz, figure, section.thumbnail-wrapper div.thumb")
                    for thumb in thumbs:
                        a = thumb.find("a", href=lambda val: val and val.endswith(".html"))
                        if not a or not a.get("href"):
                            continue
                        url = urljoin(base_url, a["href"])
                        if url in seen:
                            continue
                        seen.add(url)

                        img = thumb.find("img")
                        title = ""
                        poster = None
                        if img:
                            title = img.get("alt", "").strip()
                            poster = img.get("src") or img.get("data-src")
                            if poster:
                                poster = urljoin(base_url, poster)
                        if not title:
                            title = _clean_post_title(a.get_text(" ", strip=True))
                        if not title:
                            title = a["href"].rstrip("/").split("/")[-1].replace(".html", "").replace("-", " ")

                        items.append(
                            MovieItem(
                                site="FilmyCab",
                                title=_clean_post_title(title),
                                url=url,
                                poster=poster,
                                quality=fc_qualities(title),
                            )
                        )
    except Exception as e:
        LOGGER.debug(f"FilmyCab classic search error: {e}")
    return _filter_and_rank(query, items, limit)


async def search_mkvdrama(query: str, limit: int = 6) -> List[MovieItem]:
    """Search MkvDrama for K-Drama, C-Drama & Asian movies/series."""
    base_url = await resolve_active_mkvdrama_domain()
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []
    raw_items = parse_mkvdrama_cards(html, base_url, limit=max(limit * 2, 12))
    return _filter_and_rank(query, raw_items, limit)


async def search_fourkhdhub(query: str, limit: int = 6) -> List[MovieItem]:
    """Search 4K-HDHub for 4K & UHD movies and series."""
    base_url = (FOURKHDHUB_URL or "https://4khdhub.one").rstrip("/")
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []

    items: List[MovieItem] = []
    seen = set()
    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", href=re.compile(r"-(movie|series)-\d+/?$"))
        for a in links:
            href = a.get("href", "")
            url = urljoin(base_url, href)
            if url in seen:
                continue

            img = a.find("img")
            poster = None
            if img:
                poster = img.get("data-src") or img.get("src")
                if poster and not poster.startswith("data:"):
                    poster = urljoin(base_url, poster)

            raw_title = ""
            if img and img.get("alt"):
                raw_title = img["alt"].strip()
            elif a.get("aria-label"):
                raw_title = a["aria-label"].replace("details", "").strip()
            else:
                raw_title = a.get_text(" ", strip=True)

            if not raw_title:
                continue

            badges = [b.get_text(strip=True) for b in a.select(".quality-badge, .movie-card-format")]
            qualities = []
            for b in badges:
                if any(q in b.upper() for q in ("4K", "2160P", "1080P", "720P", "HDR", "DV", "HEVC", "REMUX")):
                    if b.upper() not in qualities:
                        qualities.append(b.upper())
            quality_str = " | ".join(qualities) if qualities else "4K / HD"

            text = a.get_text(" ", strip=True)
            ep_match = re.search(r"(S\d+(?:-S\d+)?\s*(?:EP?\d+)?)", text, re.I)
            if ep_match and ep_match.group(1) not in raw_title:
                raw_title = f"{raw_title} ({ep_match.group(1)})"

            raw_title = _clean_post_title(raw_title)
            seen.add(url)
            items.append(
                MovieItem(
                    site="4K-HDHub",
                    title=raw_title,
                    url=url,
                    poster=poster,
                    quality=quality_str,
                )
            )
    except Exception as e:
        LOGGER.debug(f"4K-HDHub search error: {e}")
    return _filter_and_rank(query, items, limit)


async def search_mlsbd(query: str, limit: int = 6) -> List[MovieItem]:
    """Search MLSBD for Bengali, Hindi & Hollywood releases."""
    base_url = "https://mlsbd.co"
    search_url = f"{base_url}/?s={quote_plus(query)}"
    html = await fetch_html(search_url, timeout=10)
    if not html:
        return []

    # 1. Prefer structured article/card items (includes posters)
    items = _extract_card_items(
        html,
        base_url,
        "MLSBD",
        mlsbd_qualities,
        selectors="article, div.post, .post-item, .result-item, .item, .movie-card",
        skip_paths=(
            "/author/", "/category/", "/tag/", "/page/", "/how-to-download",
            "/about-us", "/contact-us", "/review-news", "/reviews", "/stream", "/dmca-information",
        ),
    )

    # 2. Anchor scan fallback for non-card layouts
    seen = {it.url.rstrip("/") for it in items}
    try:
        soup = BeautifulSoup(html, "html.parser")
        skip_slugs = {
            "author", "category", "tag", "how-to-download", "about-us",
            "contact-us", "review-news", "reviews", "stream", "dmca-information",
        }
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("https://mlsbd.co/") and not href.startswith("/"):
                continue
            url = urljoin(base_url, href)
            parts = [p for p in urlparse(url).path.split("/") if p]
            if not parts or parts[0] in skip_slugs:
                continue

            img = a.find("img")
            title = a.get_text(" ", strip=True) or (a.get("title") or "")
            if not title and img and img.get("alt"):
                alt_val = img["alt"].strip()
                if alt_val.lower() not in ("featured image", "image", "poster", "thumbnail"):
                    title = alt_val
            title = _clean_post_title(title)
            if not title or len(title) < 5 or any(ign in title.lower() for ign in ("how to download", "join us", "stream", "featured image")):
                continue

            if url.rstrip("/") in seen:
                continue
            seen.add(url.rstrip("/"))
            poster = None
            if img:
                raw_p = img.get("data-src") or img.get("src")
                if raw_p and not raw_p.startswith("data:"):
                    poster = urljoin(base_url, raw_p)
            items.append(
                MovieItem(
                    site="MLSBD",
                    title=title,
                    url=url,
                    poster=poster,
                    quality=mlsbd_qualities(title),
                )
            )
    except Exception as e:
        LOGGER.debug(f"MLSBD search error: {e}")

    return _filter_and_rank(query, items, limit)


async def _search_local_db(query: str, site_name: Optional[str] = None, limit: int = 8) -> List[MovieItem]:
    """Search previously indexed releases from our local/MongoDB feed history."""
    try:
        rows = await db.search(query, site=site_name, limit=limit)
        items = [
            MovieItem(
                site=row.get("site") or site_name or "FeedDB",
                title=_clean_post_title(row.get("title") or ""),
                url=row.get("url") or "",
                poster=None,
                quality=bf_qualities(row.get("title") or ""),
            )
            for row in rows
            if row.get("url") and row.get("title")
        ]
        return _filter_and_rank(query, items, limit)
    except Exception as e:
        LOGGER.debug(f"Local DB search error: {e}")
        return []


SITE_SEARCHERS = {
    "moviesmod": {
        "name": "MoviesMod",
        "emoji": "⚡",
        "func": search_moviesmod,
        "enabled": ENABLE_MOVIESMOD,
    },
    "vegamovies": {
        "name": "VegaMovies",
        "emoji": "⭐",
        "func": search_vegamovies,
        "enabled": ENABLE_VEGAMOVIES,
    },
    "hdhub4u": {
        "name": "HDHub4u",
        "emoji": "🎯",
        "func": search_hdhub4u,
        "enabled": ENABLE_HDHUB4U,
    },
    "fourkhdhub": {
        "name": "4K-HDHub",
        "emoji": "💎",
        "func": search_fourkhdhub,
        "enabled": ENABLE_FOURKHDHUB,
    },
    "bollyflix": {
        "name": "BollyFlix",
        "emoji": "🎬",
        "func": search_bollyflix,
        "enabled": ENABLE_BOLLYFLIX,
    },
    "cinevood": {
        "name": "CineVood",
        "emoji": "🍿",
        "func": search_cinevood,
        "enabled": ENABLE_CINEVOOD,
    },
    "dramasmood": {
        "name": "DramasMood",
        "emoji": "🎭",
        "func": search_dramasmood,
        "enabled": ENABLE_DRAMASMOOD,
    },
    "katmoviehd": {
        "name": "KatMovieHD",
        "emoji": "🦁",
        "func": search_katmoviehd,
        "enabled": ENABLE_KATMOVIEHD,
    },
    "dotmovies": {
        "name": "DotMovies",
        "emoji": "🎪",
        "func": search_dotmovies,
        "enabled": ENABLE_DOTMOVIES,
    },
    "extraflix": {
        "name": "ExtraFlix",
        "emoji": "🍿",
        "func": search_extraflix,
        "enabled": ENABLE_EXTRAFLIX,
    },
    "filmycab": {
        "name": "FilmyCab",
        "emoji": "🚕",
        "func": search_filmycab,
        "enabled": ENABLE_FILMYCAB,
    },
    "tamilmv": {
        "name": "1TamilMV",
        "emoji": "🐯",
        "func": search_tamilmv,
        "enabled": ENABLE_TAMILMV,
    },
    "cloudmoviez": {
        "name": "CloudMoviez",
        "emoji": "🎬",
        "func": search_cloudmoviez,
        "enabled": ENABLE_CLOUDMOVIEZ,
    },
    "mkvdrama": {
        "name": "MkvDrama",
        "emoji": "🌸",
        "func": search_mkvdrama,
        "enabled": ENABLE_MKVDRAMA,
    },
    "katdrama": {
        "name": "KatDrama",
        "emoji": "🎭",
        "func": search_katdrama,
        "enabled": ENABLE_KATDRAMA,
    },
    "toonworld": {
        "name": "ToonWorld",
        "emoji": "🌀",
        "func": search_toonworld,
        "enabled": ENABLE_TOONWORLD,
    },
    "mlsbd": {
        "name": "MLSBD",
        "emoji": "🇧🇩",
        "func": search_mlsbd,
        "enabled": ENABLE_MLSBD,
    },
}


async def _run_site_with_variants(entry: dict, query: str, limit: int) -> List[MovieItem]:
    """Run a site's search function and automatically retry with simplified query if 0 results."""
    variants = _normalize_query_variants(query)
    if not variants:
        return []

    for q_var in variants:
        try:
            res = await asyncio.wait_for(entry["func"](q_var, limit=limit), timeout=16)
            if res:
                ranked = _filter_and_rank(query, res, limit)
                if ranked:
                    return ranked
                # If searcher used simplified query and returned valid items matching variant
                ranked_var = _filter_and_rank(q_var, res, limit)
                if ranked_var:
                    return ranked_var
        except Exception as e:
            LOGGER.debug(f"Search error on {entry['name']} for '{q_var}': {e}")
    return []


async def search_single_site(site_key: str, query: str, limit: int = 8) -> List[MovieItem]:
    """Execute search on a specific site with query-variant retry and local DB fallback."""
    query = (query or "").strip()
    if not query:
        return []
    if site_key == "all":
        return await search_all_sites(query, max_total=limit * 3)

    entry = SITE_SEARCHERS.get(site_key)
    if not entry:
        LOGGER.warning(f"Unknown site key for search: {site_key}")
        return []

    live_items = await _run_site_with_variants(entry, query, limit=limit)

    # Supplement / fallback with already-indexed items from our feed database
    db_site_name = "ToonWorld4All" if site_key == "toonworld" else entry["name"]
    db_items = await _search_local_db(query, site_name=db_site_name, limit=limit)
    if not live_items:
        return db_items[:limit]

    merged = list(live_items)
    seen = {it.url.strip().rstrip("/") for it in merged}
    for dit in db_items:
        norm = dit.url.strip().rstrip("/")
        if norm not in seen:
            seen.add(norm)
            merged.append(dit)
    return _filter_and_rank(query, merged, limit)


async def search_all_sites(query: str, max_total: int = 24) -> List[MovieItem]:
    """Search across all active movie & series websites concurrently, ranked and interleaved."""
    query = (query or "").strip()
    if not query:
        return []

    enabled_entries = [
        (s_key, s_data)
        for s_key, s_data in SITE_SEARCHERS.items()
        if s_data.get("enabled", True)
    ]
    if not enabled_entries:
        LOGGER.warning("No search sources enabled!")
        return []

    LOGGER.info(f"Executing search for query '{query}' across {len(enabled_entries)} platforms...")
    tasks = [_run_site_with_variants(s_data, query, limit=6) for _, s_data in enabled_entries]
    tasks.append(_search_local_db(query, site_name=None, limit=10))

    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    # Collect per-source ranked lists so no single site starves other sites
    per_source_lists: List[List[MovieItem]] = []
    for res in raw_results:
        if isinstance(res, list) and res:
            ranked_list = _filter_and_rank(query, res, limit=6)
            if ranked_list:
                per_source_lists.append(ranked_list)

    # Sort sources by their best hit's relevance score first
    per_source_lists.sort(
        key=lambda lst: _score_relevance(query, lst[0].title, lst[0].url),
        reverse=True,
    )

    # Round-robin interleave across sources so every matching site is represented!
    combined: List[MovieItem] = []
    seen_urls = set()
    max_depth = max((len(lst) for lst in per_source_lists), default=0)
    for depth in range(max_depth):
        for lst in per_source_lists:
            if depth < len(lst):
                item = lst[depth]
                norm = item.url.strip().rstrip("/")
                if norm not in seen_urls:
                    seen_urls.add(norm)
                    combined.append(item)
                    if len(combined) >= max_total:
                        break
        if len(combined) >= max_total:
            break

    LOGGER.info(f"Search for '{query}' returned {len(combined)} total results across {len(per_source_lists)} sources.")
    return combined[:max_total]
