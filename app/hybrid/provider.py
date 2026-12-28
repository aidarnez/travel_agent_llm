import hashlib
import json
import time
from datetime import UTC, datetime

import httpx

PLAN = "qwen/qwen3.8-flash"
SEARCH = "perplexity/sonar"


def encode(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


class Client:
    def __init__(self, key):
        self.key = key

    def request(self, stage, system, payload, web=False, limit=2500, *, timeout=25):
        model = SEARCH if web else PLAN
        req = {
            "model": model,
            "max_tokens": limit,
            "messages": [
                dict(role="system", content=system),
                dict(role="user", content=encode(payload)),
            ],
        }
        if not web:
            req.update(
                temperature=0.15,
                reasoning={"effort": "none", "exclude": True},
                response_format={"type": "json_object"},
            )
        h = hashlib.sha256(encode(req).encode()).hexdigest()

        t = time.monotonic()
        with httpx.Client(
            timeout=httpx.Timeout(timeout, connect=min(5, timeout)), trust_env=False
        ) as session:
            r = session.post(
                "https://polza.ai/api/v1/chat/completions",
                json=req,
                headers={"Authorization": "Bearer " + self.key},
            )
            r.raise_for_status()
            data = r.json()
            choice = data["choices"][0]
            m = choice["message"]
            text = m.get("content") or ""
            if not text:
                raise ValueError("Empty provider response")
        sources = []
        for obj in [data, m]:
            for a in (
                (obj.get("citations") or [])
                + (obj.get("annotations") or [])
                + (obj.get("search_results") or [])
            ):
                u = a if isinstance(a, str) else a.get("url_citation", a).get("url")
                if u and u.startswith(("https://", "http://")) and u not in sources:
                    sources.append(u)
        usage = data.get("usage") or {}
        record = dict(
            input_hash=h,
            at=datetime.now(UTC).isoformat(),
            id=data.get("id"),
            stage=stage,
            model=data.get("model", model),
            finish=choice.get("finish_reason"),
            seconds=round(time.monotonic() - t, 2),
            usage={k: v for k, v in usage.items() if isinstance(v, (float, int))},
            citations=sources,
            content=text,
        )
        if self.key in encode(record):
            raise ValueError("Unexpected secret in response")

        return record
