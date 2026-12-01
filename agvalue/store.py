"""Value history store (history.json).

Keeps every delivered reading per item, the run history, the last delivered
run time (coverage window), and the last Eastern send date (duplicate-send
guard). Readings are only appended when the summary was actually delivered,
so a failed send never marks anything as reported.
"""
from __future__ import annotations

import json
import os

EMPTY = {"version": 1, "items": {}, "runs": [], "last_run_utc": None, "last_send_date_et": None}
EPS = 1e-9


def load_json(path: str, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return json.loads(json.dumps(default))


def save_json(path: str, data):
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


class History:
    def __init__(self, path: str):
        self.path = path
        self.data = load_json(path, EMPTY)
        for k, v in EMPTY.items():
            self.data.setdefault(k, json.loads(json.dumps(v)))

    @property
    def last_run_utc(self):
        return self.data.get("last_run_utc")

    @property
    def last_send_date(self):
        return self.data.get("last_send_date_et")

    def last_reading(self, item_id: str):
        rs = self.data["items"].get(item_id, {}).get("readings", [])
        return rs[-1] if rs else None

    def label(self, readings):
        """New (first reading) / Changed / No change / Failed. A failed source
        is never labelled No change, and no value is ever carried over."""
        for r in readings:
            prev = self.last_reading(r.item_id)
            if prev:
                r.previous, r.previous_as_of = prev["value"], prev.get("as_of", "")
            if r.status != "OK":
                r.label = "Failed"
                continue
            if not prev:
                r.label = "New"
                continue
            r.date_advanced = r.as_of != r.previous_as_of
            r.change = round(r.value - r.previous, 4)
            r.pct = round((r.value - r.previous) / r.previous * 100, 2) if r.previous else None
            r.label = "No change" if abs(r.change) < EPS else "Changed"
        return readings

    def record_run(self, entry: dict, readings, delivered: bool, sent_date_et: str | None):
        """Always append the run. Only append readings / move the coverage
        window / set the send date when the summary was delivered."""
        self.data["runs"].append(entry)
        if not delivered:
            return
        run_utc = entry["run_utc"]
        for r in readings:
            if r.status != "OK":
                continue
            item = self.data["items"].setdefault(r.item_id, {"item": r.item, "unit": r.unit, "readings": []})
            item["readings"].append({"value": r.value, "as_of": r.as_of, "retrieved": r.retrieved,
                                     "source_url": r.source_url, "run_utc": run_utc})
        self.data["last_run_utc"] = run_utc
        if sent_date_et:
            self.data["last_send_date_et"] = sent_date_et

    def save(self):
        save_json(self.path, self.data)
