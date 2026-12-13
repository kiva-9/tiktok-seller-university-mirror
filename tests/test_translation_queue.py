import unittest
import threading
from unittest.mock import patch

from scripts.collector.run_translation_queue import advance, run


class TranslationRunnerTests(unittest.TestCase):
    def test_finished_trial_needs_only_one_probe(self):
        seen = []
        for state in ("paused", "complete", "attention", "disabled"):
            def request(*_):
                seen.append(state)
                return state
            self.assertEqual(run("unused", "", request=request), state)
        self.assertEqual(len(seen), 4)

    @patch("scripts.collector.run_translation_queue.http.client.HTTPSConnection")
    def test_only_advance_has_access_and_redirects_are_not_followed(self, connection):
        call = connection.return_value
        res = call.getresponse.return_value
        res.status = 302
        self.assertEqual(advance("https://example.invalid", "test"), "failed")
        call.request.assert_called_once_with(
            "POST", "/api/v1/admin/translation-queue", b'{"action":"advance"}',
            {"Content-Type": "application/json", "x-ingest-token": "test"})
        res.status = 200
        res.read.return_value = b'{"state":"complete"}'
        self.assertEqual(advance("https://example.invalid", "test"), "complete")
        res.read.return_value = b'{"state":"unexpected"}'
        self.assertEqual(advance("https://example.invalid", "test"), "failed")
        with self.assertRaises(ValueError):
            advance("http://example.invalid", "test")

    def test_article_failures_do_not_abort_healthy_work_and_outages_stay_bounded(self):
        class FastEvent:
            stopped = False

            def set(self):
                self.stopped = True

            def is_set(self):
                return self.stopped

            def wait(self, _):
                return self.stopped

        for final in ("complete", "attention", "failed"):
            states = iter(["processed"] + ["unavailable"] * 5 + ["processed", final])
            def request(*_):
                return next(states, final) if final != "failed" else "unavailable"
            with patch("scripts.collector.run_translation_queue.threading", Event=FastEvent,
                       Lock=threading.Lock):
                self.assertEqual(run("unused", "", request=request), final)

    def test_work_stops_after_completion(self):
        states = iter(["processed", "complete"])
        self.assertEqual(run("unused", "", request=lambda *_: next(states, "complete")), "complete")
