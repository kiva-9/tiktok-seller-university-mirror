"""Process only public Academy and TikTok Newsroom images in memory.

Jobs, leases, permanent files, AI work and all private uploads stay in Sites.
The job log contains counts only. No file is committed or uploaded as an artifact.
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import hashlib
import io
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter, OrderedDict
from urllib.parse import parse_qsl, urlencode

from PIL import Image, ImageOps, UnidentifiedImageError

from collect import MARKET_CONFIG, ROLES, extract_router_data, html_to_markdown
from public_queue import ApiError, CaptureError, Site, download, https_parts, image_url, refresh_search
from run_newsroom import canonical, parse_article

ORIGINAL_BYTES = 24 * 1024 * 1024
JSON_ORIGINAL_BYTES = 8 * 1024 * 1024
PREVIEW_BYTES = 1_600_000
# Official high-DPI slide exports can exceed 50 MP. Serialize large
# decodes, keep Pillow's own bomb limits, and still cap the input file,
# uncompressed dimensions and the final OCR/vision request independently.
LARGE_PIXELS = 32_000_000
MAX_PIXELS = 150_000_000
LARGE_DECODE = threading.BoundedSemaphore(1)
LANGS = {"BR": "por+eng", "NL": "nld+eng", "PL": "pol+eng"}
SIGNATURE_FIELDS = {"x-expires", "x-signature", "signature", "expires", "refresh_token",
                    "x-signature-version", "x-signature-algorithm", "x-signature-date",
                    "x-signature-expire", "x-signature-credential", "t", "lk3s", "idc"}
OCR_CACHE = OrderedDict()
CACHE_LOCK = threading.Lock()


def asset_key(url):
    if not image_url(url):
        return None
    parts = https_parts(url)
    semantic = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                      if k.lower() not in SIGNATURE_FIELDS)
    # TikTok rotates p16/p19 CDN nodes for the same object, even between two
    # reads. Keep the tenant, domain, complete resource path and transformations.
    tenant = re.sub(r"^p[0-9]+(?=[.-])", "p", parts.hostname)
    # Newsroom mirrors only these paired US paths. Preserve the asset,
    # rendition and semantic parameters, never join other tenants by filename.
    prefix = {
        "p-ttark.tiktokcdn-us.com": ("tos-useast5-i-1rzkm2vceq-tx", "1rzkm2vceq"),
        "p-ttark-useast8.tiktokcdn-us.com": ("tos-useast8-i-zr23xo8qx2-tx2", "zr23xo8qx2"),
    }.get(tenant)
    if prefix:
        match = re.fullmatch("/" + prefix[0] + r"/([a-f0-9]{32}(?:\.(?:png|jpg|jpeg|webp))?)~tplv-"
                             + prefix[1] + r"-(default:0:0:q75\.image)", parts.path)
        if match:
            return "newsroom-us", match.groups(), semantic
    return tenant, parts.path, semantic


def academy_images(item):
    market = item["market"]
    config = MARKET_CONFIG[market]
    source = item.get("sourceId")
    if not isinstance(source, str) or not re.fullmatch(r"[0-9]{1,30}", source):
        raise CaptureError("expired")
    # Construct trusted article addresses, never fetch a redirect or an arbitrary
    # URL supplied by a queue record. The short canonical URL can outlive a role.
    query = {"knowledge_id": source, "lang": config["locale"]}
    full = {"identity": 1, "role": ROLES.get(item.get("role"), 1),
            "knowledge_id": source, "from": "course", "lang": config["locale"]}
    for params in (full, query):
        address = f"https://{config['host']}/university/essay?{urlencode(params)}"
        try:
            html = download(address).decode("utf-8", "replace")
        except CaptureError as exc:
            if params is full and exc.status in (301, 302, 307, 308, 404):
                continue
            raise
        router = extract_router_data(html) or {}
        page = (router.get("loaderData") or {}).get("essay/page") or {}
        detail = page.get("knowledge_detail") or {}
        identifiers = [detail.get("knowledge_id"), (page.get("learning_info") or {}).get("learning_id")]
        if any(str(i) != source for i in identifiers if i):
            raise CaptureError("expired")
        if any(identifiers) and page.get("knowledge_content"):
            return html_to_markdown(page["knowledge_content"])[1]
    raise CaptureError("expired")


def recover(item):
    """Refresh a signed URL only from the exact same article and image path."""
    market = item["market"]
    newsroom = canonical(market, item.get("article", ""))
    if newsroom:
        record = parse_article(market, newsroom, download(newsroom))
        media = record["media"] if record else []
    else:
        media = academy_images(item)
    key = asset_key(item["url"])
    for row in media:
        url = row["url"]
        if key and row["type"] == "image" and url != item["url"] and key == asset_key(url):
            return url
    raise CaptureError("expired")


def fetch_original(item):
    url = item.get("url")
    if not image_url(url) or item.get("market") not in LANGS:
        raise CaptureError("invalid")
    for attempt in range(2):
        try:
            return download(url, image=True, maximum=ORIGINAL_BYTES)  # limits still apply before decode
        except CaptureError as exc:
            if exc.reason != "unreachable":
                raise
            if exc.status in (301, 302, 307, 308, 400, 401, 403, 404, 410):
                # Some article embeds have an invalid output format even on
                # a freshly issued official URL. Do not synthesize another
                # path/signature or borrow a neighbouring image.
                bad_source = exc.status == 400 and https_parts(url).path.endswith(".octet-stream")
                if attempt:
                    raise CaptureError("source" if bad_source else "expired") from None
                try:
                    url = recover(item)
                except CaptureError as refresh:
                    if bad_source and refresh.reason == "expired":
                        raise CaptureError("source") from None
                    raise
            elif attempt:
                raise
            else:
                time.sleep(1.2)


def preview(raw):
    if len(raw) > ORIGINAL_BYTES:
        raise CaptureError("size")
    try:
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP", "GIF")) as src:
            if src.width * src.height > MAX_PIXELS or max(src.size) > 40000:
                raise CaptureError("size")
            width, height = src.size
            with LARGE_DECODE if width * height > LARGE_PIXELS else contextlib.nullcontext():
                src.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
                frame = ImageOps.exif_transpose(src)
            if frame.has_transparency_data:
                rgba = frame.convert("RGBA")
                image = Image.new("RGB", frame.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = frame.convert("RGB")
            for quality in (92, 82, 70, 55, 40):
                buf = io.BytesIO()
                image.save(buf, "JPEG", quality=quality, optimize=True)
                if buf.tell() <= PREVIEW_BYTES:
                    return buf.getvalue(), width, height
    except Image.DecompressionBombError:
        raise CaptureError("size") from None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, TypeError):
        raise CaptureError("invalid") from None
    raise CaptureError("size")


def parse_tsv(data):
    # Preserve native lines in Tesseract reading order. Weight recognized
    # words by length, excluding non-text rows (-1) rather than averaging zeros.
    lines = {}
    total = weighted = 0
    for row in data.splitlines():
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5":
            continue
        token = " ".join(fields[11].split())
        try:
            conf = float(fields[10])
        except ValueError:
            continue
        if not token or not 0 <= conf <= 100:
            continue
        lines.setdefault(tuple(fields[1:5]), []).append(token)
        total += len(token)
        weighted += len(token) * conf
        if total >= 12000:
            break
    text = "\n".join(" ".join(words) for words in lines.values())
    return text[:12000], round(weighted / total, 2) if total else 0.0


def ocr(jpeg, language):
    digest = (language, hashlib.sha256(jpeg).digest())
    with CACHE_LOCK:
        if digest in OCR_CACHE:
            return OCR_CACHE[digest]
    environment = {k: v for k, v in os.environ.items() if k not in ("INGEST_TOKEN", "INGEST_URL")}
    environment["OMP_THREAD_LIMIT"] = "1"
    best = ("", 0)
    for layout in ("3", "11"):
        try:
            process = subprocess.run(
                ["tesseract", "stdin", "stdout", "-l", language, "--dpi", "180", "--psm", layout, "tsv"],
                input=jpeg, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=environment, timeout=32, check=True)
        except (OSError, subprocess.SubprocessError):
            if best[0]:
                break
            if layout == "3":
                continue
            raise CaptureError("ocr") from None
        result = parse_tsv(process.stdout.decode("utf-8", "replace"))
        if len(result[0]) * result[1] > len(best[0]) * best[1]:
            best = result
        if len(best[0]) >= 30 and best[1] >= 62:
            break
    with CACHE_LOCK:
        OCR_CACHE[digest] = best
        if len(OCR_CACHE) > 192:
            OCR_CACHE.popitem(last=False)
    # Matching illustrations without readable text are valid media, not a failure.
    return best


def process_item(site, item):
    if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
            or not isinstance(item.get("lease"), str) or not item["id"] or not item["lease"]):
        raise ApiError(200)
    payload = {"id": item["id"], "lease": item["lease"]}
    binary = None
    try:
        original = fetch_original(item)
        jpeg, width, height = preview(original)
        try:
            text, confidence = ocr(jpeg, LANGS[item["market"]])
        except CaptureError as exc:
            if exc.reason != "ocr":
                raise
            # Local OCR is a secondary check. Keep the verified original,
            # require a successful visual read, and mark the missing comparison.
            text, confidence = "", -1
        payload.update(action="report", preview=base64.b64encode(jpeg).decode("ascii"),
                       ocr=text, confidence=confidence, width=width, height=height)
        if len(original) > JSON_ORIGINAL_BYTES:
            binary = original
        else:
            payload["original"] = base64.b64encode(original).decode("ascii")
    except CaptureError as exc:
        payload.update(action="fail", reason=exc.reason)
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        payload.update(action="fail", reason="invalid")
    # Never resubmit uncertain reports. The server owns lease recovery and retry limits.
    try:
        if binary is not None:
            response = site.post("media-queue", payload, original=binary)
        else:
            response = site.post("media-queue", payload)
    except ApiError as exc:
        if exc.status == 409:
            return "retry"  # Another worker now holds this lease.
        raise
    state = response.get("state")
    if state not in ("processed", "partial", "waiting", "retry", "failed", "ok", "attention"):
        raise ApiError(200)
    return payload.get("reason", state)


def should_recheck(state, counts):
    # A successful batch with a time limit can ask for another health check.
    # Exhausted, held, empty or error-only batches must not trigger a loop.
    return state == "deferred" and any(counts.get(k, 0) > 0 for k in ("processed", "partial"))


def run(site, duration=23 * 60):
    end = time.monotonic() + duration
    stop, lock = threading.Event(), threading.Lock()
    counts = Counter()

    def worker():
        idle = trouble = scans = 0
        while time.monotonic() < end and not stop.is_set():
            try:
                result = site.post("media-queue", {"action": "claim", "maxOriginalBytes": ORIGINAL_BYTES})
                state = result.get("state")
                if state in ("paused", "complete", "attention"):
                    stop.set()
                    return state
                if state in ("review", "waiting"):
                    idle += 1
                    if idle > 15:
                        return "deferred"
                    stop.wait(6)
                    continue
                if state == "scanning":
                    idle = 0
                    scans += 1
                    if scans > 240:
                        return "deferred"
                    stop.wait(0.35)
                    continue
                if state != "claimed":
                    raise ApiError(200)
                outcome = process_item(site, result.get("item"))
                idle = trouble = scans = 0
                with lock:
                    counts[outcome] += 1
                    checkpoint = counts.total() % 80 == 0
                    if counts.total() % 10 == 0:
                        print(f"Handled {counts.total()} image claims", flush=True)
                # A collection pass can last 23 minutes. Keep new OCR
                # searchable during the run, one worker at a time.
                if checkpoint and end - time.monotonic() > 120:
                    refresh_search(site)
                stop.wait(1 if outcome == "processed" else 3)
            except ApiError as error:
                trouble += 1
                if not error.temporary or trouble >= 3:
                    stop.set()
                    return "failed"
                stop.wait(4 * trouble)
        return "deferred"

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: worker(), range(3)))
    print("Image jobs:", dict(counts), flush=True)
    if counts["size"]:
        print(f"::warning::{counts['size']} public image(s) exceeded the download or decoded dimension limit.")
    if any(counts[reason] for reason in ("size", "unreachable", "invalid", "expired", "source", "ocr", "failed")):
        print("::warning::Some media items need a retry or operator attention.")
    result = next((state for state in ("failed", "attention", "complete", "paused") if state in results),
                  "deferred")
    output = os.getenv("GITHUB_OUTPUT")
    if output and should_recheck(result, counts):
        with open(output, "a", encoding="utf-8") as stream:
            print("recheck=true", file=stream)
    return result


if __name__ == "__main__":
    try:
        client = Site.configured()
        state = run(client)
    except Exception:
        sys.exit("Unable to validate or reach the image queue.")
    print(f"Queue state: {state}")
    if state == "attention":
        print("::warning::Some image jobs need attention in the Site.")
    if state == "failed":
        sys.exit("Image processing stopped after a service error.")
    if state != "paused":
        refresh_search(client)
