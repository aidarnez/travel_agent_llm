"""Read-only benchmark against the live catalog; run inside the API container."""
import asyncio
import json
import statistics
import sys
import time

from app.db import get_session
from app.route_templates import load_template


async def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    if not 1 <= days <= 60:
        raise SystemExit('Days must be between 1 and 60')
    city = sys.argv[2] if len(sys.argv) > 2 else "Москва"
    times = []
    async for session in get_session():
        for _ in range(10):
            t = time.perf_counter()
            plan = await load_template(session, days, city=city)
            times.append((time.perf_counter() - t) * 1000)
            if plan is None:
                raise SystemExit("Template unavailable: check city catalog and API logs")
    print(json.dumps({"city":plan.destination,"runs":len(times),"p50_ms":round(statistics.median(times),2),
                      "min_ms":round(min(times),2),"max_ms":round(max(times),2),
                      "days":len(plan.days),"stops":sum(len(d.items) for d in plan.days),
                      "llm_calls":0},ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
