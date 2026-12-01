# Fandango premium-format scraper (Film Venue Benchmarking)

Fills the **Showtime Detail** tab of the Showtimes Tracker with one row per premium-format
showtime (IMAX, Dolby Cinema, RealD 3D): ticket prices (Adult/Senior/Child, before fee), the fee,
and the seat count when the seat map loads.

It automates the manual browser-agent process:

1. **Schedule:** reads the theater page's showtime data (the JSON behind
   `fandango.com/{theater}/theater-page?date=...`) inside a real browser. It keeps premium formats
   that have a *Buy tickets* link. No seat maps are opened in this step.
2. **Per showtime:** opens the seat map, reads *"There are X out of Y seats available"*, selects
   one seat by its accessible name (e.g. `Seat: A13 - This seat is available.`), presses **NEXT**,
   and reads the ticket-type prices. **It stops there.** Nothing on the ticket-type page is clicked.
3. **Output:** a review CSV, three tab-separated paste blocks (A–J, P–Y, AB–AE, formulas
   included), an optional *copy* of the tracker with the rows appended, and `report.md`.

## Setup (on your own computer)

Fandango's seat maps don't load from cloud servers (see *Known issues*), so run this on your
own machine.

```bash
cd Activate-Stuff
python -m pip install -r fandango_scraper/requirements.txt
python -m playwright install chromium      # or skip this and pass --channel chrome to use installed Chrome
```

Python 3.10+.

## Adding venues

```bash
python -m fandango_scraper find-theater 75225 --name northpark
```

This prints a ready-to-paste JSON entry (`name`, `tid`, `slug`, `chain_code`). Add it to
`venues` in `fandango_scraper/config.json`. Optional per-venue fields:

| field | what it does |
|---|---|
| `associated_site` | written to column C (e.g. `DAL_ARL_S1`) |
| `blocked_seats` | `{"Dolby Cinema": 6}` → column T and the "6 wheelchair-row seats blocked" note |
| `price_seats` | seats to try first when pricing, by `"Format"` or `"Title\|Format"`; otherwise it picks a regular seat mid-way along the front row |
| `expected_capacity` | known room sizes per format; other sizes get a CHECK note |
| `non_matinee_notes` | note added to non-matinee rows of a format (e.g. IMAX "Prices include est. tax, exclude fee") |
| `enabled` | `false` to leave a venue out of default runs |

Global settings in the same file:

- `formats`: ordered rules that map Fandango amenity names to the Format column. The first
  match wins, and `include: false` means the format isn't tracked. RPX, 4DX, ScreenX, XD, D-BOX,
  Infinity Vision and XL are listed but off. `report.md` lists formats it saw but didn't track.
- `title_notes`: e.g. `"Avengers: Doomsday": ["Pre-sale"]`.
- `title_aliases`: map Fandango titles to tracker titles.
- `skip_title_patterns`: regexes for live events (BTS, Fathom, Met Opera, ...).

## Running

Preview what will be captured (fast, no seat maps):

```bash
python -m fandango_scraper schedule --dates 2026-12-31
```

Full run:

```bash
python -m fandango_scraper run --dates 2026-12-31 --capture-date 2026-11-30 \
    --xlsx "2026.11.30 Film Venue Benchmarking Showtimes Tracker v3.xlsx"
```

- `--dates` takes single dates, ranges and lists: `2026-12-26..2026-12-31,2027-01-02`.
- `--venue AAQPE` (repeatable) limits the run to some venues. TID or part of the name both work.
  `--market DFW` (config `market`) and `--skip-venue AAQPE` narrow it further.
- Results go to `runs/<capture date>/`. **Rerunning the same command resumes**: shows that
  already have a price are skipped, and only failures are retried.
