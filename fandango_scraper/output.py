"""Write rows out: review CSV, three paste blocks (TSV), optional updated copy of the tracker."""

from __future__ import annotations

import csv
import datetime as dt
import shutil
from pathlib import Path

from .rows import Row

SHEET = "Showtime Detail"

HEADERS = {
    "A": "Capture Date", "B": "Capture Method", "C": "Associated Site", "D": "Theater",
    "E": "Showing Date", "F": "Day", "G": "Daypart", "H": "Start Time", "I": "Event Type",
    "J": "Film", "K": "Release Date", "L": "Days Since Release", "M": "Release Type",
    "N": "Rotten Tomatoes Score (%)", "O": "IMDb Rating", "P": "Format", "Q": "Total Seats",
    "R": "Seats Available", "S": "Seats Unavailable", "T": "Blocked Seats", "U": "Est. Seats Sold",
    "V": "% Sold", "W": "Adult Price", "X": "Senior Price", "Y": "Child Price", "Z": "Min Price",
    "AA": "Max Price", "AB": "Fee per Ticket", "AC": "Seats Checked", "AD": "Source", "AE": "Notes",
}

_LOOKUP = "IFERROR(IF(INDEX('Film Lookup'!${c}:${c},MATCH($J{r},'Film Lookup'!$A:$A,0))=\"\",\"\",INDEX('Film Lookup'!${c}:${c},MATCH($J{r},'Film Lookup'!$A:$A,0))),\"\")"

# Same formulas the tracker already has pre-filled (row number goes in {r}).
FORMULAS = {
    "F": '=IF($E{r}="","",TEXT($E{r},"ddd"))',
    "G": '=IF(OR($E{r}="",$H{r}=""),"",IF(WEEKDAY($E{r},2)>5,"Weekend",IF($H{r}>=Summary!$B$5,"Weekday Evening","Weekday Daytime")))',
    "K": '=IF($J{r}="","",' + _LOOKUP.replace("{c}", "B") + ")",
    "L": '=IF(OR($E{r}="",$K{r}=""),"",$E{r}-$K{r})',
    "M": '=IF($L{r}="","",IF($L{r}<=Summary!$B$7,"New Release","Library"))',
    "N": '=IF($J{r}="","",' + _LOOKUP.replace("{c}", "D") + ")",
    "O": '=IF($J{r}="","",' + _LOOKUP.replace("{c}", "E") + ")",
    "S": '=IF(OR($Q{r}="",$R{r}=""),"",$Q{r}-$R{r})',
    "U": '=IF($S{r}="","",$S{r}-$T{r})',
    "V": '=IF($U{r}="","",IF($Q{r}-$T{r}=0,"",$U{r}/($Q{r}-$T{r})))',
    "Z": '=IF(COUNT($W{r}:$Y{r})=0,"",MIN($W{r}:$Y{r}))',
    "AA": '=IF(COUNT($W{r}:$Y{r})=0,"",MAX($W{r}:$Y{r}))',
}

BLOCKS = [("A", "J"), ("P", "Y"), ("AB", "AE")]   # the three paste ranges (skip K-O and Z-AA)


def col_letters(first: str, last: str) -> list[str]:
    from openpyxl.utils import column_index_from_string, get_column_letter
    return [get_column_letter(i) for i in range(column_index_from_string(first), column_index_from_string(last) + 1)]


def row_values(r: Row) -> dict[str, object]:
    """Typed values for the input columns (formula columns are not included)."""
    return {
        "A": r.capture_date, "B": r.method, "C": r.site or None, "D": r.venue, "E": r.show_date,
        "H": r.start, "I": r.event_type, "J": r.title, "P": r.fmt,
        "Q": r.capacity, "R": r.available, "T": r.blocked,
        "W": r.adult, "X": r.senior, "Y": r.child, "AB": r.fee,
        "AC": r.seat or None, "AD": r.source, "AE": r.notes_text or None,
    }


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        v = v.date()
    if isinstance(v, dt.date):
        return v.strftime("%m/%d/%Y")
    if isinstance(v, dt.time):
        return v.strftime("%H:%M")
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v).replace("\t", " ").replace("\n", " ")


