"""Command line entry point:  python -m fandango_scraper <command> ...

  find-theater  ZIP [--name TEXT]           look up Fandango theater IDs/slugs for config.json
  schedule      --dates ... [--venue ...]   list premium showtimes (no seat maps opened)
  run           --dates ... [--venue ...]   full scrape: seat maps + prices -> outputs
  export        --out DIR [--xlsx FILE]     rebuild outputs from a run folder's state.json
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
from pathlib import Path

from .browser import BrowserOptions, Fandango
from .config import load_config
from .output import write_paste_blocks, write_review_csv, write_tracker_copy
from .report import build_report
from .rows import build_rows
from .runner import RunOptions, run_scrape
from .schedule import tracked
from .state import RunState


def parse_dates(spec: str) -> list[str]:
    """'2026-12-26..2026-12-31,2027-01-02' -> list of ISO dates."""
    out: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if ".." in part:
            a, b = (dt.date.fromisoformat(x.strip()) for x in part.split(".."))
            while a <= b:
                out.append(a.isoformat())
                a += dt.timedelta(days=1)
        else:
            out.append(dt.date.fromisoformat(part).isoformat())
    return sorted(dict.fromkeys(out))


def _log(msg: str) -> None:
    print(msg, flush=True)


def browser_opts(a, out_dir: Path | None = None) -> BrowserOptions:
    waits = [] if a.retries == 0 else [float(x) for x in a.retry_waits.split(",")][: a.retries]
    return BrowserOptions(
        headed=a.headed,
        channel=a.channel,
        executable_path=a.executable_path,
        load_timeout=a.load_timeout,
        retry_waits=waits,
        capture_dir=(out_dir / "api_capture") if (a.capture_api and out_dir) else None,
        log=_log,
    )


def add_browser_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("browser")
    g.add_argument("--headed", action="store_true", help="show the browser window")
    g.add_argument("--channel", help="use an installed browser instead of Playwright's: chrome or msedge")
    g.add_argument("--executable-path", help="path to a Chromium/Chrome binary")
    g.add_argument("--load-timeout", type=float, default=25, help="seconds to wait for a seat map (default 25)")
    g.add_argument("--retries", type=int, default=4,
                   help="reloads when a seat map shows 'not found' (default 4; 0 = never retry)")
    g.add_argument("--retry-waits", default="10,30,30,10",
                   help="seconds to wait before each reload (default 10,30,30,10)")
    g.add_argument("--capture-api", action="store_true",
                   help="save the checkout API responses to <out>/api_capture for debugging")


def add_scope_args(p: argparse.ArgumentParser, dates_required: bool = True) -> None:
    p.add_argument("--config", help="path to config.json (default: the one next to this code)")
    p.add_argument("--venue", action="append", help="TID or part of the venue name; repeatable (default: all enabled)")
    p.add_argument("--market", action="append", help="only venues in this market (config 'market', e.g. DFW, DC, LV); repeatable")
    p.add_argument("--skip-venue", action="append", help="leave out venues matching this TID/name; repeatable")
    p.add_argument("--dates", required=dates_required,
                   help="show dates, e.g. 2026-12-31 or 2026-12-26..2026-12-31,2027-01-02")


def export_outputs(cfg, venues, state: RunState, out_dir: Path, dates, price_mode: str, capture_date: dt.date,
                   xlsx: str | None, start_row: int | None, summary: dict | None = None,
                   include_unpriced: bool = False) -> None:
    all_rows = build_rows(cfg, venues, state, capture_date, dates, price_mode)
    rows = [r for r in all_rows if r.status != "not attempted"]          # report + review CSV
    final = [r for r in rows if r.status == "priced" or include_unpriced]  # paste blocks + workbook
    write_review_csv(rows, out_dir / "showtime_detail_rows.csv")
    extra: list[str] = []
    pending = len(all_rows) - len(rows)
    failed = sum(r.status == "failed" for r in rows)
    if pending or (failed and not include_unpriced):
        extra.append(f"- Not in the paste blocks / workbook copy: {failed} showtime(s) without a price"
                     + (f" and {pending} not attempted yet" if pending else "")
                     + ". Rerun the same `run` command to retry them (finished ones are kept), "
                       "or pass --include-unpriced to write them as flagged rows.")
        _log(extra[-1][2:])
    if xlsx:
        src = Path(xlsx)
        dest = out_dir / f"{src.stem} (with {out_dir.name} rows){src.suffix}"
        info = write_tracker_copy(final, src, dest, start_row)
        start_row = start_row or info["first_row"]
        extra.append(f"- Updated tracker copy: `{dest.name}`: {info['written']} rows written at "
                     f"{info['first_row']}–{info['last_row']}; {info['skipped_existing']} already in the workbook "
                     "were skipped. The original workbook was not changed.")
        _log(extra[-1][2:])
    if start_row:
        paths = write_paste_blocks(final, out_dir, start_row)
        extra.append(f"- Paste blocks for row {start_row}: " + ", ".join(f"`{p.name}`" for p in paths))
        _log(extra[-1][2:])
    else:
        extra.append("- No paste blocks written: pass --start-row N (first empty row in Showtime Detail) or --xlsx.")
    (out_dir / "report.md").write_text(
        build_report(venues, state, rows, dates, price_mode, summary, extra), encoding="utf-8")
    _log(f"{len(final)} rows ready to paste; review CSV ({len(rows)} rows) and report: "
         f"{out_dir / 'showtime_detail_rows.csv'}, {out_dir / 'report.md'}")


def cmd_find_theater(a) -> None:
    async def go():
        async with Fandango(browser_opts(a)) as fd:
            s = await fd.session()
            data = await s.nearby_theaters(a.zip, a.limit)
            await s.close()
            return data

    data = asyncio.run(go())
    theaters = data.get("theaters", []) or []
    if a.name:
        theaters = [t for t in theaters if a.name.lower() in (t.get("name") or "").lower()]
    if not theaters:
        print("No theaters found.")
        return
    for t in theaters:
        tid = t.get("id", "")
        slug = f"{t.get('sluggedName', '')}-{tid.lower()}"
        print(f"{t.get('name')}  [{tid}]  {t.get('fullAddress') or t.get('address1', '')}")
        print("  " + json.dumps({"name": t.get("name"), "tid": tid, "slug": slug,
                                  "chain_code": t.get("chainCode", ""), "associated_site": "", "enabled": True}))


def _scope(a):
    cfg = load_config(a.config)
    venues = cfg.select_venues(a.venue, getattr(a, "market", None), getattr(a, "skip_venue", None))
    return cfg, venues


def cmd_schedule(a) -> None:
    cfg, venues = _scope(a)
    dates = parse_dates(a.dates)
    out_dir = Path(a.out) if a.out else Path("runs") / "schedule"
    out_dir.mkdir(parents=True, exist_ok=True)
    state = RunState(out_dir / "state.json")
    ropts = RunOptions(dates=dates, refresh_schedule=True)
    asyncio.run(run_scrape(cfg, venues, browser_opts(a), ropts, state, _log, schedule_only=True))
    for v in venues:
        print(f"\n{v.name} ({v.tid})")
        for s in sorted(state.showtimes([v.tid], dates), key=lambda s: (s.show_date, s.start)):
            if s.include and s.bookable:
                mark = "PRICE"
            elif s.include:
                mark = "skip "
            elif s.format_label != "Standard":
                mark = "  -  "
            else:
                continue
            extra = f"  ({s.skip_reason})" if s.skip_reason and mark != "PRICE" else ""
            mat = " matinee" if s.matinee_flag else ""
            print(f"  {mark} {s.show_date} {s.start}  {s.title:<30} {s.format_label:<18}{mat}{extra}")
        n = len(tracked(state.showtimes([v.tid], dates)))
        print(f"  -> {n} premium showtimes to capture")


def cmd_run(a) -> None:
    cfg, venues = _scope(a)
    dates = parse_dates(a.dates)
    capture_date = dt.date.fromisoformat(a.capture_date) if a.capture_date else dt.date.today()
    out_dir = Path(a.out) if a.out else Path("runs") / capture_date.isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    state = RunState(out_dir / "state.json")
    if a.capture_date or not state.data.get("capture_date"):
        state.data["capture_date"] = capture_date.isoformat()
    capture_date = dt.date.fromisoformat(state.data["capture_date"])
    ropts = RunOptions(
        dates=dates,
        price_mode="group" if a.price_per_group else "every",
        group_seats=a.seats,
        workers=a.workers,
        delay=a.delay,
        second_pass=not a.no_second_pass,
        max_shows=a.max_shows,
        refresh=a.refresh,
        refresh_schedule=a.refresh or a.refresh_schedule,
        cooldown=a.cooldown,
    )
    print(f"Run folder: {out_dir}  (capture date {capture_date:%m/%d/%Y})")
    summary = asyncio.run(run_scrape(cfg, venues, browser_opts(a, out_dir), ropts, state, _log))
    state.data["price_mode"] = ropts.price_mode
    state.save()
    export_outputs(cfg, venues, state, out_dir, dates, ropts.price_mode, capture_date, a.xlsx, a.start_row, summary,
                   a.include_unpriced)
    if summary.get("stopped"):
        sys.exit(2)


def cmd_export(a) -> None:
    cfg, venues = _scope(a)
    out_dir = Path(a.out)
    state = RunState(out_dir / "state.json")
    if not state.data.get("schedule"):
        raise SystemExit(f"No state.json with data in {out_dir}")
    dates = parse_dates(a.dates) if a.dates else None
    capture_date = dt.date.fromisoformat(a.capture_date or state.data.get("capture_date") or dt.date.today().isoformat())
    price_mode = a.price_mode or state.data.get("price_mode", "every")
    venues = [v for v in venues if state.showtimes([v.tid], dates)]
    export_outputs(cfg, venues, state, out_dir, dates, price_mode, capture_date, a.xlsx, a.start_row,
                   include_unpriced=a.include_unpriced)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m fandango_scraper", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("find-theater", help="look up Fandango theater IDs near a ZIP code")
    p.add_argument("zip")
    p.add_argument("--name", help="only theaters whose name contains this text")
    p.add_argument("--limit", type=int, default=40)
    add_browser_args(p)
    p.set_defaults(func=cmd_find_theater)

    p = sub.add_parser("schedule", help="list premium showtimes without opening seat maps")
    add_scope_args(p)
    p.add_argument("--out", help="folder for state.json (default runs/schedule)")
    add_browser_args(p)
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("run", help="scrape seat maps and prices")
    add_scope_args(p)
    p.add_argument("--out", help="run folder (default runs/<capture date>); rerunning resumes it")
    p.add_argument("--capture-date", help="value for the Capture Date column, YYYY-MM-DD (default today)")
    p.add_argument("--price-per-group", action="store_true",
                   help="price one show per date x film x format x matinee group and reuse it (faster)")
    p.add_argument("--seats", action="store_true", help="with --price-per-group: still open every seat map for seat counts")
    p.add_argument("--workers", type=int, default=1, help="parallel browser sessions (default 1; keep it at 1-2)")
    p.add_argument("--delay", type=float, default=3, help="seconds between showtimes per session (default 3)")
    p.add_argument("--max-shows", type=int, help="only do the first N premium showtimes (for testing)")
    p.add_argument("--refresh", action="store_true", help="redo showtimes already captured in this run folder")
    p.add_argument("--refresh-schedule", action="store_true", help="re-download the schedule even if saved")
    p.add_argument("--no-second-pass", action="store_true", help="don't retry failures at the end of the run")
    p.add_argument("--cooldown", type=float, default=300,
                   help="seconds to pause after 3 blocked seat maps in a row; doubles each time, run stops "
                        "after 4 (default 300)")
    p.add_argument("--xlsx", help="tracker workbook; a COPY with the new rows is written to the run folder")
    p.add_argument("--start-row", type=int, help="first empty row in Showtime Detail, for the paste blocks")
    p.add_argument("--include-unpriced", action="store_true",
                   help="also write rows whose price could not be captured (flagged CHECK in Notes)")
    add_browser_args(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("export", help="rebuild CSV / paste blocks / workbook copy from a run folder")
    add_scope_args(p, dates_required=False)
    p.add_argument("--out", required=True, help="run folder containing state.json")
    p.add_argument("--capture-date")
    p.add_argument("--price-mode", choices=["every", "group"])
    p.add_argument("--xlsx")
    p.add_argument("--start-row", type=int)
    p.add_argument("--include-unpriced", action="store_true")
    p.set_defaults(func=cmd_export)

    a = ap.parse_args(argv)
    a.func(a)
