"""Discover local TikTok Shop press releases, excluding blogs and non-news pages."""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import parse_qsl, unquote, urljoin
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from collect import MARKET_CONFIG, html_to_markdown, image_source, normalize_inline
from public_queue import ApiError, CaptureError, NEWS_HOST, Site, download, https_parts, image_url, refresh_search

REGIONS = {"BR": "Brazil", "NL": "Netherlands", "PL": "Poland"}
SEEDS = {"BR": "tiktok-shop-chega-ao-brasil",
         "NL": "tiktok-introduceert-tiktok-shop-in-nederland",
         "PL": "introducing-tiktok-shop-in-poland"}
# Directly verified regional press releases predating the current homepage.
# They pass the same provenance and article-body tests as every discovered URL.
ARCHIVE = {
    "BR": (
        "tiktok-shop-live-commerce-formato-preferido-para-9-a-cada-10-compradores",
        "tiktok-shop-cresce-102-vezes-em-seu-primeiro-ano-no-brasil",
        "tiktop-shop-quebra-recorde-de-vendas",
        "compra-por-descoberta-vendas-no-tiktok-shop-cresceram-26x",
    ),
    "PL": ("tiktok-shop-wystartowa-w-polsce",),
}
SHOP = re.compile(r"(?<![\w])tiktok[\s-]*shop(?![\w])", re.I)
SHOP_SCOPE = re.compile(
    r"\b(?:GMV\s+Max|Seller\s+Center|Shop\s+Ads|"
    r"se\s+(?:estend\w*|aplica\w*)|aplica\w*-se|n[aã]o\s+permit\w*|proibid\w*|"
    r"geld[et]\w*\s+(?:ook\s+)?voor|(?:van\s+)?toepassing\s+op|verboden|"
    r"dotycz\w*|obowiązuj\w*|zabronion\w*|zakazan\w*|"
    r"appl(?:ies|y)\s+to|prohibited)\b", re.I)
SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,239}")
BLOG = re.compile(r"(?:^|[\W_])blogs?(?:$|[\W_])", re.I)
HOME = "https://" + NEWS_HOST + "/"
MORE = {"BR": "Carregar mais", "NL": "Meer laden", "PL": "Załaduj więcej"}
CARD_PAGES = 6  # Initial screen plus five visible "load more" requests.
DISCOVERY_LIMIT = 64


def locale(market):
    return MARKET_CONFIG[market]["locale"]


def article_url(market, slug):
    return HOME + slug + "?lang=" + locale(market)


def canonical(market, url):
    parts = https_parts(url)
    if not parts or parts.hostname != NEWS_HOST or market not in REGIONS:
        return None
    slug = parts.path.removeprefix("/").removesuffix("/")
    if (not SLUG.fullmatch(slug) or BLOG.search(slug)
            or slug.lower() in {"news", "company", "search", "community", "product", "safety", "tag"}
            or parse_qsl(parts.query, keep_blank_values=True) != [("lang", locale(market))]):
        return None
    return article_url(market, slug)


def loader_data(html, market):
    # This is the public JSON record embedded alongside the rendered article.
    # No JavaScript is executed when reading or quoting a news story.
    soup = BeautifulSoup(html, "html.parser", from_encoding="utf-8" if isinstance(html, bytes) else None)
    if not soup.html or soup.html.get("lang") != locale(market):
        raise CaptureError("invalid")
    for script in soup.find_all("script", type="application/json"):
        try:
            raw = script.get_text(strip=True)
            data = json.loads(unquote(raw) if raw.startswith("%") else raw)
            route = data["state"]["loaderData"]
            if route["root"]["locale"] == locale(market):
                return route
        except (KeyError, ValueError, TypeError):
            continue
    raise CaptureError("invalid")


