import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
from collect import Collector
from import_seed import upload
from run_live_sync import sync_market


class CollectorTests(unittest.TestCase):
    def test_recursive_directory_and_pagination(self):
        c = Collector(delay=0)
        c.get_json = Mock(return_value={"data": {"contents": {"sub_contents": [
            {"content_name": "A", "sub_contents": [
                {"content_name": "B", "sub_contents": [{"content_name": "C", "content_id": 4}]}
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

    def test_incomplete_page_and_repeated_page(self):
        for last in (None, {"data": {"learning_info": [] , "total": 2}},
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
            sync_market("BR", root, "https://example.test", "test", 0)
            self.assertIn(key, json.loads(cursor.read_text()))
            self.assertEqual(post.call_args.kwargs["json"]["seenIds"], ["1"])
            collector.errors = ["missing directory"]
            with self.assertRaises(RuntimeError):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertFalse(post.call_args.kwargs["json"]["complete"])
            post.return_value.json.return_value = {"markets": ["BR"], "complete": False, "missingIds": ["1"]}
            with self.assertRaises(RuntimeError):
                sync_market("BR", root, "https://example.test", "test", 0)
            self.assertEqual(json.loads(cursor.read_text()), {})
