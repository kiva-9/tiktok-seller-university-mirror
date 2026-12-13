"""Advance one private, server-selected translation batch per request.

No article text, translations, model configuration or glossary passes through
this runner. It cannot start, resume, or enlarge the selected set of articles.
"""
import concurrent.futures
import http.client
import json
import os
import threading
import time
from urllib.parse import urlsplit


def advance(origin, token):
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path.rstrip("/")):
        raise ValueError("Expected an HTTPS origin")
    # Do not follow redirects or log raw exceptions, headers or responses.
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=165)
    try:
        conn.request("POST", "/api/v1/admin/translation-queue",
                     b'{"action":"advance"}',
                     {"Content-Type": "application/json", "x-ingest-token": token})
        res = conn.getresponse()
        if res.status in (408, 429, 500, 502, 503, 504):
            return "temporary"
        if res.status != 200:
            return "failed"
        state = json.loads(res.read(2048)).get("state")
        if state in ("complete", "paused", "disabled", "review", "waiting",
                     "attention", "processed", "partial", "unavailable"):
            return state
        return "failed"
    finally:
        conn.close()


def run(origin, token, *, duration=24*60, request=advance):
    stop = threading.Event()
    end = time.monotonic() + duration
    lock = threading.Lock()
    count = provider_errors = streak = 0

    def work():
        nonlocal count, provider_errors, streak
        errors = idle = 0
        while not stop.is_set() and time.monotonic() < end:
            try:
                state = request(origin, token)
            except (OSError, http.client.HTTPException, ValueError, AttributeError):
                state = "temporary"
            if state in ("paused", "disabled", "attention", "complete", "failed"):
                stop.set()
                return state
            # An unavailable translation belongs to one leased article. Its
            # retry is already bounded on the server. Do not stop two healthy
            # workers because the third encounters a handful of such articles.
            if state == "unavailable":
                with lock:
                    provider_errors += 1
                    streak += 1
                    widespread = streak >= 9
                if widespread:
                    stop.set()
                    return "failed"
                errors = 0
                stop.wait(10)
            elif state == "temporary":
                errors += 1
                if errors >= 3:
                    stop.set()
                    return "failed"
                stop.wait(10 * errors)
            elif state in ("review", "waiting"):
                idle += 1
                if idle > 22:
                    return "deferred"
                stop.wait(10)
            elif state in ("processed", "partial"):
                errors = idle = 0
                with lock:
                    streak = 0
                    count += 1
                    if count % 10 == 0:
                        print(f"Processed {count} batches", flush=True)
                stop.wait(1)
            else:
                stop.set()
                return "failed"
        return "yielded"

    # Probe once so completed or paused queues need only one request.
    try:
        initial = request(origin, token)
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        initial = "temporary"
    if initial == "temporary":
        stop.wait(5)
    if initial in ("complete", "paused", "attention", "disabled", "failed"):
        return initial
    if initial in ("partial", "processed"):
        count = 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: work(), range(3)))
    print(f"Processed {count} batches in this run")
    if provider_errors:
        print(f"::warning::{provider_errors} translation requests were unavailable; check remaining work in the Site.")
    return next((s for s in ("failed", "disabled", "attention", "complete", "paused")
                 if s in results), "deferred")


if __name__ == "__main__":
    try:
        result = run(os.environ["INGEST_URL"], os.environ["INGEST_TOKEN"])
    except Exception:
        raise SystemExit("Unable to reach the translation service.") from None
    print(f"Queue state: {result}")
    if result == "failed":
        raise SystemExit("Translation runner stopped after a service error.")
