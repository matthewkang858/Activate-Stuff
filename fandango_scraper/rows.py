"""Build "Showtime Detail" rows (one per premium showtime) from run state, plus sanity checks."""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .browser import pick_type
from .config import Config, Venue
from .schedule import Showtime, tracked
from .state import RunState

DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


@dataclass
class Row:
    capture_date: dt.date
    method: str
    site: str
    venue: str
    show_date: dt.date
    start: dt.time
    event_type: str
    title: str
    fmt: str
    capacity: int | None = None
    available: int | None = None
    blocked: int | None = None
    adult: float | None = None
    senior: float | None = None
    child: float | None = None
    fee: float | None = None
    seat: str = ""
    source: str = "Fandango"
    notes: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    # audit fields (not written to the tracker columns)
    showtime_id: str = ""
    priced_showtime_id: str = ""
    matinee_flag: bool = False
    jump_url: str = ""
    status: str = ""      # "priced" | "failed" (tried, no price) | "not attempted"

    @property
    def notes_text(self) -> str:
        return "; ".join(self.notes + [f"CHECK: {c}" for c in self.checks])

    @property
    def day(self) -> str:
        return DAY_ABBR[self.show_date.weekday()]

    def dedupe_key(self) -> tuple:
        return (self.venue, self.show_date, self.start.strftime("%H:%M"), self.title, self.fmt)


def _fmt_money(x) -> str:
    return f"{x:.2f}" if isinstance(x, (int, float)) else "?"


def build_rows(cfg: Config, venues: list[Venue], state: RunState, capture_date: dt.date,
               dates: list[str] | None = None, price_mode: str = "every") -> list[Row]:
    tids = [v.tid for v in venues]
    by_tid = {v.tid: v for v in venues}
    shows = tracked(state.showtimes(tids, dates))
    shows.sort(key=lambda s: (tids.index(s.tid), s.show_date, s.start, s.title, s.format_label))

    # In group mode, find the priced showtime for each price group.
    group_price: dict[str, Showtime] = {}
    for s in shows:
        if state.price_ok(s.key) and s.price_group() not in group_price:
            group_price[s.price_group()] = s

    rows: list[Row] = []
    for s in shows:
        v = by_tid[s.tid]
        res = state.result(s.key)
        seat = res.get("seat", {}) if res.get("seat", {}).get("ok") else None
        priced_from = s if state.price_ok(s.key) else None
        if priced_from is None and price_mode == "group":
            priced_from = group_price.get(s.price_group())
        price = state.result(priced_from.key)["price"] if priced_from else None

        row = Row(
            capture_date=capture_date,
            method=cfg.capture_method,
            site=v.associated_site,
            venue=v.name,
            show_date=s.date,
            start=s.start_time,
            event_type=cfg.event_type,
            title=s.title,
            fmt=s.format_label,
            source=cfg.source_label,
            showtime_id=s.key,
            priced_showtime_id=priced_from.key if priced_from else "",
            matinee_flag=s.matinee_flag,
            jump_url=s.jump_url,
        )
        blocked_n = int(v.blocked_seats.get(s.format_label, 0))
        if seat:
            row.capacity, row.available = seat["capacity"], seat["available"]
            row.blocked = blocked_n
        if price:
            types = price.get("types", {})
            a, se, c = (pick_type(types, k) for k in ("Adult", "Senior", "Child"))
            row.adult = a and a.get("base")
            row.senior = se and se.get("base")
            row.child = c and c.get("base")
            fees = [t.get("fee") for t in types.values() if t.get("fee") is not None]
            row.fee = (a or {}).get("fee") or (Counter(fees).most_common(1)[0][0] if fees else None)
            row.seat = price.get("seat", "")
            if a and a.get("base") is None:
                row.checks.append("only ticket totals were shown; Adult/Senior/Child are totals incl. fee")

        # ---- Notes, in the order the tracker has been using
        row.notes.extend(cfg.title_notes.get(s.title, []))
        row.notes.extend(a for a in s.amenities if any(p.search(a) for p in cfg.note_amenity_patterns))
        if seat and blocked_n:
            row.notes.append(f"{blocked_n} wheelchair-row seats blocked")
        if seat and s.room_note:
            row.notes.append(f"{seat['capacity']}-seat room")
        if price:
            matinee_shown = bool(price.get("matinee_banner"))
            if matinee_shown:
                row.notes.append("Matinee discount shown")
            elif s.start_time < cfg.evening_cutoff:
                row.notes.append(f"No matinee discount at {s.display_time()}")
            if not matinee_shown and v.non_matinee_notes.get(s.format_label):
                row.notes.append(v.non_matinee_notes[s.format_label])
            if priced_from is not s:
                row.notes.append(f"Price from {priced_from.display_time()} show")
            if matinee_shown != s.matinee_flag and priced_from is s:
                row.checks.append("matinee banner on ticket page disagrees with showtime list")
        tdate = s.ticketing_date.split("+", 1)[0]
        if tdate and tdate != s.show_date:
            row.notes.append(f"Listed under {s.show_date}, ticketed for {tdate}")
        if s.sold_out:
            row.notes.append("Sold out")
        if price:
            row.status = "priced"
        elif res:
            row.status = "failed"
        else:
            row.status = "not attempted"
        if not price:
            err = (res.get("price") or {}).get("error") or (res.get("seat") or {}).get("error") or "not attempted"
            row.checks.append(f"price not captured ({err})")
        elif not seat and price_mode == "every":
            row.checks.append("seat count not captured")
        rows.append(row)

    add_checks(cfg, by_tid, rows)
    return rows


