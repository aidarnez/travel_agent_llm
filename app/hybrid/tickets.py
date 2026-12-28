from datetime import datetime

LEGS = {
    "outbound": ("arrival_at", "2027-01-02"),
    "return": ("departure_at", "2027-01-04"),
}


def options(sections):
    out = {}
    for side, (field, day) in LEGS.items():
        part = sections.get(side, {})
        rows = []
        for item in part.get("result", {}).get("items", []):
            if part.get("preliminary") or item.get("mode") not in ("avia", "rail"):
                continue
            try:
                start, end = [
                    datetime.fromisoformat(item[f])
                    for f in ("departure_at", "arrival_at")
                ]
            except (KeyError, TypeError, ValueError):
                continue
            if not item[field].startswith(day):
                continue
            price = item.get("price_total")
            rows.append(
                dict(
                    mode=item["mode"],
                    start=start.strftime("%d.%m %H:%M"),
                    end=end.strftime("%d.%m %H:%M"),
                    time=(end if side == "outbound" else start).strftime("%H:%M"),
                    label=" · ".join(
                        str(x)[:70]
                        for x in (
                            item.get("carrier"),
                            item.get("number") or item.get("train_number"),
                        )
                        if x
                    ),
                    price=price if type(price) in (int, float) else None,
                    currency=str(item.get("currency") or "RUB")[:5],
                )
            )
        out[side] = rows
    return out
