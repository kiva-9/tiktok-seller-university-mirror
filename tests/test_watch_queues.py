import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
import watch_queues as worker


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.busy = set()
        self.sent = []
        self.calls = []
        self.requested = []
        self.fail = set()

    def post(self, data):
        self.calls.append(data)
        if data["action"] == "check":
            return {"wake": self.requested}
        return {"ok": True}

    def api(self, lane, data=None):
        if data is None:
            status = "in_progress" if lane in self.busy else "completed"
            return {"workflow_runs": [{"status": status}]}
        if lane in self.fail:
            raise RuntimeError("unavailable")
        self.assertEqual(data, {"ref": "main"})
        self.sent.append(lane)

    def run_check(self):
        return worker.check({"run": "42", "revision": "c"*40, "attempt": 1}, post=self.post, api=self.api)

    def test_idle(self):
        self.assertTrue(self.run_check())
        self.assertEqual(self.sent, [])
        self.assertEqual([c["action"] for c in self.calls], ["check", "settle"])

    def test_no_overlap_or_duplicate(self):
        self.busy = {"videos"}
        self.requested = ["translation", "translation", "videos"]
        self.assertTrue(self.run_check())
        self.assertEqual(self.calls[0]["busy"], ["videos"])
        self.assertEqual(self.calls[-1]["busy"], ["videos"])
        self.assertEqual(self.sent, ["translation"])

    def test_disallow_unknown_workflow(self):
        self.requested = ["news", "../other"]
        with self.assertRaises(ValueError):
            self.run_check()
        self.assertFalse(self.sent)

    def test_independent_queue_failure(self):
        self.fail = {"images"}
        self.requested = ["videos", "images", "translation"]
        self.assertFalse(self.run_check())
        self.assertEqual(self.calls[-1]["sent"], ["videos", "translation"])

    def test_claim_held_or_replayed(self):
        self.assertTrue(worker.check({}, post=lambda d: {"skip": True}, api=self.api))
        self.assertEqual(self.sent, [])

    def test_busy_race(self):
        def action(data):
            self.busy.add("videos")
            return {"wake":["videos"], "ok":True}
        self.assertTrue(worker.check({}, post=action, api=self.api))
        self.assertEqual(self.sent, [])

    def test_public_action_receives_no_ingest_header(self):
        env = {"INGEST_URL": "https://private.invalid", "INGEST_TOKEN":"test-private", "ACTIONS_TOKEN":"test-actions"}
        with patch.dict("os.environ", env, clear=True), patch.object(worker, "request") as ask:
            worker.github("images")
            self.assertEqual(ask.call_args.args[0], "api.github.com")
            self.assertNotIn("test-private", repr(ask.call_args))
            worker.site({"action":"check"})
            self.assertEqual(ask.call_args.args[0], "private.invalid")
            self.assertNotIn("test-actions", repr(ask.call_args))
