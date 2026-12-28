"""Usage: python scripts/analyze_perf.py [log directory]"""
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean

groups = defaultdict(list)
for path in sorted(Path(sys.argv[1] if len(sys.argv) > 1 else "/app/logs").glob("agent_*.jsonl")):
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        event = row.get("event")
        if event in ("request_completed", "llm_call_completed", "tool_call_completed"):
            groups[(event, row.get("stage"), row.get("model") or row.get("tool_name"))].append(row)

def percentile(values, p):
    values = sorted(values)
    return round(values[round((len(values)-1)*p)], 1) if values else None

for group, rows in sorted(groups.items(), key=lambda item: str(item[0])):
    result = {"group": group, "count": len(rows), "errors": sum(r.get("status") != "success" for r in rows)}
    for field in ("duration_ms", "first_response_body_ms", "ttft_ms", "llm_calls", "input_tokens", "output_tokens",
                  "cached_tokens"):
        vals = [r[field] for r in rows if isinstance(r.get(field), (int, float))]
        if vals:
            result[field] = {"mean": round(mean(vals), 1),
                             **{f"p{int(p*100)}": percentile(vals,p) for p in (.5,.9,.95)}}
    print(json.dumps(result, ensure_ascii=False))
