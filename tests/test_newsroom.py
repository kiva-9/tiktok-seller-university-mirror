import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
import run_newsroom as news
from public_queue import ApiError, CaptureError


SLUG = "announcing-tiktok-shop"
IMAGE = "https://p16-ttark-useast8.tiktokcdn-us.com/press/image-42.png"


def html(market="NL", slug=SLUG, **options):
    item = {
        "id": slug, "region": news.REGIONS[market], "tags": ["news", "product"],
        "publishedDate": "2026-05-28", "firstPublishedDate": "2026-05-28T08:00:00.000Z",
        "title": "TikTok Shop",
        "content": "<p>" + ("TikTok Shop testing. " * 8) + "</p>" +
                   '<p><a href="javascript:void(0)">Keep plain text</a></p>' +
                   f'<img src="{IMAGE}" alt="Press image"><img src="https://unknown.invalid/photo">' +
                   '<script>untrusted()</script>',
    }
    item.update(options)
    loader = {"root": {"locale": news.locale(market)},
              "routes/_app.$id": {"article": {"data": item}}}
    payload = quote(json.dumps({"state": {"loaderData": loader}}))
    return (f'<html lang="{news.locale(market)}"><body>Menu is never official article text.'
            '<script type="application/json">{"env": "other"}</script>'
            f'<script type="application/json">{payload}</script></body></html>').encode("utf-8")