- `--xlsx` writes a **copy** of the workbook with the new rows appended under the last filled
  row. Rows already in the sheet are skipped, and only input columns are written (formula
  columns keep the sheet's formulas). The original file is never touched. The copy drops
  SharePoint's custom properties, so for the live SharePoint file, paste the blocks instead.
- Without `--xlsx`, pass `--start-row N` (first empty row) to get the paste blocks:
  paste `paste_A{N}_A-J.tsv` at A{N}, `paste_P{N}_P-Y.tsv` at P{N}, `paste_AB{N}_AB-AE.tsv` at AB{N}.
- Rows without a price are left out of the paste blocks and the copy (they stay in the review
  CSV and report). `--include-unpriced` writes them as flagged rows.
- `python -m fandango_scraper export --out runs/2026-11-30 --xlsx ...` rebuilds the outputs
  from a run folder without touching Fandango.

### Catchment IMAX run (Dec 2026)

`config.json` has all 25 in-catchment IMAX venues that are on Fandango (`market`: DFW 9,
DC 11, LV 5). The Smithsonian IMAX theaters and the Maryland Science Center aren't on Fandango.

```bash
# 1. finish Arlington (12/31 only, same capture date as the rest of its batch); --headed to watch it
python -m fandango_scraper run --venue AAQPE --dates 2026-12-31 --capture-date 2026-11-30 \
    --out runs/arlington-1231 --headed --xlsx "<tracker>.xlsx"

# 2. everything else (resumable: rerun the same command after an interruption or a stop)
python -m fandango_scraper run --skip-venue AAQPE --dates 2026-12-01..2026-12-31 \
    --out runs/imax-catchment --workers 2 --xlsx "<tracker>.xlsx"
```

Use `--market DFW` / `DC` / `LV` with separate `--out` folders to run regions as separate jobs.
Every log line `[n/N] HH:MM:SS` has a timestamp, so the pace is easy to check.

### Speed / politeness options

| option | default | |
|---|---|---|
| `--price-per-group` | off | price one show per *date × film × format × matinee badge* and reuse it for the others ("Price from 9:15 AM show" note). In the Dec 17–30 data, prices never differed inside such a group. |
| `--seats` | off | with `--price-per-group`, still open every seat map for seat counts |
| `--workers` | 1 | parallel browser sessions. Keep at 1–2: more makes blocking worse. |
| `--delay` | 3 | seconds between showtimes |
| `--retries` / `--retry-waits` | 4 / `10,30,30,10` | reloads when the seat map shows "not found" (the manual schedule). `--retries 0` turns this off. |
| `--cooldown` | 300 | after 3 blocked seat maps in a row, pause this many seconds (doubling each time). After 4 cool-downs the run stops; rerun later to resume. |
| `--headed` | off | show the browser window |
| `--channel chrome` | | use installed Google Chrome instead of Playwright's Chromium |
| `--capture-api` | off | save the checkout API responses to `<run>/api_capture/` (useful for switching price reading to JSON later) |
| `--max-shows N` | | only the first N showtimes (testing) |

## Columns and notes

Values match the existing AAQPE rows: Capture Method `Live`, Event Type `Film`, Source `Fandango`,
base prices before fee in W–Y, fee in AB, the seat used in AC. Notes come in this order:
title notes (`Pre-sale`), `6 wheelchair-row seats blocked`, `161-seat room` (3D), `Matinee
discount shown` or `No matinee discount at 4:15 PM` (any show before the 17:00 cutoff without
the banner), the format's non-matinee note, then **`CHECK: ...`** flags:

- capacity not in `expected_capacity`
- price differs from other shows of the same film/format/daypart on that date
- weekend-level price on a weekday, or the reverse (only when exactly two price levels are seen;
  `weekend_days` in config, default Fri/Sat/Sun). Holidays show up here.
- unusual fee, or price/seat count not captured

`report.md` has a price table per venue and day, the flagged rows, formats seen but not tracked,
premium shows without a Buy link, and values for the **Scrape Log** tab (last showing date posted,
rows added).

## Safety rails

- Read-only. The only clicks are one seat checkbox and the seat map's NEXT button. Any non-GET
  request to Fandango order/payment endpoints is aborted at the network level.
- No login, no account, no payment details.
- If Fandango shows a CAPTCHA / "verify you are human" page, the run **stops**. It never tries
  to get past one. Resume later with the same command.
- Pressing NEXT is the same step the manual process took. Fandango may hold the selected seat
  briefly, as it does for any visitor.

## Known issues

- **"not found. Please try again." is Fandango's bot defence**, not a server error. The seat-map
  data call (`/checkoutapi/showtimes/v2/{id}/seat-map`) is checked by an anti-bot system
  (`o3b4zbaevo-*` request headers). When the check fails, the call is redirected and the page shows
  "not found". That's why reloading sometimes works. From a cloud server it failed every time,
  hence "run it on your own computer".
- Fandango's `robots.txt` disallows automated access to `/napi/*`, the jump links, and all of
  `tickets.fandango.com`. Check that this fits your team's capture rules and Fandango's terms
  before running at scale.
- Fandango sometimes leaves out the numeric showtime id. Showtimes are keyed by their
  `showtimeHashCode`.

## Tests

```bash
python -m pip install pytest
python -m pytest fandango_scraper/tests -q
```

The tests use a saved 12/31 schedule and a local mock of the seat map / ticket-type pages
(including the "not found" error, a privacy banner over NEXT, and an order POST that must be
blocked). Set `FANDANGO_TEST_CHROMIUM=/path/to/chrome` to pick the browser.
