"""Polite, cached HTTP for FBref.

FBref (Sports Reference) allows roughly 10 requests per minute and answers faster
traffic with 429s and a temporary block that retries only extend. Everything that
talks to fbref.com goes through `fetch()`, which:

- spaces requests at least MIN_INTERVAL_S apart (plus jitter), tracked in a file so
  concurrent scraper processes share one budget;
- caches every successful page on disk, so re-runs and resumed runs cost nothing;
- on 429, waits out a short Retry-After once, otherwise stops the run with a clear
  message (never hammers through a block);
- retries 5xx/connection errors a few times with growing waits (still rate limited);
- refuses to exceed MAX_REQUESTS_PER_RUN network requests per process.

FBref now puts a Cloudflare JavaScript challenge in front of these pages, so scripted
requests get a 403. The default is therefore OFFLINE: pages come from the cache only,
filled by saving pages in your own browser and running `fbref_import.py import <dir>`.
Set FBREF_ONLINE=1 to allow network requests (for when direct access works).
"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import os
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
CACHE_DIR = HERE / ".cache_fbref"
STATE_FILE = CACHE_DIR / "_last_request"

MIN_INTERVAL_S = 7.0          # ~8.5 req/min, under FBref's ~10/min
JITTER_S = (0.5, 2.5)
MAX_SHORT_RETRY_AFTER_S = 120  # wait out a 429 only if the server asks for <= this
SERVER_ERROR_RETRIES = 3
MAX_REQUESTS_PER_RUN = 150

HEADERS = {"User-Agent": "Mozilla/5.0"}
_session = requests.Session()
_session.headers.update(HEADERS)
_requests_this_run = 0


class RateLimited(RuntimeError):
    """FBref returned 429; stop and resume later (cached pages will be reused)."""


class MissingPage(RuntimeError):
    """Offline mode and the page isn't cached yet."""


def online() -> bool:
    return os.environ.get("FBREF_ONLINE") == "1"


def _cache_path(url: str) -> Path:
    return CACHE_DIR / f"{hashlib.sha1(url.encode()).hexdigest()}.html.gz"


def is_cached(url: str) -> bool:
    return _cache_path(url).exists()


def cache_put(url: str, html: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(url).write_bytes(gzip.compress(html.encode("utf-8")))


def _wait_for_slot() -> None:
    """Block until MIN_INTERVAL_S has passed since the last request by any process."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # serialize across processes
        f.seek(0)
        raw = f.read().strip()
        last = float(raw) if raw else 0.0
        wait = last + MIN_INTERVAL_S + random.uniform(*JITTER_S) - time.time()
        if wait > 0:
            time.sleep(wait)
        f.seek(0)
        f.truncate()
        f.write(str(time.time()))
        f.flush()
        # lock released on close


def fetch(url: str, *, use_cache: bool = True) -> str:
    """Return the page HTML, from cache if available, else from FBref (rate limited)."""
    global _requests_this_run
    path = _cache_path(url)
    if use_cache and path.exists():
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    if not online():
        raise MissingPage(
            f"Not saved yet: {url}\nOpen it in your browser, save it (Cmd+S), then run "
            f"`python fbref_import.py import <folder>`. (Set FBREF_ONLINE=1 to fetch directly.)"
        )

    server_errors = 0
    waited_retry_after = False
    while True:
        if _requests_this_run >= MAX_REQUESTS_PER_RUN:
            raise RuntimeError(f"Request budget of {MAX_REQUESTS_PER_RUN} reached; refusing to continue.")
        _wait_for_slot()
        _requests_this_run += 1
        print(f"  GET [{_requests_this_run}] {url}", flush=True)
        try:
            resp = _session.get(url, timeout=30)
        except requests.RequestException as e:
            resp, err = None, e
        else:
            err = None

        if resp is not None and resp.status_code == 200:
            cache_put(url, resp.text)
            return resp.text

        if resp is not None and resp.headers.get("Cf-Mitigated") == "challenge":
            raise RuntimeError(
                f"FBref served a Cloudflare browser check for {url}; scripted access is blocked. "
                f"Save the page from your browser and use fbref_import.py instead."
            )

        if resp is not None and resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After", "")
            secs = int(retry_after) if retry_after.isdigit() else None
            if secs is not None and secs <= MAX_SHORT_RETRY_AFTER_S and not waited_retry_after:
                print(f"  429: server asked to wait {secs}s; waiting once.", flush=True)
                time.sleep(secs + 5)
                waited_retry_after = True
                continue
            resume = datetime.now() + timedelta(seconds=secs if secs else 3600)
            raise RateLimited(
                f"FBref returned 429 for {url} (Retry-After={retry_after or 'none'}). Stopping so the "
                f"block isn't extended. Re-run after ~{resume:%H:%M}; finished pages are cached."
            )

        status = resp.status_code if resp is not None else f"error: {err}"
        if (resp is None or resp.status_code >= 500) and server_errors < SERVER_ERROR_RETRIES:
            server_errors += 1
            backoff = 30 * 2 ** (server_errors - 1)
            print(f"  {status}; retry {server_errors}/{SERVER_ERROR_RETRIES} in {backoff}s", flush=True)
            time.sleep(backoff)
            continue
        raise RuntimeError(f"GET {url} failed: {status}")
