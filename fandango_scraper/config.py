"""Load config.json (venues + scraping rules) into typed objects."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")


@dataclass
class FormatRule:
    label: str
    patterns: list[re.Pattern]
    include: bool
    room_note: bool = False

    def matches(self, texts: list[str]) -> bool:
        return any(p.search(t) for p in self.patterns for t in texts if t)


@dataclass
class Venue:
    name: str
    tid: str
    slug: str
    chain_code: str = ""
    associated_site: str = ""
    enabled: bool = True
    blocked_seats: dict[str, int] = field(default_factory=dict)
    price_seats: dict[str, list[str]] = field(default_factory=dict)
    expected_capacity: dict[str, list[int]] = field(default_factory=dict)
    non_matinee_notes: dict[str, str] = field(default_factory=dict)

    @property
    def theater_url(self) -> str:
        return f"https://www.fandango.com/{self.slug}/theater-page"

    def preferred_seats(self, title: str, fmt: str) -> list[str]:
        """Seats to try first when pricing ("Title|Format" beats "Format")."""
        seats = self.price_seats.get(f"{title}|{fmt}") or self.price_seats.get(fmt) or []
        return [seats] if isinstance(seats, str) else list(seats)


@dataclass
class Config:
    venues: list[Venue]
    formats: list[FormatRule]
    capture_method: str = "Live"
    event_type: str = "Film"
    source_label: str = "Fandango"
    evening_cutoff: dt.time = dt.time(17, 0)
    weekend_days: list[str] = field(default_factory=lambda: ["Fri", "Sat", "Sun"])
    skip_title_patterns: list[re.Pattern] = field(default_factory=list)
    title_aliases: dict[str, str] = field(default_factory=dict)
    title_notes: dict[str, list[str]] = field(default_factory=dict)

    def select_venues(self, wanted: list[str] | None) -> list[Venue]:
        """Pick venues by TID or case-insensitive name substring; default = all enabled."""
        if not wanted:
            return [v for v in self.venues if v.enabled]
        out = []
        for w in wanted:
            hits = [v for v in self.venues
                    if v.tid.lower() == w.lower() or w.lower() in v.name.lower()]
            if not hits:
                raise SystemExit(f"No venue in config matches {w!r}")
            out.extend(h for h in hits if h not in out)
        return out


def _time(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def load_config(path: str | Path | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    formats = [
        FormatRule(
            label=f["label"],
            patterns=[re.compile(p) for p in f["patterns"]],
            include=bool(f.get("include", False)),
            room_note=bool(f.get("room_note", False)),
        )
        for f in raw.get("formats", [])
    ]
    venues = []
    for v in raw.get("venues", []):
        venues.append(Venue(
            name=v["name"],
            tid=v["tid"].upper(),
            slug=v.get("slug") or "",
            chain_code=v.get("chain_code", ""),
            associated_site=v.get("associated_site", ""),
            enabled=v.get("enabled", True),
            blocked_seats=v.get("blocked_seats", {}),
            price_seats=v.get("price_seats", {}),
            expected_capacity=v.get("expected_capacity", {}),
            non_matinee_notes=v.get("non_matinee_notes", {}),
        ))
    return Config(
        venues=venues,
        formats=formats,
        capture_method=raw.get("capture_method", "Live"),
        event_type=raw.get("event_type", "Film"),
        source_label=raw.get("source_label", "Fandango"),
        evening_cutoff=_time(raw.get("evening_cutoff", "17:00")),
        weekend_days=raw.get("weekend_days", ["Fri", "Sat", "Sun"]),
        skip_title_patterns=[re.compile(p) for p in raw.get("skip_title_patterns", [])],
        title_aliases=raw.get("title_aliases", {}),
        title_notes={k: ([v] if isinstance(v, str) else list(v))
                     for k, v in raw.get("title_notes", {}).items()},
    )
