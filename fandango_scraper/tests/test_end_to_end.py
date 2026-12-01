"""Full run against the local mock site (no network): schedule fixture -> seat maps -> prices -> outputs."""

import asyncio
import datetime as dt
import json
import os
import re
from pathlib import Path

import openpyxl

from fandango_scraper import browser as browser_mod
from fandango_scraper.browser import BrowserOptions
from fandango_scraper.config import load_config
from fandango_scraper.output import FORMULAS, write_paste_blocks, write_review_csv, write_tracker_copy
from fandango_scraper.rows import build_rows
from fandango_scraper.runner import RunOptions, run_scrape
from fandango_scraper.state import RunState

from .mock_site import MockSite

FIX = Path(__file__).parent / "fixtures"


def ARL(cfg):
    return cfg.select_venues(["AAQPE"])
CHROME = os.environ.get("FANDANGO_TEST_CHROMIUM")  # optional explicit browser binary


def _opts(log):
    return BrowserOptions(executable_path=CHROME, load_timeout=6, retry_waits=[0.5, 0.5], price_timeout=10, log=log)


def _patched_schedule(monkeypatch, site: MockSite, fail_ids=(), always_fail=()):
    # The order-endpoint guard only matches fandango.com hosts; point it at the mock too.
    monkeypatch.setattr(browser_mod, "FORBIDDEN_POST_RE",
                        re.compile(r"^http://127\.0\.0\.1:\d+/.*ConfirmOrder", re.I))
    payload = json.loads((FIX / "aaqpe_2026-12-31_showtimes.json").read_text())
    for mv in payload["viewModel"]["movies"]:
        for v in mv["variants"]:
            for ag in v["amenityGroups"]:
                for s in ag["showtimes"]:
                    if s["ticketingJumpPageURL"]:
                        fails = 99 if s["id"] in always_fail else (1 if s["id"] in fail_ids else 0)
                        s["ticketingJumpPageURL"] = site.url(s["id"], fail=fails, matinee=s["hasMatineeMessage"])

    async def showtimes(self, venue, date):
        return payload

    async def calendar(self, venue, start):
        return {"showtimeDates": ["2026-12-30", "2026-12-31", "2027-01-01"]}

    monkeypatch.setattr(browser_mod.Session, "showtimes", showtimes)
    monkeypatch.setattr(browser_mod.Session, "calendar", calendar)


