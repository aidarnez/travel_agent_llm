"""Provider receipts outlive the UI deadline. Never log a prompt or a credential."""

import logging
from threading import Lock

log = logging.getLogger("uvicorn.error")


class Usage:
    def __init__(self, stats, job_id):
        self.lock = Lock()
        self.stats = stats
        self.job_id = job_id
        self.pending = set()
        self.receipts = {}
        self.unknown = set()
        self.closed = False

    def start(self, label):
        with self.lock:
            if self.closed:
                return False
            self.pending.add(label)
            return True

    def finish(self, label, result):
        with self.lock:
            self.pending.discard(label)
            fee = (result or {}).get("usage", {}).get("cost_rub")
            if fee is None:
                self.unknown.add(label)
            else:
                self.receipts[label] = fee
            log.info(
                "planner_usage job=%s stage=%s id=%s rub=%s late=%s",
                self.job_id,
                label,
                (result or {}).get("id"),
                fee,
                self.closed,
            )
            if self.closed:
                self._update()

    def _update(self):
        self.stats.update(
            rub=sum(self.receipts.values()),
            billing=dict(
                receipts=dict(self.receipts),
                pending=sorted(self.pending),
                unknown=sorted(self.unknown),
                complete=not self.pending and not self.unknown,
            ),
        )

    def snapshot(self):
        with self.lock:
            self.closed = True
            self._update()
            return self.stats["rub"], self.stats["billing"]["complete"]
