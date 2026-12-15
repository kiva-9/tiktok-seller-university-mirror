#!/usr/bin/env python3
"""Collect TikTok Shop Academy evidence into a resumable NDJSON seed.

The collector intentionally emits evidence-level fields understood by the Sites
ingestion endpoint. It never writes directly to production D1.
"""

from __future__ import annotations

import argparse
import json
import shutil
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md

MARKET_CONFIG = {
    "BR": {
        "host": "seller-br.tiktok.com",
        "locale": "pt-BR",
        "language": "pt",
        "region": "BR",
        "timezone": "America/Sao_Paulo",
    },
    "NL": {
        "host": "seller-nl.tiktok.com",
        "locale": "nl-NL",
        "language": "nl",
        "region": "NL",
        "timezone": "Europe/Amsterdam",
    },
    "PL": {
        "host": "seller-pl.tiktok.com",
        "locale": "pl-PL",
        "language": "pl",
        "region": "PL",
        "timezone": "Europe/Warsaw",
    },
}

CONTENT_TYPES = {"policy": 2, "feature": 3, "course": 4}
ROLES = {"seller": 1, "creator": 2}
ROLE_TAGS = {
    "For Seller": "seller",
    "For Creator": "creator",
    "Vendedores": "seller",
    "Criadores": "creator",
    "Verkoper": "seller",
    "Maker": "creator",
    "Sprzedawca": "seller",
    "Twórca": "creator",
}
EU_MARKETS = {"nl", "pl"}


def iso_from_timestamp(value: Any) -> str | None:
    if not value:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 10_000_000_000:
        number /= 1000
    return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()


def normalize_inline(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", " ", value).strip()


def image_source(image: Any) -> str:
    """Prefer the lazy-loaded original over a spinner, data URI or thumbnail."""
    values = [image.get(key) for key in ("data-src", "data-original", "data-lazy-src", "src")]
    sources = [image]
    if image.parent and image.parent.name == "picture":
        sources.extend(image.parent.find_all("source"))
    for node in sources:
        for key in ("data-srcset", "srcset"):
            for entry in reversed((node.get(key) or "").split(",")):
                values.append(entry.strip().partition(" ")[0])
    for raw in values:
        if not raw:
            continue
        address = raw.strip()
        if address.startswith("//"):
            address = "https:" + address
        if address.startswith(("https://", "http://")):
            return address
    return ""


def html_to_markdown(html: str) -> tuple[str, list[dict[str, Any]]]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()
    for space in soup.find_all("div", class_="space"):
        space.decompose()

    media: list[dict[str, Any]] = []
    for video in soup.find_all("video"):
        source = video.find("source")
        url = source.get("src") if source else None
        url = url or video.get("src")
        poster = video.get("poster")
        if not url:
            video.decompose()
            continue
        index = len(media) + 1
        media.append({"type": "video", "url": url, "poster": poster, "position": index})
        fragment = soup.new_tag("div")
        if poster:
            fragment.append(soup.new_tag("img", src=poster, alt=f"Video {index} cover"))
        anchor = soup.new_tag("a", href=url)
        anchor.string = f"🎬 Video {index}"
        paragraph = soup.new_tag("p")
        paragraph.append(anchor)
        fragment.append(paragraph)
        video.replace_with(fragment)

    for index, image in enumerate(soup.find_all("img"), start=1):
        source = image_source(image)
        if source:
            image["src"] = source
            media.append(
                {
                    "type": "image",
                    "url": source,
                    "alt": image.get("alt", ""),
                    "position": index,
                }
            )

    wrapper = soup.find("div", class_="converted-html")
    inner = wrapper.decode_contents() if wrapper else str(soup)
    markdown = md(inner, heading_style="ATX", strip=["script", "style"])
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    return markdown, media


def extract_router_data(html: str) -> dict[str, Any] | None:
    marker = "window._ROUTER_DATA"
    index = html.find(marker)
    if index == -1:
        return None
    start = html.find("{", index)
    if start == -1:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(html, start)
        return value
    except json.JSONDecodeError:
        return None


def blank_editor(raw: str | None) -> bool:
    """An empty editor delta is a placeholder. Unknown encodings must stay retryable."""
    if not raw or not raw.strip():
        return True
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("attachments") or not data.get("deltas"):
        return False
    return all(
        isinstance(op.get("insert"), str) and not op["insert"].strip()
        for zone in data["deltas"].values() for op in zone["ops"]
    )


class ExcludedListing(Exception):
    """The directory lists an out-of-scope page or a verified empty placeholder."""


def render_public_article(market: str, article: dict[str, Any]) -> dict[str, Any] | None:
    """Read the rendered article on official pages that only serve an empty HTML shell."""
    from playwright.sync_api import Error as BrowserError, sync_playwright

    config = MARKET_CONFIG[market]
    article_id = str(article["learning_id"])
    params = urlencode({"knowledge_id": article_id, "lang": config["locale"]})
    url = f"https://{config['host']}/university/essay?{params}"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=shutil.which("google-chrome"))
            try:
                page = browser.new_page(locale=config["locale"])
                response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                if not response or not response.ok:
                    return None
                body = page.locator("main article .converted-html")
                body.wait_for(state="visible", timeout=45000)
                title = normalize_inline(page.locator("main article h1").first.inner_text())
                address = urlparse(page.url)
                if (address.scheme != "https" or address.hostname != config["host"]
                        or parse_qs(address.query).get("knowledge_id") != [article_id]
                        or not title or title != normalize_inline(article.get("name") or "")):
                    return None
                return {
                    "knowledge_detail": {"knowledge_id": article_id, "knowledge_name": title},
                    "learning_info": article, "knowledge_content": body.inner_html(),
                    "canonical_url": url, "rendered": True,
                }
            finally:
                browser.close()
    except BrowserError as error:
        print(f"  ! rendered article {article_id}: {type(error).__name__}", file=sys.stderr)
        return None


