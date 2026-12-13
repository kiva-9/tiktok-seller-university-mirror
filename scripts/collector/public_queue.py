"""Transport for PUBLIC sources. Never follow redirects or log response bodies."""

import http.client
import json
import os
import re
import time
from urllib.parse import urlsplit

import requests


CDN = re.compile(r"p[0-9]{1,3}(?:-[a-z0-9]+)*\.(?:i?byteimg\.com|tiktokcdn(?:-us|-eu)?\.com)", re.ASCII)
SITE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.[a-z0-9][a-z0-9-]{0,62}\.chatgpt\.site", re.ASCII)
NEWS_HOST = "newsroom.tiktok.com"
PAGE_HOSTS = {NEWS_HOST, "seller-br.tiktok.com", "seller-nl.tiktok.com", "seller-pl.tiktok.com"}
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AcademyCollector/1.0)"}


class ApiError(Exception):
    """Only a status code and retry classification can leave this function."""

    def __init__(self, status):
        self.status = status
        self.temporary = status in (0, 408, 429, 500, 502, 503, 504)
        super().__init__(str(status))


class CaptureError(Exception):
    def __init__(self, reason, status=0):
        self.reason = reason
        self.status = status
        super().__init__(reason)


def https_parts(url):
    if not isinstance(url, str) or not url or len(url) > 8192 or re.search(r"[\s\\\x00-\x1f\x7f#]", url):
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.port not in (443, None)
                or parts.netloc.lower() not in (parts.hostname, parts.hostname + ":443")):
            return None
        return parts
    except ValueError:
        return None


def image_url(url):
    parts = https_parts(url)
    return bool(parts and parts.path and CDN.fullmatch(parts.hostname))


def download(url, *, image=False, maximum=3 * 1024 * 1024):
    """Separate public HTTP client, without the Site credentials."""
    parts = https_parts(url)
    if not parts or not (image_url(url) if image else parts.hostname in PAGE_HOSTS):
        raise CaptureError("invalid")
    deadline = time.monotonic() + 35
    try:
        with requests.get(url, headers=DEFAULT_HEADERS, timeout=(6, 15),
                          stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise CaptureError("unreachable", response.status_code)
            mime = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            if image and mime in ("text/html", "application/xml", "application/json", "text/xml"):
                # Some expired signed links return a 200 error page.
                raise CaptureError("unreachable", 403)
            if int(response.headers.get("Content-Length", "0")) > maximum:
                raise CaptureError("size")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                if len(content) + len(chunk) > maximum:
                    raise CaptureError("size")
                if time.monotonic() > deadline:
                    raise CaptureError("unreachable")
                content.extend(chunk)
            return bytes(content)
    except (requests.RequestException, ValueError, OSError):
        raise CaptureError("unreachable") from None


class Site:
    def __init__(self, url, token):
        parts = https_parts(url)
        if (not parts or not SITE.fullmatch(parts.hostname) or parts.query or
                parts.path not in ("", "/") or not token or "\n" in token or "\r" in token):
            raise ValueError("Invalid Sites endpoint or credential")
        self.host = parts.hostname
        self.token = token

    @classmethod
    def configured(cls):
        # Do not inherit either secret in the OCR or browser subprocesses.
        return cls(os.environ.pop("INGEST_URL"), os.environ.pop("INGEST_TOKEN"))

    def post(self, endpoint, data, *, original=None):
        if endpoint not in ("newsroom", "media-queue", "embeddings"):
            raise ValueError("Unknown service")
        if original is not None and (endpoint != "media-queue" or data.get("action") != "report"
                                     or "original" in data or not isinstance(original, bytes)):
            raise ValueError("Binary content is for image reports only")
        path = "/api/v1/admin/" + endpoint
        conn = http.client.HTTPSConnection(self.host, timeout=40 if endpoint == "embeddings" else 170)
        try:
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            content_type = "application/json"
            if original is not None:
                # Requests only frames the two form fields locally. The authenticated
                # connection is always the same pinned, non-redirecting Site client.
                form = requests.Request(
                    "POST", f"https://{self.host}{path}", data={"payload": body},
                    files={"original": ("original.bin", original, "application/octet-stream")},
                ).prepare()
                body, content_type = form.body, form.headers["Content-Type"]
            conn.request("POST", path, body,
                         {"Content-Type": content_type, "x-ingest-token": self.token})
            response = conn.getresponse()
            if response.status != 200:
                raise ApiError(response.status)
            payload = json.loads(response.read(1024 * 1024))
            if not isinstance(payload, dict):
                raise ApiError(200)
            return payload
        except (OSError, ValueError, http.client.HTTPException):
            raise ApiError(0) from None
        finally:
            conn.close()


def refresh_search(site):
    """Ask the private Site to index new sources. Only counters leave the Site."""
    started = time.monotonic()
    processed = 0
    for _ in range(8):
        if time.monotonic() - started > 95:
            break
        try:
            limit = 48
            try:
                result = site.post("embeddings", {"limit": limit})
            except ApiError as exc:
                # Only indexing is replayable. Never re-submit an image,
                # a video or a lease, or retry a budget/provider refusal.
                if exc.status not in (0, 408, 500, 502, 504) or time.monotonic() - started > 50:
                    raise
                time.sleep(4)
                limit = 24
                result = site.post("embeddings", {"limit": limit})
            count, pending = result["processed"], result["pending"]
            if type(count) is not int or not 0 <= count <= limit or type(pending) is not int:
                raise ValueError("Malformed indexing counters")
            processed += count
            if not count or pending <= 0:
                break
            # Leave capacity for interactive search and review. The regular daily
            # maintenance job can finish any remainder within the configured cap.
            usage = result.get("usage") or {}
            if usage.get("remainingNeurons", 0) <= usage.get("budget", 0) * 0.15:
                break
        except (ApiError, KeyError, ValueError, TypeError, AttributeError):
            print("::warning::Search indexing deferred. New source text remains searchable by keyword.", flush=True)
            break
    print(f"Search index: {processed} chunks processed", flush=True)
    return processed
