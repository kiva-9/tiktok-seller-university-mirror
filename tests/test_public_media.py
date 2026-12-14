import base64
import contextlib
import io
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "collector"))
import public_queue as transport
import run_media_queue as media
from collect import html_to_markdown


ORIGIN = "https://workspace.member.chatgpt.site"
URL = "https://p16-oec-university-sign-sg.ibyteimg.com/path/to/image.jpg"
ITEM = dict(id="asset_1", lease="lease_12", market="NL", role="seller", sourceId="123",
            url=URL, article="NL public page")


def image_bytes(fmt="PNG", size=(2448, 1250)):
    stream = io.BytesIO()
    Image.new("RGBA" if fmt != "JPEG" else "RGB", size, "white").save(stream, fmt)
    return stream.getvalue()


class TransportTests(unittest.TestCase):
    @patch("public_queue.time.sleep")
    def test_index_retry_after_contention_is_bounded(self, sleep):
        site = Mock()
        site.post.side_effect = [transport.ApiError(500), {"processed": 15, "pending": 0}]
        self.assertEqual(transport.refresh_search(site), 15)
        self.assertEqual(site.post.call_args.args, ("embeddings", {"limit": 24}))
        sleep.assert_called_once()

    def test_search_refresh_uses_only_counts_and_keeps_interactive_budget(self):
        site = Mock()
        site.post.side_effect = [
            {"processed": 48, "pending": 172, "usage": {"budget": 1000, "remainingNeurons": 501}},
            {"processed": 48, "pending": 124, "usage": {"budget": 1000, "remainingNeurons": 145}},
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(transport.refresh_search(site), 96)
        self.assertEqual(site.post.call_count, 2)
        for call in site.post.call_args_list:
            self.assertEqual(call.args, ("embeddings", {"limit": 48}))

    def test_search_refresh_bounded_and_independent_of_provider_errors(self):
        site = Mock()
        site.post.return_value = {"processed": 48, "pending": 999,
                                  "usage": {"budget": 1000, "remainingNeurons": 900}}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(transport.refresh_search(site), 384)
            self.assertEqual(site.post.call_count, 8)
            site.post.side_effect = transport.ApiError(429)
            self.assertEqual(transport.refresh_search(site), 0)
            site.post.side_effect = None
            site.post.return_value = {"processed": "secret content", "pending": 1}
            self.assertEqual(transport.refresh_search(site), 0)
        self.assertNotIn("secret content", output.getvalue())
        self.assertIn("deferred", output.getvalue())

    @patch("public_queue.requests.Session.send")
    @patch("public_queue.http.client.HTTPSConnection")
    def test_binary_report_only_to_original_site_never_follows_redirects(self, connect, send):
        site = transport.Site(ORIGIN, "unit-credential")
        with self.assertRaises(ValueError):
            site.post("newsroom", {"action": "ingest"}, original=b"data")
        with self.assertRaises(ValueError):
            site.post("media-queue", {"action": "report", "original": "duplicate"}, original=b"data")
        connect.assert_not_called()
        response = connect.return_value.getresponse.return_value
        response.status = 307
        with self.assertRaises(transport.ApiError):
            site.post("media-queue", {"action": "report"}, original=b"data")
        send.assert_not_called()
        connect.assert_called_once_with("workspace.member.chatgpt.site", timeout=170)
        connect.return_value.request.assert_called_once()
        response.read.assert_not_called()

    def test_only_fixed_site_https_origin_accepts_credential(self):
        for bad in ("http://workspace.member.chatgpt.site", "https://chatgpt.site.example.com",
                    ORIGIN + ".attacker.invalid", ORIGIN + "/path", ORIGIN + "#anchor",
                    "https://name@workspace.member.chatgpt.site", ORIGIN + ":8443", ORIGIN + "?foo=bar"):
            with self.assertRaises(ValueError):
                transport.Site(bad, "token")
        with patch("public_queue.http.client.HTTPSConnection") as connect:
            client = transport.Site(ORIGIN + "/", "credential")
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 302
            with self.assertRaises(transport.ApiError) as raised:
                client.post("media-queue", {"action": "claim"})
            self.assertFalse(raised.exception.temporary)
            connect.assert_called_once_with("workspace.member.chatgpt.site", timeout=170)
            conn.request.assert_called_once()
            self.assertEqual(conn.request.call_args.args[1], "/api/v1/admin/media-queue")
            response.read.assert_not_called()
            conn.close.assert_called_once()

    def test_no_arbitrary_download_or_url_credentials(self):
        for domain in ("p16-ttark-useast8.tiktokcdn-us.com", "p16-oec-university-sign-sg.ibyteimg.com",
                       "p19-test.byteimg.com", "p16-common-sign.tiktokcdn.com", "p19-a.tiktokcdn-eu.com"):
            self.assertTrue(transport.image_url("https://" + domain + "/x"))
        for bad in ("http://p16.tiktokcdn.com/a", "https://p16.tiktokcdn.com.evil.test/a",
                    "https://localhost/test", "https://127.0.0.1/x", "https://p16.tiktokcdn.com:8443/y",
                    "https://name:pass@p16.tiktokcdn.com/x", "https://p16.tiktokcdn.com\\@attacker.invalid/p",
                    "https://untrusted.tiktokcdn.com/blah", URL + "\n"):
            with self.assertRaises(transport.CaptureError):
                transport.download(bad, image=True)

    @patch("public_queue.requests.get")
    def test_stream_limit_and_redirect(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 302
        with self.assertRaises(transport.CaptureError):
            transport.download(URL, image=True)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("x-ingest-token", get.call_args.kwargs["headers"])
        response.status_code, response.headers = 200, {}
        response.iter_content.return_value = iter([b"12", b"3456"])
        with self.assertRaisesRegex(transport.CaptureError, "size"):
            transport.download(URL, image=True, maximum=5)


class ImageTests(unittest.TestCase):
    def test_paired_newsroom_paths_require_same_object_and_rendition(self):
        file = "b" * 32 + ".png"
        a = "https://p16-ttark.tiktokcdn-us.com/tos-useast5-i-1rzkm2vceq-tx/" + file + "~tplv-1rzkm2vceq-default:0:0:q75.image"
        b = "https://p16-ttark-useast8.tiktokcdn-us.com/tos-useast8-i-zr23xo8qx2-tx2/" + file + "~tplv-zr23xo8qx2-default:0:0:q75.image"
        self.assertIsNotNone(media.asset_key(a))
        self.assertEqual(media.asset_key(a), media.asset_key(b))
        for other in (b + "?w=30", b.replace(file, "a" * 32 + ".png"),
                      b.replace("q75", "q80"), b.replace("-useast8.", "-useast7.")):
            self.assertNotEqual(media.asset_key(a), media.asset_key(other))

    @patch("public_queue.http.client.HTTPSConnection")
    @patch("run_media_queue.ocr", return_value=("Opłata 2% · 条件", 94.5))
    @patch("run_media_queue.download")
    def test_large_png_roundtrip_multipart_original_and_utf8_payload(self, get, ocr, connect):
        buf = io.BytesIO()
        Image.new("RGB", (1888, 1800), "white").save(buf, "PNG", compress_level=0)
        raw = buf.getvalue()
        self.assertGreater(len(raw), 8 * 1024 * 1024)
        get.return_value = raw
        conn = connect.return_value
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'{"state":"processed"}'
        self.assertEqual(media.process_item(transport.Site(ORIGIN, "unit-token"), ITEM), "processed")
        get.assert_called_once_with(URL, image=True, maximum=24 * 1024 * 1024)
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/v1/admin/media-queue"))
        self.assertEqual(headers["x-ingest-token"], "unit-token")
        mime, boundary = headers["Content-Type"].split("; boundary=")
        self.assertEqual(mime, "multipart/form-data")
        _, description, binary, end = body.split(b"--" + boundary.encode("ascii"))
        self.assertEqual(end, b"--\r\n")
        self.assertIn(b'name="payload"\r\n\r\n', description)
        data = json.loads(description.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
        self.assertNotIn("original", data)
        self.assertEqual(data["ocr"], "Opłata 2% · 条件")
        self.assertEqual((data["width"], data["height"]), (1888, 1800))
        self.assertEqual((data["action"], data["id"], data["lease"]), ("report", ITEM["id"], ITEM["lease"]))
        self.assertTrue(base64.b64decode(data["preview"]).startswith(b"\xff\xd8"))
        self.assertIn(b'name="original"; filename="original.bin"', binary)
        self.assertEqual(binary.split(b"\r\n\r\n", 1)[1][:-2], raw)

    @patch("run_media_queue.ocr", return_value=("text", 99))
    @patch("run_media_queue.fetch_original")
    def test_threshold_keeps_json_and_over_limit_releases_job(self, fetch, ocr):
        site = Mock()
        site.post.return_value = {"state": "processed"}
        png = image_bytes("PNG", (20, 30))
        fetch.return_value = png.ljust(8 * 1024 * 1024, b"\0")
        self.assertEqual(media.process_item(site, ITEM), "processed")
        self.assertFalse(site.post.call_args.kwargs)
        self.assertEqual(base64.b64decode(site.post.call_args.args[1]["original"]), fetch.return_value)
        fetch.return_value = png.ljust(20 * 1024 * 1024 + 1, b"\0")
        self.assertEqual(media.process_item(site, ITEM), "processed")
        self.assertEqual(site.post.call_args.kwargs["original"], fetch.return_value)
        fetch.return_value = png.ljust(24 * 1024 * 1024 + 1, b"\0")
        self.assertEqual(media.process_item(site, ITEM), "size")
        site.post.assert_called_with("media-queue",
            {"action": "fail", "id": ITEM["id"], "lease": ITEM["lease"], "reason": "size"})

    def test_lazy_images_prefer_visible_asset(self):
        raw = (f'<img src="data:image/gif;base64,AA" data-src="{URL}">'
               f'<picture><source srcset="{URL} 1x, {URL}2 2x"><img></picture>')
        body, media_list = html_to_markdown(raw)
        self.assertEqual([m["url"] for m in media_list], [URL, URL + "2"])
        self.assertNotIn("base64", body)
        self.assertIn(URL, body)

    def test_high_density_academy_slide_is_bounded_before_ocr(self):
        for size in ((9390, 5373), (5760, 5916), (240, 23000)):
            raw = io.BytesIO()
            with Image.new("1", size, 1) as page:
                page.save(raw, "PNG")
            jpeg, width, height = media.preview(raw.getvalue())
            self.assertEqual((width, height), size)
            self.assertLessEqual(len(jpeg), media.PREVIEW_BYTES)
            with Image.open(io.BytesIO(jpeg)) as out:
                self.assertLessEqual(max(out.size), 2000)
        with patch.object(media, "MAX_PIXELS", 999):
            with self.assertRaisesRegex(transport.CaptureError, "size"):
                media.preview(image_bytes("JPEG", (100, 10)))

    def test_first_layout_failure_still_checks_sparse_layout(self):
        row = b"5\t1\t5\t1\t1\t1\t1\t1\t1\t1\t96\tReference\n"
        with patch("run_media_queue.subprocess.run",
                   side_effect=[OSError("layout failed"), Mock(stdout=row)]) as renderer:
            self.assertEqual(media.ocr(b"second-layout-test", "pol+eng"), ("Reference", 96))
            self.assertEqual(renderer.call_count, 2)

    def test_ocr_outage_preserves_original_and_flags_vision_only(self):
        raw = image_bytes("JPEG", (150, 90))
        with patch("run_media_queue.fetch_original", return_value=raw), patch(
                "run_media_queue.ocr", side_effect=transport.CaptureError("ocr")):
            site = Mock()
            site.post.return_value = {"state": "processed"}
            self.assertEqual(media.process_item(site, ITEM), "processed")
            payload = site.post.call_args.args[1]
            self.assertEqual((payload["ocr"], payload["confidence"]), ("", -1))
            self.assertEqual(base64.b64decode(payload["original"]), raw)

    def test_unavailable_output_format_is_not_a_signed_link_expiration(self):
        item = {**ITEM, "url": URL.rsplit(".", 1)[0] + ".octet-stream"}
        with patch("run_media_queue.download", side_effect=transport.CaptureError("unreachable", 400)), patch(
                "run_media_queue.recover", side_effect=transport.CaptureError("expired")):
            with self.assertRaisesRegex(transport.CaptureError, "source"):
                media.fetch_original(item)

    def test_preview_accepts_supported_formats_and_limits_dimensions(self):
        for fmt in ("JPEG", "GIF", "PNG", "WEBP"):
            jpeg, width, height = media.preview(image_bytes(fmt))
            self.assertEqual((width, height), (2448, 1250))
            self.assertLessEqual(len(jpeg), media.PREVIEW_BYTES)
            with Image.open(io.BytesIO(jpeg)) as out:
                self.assertEqual(out.format, "JPEG")
                self.assertEqual(max(out.size), 2000)
        with self.assertRaisesRegex(transport.CaptureError, "invalid"):
            media.preview(b"<html>Not an image</html>")
        with patch.object(media, "ORIGINAL_BYTES", 20):
            with self.assertRaisesRegex(transport.CaptureError, "size"):
                media.preview(image_bytes("JPEG", (2, 2)))

    @patch("run_media_queue.download")
    def test_expired_url_exact_fresh_document_and_asset(self, get):
        item = {**ITEM, "url": URL + "?x-expires=1&size=10"}
        new = URL.replace("p16-", "p19-") + "?x-expires=2&size=10&idc=other"
        page = {"knowledge_detail": {"knowledge_id": 123},
                "knowledge_content": f'<img src="{URL}?size=11"><img src="{new}">'}
        def html():
            return ("window._ROUTER_DATA=" + json.dumps(
                {"loaderData": {"essay/page": page}})).encode()
        get.side_effect = [transport.CaptureError("unreachable", 403), html(), b"image"]
        self.assertEqual(media.fetch_original(item), b"image")
        self.assertEqual(get.call_args.args[0], new)
        self.assertTrue(get.call_args_list[1].args[0].startswith("https://seller-nl.tiktok.com/university/essay?"))
        get.side_effect = [transport.CaptureError("unreachable", 404), html()]
        self.assertEqual(media.recover(item), new)
        self.assertNotIn("identity", get.call_args.args[0])
        page["knowledge_content"] = '<img src="' + new.replace("p19-oec", "p19-other") + '">'
        get.side_effect = [html()]
        with self.assertRaisesRegex(transport.CaptureError, "expired"):
            media.recover(item)
        page["knowledge_content"] = f'<img src="{URL}2?size=10">'
        get.side_effect = [html()]
        with self.assertRaisesRegex(transport.CaptureError, "expired"):
            media.recover(item)
        page["knowledge_detail"]["knowledge_id"] = 400
        page["knowledge_content"] = f'<img src="{new}">'
        get.side_effect = [html()]
        with self.assertRaisesRegex(transport.CaptureError, "expired"):
            media.recover(item)

    def test_native_lines_confidence_and_length(self):
        rows = ("4\t1\t5\t1\t1\t0\t1\t1\t1\t1\t-1\t\n"
                "5\t1\t5\t1\t1\t1\t1\t1\t1\t1\t80\tEUR\n"
                "5\t1\t5\t1\t1\t2\t1\t1\t1\t1\t90\t7,5\n"
                "5\t1\t5\t1\t2\t1\t1\t1\t1\t1\t100\t6\n")
        self.assertEqual(media.parse_tsv(rows), ("EUR 7,5\n6", 87.14))
        self.assertLessEqual(len(media.parse_tsv(rows * 3000)[0]), 12000)

    @patch("run_media_queue.subprocess.run")
    def test_ocr_memoizes_by_language_and_never_inherits_tokens(self, runner):
        text = b"5\t1\t5\t1\t1\t1\t1\t1\t1\t1\t100\tDocumentationThatIsLongEnoughToSkipFallback\n"
        runner.return_value.stdout = text
        with patch.dict(os.environ, {"INGEST_TOKEN": "unit", "INGEST_URL": ORIGIN}):
            for language in ("por+eng", "por+eng", "nld+eng"):
                self.assertEqual(media.ocr(b"jpeg_ocr_unit_test", language)[1], 100)
        self.assertEqual(runner.call_count, 2)
        self.assertNotIn("INGEST_TOKEN", runner.call_args.kwargs["env"])
        self.assertNotIn("INGEST_URL", runner.call_args.kwargs["env"])

    @unittest.skipUnless(shutil.which("tesseract"), "Requires installed Tesseract")
    def test_real_tesseract_on_generated_english_card(self):
        img = Image.new("RGB", (720, 160), "white")
        ImageDraw.Draw(img).text((25, 30), "TikTok Shop 2026", fill="black", font_size=60)
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        ocr_text, score = media.ocr(buf.getvalue(), "eng")
        self.assertIn("2026", ocr_text)
        self.assertGreater(score, 35)

    @patch("run_media_queue.ocr", return_value=("Regels", 97))
    @patch("run_media_queue.fetch_original")
    def test_roundtrip_and_sanitized_failure(self, fetch, ocr):
        raw = image_bytes("PNG", (320, 180))
        fetch.return_value = raw
        site = Mock()
        site.post.return_value = {"state": "processed"}
        self.assertEqual(media.process_item(site, ITEM), "processed")
        data = site.post.call_args.args[1]
        self.assertEqual(base64.b64decode(data["original"]), raw)
        self.assertEqual((data["ocr"], data["width"], data["height"]), ("Regels", 320, 180))
        self.assertNotIn("url", data)
        self.assertEqual(ocr.call_args.args[1], "nld+eng")
        fetch.side_effect = transport.CaptureError("invalid")
        site.post.return_value = {"state": "retry"}
        self.assertEqual(media.process_item(site, ITEM), "invalid")
        site.post.assert_called_with("media-queue",
            {"action": "fail", "id": ITEM["id"], "lease": ITEM["lease"], "reason": "invalid"})

    def test_only_a_productive_deferred_batch_requests_a_recheck(self):
        self.assertTrue(media.should_recheck("deferred", {"processed": 1}))
        self.assertTrue(media.should_recheck("deferred", {"partial": 2}))
        self.assertFalse(media.should_recheck("deferred", {}))
        self.assertFalse(media.should_recheck("deferred", {"retry": 8, "unreachable": 6}))
        for state in ("complete", "attention", "failed", "paused"):
            self.assertFalse(media.should_recheck(state, {"processed": 12}))

    @patch("run_media_queue.process_item", return_value="processed")
    def test_scanning_then_work_then_complete(self, process):
        class Fake:
            n = 0
            def post(self, endpoint, body):
                self.n += 1
                if self.n <= 4:
                    return {"state": "scanning"}
                if self.n == 5:
                    return {"state": "claimed", "item": ITEM}
                return {"state": "complete"}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(media.run(Fake(), duration=7), "complete")
        self.assertEqual(process.call_count, 1)

    @patch("run_media_queue.threading.Event.wait", return_value=False)
    @patch("run_media_queue.concurrent.futures.ThreadPoolExecutor")
    def test_first_full_scan_renews_idle_counter_and_is_bounded(self, pool, wait):
        pool.return_value.__enter__.return_value.map.side_effect = lambda worker, _: [worker(0)]
        site = Mock()
        states = (["waiting"] * 15 + ["scanning"] * 120 + ["waiting"] * 15
                  + ["scanning"] * 120 + ["complete"])
        site.post.side_effect = [{"state": state} for state in states]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(media.run(site), "complete")
            site.post.reset_mock()
            site.post.side_effect = [{"state": "scanning"}] * 241
            self.assertEqual(media.run(site), "deferred")
            self.assertEqual(site.post.call_count, 241)
