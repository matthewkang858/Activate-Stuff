"""Run state on disk so an interrupted or partly-blocked run can be resumed."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from .schedule import Showtime


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


class RunState:
    """state.json layout:
        capture_date: "YYYY-MM-DD"
        schedule:  {"TID|YYYY-MM-DD": {"fetched_at", "showtimes": [Showtime dicts]}}
        calendar:  {"TID": {"fetched_at", "dates": [...]}}
        results:   {"<showtime id>": {"seat": {...}, "price": {...}, "updated_at"}}
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {"version": 1, "capture_date": None, "schedule": {}, "calendar": {}, "results": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # schedule -------------------------------------------------------------
    def has_schedule(self, tid: str, date: str) -> bool:
        return f"{tid}|{date}" in self.data["schedule"]

    def set_schedule(self, tid: str, date: str, shows: list[Showtime]) -> None:
        self.data["schedule"][f"{tid}|{date}"] = {"fetched_at": now(), "showtimes": [s.to_dict() for s in shows]}

    def showtimes(self, tids: list[str] | None = None, dates: list[str] | None = None) -> list[Showtime]:
        out = []
        for key, entry in self.data["schedule"].items():
            tid, date = key.split("|", 1)
            if tids is not None and tid not in tids:
                continue
            if dates is not None and date not in dates:
                continue
            out.extend(Showtime.from_dict(d) for d in entry["showtimes"])
        return out

    # results --------------------------------------------------------------
    def result(self, key: str) -> dict:
        return self.data["results"].get(key, {})

    def set_part(self, key: str, part: str, value: dict) -> None:
        r = self.data["results"].setdefault(key, {})
        value = dict(value, at=now())
        r[part] = value
        r["updated_at"] = now()

    def seat_ok(self, key: str) -> bool:
        return bool(self.result(key).get("seat", {}).get("ok"))

    def price_ok(self, key: str) -> bool:
        return bool(self.result(key).get("price", {}).get("ok"))