def _make_tracker(path: Path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Showtime Detail"
    for i, h in enumerate(["Capture Date", "Capture Method"], start=1):
        ws.cell(1, i, h)
    ws["A2"] = dt.datetime(2026, 11, 30)
    ws["A2"].number_format = "mm-dd-yy"
    ws["D2"] = "AMC The Parks At Arlington 18"
    ws["E2"] = dt.datetime(2026, 12, 31)
    ws["H2"] = dt.time(9, 15)
    ws["J2"] = "Dune: Part Three"
    ws["P2"] = "IMAX with Laser"
    for r in range(3, 30):
        ws[f"F{r}"] = FORMULAS["F"].format(r=r)
    wb.save(path)


def test_run_every_show(tmp_path, monkeypatch):
    logs = []
    cfg = load_config()
    venues = ARL(cfg)
    with MockSite() as site:
        # 560115760 = Avengers 3D 10:30 fails once; 560467247 = Dune IMAX 19:45 never loads
        _patched_schedule(monkeypatch, site, fail_ids={560115760}, always_fail={560467247})
        state = RunState(tmp_path / "state.json")
        state.data["capture_date"] = "2026-11-30"
        ropts = RunOptions(dates=["2026-12-31"], delay=0, second_pass=True)
        summary = asyncio.run(run_scrape(cfg, venues, _opts(logs.append), ropts, state, logs.append))
        posts = list(site.posts)

    assert posts == [], "ConfirmOrder POST must be blocked"
    assert summary["stopped"] is None
    assert summary["failed"] == ["2026-12-31 19:45 Dune: Part Three [IMAX with Laser]"]
    assert any("blocked POST" in l for l in logs)

    rows = build_rows(cfg, venues, state, dt.date(2026, 11, 30), ["2026-12-31"], "every")
    assert len(rows) == 11
    r0 = rows[0]   # 09:15 IMAX
    assert (r0.title, r0.fmt, r0.capacity, r0.available) == ("Dune: Part Three", "IMAX with Laser", 60, 57)
    assert (r0.adult, r0.senior, r0.child, r0.fee) == (18.82, 17.53, 16.23, 2.95)
    assert r0.seat == "A13"                                       # preferred seat from config
    assert r0.notes == ["Matinee discount shown"]
    dolby = next(r for r in rows if r.fmt == "Dolby Cinema" and r.start == dt.time(11, 5))
    assert dolby.notes_text.startswith("Pre-sale; 6 wheelchair-row seats blocked; Matinee discount shown")
    assert dolby.blocked == 6
    imax415 = next(r for r in rows if r.start == dt.time(16, 15))
    assert imax415.notes[:2] == ["No matinee discount at 4:15 PM", "Prices include est. tax, exclude fee"]
    jumanji = next(r for r in rows if r.title == "Jumanji: Open World")
    assert jumanji.seat == "A6" and "60-seat room" in jumanji.notes
    failed = rows[-1]
    assert failed.adult is None and any("price not captured" in c for c in failed.checks)
    # mock room is 60 seats, so the capacity check fires
    assert any("not in known room sizes" in c for c in r0.checks)

    # outputs
    write_review_csv(rows, tmp_path / "rows.csv")
    paths = write_paste_blocks(rows, tmp_path, 227)
    first = paths[0].read_text().splitlines()[0].split("\t")
    assert first[:5] == ["11/30/2026", "Live", "", "AMC The Parks At Arlington 18", "12/31/2026"]
    assert first[5] == '=IF($E227="","",TEXT($E227,"ddd"))' and first[7] == "09:15"
    block2 = paths[1].read_text().splitlines()[0].split("\t")
    assert block2[:3] == ["IMAX with Laser", "60", "57"] and block2[3].startswith("=IF(OR($Q227")
    block3 = paths[2].read_text().splitlines()[0].split("\t")
    assert block3 == ["2.95", "A13", "Fandango", r0.notes_text]

    src = tmp_path / "tracker.xlsx"
    _make_tracker(src)
    info = write_tracker_copy(rows, src, tmp_path / "copy.xlsx")
    assert info == {"written": 10, "skipped_existing": 1, "first_row": 3, "last_row": 12}
    ws = openpyxl.load_workbook(tmp_path / "copy.xlsx")["Showtime Detail"]
    assert ws["J3"].value == "Avengers: Doomsday" and ws["W3"].value == 18.82
    assert ws["F3"].value == FORMULAS["F"].format(r=3) and ws["S3"].value == FORMULAS["S"].format(r=3)
    assert openpyxl.load_workbook(src)["Showtime Detail"]["J3"].value is None   # original untouched


def test_run_group_mode_and_resume(tmp_path, monkeypatch):
    cfg = load_config()
    with MockSite() as site:
        _patched_schedule(monkeypatch, site)
        state = RunState(tmp_path / "state.json")
        ropts = RunOptions(dates=["2026-12-31"], delay=0, price_mode="group")
        asyncio.run(run_scrape(cfg, ARL(cfg), _opts(lambda m: None), ropts, state, lambda m: None))
        priced = [k for k, v in state.data["results"].items() if v.get("price", {}).get("ok")]
        assert len(priced) == 7   # IMAX M/E, Dolby M/E, Avengers 3D M/E, Jumanji 3D M
        rows = build_rows(cfg, ARL(cfg), state, dt.date(2026, 11, 30), ["2026-12-31"], "group")
        assert all(r.adult is not None for r in rows)
        reused = [r for r in rows if r.priced_showtime_id != r.showtime_id]
        assert len(reused) == 4 and all(any(n.startswith("Price from ") for n in r.notes) for r in reused)
        # resume: nothing left to do
        logs = []
        state2 = RunState(tmp_path / "state.json")
        s = asyncio.run(run_scrape(cfg, ARL(cfg), _opts(logs.append), ropts, state2, logs.append))
        assert s["jobs"] == 0


def test_partial_run_exports_only_priced_rows(tmp_path, monkeypatch):
    from fandango_scraper.cli import export_outputs

    cfg = load_config()
    with MockSite() as site:
        _patched_schedule(monkeypatch, site, always_fail={560115760})   # 2nd show (Avengers 3D 10:30) fails
        state = RunState(tmp_path / "state.json")
        state.data["capture_date"] = "2026-11-30"
        ropts = RunOptions(dates=["2026-12-31"], delay=0, max_shows=3, second_pass=False)
        asyncio.run(run_scrape(cfg, ARL(cfg), _opts(lambda m: None), ropts, state, lambda m: None))
    export_outputs(cfg, ARL(cfg), state, tmp_path, ["2026-12-31"], "every", dt.date(2026, 11, 30), None, 227)
    block1 = (tmp_path / "paste_A227_A-J.tsv").read_text().splitlines()
    assert [l.split("\t")[7] for l in block1] == ["09:15", "11:05"]          # failed + not-attempted left out
    assert "=IF($E228" in block1[1]                                            # row numbers stay contiguous
    report = (tmp_path / "report.md").read_text()
    assert "1 showtime(s) without a price and 8 not attempted yet" in report


def test_backs_off_then_stops_when_everything_is_blocked(tmp_path, monkeypatch):
    cfg = load_config()
    ids = [560467246, 560115760, 573897363, 560467245, 573800386, 560115759]
    logs = []
    with MockSite() as site:
        _patched_schedule(monkeypatch, site, always_fail=set(ids))
        state = RunState(tmp_path / "state.json")
        ropts = RunOptions(dates=["2026-12-31"], delay=0, second_pass=False,
                           block_streak=2, cooldown=0.5, max_cooldowns=1)
        opts = BrowserOptions(executable_path=CHROME, load_timeout=4, retry_waits=[], log=logs.append)
        s = asyncio.run(run_scrape(cfg, ARL(cfg), opts, ropts, state, logs.append))
    assert any("cooling down" in l for l in logs)
    assert s["stopped"] and "cool-downs" in s["stopped"]
    attempted = [k for k, v in state.data["results"].items() if "seat" in v]
    assert len(attempted) == 4      # 2 blocked -> cool-down -> 2 more blocked -> stop
