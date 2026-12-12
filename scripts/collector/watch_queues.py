"""Start only eligible, idle Academy workflows. All queue data stays on the Site."""
import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit

REPO = "kiva-9/tiktok-seller-university-mirror"
FILES = {
    "translation": "academy-translation.yml",
    "images": "academy-images.yml",
    "videos": "academy-videos.yml",
    "academy": "academy-evidence-live-sync.yml",
    "news": "academy-news.yml",
}
PREFIX = "/repos/" + REPO + "/actions/workflows/"


def request(host, path, headers, body=None):
    # Direct HTTPS only. No redirects, proxies, response dumps, or external dependencies.
    conn = http.client.HTTPSConnection(host, timeout=12)
    try:
        payload = None if body is None else json.dumps(body).encode("utf8")
        conn.request("GET" if body is None else "POST", path, payload,
                     {"Content-Type": "application/json", "User-Agent": "academy-watch", **headers})
        response = conn.getresponse()
        if response.status not in (200, 201, 202, 204):
            raise RuntimeError("Unexpected status " + str(response.status))
        raw = response.read(2_000_000)
        return json.loads(raw) if raw else {}
    finally:
        conn.close()


def site(data):
    host = urlsplit(os.environ["INGEST_URL"])
    if (host.scheme != "https" or not host.hostname or host.netloc != host.hostname
            or host.query or host.fragment or host.path.rstrip("/")):
        raise ValueError("Invalid configured Site")
    return request(host.hostname, "/api/v1/admin/queue-watch",
                   {"x-ingest-token": os.environ["INGEST_TOKEN"]}, data)


def github(lane, data=None):
    suffix = "/dispatches" if data is not None else "/runs?branch=main&per_page=20"
    return request("api.github.com", PREFIX + FILES[lane] + suffix,
                   {"Authorization": "Bearer " + os.environ["ACTIONS_TOKEN"],
                    "Accept": "application/vnd.github+json"}, data)


def working(lane, api):
    runs = api(lane)["workflow_runs"]
    if not isinstance(runs, list):
        raise ValueError("Bad workflow response")
    return any(r["status"] != "completed" for r in runs)


def check(meta, *, post=site, api=github):
    busy = [k for k in FILES if working(k, api)]
    result = post({**meta, "action": "check", "busy": busy})
    if result.get("skip") is True:
        return True
    pending = result.get("wake")
    if not isinstance(pending, list) or len(pending) > len(FILES) or any(k not in FILES for k in pending):
        raise ValueError("Invalid queue response")
    sent = []
    claimed = []
    errors = 0
    for lane in dict.fromkeys(pending):
        try:
            # A native scheduled run may have started while the Site sampled the queues.
            if lane in busy or working(lane, api):
                claimed.append(lane)
                continue
            api(lane, {"ref": "main"})
            sent.append(lane)
        except (OSError, http.client.HTTPException, RuntimeError, KeyError, ValueError):
            errors += 1
    ack = post({**meta, "action": "settle", "sent": sent, "busy": claimed})
    print("Queue check completed. Workflows started:", len(sent))
    return ack.get("ok") is True and not errors


def main():
    if (os.environ["GITHUB_REPOSITORY"] != REPO or os.environ["GITHUB_REF"] != "refs/heads/main"
            or not re.fullmatch(r"[a-f0-9]{40}", os.environ["GITHUB_SHA"])):
        raise ValueError("Untrusted workflow")
    return check({"run": os.environ["GITHUB_RUN_ID"], "revision": os.environ["GITHUB_SHA"],
                  "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"])})


if __name__ == "__main__":
    try:
        success = main()
    except Exception:
        success = False
    if not success:
        sys.exit("Queue check was incomplete. See the private Site for details.")
