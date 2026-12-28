"""Single, unambiguous commands for existing itinerary items."""

import re

from app.route_template_data import norm

_ORDINALS = "первый второй третий четвертый пятый шестой седьмой восьмой девятый десятый".split()
_DAY = r"(?:день\s+(\d{1,3})|(\d{1,3})(?:-й)?\s+день|(" + "|".join(_ORDINALS) + r")\s+день)(?: поездки)?"
_MINUTES = r"(\d{1,4}\s*мин(?:ут[уы]?)?|четверть часа|полчаса|час)"
_PATTERNS = (
    ("move", rf"перенеси (.+?) (?:на|в) {_DAY}"),
    ("time", r"(?:перенеси|поставь|сдвинь) (?:начало (?:посещения )?)?(.+?) (?:на|в) (\d{1,2}:\d{2})"),
    (
        "duration",
        rf"(увеличь|продли|сократи) (?:(?:время|длительность) )?(?:посещение |посещения |визита |в )?"
        rf"(.+?) (на|до) {_MINUTES}",
    ),
    ("extra", rf"добавь {_MINUTES} к (.+)"),
    ("remove", r"(?:удали|убери|исключи) (.+?)(?: из маршрута)?"),
    ("lock_day", r"закрепи (.+)"),
    ("unlock_day", r"открепи (.+)"),
)
_UNITS = {"четверть часа": 15, "полчаса": 30, "час": 60}


def _resolve(name, days, selected_day):
    visits = [
        (d, row)
        for d, rows in days.items()
        for row in rows
        if row["kind"] in ("place", "activity") and row["data"].get("category") != "move"
    ]
    matches = [(d, row) for d, row in visits if norm(row["title"]) == name]
    if matches:
        if len(matches) > 1 and selected_day:
            matches = [(d, row) for d, row in matches if d == selected_day]
        return [row for _, row in matches]
    if name not in ("последнее место", "первое место", "прогулке", "прогулку"):
        return None
    if not selected_day and len(days) > 1:
        return []
    points = [
        r
        for d, r in visits
        if (not selected_day or d == selected_day)
        and not r["data"].get("meal")
        and r["data"].get("hybrid_role") != "event"
        and not r["data"].get("pending_placement")
    ]
    if name.startswith("прогул"):
        return [r for r in points if r["data"].get("hybrid_role") == "walk"]
    return points[-1:] if name.startswith("последнее") else points[:1]


def direct_edit(message, days, selected_day):
    text = re.sub(r"^пожалуйста,? |,? пожалуйста$", "", norm(message).rstrip(".!"))
    for action, pattern in _PATTERNS:
        match = re.fullmatch(pattern, text)
        if not match:
            continue
        name = match[2 if action in ("duration", "extra") else 1].strip(' «»"')
        matches = _resolve(name, days, selected_day)
        if matches is None:
            return None
        if len(matches) != 1:
            return {"supported": True, "operations": []}
        row = matches[0]
        op = dict(action=action, item_id=row["id"])
        if action == "move":
            op["day"] = _ORDINALS.index(match[4]) + 1 if match[4] else int(match[2] or match[3])
        elif action == "time":
            op["time"] = match[2].zfill(5)
        elif action in ("duration", "extra"):
            op["action"] = "duration"
            amount = match[1] if action == "extra" else match[4]
            minutes = _UNITS.get(amount) or int(re.match(r"\d+", amount)[0])
            if action == "extra" or match[3] == "на":
                current = row["data"].get("duration_min")
                if type(current) is not int:
                    return None
                minutes = current + (-minutes if match[1] == "сократи" else minutes)
            op["minutes"] = minutes
        return {"supported": True, "operations": [op]}
