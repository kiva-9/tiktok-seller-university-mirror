import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
from collect import Collector, ExcludedListing, blank_editor
from import_seed import upload
from run_live_sync import sync_market, embedding_request


class CollectorTests(unittest.TestCase):
    def test_no_blank_or_foreign_evidence(self):
        empty = {"deltas": {"0": {"ops": [{"insert": "\n"}]}}, "attachments": []}
        self.assertTrue(blank_editor(json.dumps(empty)))
        self.assertFalse(blank_editor(json.dumps({**empty, "attachments": ["video"]})))
        self.assertFalse(blank_editor("unrecognized payload"))
        c = Collector(0)
        c.session.get = Mock(return_value=Mock(text="static"))
        for regions, reason in [(["nl", "pl"], "emptyListing"), (["fr"], "outsideMarket")]:
            page = {"knowledge_detail": {"knowledge_id": "42", "knowledge_content": json.dumps(empty),
                                          "knowledge_plain_content": ""},
                    "country_scope_info": {"region": regions}}
            with patch("collect.extract_router_data", return_value={"loaderData": {"essay/page": page}}):
                with self.assertRaisesRegex(ExcludedListing, reason):
                    c.detail("NL", "seller", {"learning_id": "42"}, [], "feature")

    @patch("collect.render_public_article")
    @patch("collect.time.sleep")
    def test_render_fallback_for_client_side_article(self, sleep, render):
        c = Collector(0)
        c.session.get = Mock(return_value=Mock(text="<html></html>"))
        article = {"learning_id": "42", "name": "Titel"}
        render.side_effect = [None, {"knowledge_content": ""}, {"knowledge_detail": {"knowledge_id": "42", "knowledge_name": "Titel"},
                               "knowledge_content": "<h2>Termijn</h2><p>Een dag.</p>", "rendered": True}]
        result = c.detail("NL", "seller", article, ["Test"], "policy")
        self.assertEqual(result["metadata"]["captureMode"], "rendered")
        self.assertIn("Een dag", result["markdown"])
        self.assertEqual(render.call_count, 3)

    @patch("run_live_sync.time.sleep")
    @patch("run_live_sync.requests.post")
    def test_temporary_embedding_failure_retries_without_overriding_budget(self, post, sleep):
        retry = Mock(status_code=429, headers={"Retry-After": "11"})
        retry.json.return_value = {"usage": {"remainingNeurons": 300}}
        ok = Mock(status_code=200)
        post.side_effect = [retry, ok]
        self.assertIs(embedding_request("https://example.test", {}, 48), ok)
        sleep.assert_called_once_with(11)
        retry.json.return_value = {"usage": {"remainingNeurons": 0}}
        post.side_effect = [retry]
        self.assertIs(embedding_request("https://example.test", {}, 48), retry)
        self.assertEqual(post.call_count, 3)

    @patch("run_live_sync.time.sleep")
    @patch("run_live_sync.requests.post")
    def test_transient_database_error_retries_smaller_index_batches(self, post, sleep):
        busy = Mock(status_code=500, headers={})
        busy.json.return_value = {"error": "temporary"}
        ok = Mock(status_code=200)
        post.side_effect = [busy, busy, ok]
        self.assertIs(embedding_request("https://example.test", {}, 48), ok)
        self.assertEqual([c.kwargs["json"]["limit"] for c in post.call_args_list], [48, 24, 12])
        self.assertEqual(sleep.call_count, 2)

    def test_recursive_directory_and_pagination(self):
        c = Collector(delay=0)
        c.get_json = Mock(return_value={"data": {"contents": {"content_name": "Root", "content_id": 1, "sub_contents": [
            {"content_name": "A", "content_type": 1, "content_id": 2, "sub_contents": [
                {"content_name": "B", "content_type": 1, "content_id": 3, "sub_contents": [
                    {"content_type": 1, "content_name": "C", "content_id": 4}]}
            ]}
        ]}}})
        leaves = c.category_leaves("BR", "seller", "policy")
        self.assertEqual(leaves, [{"id": 4, "path": ["A", "B", "C"]}])
        c.get_json = Mock(side_effect=[
            {"data": {"learning_info": [{"learning_id": "1"}]}},
            {"data": {"learning_info": [{"learning_id": "2"}]}},
            {"data": {"learning_info": []}},
        ])
        self.assertEqual(len(c.list_articles("BR", "seller", "policy", 4)), 2)
        self.assertEqual(c.errors, [])

    def test_catalog_mixed_order_moves_aliases_and_scope_without_refetching(self):
        def folder(key, name, *items):
            return {"content_type": 1, "content_id": key, "content_name": name, "sub_contents": list(items)}
        article = lambda k: {"content_type": 2, "content_id": k}
        root = folder(1, "Vendedor", article(10), folder(2, "A", article(20), folder(3, "B", article(10))),
                      article(30), folder(4, "New", article(40)))
        with tempfile.TemporaryDirectory() as directory, patch("collect.ROLES", {"seller": 1}), \
                patch("collect.CONTENT_TYPES", {"feature": 3}):
            c = Collector(0)
            c.get_json = Mock(return_value={"data": {"contents": root}})
            ids = {1: [10, 30, 31], 2: [20], 3: [10], 4: [40]}
            c.list_articles = lambda m, r, t, key: [{"learning_id": i, "modify_time": 123} for i in ids[key]]
            state = Path(directory, "state.json")
            state.write_text(json.dumps({f"BR|seller|feature|{k}": {"modified": 123} for k in (10, 31, 40)}))
            def detail(m, role, item, path, content):
                if item["learning_id"] == 30:
                    raise ExcludedListing("outsideMarket")
                self.assertEqual(path, ["A"])
                return {"title": "Test", "sourceModifiedAt": None, "fetchedAt": "now"}
            c.detail = Mock(side_effect=detail)
            seed = Path(directory, "seed.ndjson")
            self.assertEqual(c.collect_sources(["BR"], "all", seed, state), 1)
            self.assertEqual(c.detail.call_count, 2)
            self.assertEqual(c.errors, [])
            items = c.catalog["BR"][0]["root"]["items"]
            self.assertEqual([i["id"] if isinstance(i, dict) else i for i in items], ["10", "2", "4", "31"])
            self.assertEqual(items[1]["items"][1]["items"], ["10"])
            self.assertEqual(items[2]["items"], ["40"])
            self.assertEqual(c.seen, {"10", "20", "31", "40"})
            ids[1] = [30]
            c.collect_sources(["BR"], "all", seed, state)
            self.assertTrue(any("incomplete listing" in e for e in c.errors))

    def test_invalid_tree_fails_closed(self):
        c = Collector(0)
        for node in [{"content_type": 3}, {"content_id": 1, "content_type": 1, "content_name": "Self"}]:
            c.get_json = Mock(return_value={"data": {"contents": {"content_name": "root", "content_id": 1,
                                                                   "sub_contents": [node]}}})
            self.assertEqual(c.directory("BR", "seller", "policy"), [])
            self.assertTrue(c.errors)
            self.assertEqual(c.catalog, {})

    def test_incomplete_page_and_repeated_page(self):
        for last in (None, {"data": {"learning_info": [], "total": 2}},
                     {"data": {"learning_info": [{"learning_id": "1"}], "total": 2}}):
            c = Collector(0)
            c.get_json = Mock(side_effect=[
                {"data": {"learning_info": [{"learning_id": "1"}], "total": 2}}, last])
            c.list_articles("BR", "seller", "policy", 1)
            self.assertTrue(c.errors)

    @patch("import_seed.requests.post")
    def test_http_200_with_partial_failure_or_missing_count_is_not_success(self, post):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.ndjson"
            path.write_text('{}\n', encoding="utf8")
            for response in [{"received": 1, "failed": 1, "status": "partial"},
                             {"received": 1, "failed": 0, "status": "succeeded"}]:
                post.return_value.json.return_value = response
                with self.assertRaises(RuntimeError):
                    upload(path, "https://example.test", "test")
                self.assertTrue(path.read_text())

    @patch("run_live_sync.requests.post")
    @patch("run_live_sync.upload")
    @patch("run_live_sync.Collector")
    def test_cursor_promotion_and_no_change_manifest(self, klass, upload_mock, post):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cursor = root / "sync-br.state.json"
            cursor.write_text("{}", encoding="utf8")
            collector = klass.return_value
            collector.seen = {"1"}
            collector.errors = []
            collector.catalog = {"BR": [{}] * 6}
            key = "BR|seller|policy|1"
            def collect(markets, mode, seed, candidate):
                candidate.write_text(json.dumps({key: {}}), encoding="utf8")
                seed.touch()
            collector.collect_sources.side_effect = collect
            upload_mock.side_effect = RuntimeError("partial")
            with self.assertRaises(RuntimeError):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertEqual(cursor.read_text(), "{}")
            upload_mock.side_effect = None
            upload_mock.return_value = {"received": 0, "failed": 0}
            post.return_value.json.return_value = {"markets": ["BR"], "complete": True}
            with self.assertRaisesRegex(RuntimeError, "not acknowledged"):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertEqual(cursor.read_text(), "{}")
            post.return_value.json.return_value["catalogStored"] = 6
            sync_market("BR", root, "https://example.test", "test", 0)
            self.assertIn(key, json.loads(cursor.read_text()))
            self.assertEqual(len(post.call_args.kwargs["json"]["catalog"]), 6)
            self.assertEqual(post.call_args.kwargs["json"]["seenIds"], ["1"])
            collector.errors = ["missing directory"]
            with self.assertRaises(RuntimeError):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertFalse(post.call_args.kwargs["json"]["complete"])
            self.assertNotIn("catalog", post.call_args.kwargs["json"])
            post.return_value.json.return_value = {"markets": ["BR"], "complete": False, "missingIds": ["1"]}
            with self.assertRaises(RuntimeError):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertEqual(json.loads(cursor.read_text()), {})
