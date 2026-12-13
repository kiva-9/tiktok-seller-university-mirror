"""Process leased, public TikTok Academy MP4s. No private uploads or AI keys leave Sites.

Only public course files enter the per-job temporary directory. The server enforces
the rollout, budget and evidence policy. Never print media, URLs, or response bodies.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import http.client
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from array import array
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import requests
from PIL import Image, ImageChops, ImageFilter, ImageStat

from collect import MARKET_CONFIG, ROLES, extract_router_data, html_to_markdown
from public_queue import ApiError, CaptureError, DEFAULT_HEADERS, Site, download, https_parts, refresh_search


MAX_SOURCE = 600 * 1024 * 1024
MAX_DURATION = 7200
PART = 75
OVERLAP = 1.5
MAX_POST = 4 * 1024 * 1024
MAX_JPEG = 480000
SAMPLE = (192, 108)
CDNS = {"v16m-default.tiktokcdn.com", "v16m-default.tiktokcdn-eu.com"}
ARC = "p16-arcosite-sg.ibyteimg.com"
# Only the first two path segments are ephemeral. Keep the entire immutable object key.
VIDEO = re.compile(r"/[a-fA-F0-9]{32}/[a-fA-F0-9]{8}(/video/tos/[A-Za-z0-9_-]{1,48}/"
                   r"[A-Za-z0-9_-]{1,128}/[A-Za-z0-9_-]{10,256})/?")
ARC_PATH = re.compile(r"/tos-alisg-i-k9wyc2ijk0-sg/[A-Za-z0-9_-][A-Za-z0-9._~:-]{1,500}image\.image")
REASONS = {"invalid", "size", "expired", "unreachable", "decode", "timeout", "service"}
STOP = {"paused", "wait", "waiting", "skipped"}


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class VideoSite(Site):
    """Use the original Site validation and one fixed path, without enabling other uploads."""

    def post(self, endpoint, data):
        if endpoint == "embeddings":
            return super().post(endpoint, data)
        if endpoint != "video-queue":
            raise ValueError("Unexpected service")
        body = encode(data)
        if len(body) > MAX_POST:
            raise CaptureError("size")
        conn = http.client.HTTPSConnection(self.host, timeout=185)
        try:
            conn.request("POST", "/api/v1/admin/video-queue", body,
                         {"Content-Type": "application/json", "x-ingest-token": self.token})
            response = conn.getresponse()
            if response.status != 200:
                raise ApiError(response.status)
            result = json.loads(response.read(65536))
            if not isinstance(result, dict) or not isinstance(result.get("state"), str):
                raise ApiError(200)
            return result
        except (OSError, ValueError, http.client.HTTPException):
            raise ApiError(0) from None
        finally:
            conn.close()


def video_key(url):
    parts = https_parts(url)
    if not parts or ".." in parts.path:
        return None
    if parts.hostname in CDNS:
        match = VIDEO.fullmatch(parts.path)
        if match:
            return parts.hostname, match.group(1)
    if parts.hostname == ARC and ARC_PATH.fullmatch(parts.path):
        return parts.hostname, parts.path
    return None


def article_id(market, source):
    if market not in MARKET_CONFIG or not isinstance(source, str):
        return None
    if re.fullmatch(r"[0-9]{1,30}", source):
        return source
    parts = https_parts(source)
    config = MARKET_CONFIG[market]
    if (not parts or parts.hostname != config["host"]
            or parts.path not in ("/university/essay", "/university/essay/")):
        return None
    params = parse_qs(parts.query, keep_blank_values=True)
    ids = params.get("knowledge_id", [])
    if (len(ids) == 1 and re.fullmatch(r"[0-9]{1,30}", ids[0])
            and params.get("lang", [config["locale"]]) == [config["locale"]]):
        return ids[0]
    return None


def find_replacement(html, previous):
    key = video_key(previous)
    if not key or not html:
        return None
    # Never substitute another lesson when an editor reorders the videos.
    for row in html_to_markdown(html)[1]:
        candidate = row.get("url")
        if row["type"] == "video" and candidate != previous and video_key(candidate) == key:
            return candidate
    return None


def private_env():
    names = {"PATH", "PATHEXT", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
             "TMPDIR", "LANG", "LC_ALL", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"}
    return {**{k: v for k, v in os.environ.items() if k in names},
            "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}


def rendered_replacement(market, source, article, previous):
    """Read only normal article video tags on client-rendered Academy pages."""
    from playwright.sync_api import Error as BrowserError, sync_playwright

    config = MARKET_CONFIG[market]
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("google-chrome"), env=private_env())
            try:
                page = browser.new_page(locale=config["locale"])

                def route_request(route):
                    request = route.request
                    if (request.resource_type in ("image", "media", "font")
                            or video_key(request.url)
                            or (request.is_navigation_request() and article_id(market, request.url) != source)):
                        route.abort()
                    else:
                        route.continue_()

                page.route("**/*", route_request)
                response = page.goto(article, wait_until="domcontentloaded", timeout=35000)
                if not response or not response.ok or article_id(market, page.url) != source:
                    return None
                body = page.locator("main article .converted-html").first
                body.locator("video[src], video source[src]").first.wait_for(state="attached", timeout=18000)
                html = body.inner_html(timeout=5000)
                if article_id(market, page.url) == source:
                    return find_replacement(html, previous)
            finally:
                browser.close()
    except (BrowserError, ImportError, OSError):
        return None
    return None


def refreshed_url(item):
    market, previous = item["market"], item["url"]
    source = article_id(market, item.get("source"))
    if not source or not video_key(previous):
        raise CaptureError("invalid")
    config = MARKET_CONFIG[market]
    base = f"https://{config['host']}/university/essay?"
    short = {"knowledge_id": source, "lang": config["locale"]}
    full = {"identity": 1, "role": ROLES.get(item.get("role"), 1),
            "knowledge_id": source, "from": "course", "lang": config["locale"]}
    for params in (full, short):
        try:
            html = download(base + urlencode(params)).decode("utf-8", "replace")
        except CaptureError:
            continue
        page = ((extract_router_data(html) or {}).get("loaderData") or {}).get("essay/page") or {}
        ids = [(page.get("knowledge_detail") or {}).get("knowledge_id"),
               (page.get("learning_info") or {}).get("learning_id")]
        if any(str(i) != source for i in ids if i):
            raise CaptureError("expired")
        if any(ids):
            match = find_replacement(page.get("knowledge_content"), previous)
            if match:
                return match
    match = rendered_replacement(market, source, base + urlencode(short), previous)
    if match and video_key(match) == video_key(previous):
        return match
    raise CaptureError("expired")


def download_mp4(url, path):
    if not video_key(url):
        raise CaptureError("invalid")
    end = time.monotonic() + 160
    digest, size = hashlib.sha256(), 0
    try:
        with requests.get(url, stream=True, headers={**DEFAULT_HEADERS, "Accept-Encoding": "identity"},
                          timeout=(8, 22), allow_redirects=False) as response:
            if response.status_code != 200:
                raise CaptureError("unreachable", response.status_code)
            expected = int(response.headers.get("Content-Length", "0"))
            if expected > MAX_SOURCE:
                raise CaptureError("size")
            with path.open("wb") as output:
                for chunk in response.iter_content(chunk_size=128 * 1024):
                    if time.monotonic() > end:
                        raise CaptureError("timeout")
                    size += len(chunk)
                    if size > MAX_SOURCE:
                        raise CaptureError("size")
                    output.write(chunk)
                    digest.update(chunk)
    except requests.Timeout:
        raise CaptureError("timeout") from None
    except (OSError, ValueError, requests.RequestException):
        raise CaptureError("unreachable") from None
    if not size or (expected and size != expected):
        raise CaptureError("unreachable")
    # Some Academy objects end in ".image" but contain MP4. Reject images, error
    # pages and playlists on their bytes before the fixed-format local decoder.
    with path.open("rb") as handle:
        if handle.read(12)[4:8] != b"ftyp":
            raise CaptureError("invalid")
    return digest.hexdigest()


def fetch(item, path):
    url = item.get("url")
    if not video_key(url) or not article_id(item.get("market"), item.get("source")):
        raise CaptureError("invalid")
    try:
        return download_mp4(url, path)
    except CaptureError as exc:
        if exc.reason == "size":
            raise
        if exc.reason == "timeout" or (exc.reason == "unreachable" and exc.status in (0, 429, 502, 503, 504)):
            time.sleep(1)
            try:
                return download_mp4(url, path)
            except CaptureError as retry:
                if retry.reason == "size":
                    raise
    return download_mp4(refreshed_url(item), path)


def tool(name, args, *, timeout=60, data=None):
    """Bound both decoding time and native resources. FFmpeg never gets a URL."""
    cmd = [name, "-hide_banner", "-loglevel", "error", "-max_alloc", str(256 * 1024 * 1024)]
    if name == "ffmpeg":
        cmd.extend(["-nostdin", "-filter_threads", "1", "-filter_complex_threads", "1"])
    cmd.extend(args)
    if sys.platform == "linux" and shutil.which("prlimit"):
        cmd = ["prlimit", "--cpu=80", "--as=4294967296", "--nofile=128", "--", *cmd]
    try:
        result = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=private_env(), check=True, timeout=timeout)
        return result.stdout
    except subprocess.TimeoutExpired:
        raise CaptureError("timeout") from None
    except (OSError, subprocess.CalledProcessError):
        raise CaptureError("decode") from None


def movie(path, start=None):
    before = ["-ss", f"{start:.6f}"] if start is not None else []
    return [*before, "-threads", "1", "-protocol_whitelist", "file", "-f", "mov", "-max_streams", "16",
            "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path)]


@dataclass(frozen=True)
class Clip:
    duration: float
    video: int
    audio: int | None


def probe(path):
    result = tool("ffprobe", [
        "-show_entries", "format=duration:stream=index,codec_type,width,height:stream_disposition=attached_pic",
        "-of", "json", *movie(path)], timeout=25)
    try:
        data = json.loads(result)
        duration = float(data["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise CaptureError("invalid")
        if duration > MAX_DURATION:
            raise CaptureError("size")
        video = next(t for t in data["streams"] if t.get("codec_type") == "video"
                     and not t.get("disposition", {}).get("attached_pic"))
        width, height = int(video["width"]), int(video["height"])
        if min(width, height) < 2 or max(width, height) > 8192 or width * height > 16777216:
            raise CaptureError("size")
        audio = next((int(t["index"]) for t in data["streams"] if t.get("codec_type") == "audio"), None)
        return check_tail(path, Clip(duration, int(video["index"]), audio))
    except (KeyError, TypeError, ValueError, StopIteration):
        raise CaptureError("decode") from None


def check_tail(path, clip):
    """Exclude MP4 padding only after confirming the extra segment has no content."""
    boundary = int(clip.duration // PART) * PART
    if not boundary or not 0 < clip.duration - boundary < 1:
        return clip
    # Do not mistake overlap from the previous segment for actual media
    # after the boundary. A decode error still fails and remains retryable.
    if jpeg_frame(path, clip, boundary) or audio_segment(path, clip, boundary, clip.duration):
        return clip
    print("Confirmed an empty sub-second container tail; keeping all decoded segments.", flush=True)
    return Clip(float(boundary), clip.video, clip.audio)


def audio_segment(path, clip, start, end):
    if clip.audio is None:
        return b""
    pcm_args = ["-ar", "24000", "-ac", "1", "-f", "s16le"]
    pcm = tool("ffmpeg", [*movie(path, start), "-t", f"{end - start:.6f}", "-map", f"0:{clip.audio}",
                          "-vn", *pcm_args, "pipe:1"])
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    # No speech gating: retain quiet audio, pauses and the overlap across boundaries.
    if not samples or (min(samples) >= -8 and max(samples) <= 8):
        return b""
    return tool("ffmpeg", [*pcm_args, "-i", "pipe:0", "-threads", "1",
                           "-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", "80k",
                           "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1"],
                timeout=25, data=pcm)


def thumbnails(path, clip, start, end):
    width, height = SAMPLE
    count = math.ceil((end - start) * 2)
    raw = tool("ffmpeg", [*movie(path, start), "-t", f"{end - start:.6f}", "-map", f"0:{clip.video}",
                          "-an", "-vf", f"fps=2:round=up,scale={width}:{height}:flags=area,format=gray",
                          "-frames:v", str(count), "-threads", "1", "-f", "rawvideo", "pipe:1"])
    size = width * height
    return [Image.frombytes("L", SAMPLE, raw[i:i + size]) for i in range(0, len(raw) - size + 1, size)]


def change(a, b):
    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    size = a.width * a.height
    mean = sum(i * n for i, n in enumerate(hist)) / size
    area = sum(hist[15:]) / size
    # Localized UI changes (menus, fields) can be important even on a static slide.
    peak = diff.resize((12, 8), Image.Resampling.BOX).getextrema()[1]
    if mean < 2.2 and area < 0.019 and peak < 26:
        return 0.0
    return min(1.0, mean / 40 + area * 1.1 + peak / 420)


def choose_frames(samples, previous=()):
    if not samples:
        return []
    cuts = [0.0] + [change(a, b) for a, b in zip(samples, samples[1:])]
    candidates = {}
    for i, frame in enumerate(samples):
        if ImageStat.Stat(frame).stddev[0] < 3:
            continue  # Empty fades, letterbox black and blank title cards.
        if any(change(frame, old) == 0 for old in previous):
            continue
        edges = frame.filter(ImageFilter.FIND_EDGES).crop((2, 2, frame.width - 2, frame.height - 2))
        sharpness = min(1.0, ImageStat.Stat(edges).mean[0] / 25)
        stable = 1 - max(cuts[i], cuts[i + 1] if i + 1 < len(cuts) else 0)
        # Prefer a settled frame shortly after a transition over the transition itself.
        recent = max(cuts[max(0, i - 4):i], default=0)
        candidates[i] = 0.37 * sharpness + 0.37 * stable + 0.26 * recent
    chosen = []
    while candidates and len(chosen) < 4:
        def rank(i):
            if not chosen:
                return candidates[i] + (0.25 if i < 5 else 0)
            novelty = min(change(samples[i], samples[j]) for j in chosen)
            spread = min(abs(i - j) for j in chosen) / len(samples)
            return candidates[i] + 0.82 * novelty + min(0.55, 2.1 * spread)

        selected = max(candidates, key=rank)
        chosen.append(selected)
        distance = min(4, max(1, len(samples) // 12))
        candidates = {i: score for i, score in candidates.items()
                      if abs(i - selected) >= distance and change(samples[i], samples[selected]) > 0}
    return sorted(chosen)


def jpeg_frame(path, clip, at):
    filt = "scale=w='min(iw,1920)':h='min(ih,1920)':force_original_aspect_ratio=decrease:flags=lanczos"
    raw = tool("ffmpeg", [*movie(path, at), "-map", f"0:{clip.video}", "-an",
                          "-frames:v", "1", "-vf", filt, "-threads", "1", "-c:v", "png",
                          "-compression_level", "2", "-f", "image2pipe", "pipe:1"], timeout=35)
    if not raw:
        return None
    with Image.open(io.BytesIO(raw), formats=("PNG",)) as frame:
        rgb = frame.convert("RGB")
    for maximum in (1920, 1440, 1080, 800):
        rgb.thumbnail((maximum, maximum), Image.Resampling.LANCZOS)
        for quality in (93, 84, 73):
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=quality, optimize=True, subsampling=0)
            if buf.tell() <= MAX_JPEG:
                return buf.getvalue()
    raise CaptureError("size")


def b64(data):
    return base64.b64encode(data).decode("ascii")


def extract_part(path, clip, seq, previous):
    start, end = PART * seq, min(clip.duration, PART * (seq + 1))
    audio_start = max(0, start - OVERLAP)
    sound = audio_segment(path, clip, audio_start, end)
    samples = thumbnails(path, clip, start, end)
    indices = choose_frames(samples, previous)
    if not indices and not sound:
        # A completely static, silent interval still needs a representative image.
        indices = choose_frames(samples)[:1] or [len(samples) // 2]
    frames, recent = [], []
    for index in indices:
        at = round(max(start, min(start + index / 2 + 0.15, end - 0.08)), 4)
        jpeg = jpeg_frame(path, clip, at)
        if jpeg:
            frames.append({"at": at, "data": b64(jpeg)})
            if samples:
                recent.append(samples[index])
    if not frames and not sound:
        jpeg = jpeg_frame(path, clip, start)
        if not jpeg:
            raise CaptureError("decode")
        frames.append({"at": start, "data": b64(jpeg)})
    return {"audio": b64(sound), "audioStart": audio_start, "frames": frames}, recent or previous


def notify(site, job, action, **fields):
    # Retries are tied to the same claim, file digest and part number.
    for attempt in range(2):
        try:
            return site.post("video-queue", {"action": action, **job, **fields})
        except ApiError as exc:
            if exc.status in (409, 410):
                return {"state": "skipped"}
            if not exc.temporary or attempt or action not in ("begin", "part", "finish"):
                raise
            time.sleep(3)


def transfer(site, item, job, deadline):
    with tempfile.TemporaryDirectory(prefix="academy-video-") as directory:
        path = Path(directory) / "course.mp4"
        digest = fetch(item, path)
        clip = probe(path)
        fields = {"duration": clip.duration, "sha": digest}
        begin = notify(site, job, "begin", **fields)
        if begin["state"] in STOP | {"done"}:
            return begin["state"]
        if begin["state"] != "ready":
            raise ApiError(200)
        total = math.ceil(clip.duration / PART)
        # A changed file may reuse a URL. Only trust progress for the current SHA.
        done = begin.get("done", item.get("done", []))
        if not isinstance(done, list) or any(type(x) is not int or x not in range(total) for x in done):
            raise ApiError(200)
        previous = []
        for seq in range(total):
            if seq in done:
                previous = []
                continue
            if time.monotonic() >= deadline:
                notify(site, job, "release")
                return "released"
            part, previous = extract_part(path, clip, seq, previous)
            result = notify(site, job, "part", seq=seq, **fields, **part)
            if result["state"] in STOP | {"done"}:
                return result["state"]
            if result["state"] != "saved":
                raise ApiError(200)
        result = notify(site, job, "finish")
        if result["state"] not in STOP | {"done", "ok", "saved"}:
            raise ApiError(200)
        return "done" if result["state"] in ("ok", "saved") else result["state"]


def process_item(site, item, deadline):
    if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or
                                        not 0 < len(item[k]) <= 512 for k in ("id", "owner")):
        raise ApiError(200)
    job = {k: item[k] for k in ("id", "owner")}
    try:
        return transfer(site, item, job, deadline)
    except CaptureError as exc:
        reason = exc.reason if exc.reason in REASONS else "invalid"
    except ApiError as exc:
        if not exc.temporary:
            raise
        reason = "service"
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        reason = "invalid"
    result = notify(site, job, "fail", reason=reason)
    return result["state"] if result["state"] in STOP else reason


def run(site, duration=22 * 60):
    deadline = time.monotonic() + duration

    def worker(_):
        counts = Counter()
        scans = 0
        while time.monotonic() < deadline:
            try:
                # Do not retry an ambiguous claim. The Site expires abandoned leases.
                result = site.post("video-queue", {"action": "claim"})
                if result.get("state") == "scanning" and scans < 240:
                    scans += 1
                    time.sleep(0.35)
                    continue
                if result.get("state") != "job":
                    break
                scans = 0
                state = process_item(site, result.get("item"), deadline)
                if state in {"paused", "waiting", "wait", "released"}:
                    break
                counts[state] += 1
                if state == "service":
                    break
            except ApiError:
                counts["service"] += 1
                break
        return counts

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        counts = sum(pool.map(worker, range(2)), Counter())
    print("Video jobs:", dict(counts), flush=True)
    if any(counts[reason] for reason in REASONS):
        print("::warning::Some videos require retry or review in the Site.")
    return counts


if __name__ == "__main__":
    try:
        service = VideoSite.configured()
        summary = run(service)
        if summary["done"]:
            refresh_search(service)
    except Exception:
        sys.exit("Unable to reach or validate the video service.")
    if summary["service"]:
        sys.exit("Video queue stopped after a service error.")
