import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
import run_video_queue as video
from public_queue import ApiError, CaptureError


def fixture_url(key="example-object-id", sign="a", host="v16m-default.tiktokcdn.com"):
    return f"https://{host}/" + sign * 32 + "/12345678/video/tos/alisg/bucket/" + key + "/"


ITEM = dict(id="sample", owner="lease", source="123", url=fixture_url(),
            role="seller", market="BR", slot=0, done=[])
LOCAL = "https://workspace.member.chatgpt.site"
SOURCE = "https://seller-br.tiktok.com/university/essay?knowledge_id=123&lang=pt-BR"


def slide(number):
    image = Image.new("RGB", video.SAMPLE, "white")
    draw = ImageDraw.Draw(image)
    x = 10 + number * 48
    draw.rectangle((x, 5, x + 30, 28), fill="black")
    draw.text((5, 42), f"Step {number}", font_size=28, fill="black")
    return image


class AccessTests(unittest.TestCase):
    def test_video_object_identity_ignores_only_the_delivery_signature(self):
        for host in video.CDNS:
            self.assertIsNotNone(video.video_key(fixture_url(host=host)))
        self.assertEqual(video.video_key(ITEM["url"]), video.video_key(fixture_url(sign="b") + "?x=1"))
        self.assertNotEqual(video.video_key(ITEM["url"]), video.video_key(fixture_url(key="second-asset")))
        arc = "https://p16-arcosite-sg.ibyteimg.com/tos-alisg-i-k9wyc2ijk0-sg/asset~tplv-test-image.image"
        self.assertIsNotNone(video.video_key(arc))
        for url in (arc.replace("tos-alisg-i", "unknown"), arc.replace("image.image", "poster.png"),
                    ITEM["url"].replace("https", "http"), fixture_url(host="name@v16m-default.tiktokcdn.com"),
                    fixture_url(host="v16m-default.tiktokcdn.com.evil.test"),
                    fixture_url(host="v16m-default.tiktokcdn.com:8080"),
                    fixture_url(key="a/../../private"), fixture_url(key="bad%2fpath-segment"),
                    "https://v16m-default.tiktokcdn.com/", "https://127.0.0.1/private", None):
            self.assertIsNone(video.video_key(url))
        self.assertEqual(video.article_id("BR", SOURCE), "123")
        self.assertEqual(video.article_id("NL", "678"), "678")
        for source in (SOURCE.replace("seller-br", "seller-nl"), SOURCE + "&knowledge_id=456",
                       SOURCE.replace("pt-BR", "nl-NL"), SOURCE.replace("essay", "other"), "bad"):
            self.assertIsNone(video.article_id("BR", source))

    @patch("run_video_queue.http.client.HTTPSConnection")
    def test_pinned_transport_refuses_redirect_and_oversize_body(self, https):
        service = video.VideoSite(LOCAL, "local-only")
        with self.assertRaises(ValueError):
            video.VideoSite(LOCAL + ".other.invalid", "ignored")
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 302
        with self.assertRaises(ApiError):
            service.post("video-queue", {"action": "claim"})
        https.assert_called_once_with("workspace.member.chatgpt.site", timeout=185)
        self.assertEqual(conn.request.call_args.args[0:2], ("POST", "/api/v1/admin/video-queue"))
        self.assertEqual(conn.request.call_args.args[3]["x-ingest-token"], "local-only")
        response.read.assert_not_called()
        with self.assertRaisesRegex(CaptureError, "size"):
            service.post("video-queue", {"action": "part", "audio": "x" * video.MAX_POST})
        conn.request.assert_called_once()

    @patch("run_video_queue.requests.get")
    def test_download_hash_size_partial_and_non_mp4_detection(self, get):
        response = get.return_value.__enter__.return_value
        content = b"\0\0\0 ftypisom" + b"public-test"
        response.headers = {"Content-Length": str(len(content))}
        response.status_code = 200
        response.iter_content.return_value = [content[:3], content[3:]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "video.mp4"
            self.assertEqual(video.download_mp4(ITEM["url"], path), hashlib.sha256(content).hexdigest())
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertNotIn("x-ingest-token", get.call_args.kwargs["headers"])
            response.headers = {}
            response.iter_content.return_value = [b"<html>not a video</html>"]
            with self.assertRaisesRegex(CaptureError, "invalid"):
                video.download_mp4(ITEM["url"], path)
            response.headers = {"Content-Length": "1000"}
            with self.assertRaisesRegex(CaptureError, "unreachable"):
                video.download_mp4(ITEM["url"], path)
            response.headers = {"Content-Length": str(video.MAX_SOURCE + 1)}
            with self.assertRaisesRegex(CaptureError, "size"):
                video.download_mp4(ITEM["url"], path)
            response.status_code = 302
            with self.assertRaisesRegex(CaptureError, "unreachable"):
                video.download_mp4(ITEM["url"], path)

    @patch("run_video_queue.rendered_replacement", return_value=None)
    @patch("run_video_queue.download")
    def test_renewal_uses_matched_object_never_slot_or_other_article(self, download, render):
        expected = fixture_url(sign="c")
        page = {"knowledge_detail": {"knowledge_id": "123"},
                "knowledge_content": f'<video src="{fixture_url(key="other-object-id")}"></video>'
                                     f'<video><source src="{expected}"></video>'}

        def content():
            return ("window._ROUTER_DATA=" + json.dumps({"loaderData": {"essay/page": page}})).encode()

        download.return_value = content()
        self.assertEqual(video.refreshed_url(ITEM), expected)
        self.assertIn("seller-br.tiktok.com/university/essay?", download.call_args.args[0])
        render.assert_not_called()
        page["knowledge_detail"]["knowledge_id"] = "999"
        download.return_value = content()
        with self.assertRaisesRegex(CaptureError, "expired"):
            video.refreshed_url(ITEM)
        render.assert_not_called()
        download.return_value = b"<html>Dynamic lesson</html>"
        render.return_value = fixture_url(key="different-clip")
        with self.assertRaisesRegex(CaptureError, "expired"):
            video.refreshed_url(ITEM)
        render.return_value = expected
        self.assertEqual(video.refreshed_url({**ITEM, "source": SOURCE}), expected)
        render.assert_called_with("BR", "123", SOURCE, ITEM["url"])

    @patch("run_video_queue.subprocess.run")
    def test_probe_restricts_domains_and_resource_limits(self, run):
        stream = dict(codec_type="video", width=1080, height=1920, index=1)
        run.return_value.stdout = json.dumps({"streams": [stream], "format": {"duration": "7200"}}).encode()
        with patch.dict(os.environ, {"INGEST_TOKEN": "private", "INGEST_URL": LOCAL}):
            self.assertEqual(video.probe("fixture.mp4"), video.Clip(7200, 1, None))
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(command[command.index("-enable_drefs") + 1], "0")
        self.assertNotIn("INGEST_TOKEN", run.call_args.kwargs["env"])
        self.assertNotIn("INGEST_URL", run.call_args.kwargs["env"])
        self.assertEqual(run.call_args.kwargs["timeout"], 25)
        run.return_value.stdout = json.dumps({"streams": [stream], "format": {"duration": "7200.01"}}).encode()
        with self.assertRaisesRegex(CaptureError, "size"):
            video.probe("fixture.mp4")


class SegmentTests(unittest.TestCase):
    @patch("run_video_queue.audio_segment")
    @patch("run_video_queue.jpeg_frame")
    def test_short_tail_needs_a_real_probe_before_excluding_padding(self, frame, audio):
        clip = video.Clip(2550.026, 0, 1)
        frame.return_value = None
        audio.return_value = b""
        self.assertEqual(video.check_tail("p", clip).duration, 2550)
        audio.assert_called_once_with("p", clip, 2550, clip.duration)
        audio.return_value = b"speech"
        self.assertIs(video.check_tail("p", clip), clip)
        audio.return_value = b""
        frame.return_value = b"slide"
        self.assertIs(video.check_tail("p", clip), clip)
        frame.side_effect = video.CaptureError("decode")
        with self.assertRaises(video.CaptureError):
            video.check_tail("p", clip)
        for seconds in (0.05, 75, 76, 2551.5):
            other = video.Clip(seconds, 0, None)
            self.assertIs(video.check_tail("p", other), other)

    def test_distinct_steps_over_a_static_sequence(self):
        shots = [slide(i) for i in range(3)]
        frames = [s.convert("L") for s in shots for _ in range(15)]
        indices = video.choose_frames(frames)
        self.assertEqual([i // 15 for i in indices], [0, 1, 2])
        self.assertEqual(video.choose_frames(frames[:15], previous=[frames[0]]), [])

    def test_payload_limit_fits_four_maximum_frames_and_80kbps_overlap(self):
        payload = dict(action="part", owner="x" * 512, id="a" * 512, seq=95, duration=7200,
                       sha="0" * 64, audio=video.b64(bytes(770000)), audioStart=7123.5,
                       frames=[dict(at=7199.99, data=video.b64(bytes(video.MAX_JPEG)))] * 4)
        self.assertLess(len(video.encode(payload)), video.MAX_POST)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
    def test_real_mp4_audio_silence_no_track_and_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "input.png"
            slide(1).save(image)
            path = Path(tmp) / "fixture.mp4"
            for label, duration, sound in (
                ("tone", "76.5", "sine=frequency=880:sample_rate=24000"),
                ("silent", "2.0", "anullsrc=r=24000:cl=mono"),
                ("no-audio", "2.0", None),
            ):
                command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-loop", "1", "-framerate", "2",
                           "-i", str(image)]
                if sound:
                    command.extend(["-f", "lavfi", "-i", sound, "-c:a", "aac"])
                command.extend(["-t", duration, "-threads", "1", "-pix_fmt", "yuv420p",
                                "-c:v", "libx264", "-preset", "ultrafast", str(path)])
                subprocess.run(command, env=video.private_env(), check=True, timeout=20)
                clip = video.probe(path)
                self.assertAlmostEqual(clip.duration, float(duration), delta=0.04)
                self.assertEqual(clip.audio is None, label == "no-audio")
                first, previous = video.extract_part(path, clip, 0, [])
                self.assertEqual(bool(first["audio"]), label == "tone")
                self.assertEqual(len(first["frames"]), 1)
                jpeg = base64.b64decode(first["frames"][0]["data"], validate=True)
                self.assertLessEqual(len(jpeg), video.MAX_JPEG)
                with Image.open(io.BytesIO(jpeg)) as frame:
                    self.assertEqual(frame.format, "JPEG")
                    frame.verify()
                if label != "tone":
                    continue
                last, _ = video.extract_part(path, clip, 1, previous)
                self.assertEqual(last["audioStart"], 73.5)
                self.assertEqual(last["frames"], [])
                for part, seconds in ((first, 75), (last, 3)):
                    mp3 = base64.b64decode(part["audio"], validate=True)
                    pcm = video.tool("ffmpeg", ["-f", "mp3", "-i", "pipe:0", "-ac", "1", "-ar", "24000",
                                                "-f", "s16le", "pipe:1"], data=mp3)
                    self.assertAlmostEqual(len(pcm) / 48000, seconds, delta=0.12)


class QueueTests(unittest.TestCase):
    @patch("run_video_queue.time.sleep")
    @patch("run_video_queue.fetch", return_value="a" * 64)
    @patch("run_video_queue.probe", return_value=video.Clip(150.01, 0, 1))
    @patch("run_video_queue.extract_part", return_value=({"audio": "YWJj", "frames": []}, []))
    def test_begin_resume_idempotent_retry_and_finish(self, extract, probe, fetch, sleep):
        site = Mock()
        site.post.side_effect = [{"state": "ready", "done": [1]}, {"state": "saved"}, ApiError(504),
                                 {"state": "saved"}, {"state": "done"}]
        result = video.process_item(site, {**ITEM, "done": [0]}, time.monotonic() + 90)
        self.assertEqual(result, "done")
        self.assertEqual([c.args[2] for c in extract.call_args_list], [0, 2])
        self.assertFalse(fetch.call_args.args[1].parent.exists())
        bodies = [c.args[1] for c in site.post.call_args_list]
        self.assertEqual([p["action"] for p in bodies], ["begin", "part", "part", "part", "finish"])
        self.assertEqual(bodies[2], bodies[3])
        self.assertEqual(bodies[2]["seq"], 2)
        for body in bodies[:4]:
            self.assertEqual(body["sha"], "a" * 64)
            self.assertEqual(body["duration"], 150.01)
            self.assertNotIn("url", body)

    @patch("run_video_queue.fetch", return_value="b" * 64)
    @patch("run_video_queue.probe", return_value=video.Clip(48, 0, None))
    @patch("run_video_queue.extract_part")
    def test_dedupe_or_defer_does_not_reencode(self, extract, probe, fetch):
        site = Mock()
        for state in ("done", "skipped", "wait", "paused"):
            site.post.return_value = {"state": state}
            self.assertEqual(video.process_item(site, ITEM, 0), state)
        site.post.side_effect = [{"state": "ready", "done": []}, {"state": "ok"}]
        self.assertEqual(video.process_item(site, ITEM, 0), "released")
        site.post.assert_called_with("video-queue", {"action": "release", "id": "sample", "owner": "lease"})
        extract.assert_not_called()

    @patch("run_video_queue.fetch")
    def test_failures_are_sanitized_and_files_removed(self, fetch):
        site = Mock()
        site.post.return_value = {"state": "retry"}
        fetch.side_effect = CaptureError("private_or_unrecognized_message")
        self.assertEqual(video.process_item(site, ITEM, 0), "invalid")
        site.post.assert_called_once_with("video-queue", {"action": "fail", "id": "sample", "owner": "lease",
                                                       "reason": "invalid"})
        self.assertFalse(fetch.call_args.args[1].parent.exists())

    @patch("run_video_queue.process_item", return_value="done")
    def test_scanning_only_then_two_claimers_stop_on_idle(self, process):
        class SiteStub:
            def __init__(self):
                self.responses = iter([{"state": "scanning"}, {"state": "job", "item": ITEM},
                                       {"state": "wait"}, {"state": "paused"}])

            def post(self, endpoint, payload):
                if endpoint != "video-queue" or payload != {"action": "claim"}:
                    raise AssertionError("Unexpected request")
                return next(self.responses)

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(video.run(SiteStub(), duration=3)["done"], 1)
        process.assert_called_once()