class PressTests(unittest.TestCase):
    def test_normalize_local_article_and_block_other_channels(self):
        url = news.article_url("NL", SLUG)
        self.assertEqual(news.canonical("NL", url.replace("?", "/?")), url)
        for address in ("http://newsroom.tiktok.com/story?lang=nl-NL",
                        "https://newsroom.tiktok.com.example/story?lang=nl-NL",
                        "https://newsroom.tiktok.com/blog/story?lang=nl-NL",
                        "https://newsroom.tiktok.com/tiktok-shop-blog-2026?lang=nl-NL",
                        "https://newsroom.tiktok.com/%62log?lang=nl-NL",
                        "https://newsroom.tiktok.com/story?lang=nl-NL&lang=pl-PL",
                        "https://newsroom.tiktok.com/story?lang=nl-NL&preview=true",
                        "https://newsroom.tiktok.com/search?lang=nl-NL", "invalid",
                        news.article_url("PL", SLUG), None):
            self.assertIsNone(news.canonical("NL", address), address)

    def test_local_news_release_only(self):
        for market in news.REGIONS:
            url = news.article_url(market, SLUG)
            doc = news.parse_article(market, url, html(market))
            self.assertEqual(doc["publishedAt"], "2026-05-28T00:00:00.000Z")
            self.assertEqual(doc["market"], market)
            self.assertEqual(doc["url"], url)
            self.assertEqual(doc["action"], "ingest")
            self.assertIn("Keep plain text", doc["markdown"])
            for excluded in ("javascript", "Menu", "unknown.invalid", "untrusted()"):
                self.assertNotIn(excluded, doc["markdown"])
            self.assertEqual(doc["media"], [{"type": "image", "url": IMAGE, "alt": "Press image"}])
        utc = news.published({"publishedDate": "2025-05-08T09:10:08-03:00"})
        self.assertEqual(utc, "2025-05-08T12:10:08.000Z")

    def test_fail_closed_on_wrong_market_source_and_scope(self):
        url = news.article_url("NL", SLUG)
        for options in ({"tags": ["news", "blog"]}, {"tags": ["product"]}, {"tags": []},
                        {"region": "Poland"}, {"title": "TikTok Shop Blog"},
                        {"title": "TikTok Shopping", "content": "<p>Something else</p>" * 10}):
            self.assertIsNone(news.parse_article("NL", url, html(**options)))
        for raw in (html("BR"), html("NL", "other-id"), html(publishedDate="yesterday"),
                    html(content="<p>short</p>"), b"<html>access declined</html>"):
            with self.assertRaises(CaptureError):
                news.parse_article("NL", url, raw)

    def test_single_mentions_need_a_real_shop_connection(self):
        def release(market, title, paragraph):
            return news.relevant(market, {
                "region": news.REGIONS[market], "tags": ["news"], "title": title,
                "id": "conference", "content": paragraph,
            })
        self.assertFalse(release("NL", "Festival", "<p>Er waren vele stands, waaronder TikTok Shop.</p>"))
        self.assertFalse(release("BR", "Shop conference", "<p>Loja local.</p>"))
        self.assertTrue(release("BR", "Shop conference", "<p>Conheça o TikTok Shop.</p>"))
        self.assertTrue(release("BR", "Atualização", "<p>Essa política também se estende ao TikTok Shop.</p>"))
        self.assertTrue(release("NL", "Adverteerders", "<p>Wij breiden GMV Max uit voor TikTok Shop.</p>"))
        self.assertTrue(release("PL", "Bezpieczeństwo", "<h3>Zasady TikTok Shop</h3><p>Nowe zasady.</p>"))
        self.assertTrue(release("PL", "Reguły", "<p>Nowe zasady od 1 stycznia dotyczą również TikTok Shop.</p>"))
        self.assertTrue(release("NL", "Report", "<p>Over TikTok Shop.</p><p>Meer over TikTok Shop.</p>"))

    def test_listing_extracts_only_local_articles_and_removes_duplicates(self):
        listing = ('<html lang="pl-PL"><a href="/launch?lang=pl-PL">PL</a>'
                   '<a href="/launch/?lang=pl-PL">PL</a><a href="/other?lang=nl-NL">NL</a>'
                   '<a href="/blog?lang=pl-PL">blog</a><a href="https://external.invalid">Other</a></html>')
        self.assertEqual(news.listing_links("PL", listing), [news.article_url("PL", "launch")])
        with self.assertRaises(CaptureError):
            news.listing_links("BR", listing)

    def test_waits_for_actual_story_cards_and_only_clicks_available_native_paging(self):
        page = Mock()
        cards = page.locator.return_value
        cards.count.side_effect = [9, 18, 27]
        button = page.get_by_role.return_value
        button.is_visible.side_effect = [True, True, False]
        news.expand_news(page, "PL")
        selector = page.locator.call_args.args[0]
        self.assertIn("main section li", selector)
        self.assertIn(':not([href^="/?"])', selector)
        page.get_by_role.assert_called_once_with("button", name="Załaduj więcej", exact=True)
        cards.first.wait_for.assert_called_once()
        self.assertEqual([c.args[0] for c in cards.nth.call_args_list], [9, 18])
        self.assertEqual(button.click.call_count, 2)

    def test_a_never_ending_news_feed_is_bounded(self):
        for market in news.REGIONS:
            page = Mock()
            page.locator.return_value.count.return_value = 8
            page.get_by_role.return_value.is_visible.return_value = True
            news.expand_news(page, market)
            self.assertEqual(page.get_by_role.return_value.click.call_count, news.CARD_PAGES - 1)

    @patch("run_newsroom.sitemap_urls")
    @patch("run_newsroom.get_page")
    @patch("run_newsroom.render_listing", side_effect=CaptureError("unreachable"))
    def test_discover_uses_headline_and_regional_sitemap_if_browser_unavailable(self, render, get, maps):
        get.return_value = '<html lang="pt-BR"><a href="/first?lang=pt-BR">news</a></html>'
        maps.return_value = [news.article_url("BR", "tiktok-shop-brasil"), news.article_url("PL", "tiktok-shop-pl")]
        with contextlib.redirect_stdout(io.StringIO()):
            links = news.discover("BR")
        self.assertEqual(links, [news.article_url("BR", "first"), news.article_url("BR", "tiktok-shop-brasil")])

    @patch("run_newsroom.time.sleep")
    @patch("run_newsroom.get_page")
    @patch("run_newsroom.discover")
    def test_only_enabled_markets_seed_config_and_discovery_are_merged(self, discover, get, sleep):
        seed = news.article_url("NL", news.SEEDS["NL"])
        manual = news.article_url("NL", "manual")
        discover.return_value = [seed, news.article_url("NL", "recent")]
        get.side_effect = lambda url: html("NL", news.https_parts(url).path[1:])
        site = Mock()
        config = {"markets": ["NL"], "articles": [{"market": "NL", "url": manual},
                                                     {"market": "BR", "url": "not-enabled"}]}
        site.post.side_effect = [config, {"state": "unchanged"}, {"state": "added"},
                                {"state": "ignored"}, {"state": "ok"}]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(news.run(site), 0)
        self.assertEqual([c.args[0] for c in get.call_args_list], [seed, manual, news.article_url("NL", "recent")])
        site.post.assert_called_with("newsroom", {"action": "finish", "market": "NL", "seen": 2, "errors": 0})

    @patch("run_newsroom.time.sleep")
    @patch("run_newsroom.get_page", side_effect=CaptureError("unreachable"))
    @patch("run_newsroom.discover", return_value=[])
    def test_missing_articles_raise_explicit_partial_result(self, discover, get, sleep):
        site = Mock()
        site.post.side_effect = [{"markets": ["NL"]}, {"state": "ok"}]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(news.run(site), 2)
        site.post.assert_called_with("newsroom", {"action": "finish", "market": "NL", "seen": 0, "errors": 2})

    @patch("run_newsroom.time.sleep")
    def test_only_transient_failures_retry(self, sleep):
        site = Mock()
        site.post.side_effect = [ApiError(429), ApiError(502), {"markets": []}]
        self.assertEqual(news.run(site), 0)
        self.assertEqual(sleep.call_count, 2)
        site.post.side_effect = ApiError(403)
        with self.assertRaises(ApiError):
            news.run(site)
        self.assertEqual(sleep.call_count, 2)
