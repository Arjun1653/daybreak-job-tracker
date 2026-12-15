"""Reuse successful public reads only within one discovery run."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from urllib.error import HTTPError

from django.utils import timezone


current_scan = ContextVar("current_scan", default=None)


@contextmanager
def scan_session():
    stats = {"queries": [], "reused_reads": 0, "search_requests": 0}
    token = current_scan.set({"stats": stats, "cache": {}, "started": {}})
    try:
        yield stats
    finally:
        current_scan.reset(token)


def scan_read(function):
    @wraps(function)
    def read(*args, **kwargs):
        scan = current_scan.get()
        if scan is None:
            return function(*args, **kwargs)
        key = (function, args, tuple(sorted(kwargs.items())))
        if key in scan["cache"]:
            scan["stats"]["reused_reads"] += 1
            return scan["cache"][key]
        started = timezone.now()
        result = function(*args, **kwargs)
        scan["cache"][key] = result
        scan["started"][read, args] = started
        return result
    return read


def board_read_time(fetch, board, fallback):
    scan = current_scan.get()
    if not scan:
        return fallback
    if board.startswith("workday:"):
        from .internship_feeds import workday_board, workday_posting
        for (reader, args), started in scan["started"].items():
            if reader is workday_posting and workday_board(args[0]) == board:
                return started
    if board.startswith("careers:"):
        from .career_pages import fetch_careers
        return scan["started"].get((fetch_careers, (board.partition(":")[2],)), fallback)
    return scan["started"].get((fetch, (board,)), fallback)


class SearchPaused(Exception):
    pass


def provider_request(request):
    @scan_read
    @wraps(request)
    def limited(query, key):
        scan = current_scan.get()
        if not scan:
            return request(query, key)
        if scan.get("paused"):
            raise SearchPaused(scan["paused"])
        if scan["stats"]["search_requests"] >= 12:
            raise SearchPaused("Search request budget reached.")
        scan["stats"]["search_requests"] += 1
        try:
            return request(query, key)
        except HTTPError as exc:
            if exc.code in (401, 402, 403, 429, 432, 433):
                scan["paused"] = f"Web search returned HTTP {exc.code}."
            raise
    return limited
