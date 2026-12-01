import json
from pathlib import Path

from fandango_scraper.browser import Seat, choose_seat, parse_prices, parse_seats, pick_type
from fandango_scraper.config import load_config
from fandango_scraper.schedule import clean_title, parse_showtimes, tracked

FIX = Path(__file__).parent / "fixtures"


def test_parse_prices_ticket_type_page():
    text = ("Select Tickets\nMATINEE DISCOUNT\nAdult $21.77\n$18.82 + $2.95 Fee*\n"
            "Senior $20.48\n$17.53 + $2.95 Fee*\nChild $19.18\n$16.23 + $2.95 Fee*\n"
            "*Fee is the Convenience Fee per ticket.")
    p = parse_prices(text)
    assert pick_type(p, "Adult") == {"total": 21.77, "base": 18.82, "fee": 2.95}
    assert pick_type(p, "Senior")["base"] == 17.53
    assert pick_type(p, "Child")["base"] == 16.23


def test_parse_prices_totals_only_fallback():
    p = parse_prices("Adult $21.77\nSenior $20.48\nChild $19.18")
    assert pick_type(p, "Adult") == {"total": 21.77, "base": None, "fee": None}


def test_parse_seats_and_choose():
    snap = '\n'.join([
        "- 'checkbox \"Seat: A1 - This seat is unavailable.\" [disabled]'",
        '- checkbox "Seat: A2 - Wheelchair accessible seat. This seat is available."',
        '- checkbox "Seat: A3 - This seat is available."',
        '- checkbox "Seat: A4 - This seat is available."',
        '- checkbox "Seat: A5 - This seat is available."',
        '- checkbox "Seat: B13 - This seat is available."',
    ])
    seats = parse_seats(snap)
    assert [s.seat for s in seats] == ["A1", "A2", "A3", "A4", "A5", "B13"]
    assert not seats[0].available and seats[1].special
    assert choose_seat(seats, ["B13"]).seat == "B13"          # preferred seat wins
    assert choose_seat(seats, ["A1"]).seat == "A4"            # unavailable preferred -> middle of front row
    assert choose_seat([Seat("AA1", "This seat is available.", "checkbox"),
                        Seat("B2", "This seat is available.", "checkbox")], []).seat == "B2"


def test_clean_title():
    assert clean_title("Avengers: Doomsday (2026)", {}) == "Avengers: Doomsday"
    assert clean_title("Hexed (2026)", {"Hexed": "Disney's Hexed"}) == "Disney's Hexed"


def test_schedule_aaqpe_new_years_eve():
    cfg = load_config()
    venue = cfg.venues[0]
    payload = json.loads((FIX / "aaqpe_2026-12-31_showtimes.json").read_text())
    shows = parse_showtimes(payload, venue, "2026-12-31", cfg)
    prem = tracked(shows)
    got = [(s.start, s.title, s.format_label, s.matinee_flag) for s in prem]
    assert got == [
        ("09:15", "Dune: Part Three", "IMAX with Laser", True),
        ("10:30", "Avengers: Doomsday", "RealD 3D", True),
        ("11:05", "Avengers: Doomsday", "Dolby Cinema", True),
        ("12:45", "Dune: Part Three", "IMAX with Laser", True),
        ("13:15", "Jumanji: Open World", "RealD 3D", True),
        ("14:15", "Avengers: Doomsday", "RealD 3D", True),
        ("14:45", "Avengers: Doomsday", "Dolby Cinema", True),
        ("16:15", "Dune: Part Three", "IMAX with Laser", False),
        ("18:00", "Avengers: Doomsday", "RealD 3D", False),
        ("18:30", "Avengers: Doomsday", "Dolby Cinema", False),
        ("19:45", "Dune: Part Three", "IMAX with Laser", False),
    ]
    # XL / Infinity Vision and standard shows are not tracked
    assert {s.format_label for s in shows if not s.include} >= {"Infinity Vision", "Standard"}
    # every tracked show has a jump URL and a unique key, even when Fandango omits the numeric id
    assert all("showtimehashcode=v2-" in s.jump_url for s in prem)
    assert len({s.key for s in prem}) == len(prem) and all(s.key.startswith("v2-") for s in prem)
    for mv in payload["viewModel"]["movies"]:
        for v in mv["variants"]:
            for ag in v["amenityGroups"]:
                for st in ag["showtimes"]:
                    st.pop("id", None)
    prem2 = tracked(parse_showtimes(payload, venue, "2026-12-31", cfg))
    assert len({s.key for s in prem2}) == len(prem2)
    # price groups split on the matinee badge (4:15 PM IMAX is not a matinee)
    assert prem[0].price_group() == prem[3].price_group() != prem[7].price_group()
