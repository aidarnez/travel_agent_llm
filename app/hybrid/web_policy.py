"""Select time-sensitive stops and reuse public evidence only for identical queries."""

import json
import re
from datetime import date
from threading import Lock
from time import monotonic

_TTL = 3600
_MAX = 128
_cache = {}
_lock = Lock()


def select(venues, points, pins, brief):
    requested = re.search(
        r"проверь|уточни.{0,20}(час|режим|расписани)|празднич",
        " ".join(str(brief.get(k, "")) for k in ("notes", "request")),
        re.I,
    )
    chosen = []
    for v in venues:
        point = points[v["id"]]
        if requested or point["uid"] in pins:
            priority = 0
        elif not brief.get("start_date"):
            continue
        elif v["kind"] == "museum" and (point.get("unverified") or v.get("code")):
            priority = 1
        elif (
            point.get("unverified")
            and 0 <= (date.fromisoformat(v["day"]) - date.today()).days <= 14
        ):
            priority = 2
        else:
            continue
        chosen.append((priority, v))
    return [v for _, v in sorted(chosen, key=lambda entry: entry[0])[:18]]


def key(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def get(query):
    with _lock:
        item = _cache.get(query)
        if item and monotonic() - item[0] < _TTL:
            return item[1]
        _cache.pop(query, None)


def put(query, web):
    if not web.get("citations") or not web.get("content"):
        return
    # Keep neither provider metadata nor any user's brief.
    with _lock:
        if len(_cache) >= _MAX:
            _cache.pop(next(iter(_cache)))
        _cache[query] = monotonic(), dict(content=web["content"], citations=web["citations"])