class Collector:
    def __init__(self, delay: float = 0.8, timeout: int = 30):
        self.excluded: dict[str, str] = {}
        self.seen: set[str] = set()
        self.catalog: dict[str, list[dict[str, Any]]] = {}
        self.errors: list[str] = []
        self.delay = delay
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/149.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
            }
        )

    def params(self, market: str, role: int, content_type: int, **extra: Any) -> dict[str, Any]:
        config = MARKET_CONFIG[market]
        return {
            "locale": config["locale"],
            "language": config["language"],
            "region": config["region"],
            "aid": "4068",
            "app_name": "i18n_ecom_shop",
            "device_id": "0",
            "device_platform": "web",
            "cookie_enabled": "true",
            "screen_width": "3008",
            "screen_height": "1269",
            "browser_language": config["locale"],
            "browser_platform": "MacIntel",
            "browser_name": "Mozilla",
            "browser_version": self.session.headers["User-Agent"],
            "browser_online": "true",
            "timezone_name": config["timezone"],
            "category": content_type,
            "role_type": role,
            **extra,
        }

    def get_json(self, url: str, params: dict[str, Any], retries: int = 3) -> dict[str, Any] | None:
        for attempt in range(1, retries + 1):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
                response.raise_for_status()
                payload = response.json()
                if payload.get("code") == 0:
                    return payload
                print(
                    f"  ! API code={payload.get('code')} {payload.get('message')}",
                    file=sys.stderr,
                )
            except (requests.RequestException, ValueError) as error:
                print(f"  ! request {attempt}/{retries}: {error}", file=sys.stderr)
            time.sleep(min(8, 0.8 * 2 ** (attempt - 1)))
        return None

    def directory(self, market: str, role: str, content_type: str) -> list[dict[str, Any]]:
        """Keep the mixed order of folders and articles, including root articles.

        A folder with only subfolders has no listing endpoint (13008001).
        Use the full tree to identify article-bearing folders, then paginate
        their lists for modification times and entries beyond the preview.
        """
        config = MARKET_CONFIG[market]
        payload = self.get_json(
            f"https://{config['host']}/api/v1/seller/learning_center/contents/get",
            self.params(
                market,
                ROLES[role],
                CONTENT_TYPES[content_type],
                only_directory="false",
                list_contents_number=3,
                list_contents_limit=50,
            ),
        )
        contents = ((payload or {}).get("data") or {}).get("contents") or {}
        groups: list[dict[str, Any]] = []
        seen_nodes: set[str] = set()
        prefix = f"{market}/{role}/{content_type}"

        def walk(item: dict[str, Any], path: list[str]) -> dict[str, Any]:
            key = str(item.get("content_id") or "")
            name = normalize_inline(item.get("content_name") or "")
            if not key.isdecimal() or key in seen_nodes or not name or len(path) > 12:
                raise ValueError(f"invalid category {key}")
            seen_nodes.add(key)
            items: list[Any] = []
            for child in item.get("sub_contents") or []:
                if child.get("content_type") == 1:
                    items.append(walk(child, [*path, normalize_inline(child.get("content_name") or "")]))
                elif child.get("content_type") == 2 and child.get("content_id"):
                    items.append(str(child["content_id"]))
                else:
                    raise ValueError(f"unexpected directory entry in {key}")
            direct = [entry for entry in items if isinstance(entry, str)]
            if direct or not items:
                groups.append({"id": item["content_id"], "path": path, "items": items, "direct": direct})
            return {"id": key, "name": name, "items": items}

        try:
            if not contents.get("sub_contents"):
                raise ValueError("directory missing or empty")
            root = walk(contents, [])
        except (ValueError, AttributeError, TypeError) as error:
            self.errors.append(f"{prefix}: {error}")
            return []
        self.catalog.setdefault(market, []).append({"role": role, "contentType": content_type, "root": root})
        return groups

    def category_leaves(self, market: str, role: str, content_type: str) -> list[dict[str, Any]]:
        """The cursor reconciliation tool also needs direct parent listings."""
        return [{"id": group["id"], "path": group["path"]}
                for group in self.directory(market, role, content_type)]

    def list_articles(
        self, market: str, role: str, content_type: str, content_id: int
    ) -> list[dict[str, Any]]:
        articles: list[dict[str, Any]] = []
        identifiers: set[str] = set()
        page = 1
        limit = 50
        while True:
            config = MARKET_CONFIG[market]
            payload = self.get_json(
                f"https://{config['host']}/api/v1/seller/learning_center/contents/list",
                self.params(
                    market,
                    ROLES[role],
                    CONTENT_TYPES[content_type],
                    content_id=content_id,
                    page=page,
                    limit=limit,
                ),
            )
            location = f"{market}/{role}/{content_type}/{content_id} page {page}"
            if not payload or not isinstance(payload.get("data"), dict):
                self.errors.append(f"{location}: request failed")
                break
            data = payload["data"]
            items = data.get("learning_info") or []
            total = int(data["total"]) if data.get("total") is not None else None
            if not items:
                if (total is not None and len(identifiers) < total) or (total is None and page == 1):
                    self.errors.append(f"{location}: incomplete list")
                break
            before = len(identifiers)
            for item in items:
                key = item.get("learning_id")
                if not key:
                    self.errors.append(f"{location}: missing article ID")
                elif str(key) not in identifiers:
                    identifiers.add(str(key))
                    articles.append(item)
            if len(identifiers) == before:
                self.errors.append(f"{location}: repeated page")
                break
            if total is not None and total > 0 and len(identifiers) >= total:
                break
            page += 1
            time.sleep(self.delay)
        return articles

    def detail(
        self,
        market: str,
        role: str,
        article: dict[str, Any],
        category_path: list[str],
        content_type: str,
    ) -> dict[str, Any] | None:
        config = MARKET_CONFIG[market]
        learning_id = article.get("learning_id")
        base = f"https://{config['host']}/university/essay"
        params = {
            "identity": 1,
            "role": ROLES[role],
            "knowledge_id": str(learning_id),
            "from": "course",
            "lang": config["locale"],
        }
        router = None
        for attempt in range(1, 4):
            try:
                response = self.session.get(
                    base,
                    params=params,
                    timeout=self.timeout,
                    headers={"Referer": f"https://{config['host']}/university/home?identity=1"},
                )
                response.raise_for_status()
                router = extract_router_data(response.text)
                if router:
                    break
            except requests.RequestException as error:
                print(f"  ! detail {attempt}/3: {error}", file=sys.stderr)
            time.sleep(min(8, 0.8 * 2 ** (attempt - 1)))
        page = ((router or {}).get("loaderData") or {}).get("essay/page") or {}
        if not page.get("knowledge_detail") and article.get("name"):
            # Slow client-rendered tables can fail even after the document itself loaded.
            # Retry in a new browser context. Never promote a shell or an unrelated title.
            for attempt in range(3):
                rendered = render_public_article(market, article)
                if rendered and rendered.get("knowledge_content", "").strip():
                    page = rendered
                    break
                if attempt < 2:
                    print(f"  ! retry rendering {learning_id} ({attempt + 1}/2)", file=sys.stderr)
                    time.sleep(2 ** (attempt + 1))
        detail = page.get("knowledge_detail") or {}
        learning = page.get("learning_info") or article
        html = page.get("knowledge_content") or ""
        if not detail:
            return None
        if any(str(item) != str(learning_id) for item in
               (learning.get("learning_id"), detail.get("knowledge_id")) if item):
            return None
        country_scope = page.get("country_scope_info") or {}
        raw_regions = [str(item).lower() for item in country_scope.get("region") or []]
        applies = [
            code for code, lower in (("BR", "br"), ("NL", "nl"), ("PL", "pl")) if lower in raw_regions
        ]
        if raw_regions and market not in applies and not (
            "global" in raw_regions or (market.lower() in EU_MARKETS and "eu" in raw_regions)
        ):
            raise ExcludedListing("outsideMarket")
        if market not in applies:
            applies.append(market)
        markdown, media = html_to_markdown(html)
        if not markdown:
            plain = (detail.get("knowledge_plain_content") or "").strip()
            if plain:
                markdown = plain
            elif (not page.get("rendered") and detail.get("knowledge_id")
                  and "knowledge_content" in detail and "knowledge_plain_content" in detail
                  and blank_editor(detail["knowledge_content"])
                  and not media and not re.search(r"<(?:img|video|iframe|audio)\b", html, re.I)):
                raise ExcludedListing("emptyListing")
            else:
                return None
        modified = learning.get("modify_time") or detail.get("modify_time")
        created = learning.get("create_time") or detail.get("create_time")
        canonical = page.get("canonical_url") or (
            f"https://{config['host']}/university/essay"
            f"?knowledge_id={learning_id}&lang={config['locale']}"
        )
        source_tags = [str((tag or {}).get("name") or "") for tag in article.get("tag_info") or []]
        inferred_roles = {ROLE_TAGS[tag] for tag in source_tags if tag in ROLE_TAGS}
        return {
            "sourceSite": config["host"],
            "sourceId": str(learning_id),
            "market": market,
            "sourceMarket": market,
            "locale": config["locale"],
            "role": role,
            "contentType": content_type,
            "title": normalize_inline(detail.get("knowledge_name") or learning.get("name") or article.get("name") or ""),
            "officialUrl": canonical,
            "categoryPath": [normalize_inline(item) for item in category_path if item],
            "topic": None,
            "courseOrder": None,
            "appliesToMarkets": applies,
            "markdown": markdown,
            "sourceModifiedAt": iso_from_timestamp(modified),
            "sourcePublishedAt": iso_from_timestamp(created),
            "sourceDisplayDate": (iso_from_timestamp(modified) or "")[:10] or None,
            "effectiveFrom": None,
            "effectiveTo": None,
            "fetchedAt": datetime.now(tz=timezone.utc).isoformat(),
            "verifiedAt": datetime.now(tz=timezone.utc).isoformat(),
            "sourceStatus": "active",
            "media": media,
            "metadata": {
                "captureMode": "rendered" if page.get("rendered") else "static",
                "sourceTags": source_tags,
                "inferredRoles": sorted(inferred_roles),
                "scopeText": country_scope.get("tag_text"),
                "canonicalUrl": canonical,
                "sourceDisplayDateStatus": "effective_date_unverified",
                "sourceModifiedRaw": modified,
            },
        }

    def collect_sources(
        self,
        markets: Iterable[str],
        mode: str,
        output_path: Path,
        state_path: Path | None = None,
    ) -> int:
        state_path = state_path or output_path.with_suffix(".state.json")
        state: dict[str, dict[str, Any]] = {}
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                print(f"State file is invalid: {state_path}", file=sys.stderr)
        self.errors.clear()
        self.seen.clear()
        self.excluded.clear()
        self.catalog.clear()
        output_path.touch(exist_ok=True)
        failure_path = output_path.with_suffix(".failures.jsonl")
        written = 0
        with output_path.open("a", encoding="utf-8") as output:
            for market in markets:
                captured: set[str] = set()
                for role in ROLES:
                    for content_type in CONTENT_TYPES:
                        leaves = self.directory(market, role, content_type)
                        print(
                            f"\n{market} / {role} / {content_type}: {len(leaves)} categories",
                            flush=True,
                        )
                        for leaf in leaves:
                            articles = self.list_articles(
                                market, role, content_type, leaf["id"]
                            )
                            listed = [str(article["learning_id"]) for article in articles]
                            direct = set(leaf["direct"])
                            if not direct.issubset(listed):
                                self.errors.append(f"{market}/{role}/{content_type}/{leaf['id']}: incomplete listing")
                            # Do not move folders when a listing is paginated.
                            leaf["items"].extend(key for key in listed if key not in direct)
                            if mode == "sample" and not (
                                role == "seller" and content_type == "policy"
                            ):
                                articles = articles[:1]
                            elif mode == "policy" and content_type != "policy":
                                continue
                            print(
                                f"  {' / '.join(leaf['path']) or '(root)'}: {len(articles)} articles",
                                flush=True,
                            )
                            for article in articles:
                                source_id = str(article.get("learning_id"))
                                state_key = f"{market}|{role}|{content_type}|{source_id}"
                                if source_id in captured:
                                    continue
                                modified = article.get("modify_time")
                                modified_iso = iso_from_timestamp(modified)
                                previous = state.get(state_key)
                                if (
                                    previous
                                    and modified_iso is not None
                                    and (
                                        previous.get("modifiedIso") == modified_iso
                                        or iso_from_timestamp(previous.get("modified"))
                                        == modified_iso
                                    )
                                ):
                                    self.seen.add(source_id)
                                    captured.add(source_id)
                                    continue
                                try:
                                    record = self.detail(market, role, article, leaf["path"], content_type)
                                except ExcludedListing as excluded:
                                    self.excluded[state_key] = str(excluded)
                                    print(f"    {excluded}: {source_id}", flush=True)
                                    # Do not mark this as captured. Check for new content on every run.
                                    continue
                                finally:
                                    time.sleep(self.delay)
                                if not record:
                                    print(
                                        f"    ! failed {article.get('learning_id')}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                    with failure_path.open("a", encoding="utf-8") as failures:
                                        failures.write(
                                            json.dumps(
                                                {
                                                    "market": market,
                                                    "role": role,
                                                    "contentType": content_type,
                                                    "sourceId": source_id,
                                                    "title": article.get("name"),
                                                    "stage": "detail",
                                                    "failedAt": datetime.now(
                                                        tz=timezone.utc
                                                    ).isoformat(),
                                                },
                                                ensure_ascii=False,
                                            )
                                            + "\n"
                                        )
                                    self.errors.append(f"{state_key}: detail failed")
                                    state.pop(state_key, None)
                                    state_path.write_text(
                                        json.dumps(state, ensure_ascii=False, indent=2),
                                        encoding="utf-8",
                                    )
                                    continue
                                output.write(
                                    json.dumps(record, ensure_ascii=False) + "\n"
                                )
                                output.flush()
                                self.seen.add(source_id)
                                captured.add(source_id)
                                state[state_key] = {
                                    "modified": modified,
                                    "modifiedIso": record["sourceModifiedAt"],
                                    "title": record["title"],
                                    "fetchedAt": record["fetchedAt"],
                                }
                                state_path.write_text(
                                    json.dumps(state, ensure_ascii=False, indent=2),
                                    encoding="utf-8",
                                )
                                written += 1
                            # Foreign-only and empty pages never become navigation targets.
                            leaf["items"][:] = [entry for entry in leaf["items"]
                                               if not isinstance(entry, str) or entry in captured]
        return written


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("work/seed.ndjson"))
    parser.add_argument("--markets", default="BR,NL,PL")
    parser.add_argument("--mode", choices=["sample", "policy", "all"], default="all")
    parser.add_argument("--delay", type=float, default=0.8)
    parser.add_argument("--state", type=Path, default=None)
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    collector = Collector(delay=args.delay)
    count = collector.collect_sources(
        [market.strip().upper() for market in args.markets.split(",") if market.strip()],
        args.mode,
        args.output,
        args.state,
    )
    print(f"Collected {count} live documents")
    if collector.errors:
        raise SystemExit(f"Incomplete collection ({len(collector.errors)} errors): {collector.errors[:8]}")


if __name__ == "__main__":
    main()