def relevant(market, item):
    tags = item.get("tags") or []
    title = item.get("title") or ""
    if (item.get("region") != REGIONS[market] or not isinstance(tags, list)
            or "news" not in tags or any(BLOG.search(str(tag)) for tag in tags) or BLOG.search(title)):
        return False
    if SHOP.search(title):
        return True
    body = BeautifulSoup(item.get("content") or "", "html.parser")
    text = body.get_text(" ", strip=True)
    mentions = list(SHOP.finditer(text))
    if not mentions:
        return False
    if len(mentions) > 1 or re.search(r"\bshop\b", title, re.I) or SHOP.search(item.get("id", "")):
        return True
    # Keep a single substantive section, rollout, or explicit policy extension.
    # A passing mention among unrelated festival guests or product names is insufficient.
    for block in body.select("h1,h2,h3,h4,h5,h6,p,li,td"):
        line = block.get_text(" ", strip=True)
        hit = SHOP.search(line)
        if hit and (block.name.startswith("h") or (hit.start() < 20 and len(line) >= 45)
                    or SHOP_SCOPE.search(line[max(0, hit.start() - 140):hit.end() + 140])):
            return True
    return False


def published(item):
    date = item.get("publishedDate") or item.get("firstPublishedDate")
    try:
        parsed = datetime.fromisoformat(date.replace("Z", "+00:00"))
        if not parsed.tzinfo:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (AttributeError, ValueError, TypeError):
        raise CaptureError("invalid") from None


def parse_article(market, url, html):
    url = canonical(market, url)
    if not url:
        raise CaptureError("invalid")
    route = loader_data(html, market).get("routes/_app.$id") or {}
    item = (route.get("article") or {}).get("data") or {}
    if not isinstance(item, dict) or item.get("id") != https_parts(url).path[1:]:
        raise CaptureError("invalid")
    if not relevant(market, item):
        return None
    title = normalize_inline(item["title"])
    body = BeautifulSoup(item["content"], "html.parser")
    for tag in body.find_all(["script", "style", "iframe", "svg", "form", "video", "audio", "object"]):
        tag.decompose()
    for anchor in body.find_all("a"):
        if not https_parts(anchor.get("href")):
            anchor.unwrap()
    for img in body.find_all("img"):
        if not image_url(image_source(img)):
            img.decompose()
    markdown, media = html_to_markdown(str(body))
    if len(title) < 3 or len(body.get_text(" ", strip=True)) < 80 or not (80 <= len(markdown) <= 200000):
        raise CaptureError("invalid")
    return {"action": "ingest", "market": market, "url": url, "title": title,
            "publishedAt": published(item), "markdown": markdown,
            "media": [{"type": "image", "url": m["url"], "alt": m["alt"][:400]} for m in media
                      if m["type"] == "image" and image_url(m["url"])]}


def listing_links(market, html):
    """Collect only links on the matching localized newsroom homepage."""
    page = BeautifulSoup(html, "html.parser", from_encoding="utf-8" if isinstance(html, bytes) else None)
    if not page.html or page.html.get("lang") != locale(market):
        raise CaptureError("invalid")
    results = []
    for link in page.select("a[href]"):
        url = canonical(market, urljoin(HOME, link.get("href", "")))
        if url and url not in results:
            results.append(url)
    return results


def expand_news(page, market):
    # The static header/footer alone contain over twenty localized anchors.
    # Wait for actual story cards, then use only the visible native paging button.
    cards = page.locator('main section li:has(a[href^="/"][href*="?lang="]:not([href^="/?"]))')
    more = page.get_by_role("button", name=MORE[market], exact=True)
    cards.first.wait_for(state="attached", timeout=12000)
    for _ in range(CARD_PAGES - 1):
        count = cards.count()
        if not more.is_visible() or count >= DISCOVERY_LIMIT:
            break
        more.click(timeout=6000)
        cards.nth(count).wait_for(state="attached", timeout=12000)


def render_listing(market):
    # The public index has a server-side lead and client-rendered news cards.
    from playwright.sync_api import Error as BrowserError, sync_playwright

    index = article_url(market, "") + "&tag=news"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("google-chrome"))
            try:
                page = browser.new_page(locale=locale(market))
                page.route("**/*", lambda route: route.abort() if route.request.resource_type in
                           ("media", "image", "font") else route.continue_())
                response = page.goto(index, wait_until="domcontentloaded", timeout=38000)
                if not response or not response.ok or page.url not in (index, article_url(market, "")):
                    raise CaptureError("unreachable")
                try:
                    page.locator("footer").first.scroll_into_view_if_needed(timeout=2500)
                except BrowserError:
                    pass
                try:
                    expand_news(page, market)
                except BrowserError:
                    # Preserve cards from successful pages if a later page stalls.
                    print(f"::warning::{market}: could not load every requested news page.")
                if page.url not in (index, article_url(market, "")):
                    raise CaptureError("unreachable")
                return page.content()
            finally:
                browser.close()
    except BrowserError:
        raise CaptureError("unreachable") from None


