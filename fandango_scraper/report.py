"""Human-readable run report (report.md)."""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict

from .config import Venue
from .rows import Row
from .state import RunState


def _m(x) -> str:
    return f"{x:.2f}" if isinstance(x, (int, float)) else "–"


def build_report(venues: list[Venue], state: RunState, rows: list[Row], dates: list[str] | None,
                 price_mode: str, summary: dict | None = None, extra: list[str] | None = None) -> str:
    out: list[str] = []
    out.append(f"# Fandango premium-format run: {state.data.get('capture_date')}")
    out.append("")
    out.append(f"- Price mode: **{price_mode}**"
               + (" (every showtime priced individually)" if price_mode == "every" else
                  " (one show priced per date x film x format x matinee group; other rows reuse it)"))
    if dates:
        out.append(f"- Show dates: {', '.join(dates)}")
    out.append(f"- Rows: {len(rows)}; priced: {sum(r.adult is not None for r in rows)}; "
               f"with seat counts: {sum(r.capacity is not None for r in rows)}; "
               f"flagged: {sum(bool(r.checks) for r in rows)}")
    if summary and summary.get("stopped"):
        out += ["", f"> **Run stopped early:** {summary['stopped']}",
                "> Fandango showed a human-verification page. The tool does not try to get past these. "
                "Wait, then resume with the same command later (finished showtimes are kept)."]
    if summary and summary.get("failed"):
        out += ["", "**Did not load after retries** (rerun the same command to retry just these):"]
        out += [f"- {f}" for f in summary["failed"]]
    for line in extra or []:
        out.append(line)

    for v in venues:
        vrows = [r for r in rows if r.venue == v.name]
        out += ["", f"## {v.name} ({v.tid})", ""]
        cal = state.data["calendar"].get(v.tid, {})
        posted = cal.get("dates") or []
        if posted:
            out.append(f"- Last showing date posted on Fandango: **{posted[-1]}** (checked {cal.get('fetched_at')})")
        out.append(f"- Rows: {len(vrows)}")

        shows = state.showtimes([v.tid], dates)
        no_link = [s for s in shows if s.include and not s.bookable]
        other = Counter(s.format_label for s in shows if not s.include and s.format_label not in ("Standard",)
                        and not s.skip_reason.startswith("title matches"))
        title_skips = sorted({s.title for s in shows if s.skip_reason.startswith("title matches")})
        if no_link:
            out.append("- Premium showtimes skipped (no Buy tickets link): "
                       + "; ".join(f"{s.show_date} {s.start} {s.title} [{s.format_label}] – {s.skip_reason}"
                                   for s in no_link))
        if other:
            out.append("- Formats seen but not tracked: "
                       + ", ".join(f"{k} ({n} shows)" for k, n in other.most_common())
                       + ". Set `include: true` in config.json to track one.")
        if title_skips:
            out.append("- Titles skipped as events: " + ", ".join(title_skips))
        caps = defaultdict(Counter)
        for r in vrows:
            if r.capacity is not None:
                caps[r.fmt][r.capacity] += 1
        if caps:
            out.append("- Seat capacities seen: " + "; ".join(
                f"{f}: " + ", ".join(f"{c} ({n}x)" for c, n in cnt.most_common()) for f, cnt in caps.items()))

        if vrows:
            out += ["", "| Date | Day | Film | Format | Times | Adult | Senior | Child | Fee |",
                    "|---|---|---|---|---|---|---|---|---|"]
            groups: dict[tuple, list[Row]] = defaultdict(list)
            for r in vrows:
                groups[(r.show_date, r.title, r.fmt, r.adult, r.senior, r.child, r.fee)].append(r)
            for (d, title, fmt, a, s, c, fee), rs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[1][0].start)):
                times = ", ".join(r.start.strftime("%H:%M") for r in sorted(rs, key=lambda r: r.start))
                out.append(f"| {d:%m/%d} | {rs[0].day} | {title} | {fmt} | {times} | {_m(a)} | {_m(s)} | {_m(c)} | {_m(fee)} |")

        flagged = [r for r in vrows if r.checks]
        if flagged:
            out += ["", "**Rows to double-check:**"]
            out += [f"- {r.show_date:%m/%d} {r.start:%H:%M} {r.title} [{r.fmt}]: " + "; ".join(r.checks)
                    for r in flagged]

    out += ["", "## Scrape Log values", "",
            "| Fandango Theater Name | Last Showing Date Posted | Rows Added | Last Updated |",
            "|---|---|---|---|"]
    today = dt.date.today().strftime("%m/%d/%Y")
    for v in venues:
        posted = (state.data["calendar"].get(v.tid, {}) or {}).get("dates") or []
        last = dt.date.fromisoformat(posted[-1]).strftime("%m/%d/%Y") if posted else ""
        out.append(f"| {v.name} | {last} | {sum(r.venue == v.name for r in rows)} | {today} |")
    return "\n".join(out) + "\n"
