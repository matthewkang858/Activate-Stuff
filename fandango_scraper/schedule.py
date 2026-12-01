"""Turn Fandango's theaterMovieShowtimes JSON into a flat list of showtimes.

The theater page (www.fandango.com/{slug}/theater-page?date=...) fills its movie
list from  /napi/theaterMovieShowtimes/{TID}?startDate=YYYY-MM-DD . Each movie has
"variants" (format headers such as "Premium Format", "3D", "Standard"), each
variant has "amenityGroups" (e.g. "Dolby Cinema @ AMC" vs "XL at AMC"), and each
group has the showtimes with their ticketing jump URL.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import asdict, dataclass

from .config import Config, FormatRule, Venue

YEAR_SUFFIX = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")


@dataclass
class Showtime:
    venue_name: str
    tid: str
    show_date: str            # listing date, YYYY-MM-DD (the date tab it appears under)
    start: str                # HH:MM, 24h
    ticketing_date: str       # Fandango's "YYYY-MM-DD+HH:MM"
    title: str                # cleaned title written to the tracker
    raw_title: str
    movie_id: int
    variant_id: int           # "mid" in the jump URL (movie + format)
    header: str               # filmFormatHeader, e.g. "Premium Format"
    amenities: list[str]
    format_label: str         # value for the tracker's Format column (or skip label)
    include: bool             # True = premium format we track
    showtime_id: int          # Fandango internal id (row_count= on the seat map); 0 if not sent
    jump_url: str
    status: str               # "available", "restricted", ...
    sold_out: bool
    expired: bool
    matinee_flag: bool        # Fandango shows a matinee discount badge for this time
    matinee_message: str
    message: str
    release_date: str
    room_note: bool = False
    skip_reason: str = ""
    hash_code: str = ""       # showtimeHashCode: always present and unique (the numeric id is not always sent)

    @property
    def key(self) -> str:
        return self.hash_code or str(self.showtime_id)

    @property
    def bookable(self) -> bool:
        return bool(self.jump_url) and self.status == "available" and not self.expired

    @property
    def start_time(self) -> dt.time:
        h, m = self.start.split(":")
        return dt.time(int(h), int(m))

    @property
    def date(self) -> dt.date:
        return dt.date.fromisoformat(self.show_date)

    def display_time(self) -> str:
        """'4:15 PM' style, as used in the Notes column."""
        return self.start_time.strftime("%I:%M %p").lstrip("0")

    def price_group(self) -> str:
        """Shows expected to share a price: same venue, date, film+format, matinee badge and
        amenity set (so e.g. "Excluded from 50% off Discount" or "Fan Event" shows stay separate)."""
        return "|".join([self.tid, self.show_date, str(self.variant_id), self.format_label,
                         "M" if self.matinee_flag else "E", ",".join(sorted(self.amenities))])

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Showtime":
        return cls(**d)


def clean_title(raw: str, aliases: dict[str, str]) -> str:
    t = YEAR_SUFFIX.sub("", raw or "").strip()
    return aliases.get(t, t)


def classify(amenities: list[str], header: str, rules: list[FormatRule]) -> FormatRule | None:
    texts = list(amenities) + [header or ""]
    for rule in rules:
        if rule.matches(texts):
            return rule
    return None


def parse_showtimes(payload: dict, venue: Venue, date: str, cfg: Config) -> list[Showtime]:
    vm = payload.get("viewModel", payload)
    out: list[Showtime] = []
    for movie in vm.get("movies", []) or []:
        raw_title = movie.get("title", "")
        title = clean_title(raw_title, cfg.title_aliases)
        title_skip = next((p.pattern for p in cfg.skip_title_patterns if p.search(raw_title)), None)
        for variant in movie.get("variants", []) or []:
            header = variant.get("filmFormatHeader", "") or ""
            for group in variant.get("amenityGroups", []) or []:
                amenities = [a.get("name", "") for a in group.get("amenities", []) or []]
                rule = classify(amenities, header, cfg.formats)
                if rule is None:
                    label, include, room_note = (header or "Standard"), False, False
                else:
                    label, include, room_note = rule.label, rule.include, rule.room_note
                for s in group.get("showtimes", []) or []:
                    tdate = s.get("ticketingDate") or ""
                    start = tdate.split("+", 1)[1] if "+" in tdate else ""
                    st = Showtime(
                        venue_name=venue.name,
                        tid=venue.tid,
                        show_date=date,
                        start=start,
                        ticketing_date=tdate,
                        title=title,
                        raw_title=raw_title,
                        movie_id=int(movie.get("id") or 0),
                        variant_id=int(group.get("movieVariantId") or 0),
                        header=header,
                        amenities=amenities,
                        format_label=label,
                        include=include,
                        showtime_id=int(s.get("id") or 0),
                        jump_url=s.get("ticketingJumpPageURL") or "",
                        status=s.get("type") or "",
                        sold_out=bool(s.get("isSoldOut")),
                        expired=bool(s.get("expired")),
                        matinee_flag=bool(s.get("hasMatineeMessage")),
                        matinee_message=s.get("matineeMessage") or "",
                        message=s.get("message") or "",
                        release_date=movie.get("releaseDate") or "",
                        room_note=room_note,
                        hash_code=s.get("showtimeHashCode") or "",
                    )
                    if not start:
                        st.include, st.skip_reason = False, "no ticketing time"
                    elif title_skip and st.include:
                        st.include, st.skip_reason = False, f"title matches skip pattern {title_skip}"
                    elif not include:
                        st.skip_reason = f"format not tracked ({label})"
                    elif not st.bookable:
                        why = st.message or st.status or "no buy link"
                        st.skip_reason = f"no Buy tickets link ({why})"
                    out.append(st)
    out.sort(key=lambda s: (s.show_date, s.start, s.title, s.format_label))
    return out


def tracked(showtimes: list[Showtime]) -> list[Showtime]:
    """Premium-format showtimes that have a working Buy tickets link."""
    return [s for s in showtimes if s.include and s.bookable]