def _computed(r: Row) -> dict[str, object]:
    """Python versions of the formula columns, for the review CSV only."""
    sold = r.capacity - r.available if r.capacity is not None and r.available is not None else None
    net = sold - (r.blocked or 0) if sold is not None else None
    denom = (r.capacity - (r.blocked or 0)) if r.capacity is not None else None
    prices = [p for p in (r.adult, r.senior, r.child) if p is not None]
    if r.start >= dt.time(17, 0):
        part = "Weekday Evening"
    else:
        part = "Weekday Daytime"
    if r.show_date.weekday() >= 5:
        part = "Weekend"
    return {
        "F": r.day, "G": part, "S": sold, "U": net,
        "V": f"{net / denom:.1%}" if net is not None and denom else None,
        "Z": min(prices) if prices else None, "AA": max(prices) if prices else None,
    }


def write_review_csv(rows: list[Row], path: Path) -> None:
    cols = col_letters("A", "AE")
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([HEADERS[c] for c in cols] + ["Fandango Showtime Key", "Priced From Showtime Key", "Buy Link"])
        for r in rows:
            vals = {**row_values(r), **_computed(r)}
            w.writerow([_text(vals.get(c)) for c in cols] + [r.showtime_id, r.priced_showtime_id, r.jump_url])


def write_paste_blocks(rows: list[Row], out_dir: Path, start_row: int) -> list[Path]:
    """Three tab-separated blocks to paste at A{start_row}, P{start_row}, AB{start_row}."""
    paths = []
    for first, last in BLOCKS:
        cols = col_letters(first, last)
        p = out_dir / f"paste_{first}{start_row}_{first}-{last}.tsv"
        lines = []
        for i, r in enumerate(rows):
            n = start_row + i
            vals = row_values(r)
            cells = [FORMULAS[c].format(r=n) if c in FORMULAS else _text(vals.get(c)) for c in cols]
            lines.append("\t".join(cells))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        paths.append(p)
    return paths


def next_empty_row(ws) -> int:
    last = 1
    for r in range(ws.max_row, 1, -1):
        if ws.cell(r, 1).value not in (None, ""):
            last = r
            break
    return last + 1


def existing_keys(ws) -> set[tuple]:
    keys = set()
    for row in ws.iter_rows(min_row=2, max_col=16, values_only=True):
        a, _, _, d, e, _, _, h, _, j = row[:10]
        p = row[15]
        if a in (None, "") or e is None or h is None:
            continue
        e = e.date() if isinstance(e, dt.datetime) else e
        h = h.strftime("%H:%M") if isinstance(h, dt.time) else str(h)[:5]
        keys.add((d, e, h, j, p))
    return keys


def write_tracker_copy(rows: list[Row], src: Path, dest: Path, start_row: int | None = None) -> dict:
    """Append rows to a COPY of the tracker (the original is never modified).
    Only input columns are written; formula columns keep the workbook's own formulas
    (and get them filled in if the cell is empty)."""
    import openpyxl

    shutil.copyfile(src, dest)
    wb = openpyxl.load_workbook(dest)
    ws = wb[SHEET]
    have = existing_keys(ws)
    new_rows = [r for r in rows if r.dedupe_key() not in have]
    skipped = len(rows) - len(new_rows)
    r0 = start_row or next_empty_row(ws)
    fmt_row = max(2, next_empty_row(ws) - 1)   # copy number formats from the last filled row
    for i, r in enumerate(new_rows):
        n = r0 + i
        for c, v in row_values(r).items():
            cell = ws[f"{c}{n}"]
            cell.value = v
            if fmt_row < n:
                cell.number_format = ws[f"{c}{fmt_row}"].number_format
        for c, f in FORMULAS.items():
            if ws[f"{c}{n}"].value in (None, ""):
                ws[f"{c}{n}"].value = f.format(r=n)
    wb.save(dest)
    return {"written": len(new_rows), "skipped_existing": skipped, "first_row": r0,
            "last_row": r0 + len(new_rows) - 1}
