"""Opt-in real interpretation of synthetic variants. No database or booking calls.
Run from repo root with POLZA_API_KEY and a new output directory.
"""

import asyncio
import json
import os
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as Box

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=False)
sys.path.insert(0, str(Path.cwd()))
secret = os.environ["POLZA_API_KEY"]
os.environ["POLZA_API_KEY"] = secret

# Импорт app — после настройки sys.path и окружения выше; это осознанный порядок запуска скрипта.
from app import llm, turn  # noqa: E402
from app.config import get_settings  # noqa: E402

assert get_settings().llm_base_url == "https://polza.ai/api/v1"
data = json.loads((Path("tests") / "dialogue_cases.json").read_text("utf-8-sig"))
expect = [
    [["plan"], ["places", "add"], ["more"], ["choose", "add"], ["pace", "repair"]],
    [["plan"], ["outbound"], ["hotel", "return", "outbound"], ["parameters", "outbound", "hotel"]],
    [["plan"], ["places"], ["add"], ["move", "choose"], ["choose"], ["question"]],
    [["check"], ["repair"], ["extend"], ["repair", "choose"]],
    [["plan"]],
    [["plan"], ["hotel"], ["hotel"], ["hotel"], ["choose"], ["plan"]],
    [["plan"], ["add"]],
    [["plan"], ["pace"]],
    [["plan"], ["hotel"], ["outbound"], ["outbound"], ["outbound"]],
    [["add"]],
    [["question"]] * 4,
    [["check", "question"], ["repair"]],
]
context = ContextVar("case")
client = llm._get_client()
old = client.chat.completions.create


async def trace(*args, **kw):
    row = context.get()
    row.setdefault("calls", []).append({})
    response = await old(*args, **kw)
    u = response.usage.model_dump()
    row["calls"][-1] = dict(
        cost=u.get("cost_rub", u.get("cost")), i=u.get("prompt_tokens"), o=u.get("completion_tokens")
    )
    return response


client.chat.completions.create = trace
sem = asyncio.Semaphore(3)


async def scenario(case):
    n = case["id"]
    rows = []
    state = {}
    trip = Box(destination=None, meta={}, items=[])
    previous = []
    for msg, targets in zip(case["variant"], expect[n - 1], strict=True):
        async with sem:
            row = dict(msg=msg, expected=targets)
            context.set(row)
            start = time.monotonic()
            a = await turn.interpret(msg, trip, previous, state)
            row.update(
                sec=round(time.monotonic() - start, 3),
                actions=a.actions,
                ok=bool(set(a.actions) & set(targets)),
            )
            rows.append(row)
            previous.append(Box(role="user", content=msg))
            if a.destination:
                trip.destination = a.destination
            if a.days:
                trip.meta["brief"] = dict(days=a.days)
            for action in a.actions:
                if action in ("places", "add", "hotel", "outbound", "repair"):
                    state.update(last="places" if action in ("places", "add") else action)
                if action == "plan":
                    trip.items = [1]
    raw = json.dumps(rows, ensure_ascii=False)
    assert secret not in raw
    (out / f"variant-{n}.json").write_text(raw, "utf8")
    print(n, sum(1 for r in rows if r["ok"]), len(rows), flush=True)


async def main():
    await asyncio.gather(*(scenario(c) for c in data))


asyncio.run(main())