def add_checks(cfg: Config, venues: dict[str, Venue], rows: list[Row]) -> None:
    """Flag rows that look off, so they can be eyeballed before pasting."""
    by_name = {v.name: v for v in venues.values()}

    # 1) seat capacity vs. known room sizes
    for r in rows:
        exp = by_name[r.venue].expected_capacity.get(r.fmt) if r.venue in by_name else None
        if exp and r.capacity is not None and r.capacity not in exp:
            r.checks.append(f"capacity {r.capacity} not in known room sizes {exp}")

    priced = [r for r in rows if r.adult is not None]

    # 2) same film/format/date/matinee status should share a price
    groups: dict[tuple, list[Row]] = defaultdict(list)
    for r in priced:
        groups[(r.venue, r.show_date, r.title, r.fmt, r.matinee_flag)].append(r)
    for g in groups.values():
        tuples = Counter((r.adult, r.senior, r.child) for r in g)
        if len(tuples) > 1:
            usual = tuples.most_common(1)[0][0]
            for r in g:
                if (r.adult, r.senior, r.child) != usual:
                    r.checks.append("price differs from other shows of this film/format/daypart on this date "
                                    f"(usual Adult {_fmt_money(usual[0])})")

    # 3) weekday vs weekend price level: compare each row with the usual weekend and weekday prices
    #    for the same venue/format/daypart (other levels, e.g. discount Tuesdays, are left alone)
    tiers: dict[tuple, list[Row]] = defaultdict(list)
    for r in priced:
        tiers[(r.venue, r.fmt, r.matinee_flag)].append(r)
    for g in tiers.values():
        wk = Counter(r.adult for r in g if r.day in cfg.weekend_days)
        wd = Counter(r.adult for r in g if r.day not in cfg.weekend_days)
        if not wk or not wd:
            continue
        weekend_p, weekday_p = wk.most_common(1)[0][0], wd.most_common(1)[0][0]
        if weekend_p == weekday_p:
            continue
        for r in g:
            if r.day not in cfg.weekend_days and r.adult == weekend_p:
                r.checks.append(f"weekend-level price on a {r.day} (Adult {_fmt_money(weekend_p)} vs usual "
                                f"{_fmt_money(weekday_p)})")
            elif r.day in cfg.weekend_days and r.adult == weekday_p:
                r.checks.append(f"weekday-level price on a {r.day} (Adult {_fmt_money(weekday_p)} vs usual "
                                f"{_fmt_money(weekend_p)})")

    # 4) unusual convenience fee
    fees = Counter(r.fee for r in priced if r.fee is not None)
    if fees:
        usual_fee = fees.most_common(1)[0][0]
        for r in priced:
            if r.fee is not None and r.fee != usual_fee:
                r.checks.append(f"fee {_fmt_money(r.fee)} differs from usual {_fmt_money(usual_fee)}")