def get_page(url):
    for attempt in range(3):
        try:
            return download(url)
        except CaptureError as exc:
            if attempt == 2 or exc.reason != "unreachable" or exc.status in (400, 401, 403, 404):
                raise
            time.sleep(1.5 * (attempt + 1))


@lru_cache(maxsize=1)
def sitemap_urls():
    # The same-origin sitemap declared in Newsroom robots.txt is intermittent.
    # Do not follow redirects or URLs supplied by arbitrary sitemap indexes.
    try:
        data = download(HOME + "tos/node/sitemaps/sitemap.xml", maximum=8 * 1024 * 1024)
        if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
            return ()
        root = ElementTree.fromstring(data)
        return tuple((e.text or "").strip() for e in root.findall("./{*}url/{*}loc"))
    except (CaptureError, ElementTree.ParseError):
        return ()


def discover(market):
    links = {}
    try:
        listing = render_listing(market)
        links.update(dict.fromkeys(listing_links(market, listing)))
    except CaptureError:
        pass
    for suffix in ("", "&tag=news") if len(links) < 2 else ("",):
        try:
            index = get_page(article_url(market, "") + suffix)
            links.update(dict.fromkeys(listing_links(market, index)))
        except CaptureError:
            continue
    if len(links) < 2:
        print(f"::warning::{market}: limited homepage results; checking known releases and configured URLs.")
    for address in sitemap_urls():
        url = canonical(market, address)
        if url and SHOP.search(https_parts(url).path):
            links[url] = None
    return list(links)[:DISCOVERY_LIMIT]


def post(site, payload):
    for attempt in range(3):
        try:
            return site.post("newsroom", payload)
        except ApiError as exc:
            if not exc.temporary or attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def sync_market(site, market, configured):
    candidates = {article_url(market, SEEDS[market]): None}
    for slug in ARCHIVE.get(market, ()):
        candidates[article_url(market, slug)] = None
    errors = seen = 0
    for row in configured:
        if not isinstance(row, dict) or row.get("market") != market:
            continue
        url = canonical(market, row.get("url"))
        if url:
            candidates[url] = None
        else:
            errors += 1
    try:
        links = discover(market)
        for url in links:
            candidates[url] = None
        if not links:
            errors += 1
    except (CaptureError, ValueError):
        errors += 1
    for url in candidates:
        try:
            article = parse_article(market, url, get_page(url))
            if article:
                result = post(site, article)
                if result.get("state") in ("added", "unchanged"):
                    seen += 1
                elif result.get("state") != "ignored":
                    errors += 1
        except (CaptureError, ApiError, ValueError, TypeError, KeyError, AttributeError):
            errors += 1
        time.sleep(0.5)
    result = post(site, {"action": "finish", "market": market, "seen": seen, "errors": errors})
    if result.get("state") != "ok":
        raise ApiError(200)
    print(f"{market}: checked={len(candidates)}, accepted={seen}, errors={errors}", flush=True)
    return errors


def run(site):
    config = post(site, {"action": "config"})
    if not isinstance(config.get("markets"), list) or not isinstance(config.get("articles", []), list):
        raise ApiError(200)
    errors = 0
    for market in REGIONS:
        if market in config["markets"]:
            try:
                errors += sync_market(site, market, config.get("articles", []))
            except ApiError:
                print(f"{market}: unable to finalize newsroom sync", flush=True)
                errors += 1
    return errors


if __name__ == "__main__":
    try:
        client = Site.configured()
        failures = run(client)
        refresh_search(client)
    except Exception:
        sys.exit("Unable to reach or validate the newsroom service.")
    if failures:
        sys.exit("Some official news sources need another check.")
