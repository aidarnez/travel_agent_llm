"""Synchronized pins and progress. The generator never writes to a client socket."""

from json import dumps
from threading import Condition
from time import monotonic

from app.scheduling.config import MAX_SELECTED_PLACES

from .labels import Labels

ROLES = ("museum", "meal", "walk")
END = ("done", "failed")


def card(p, final=False):
    row = dict(
        id=str(p["uid"]), title=p["title"], kind=p["role"], coords=p["coordinates"]
    )
    if p.get("role") in ("meal", "breakfast", "dinner") and p.get("source") != "pause":
        row.update(
            photo=p.get("photo"),
            photoSource=p.get("photo_source"),
            amenity=p.get("amenity"),
        )
    if p.get("source") == "pause":
        row["pause"] = True
    if "start" in p and "end" in p:
        row.update(start=p["start"], end=p["end"])
    elif "fixed" in p:
        row.update(start=p["fixed"], end=p["fixed"] + p["duration"])
    if final:
        row.update(note=p.get("why", ""), address=p.get("address", ""))
    return row


def project(stage, info):
    if "points" in info:
        groups = [[] for _ in ROLES]
        seen = set()
        for p in info["points"]:
            if p["role"] not in ROLES or not p["title"] or p["uid"] in seen:
                continue
            seen.add(p["uid"])
            col = groups[ROLES.index(p["role"])]
            if len(col) < 4:
                col.append(card(p))
        return dict(layout="pool", cols=groups, count=len(seen))
    if "groups" in info:
        return dict(
            layout="days",
            cols=[[card(p) for p in g] for g in info["groups"]],
            count=info["count"],
        )
    if "days" in info:
        days = info["days"]
        out = dict(
            layout="days",
            cols=[[card(p, stage == "done") for p in d["route"]] for d in days],
            km=[round(d["km"], 2) for d in days],
        )
        if stage == "done":
            out.update(
                seconds=info["seconds"],
                rub=info["rub"],
                billing_complete=info.get("billing_complete", True),
                warnings=info["warnings"],
                trip_id=info.get("trip_id"),
            )
        out["decisions"] = info.get("decisions", [])
        return out
    return {k: info[k] for k in ("count", "reason") if k in info}


class Journal:
    def __init__(self, city, form=None):
        self.city = city
        self.labels = Labels(city)
        self.started = monotonic()
        self.cv = Condition()
        self.events = []
        self.visible = {}
        self.form = form
        self.required = {p["uid"]: p["title"] for p in form["required"]} if form else {}
        self.pins = dict(self.required)
        self.pending = True
        self.sealed = False

    def set_pin(self, uid, on):
        with self.cv:
            if self.sealed:
                return "closed"
            if uid in self.required and not on:
                return "required"
            if on and uid not in self.visible and uid not in self.pins:
                return "stale"
            if on == (uid in self.pins):
                return "ok"
            if on and len(self.pins) >= MAX_SELECTED_PLACES:
                return "limit"
            title = self.visible.get(uid, self.pins.get(uid))
            if on:
                self.pins[uid] = self.visible[uid]
            else:
                self.pins.pop(uid)
            self.publish(
                "pin",
                reason="pending"
                if on and self.pending
                else "saved"
                if on
                else "removed",
                title=title,
            )
            return "ok"

    def eligible(self, rows, opts, pts):
        """Called under cv, immediately before publishing proposal."""
        index = {str(p["uid"]): i for i, p in pts.items()}
        for uid, title in list(self.pins.items()):
            if uid in self.required:
                continue
            target = index.get(uid)
            matching = [
                row for row in rows if any(target in opts[c][0] for c in row[1])
            ]
            if matching:
                rows = matching
            else:
                self.pins.pop(uid)
                self.publish("pin", reason="incompatible", title=title)
        self.pending = False
        return rows

    def freeze(self):
        with self.cv:
            self.sealed = True
            return set(self.pins)

    def publish(self, stage, **info):
        with self.cv:
            if self.events and self.events[-1]["stage"] in END:
                return
            item = project(stage, info)
            if stage in END:
                self.sealed = True
            if "cols" in item:
                self.visible = {
                    p["id"]: p["title"]
                    for g in item["cols"]
                    for p in g
                    if not p.get("pause")
                }
            if self.form and self.form.get("tickets"):
                item["tickets"] = self.form["tickets"]
            if stage == "pin":
                item["title"] = info["title"]
            item.update(pins=dict(self.pins), pending=self.pending, sealed=self.sealed)
            if self.form:
                item["required"] = list(self.required)
            self.events.append(
                self.labels.display(
                    dict(
                        seq=len(self.events) + 1,
                        ms=round((monotonic() - self.started) * 1000),
                        city=self.city,
                        stage=stage,
                        **item,
                    )
                )
            )
            self.cv.notify_all()

    def read(self, after=0):
        while True:
            with self.cv:
                if after >= len(self.events):
                    if self.events and self.events[-1]["stage"] in END:
                        return
                    self.cv.wait_for(lambda after=after: len(self.events) > after, timeout=5)
                batch = self.events[after:]
            if not batch:
                yield b": heartbeat\n\n"
            for event in batch:
                after = event["seq"]
                data = dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {after}\ndata: {data}\n\n".encode()
                if event["stage"] in END:
                    return
