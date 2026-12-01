"""Playwright automation: schedule JSON, seat map, ticket-type prices.

Safety rails (do not remove):
  * Read-only. The only clicks are: one seat checkbox, then the NEXT button on the
    seat map. Nothing on the ticket-type page is ever clicked.
  * Non-GET requests to order / payment endpoints are aborted at the network level.
  * No login, no account creation, no form filling.
  * If a CAPTCHA / "verify you are human" page shows up we stop the whole run
    (ChallengeDetected) instead of trying to get past it.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from .schedule import Showtime

WWW = "https://www.fandango.com"

SEAT_COUNT_RE = re.compile(r"There are\s+(\d+)\s+out of\s+(\d+)\s+seats?\s+available", re.I)
NOT_FOUND_RE = re.compile(r"not found\.?\s*Please try again", re.I)
CHALLENGE_RE = re.compile(
    r"(verify (?:that )?you(?:'re| are) (?:a )?human|are you a robot|captcha|"
    r"press (?:and|&) hold|unusual (?:traffic|activity)|access denied|request blocked)",
    re.I,
)
SEATMAP_API_RE = re.compile(r"/checkoutapi/showtimes/v\d+/(\d+)/seat-map", re.I)
TICKET_TYPES_ROUTE_RE = re.compile(r"route=map-ticket-types", re.I)
SELECTED_RE = re.compile(r"\b([1-9]\d*)\s+Selected\b", re.I)
MATINEE_RE = re.compile(r"matinee\s+discount", re.I)

# "Adult $21.77\n$18.82 + $2.95 Fee*"
PRICE_RE = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z0-9 '’/&().-]{0,40}?)\s*\$(?P<total>\d+(?:\.\d{1,2})?)\s*"
    r"\$(?P<base>\d+(?:\.\d{1,2})?)\s*\+\s*\$(?P<fee>\d+(?:\.\d{1,2})?)\s*Fee",
    re.I,
)
# Fallback when the page shows only one number per ticket type.
PRICE_TOTAL_ONLY_RE = re.compile(r"\b(?P<name>Adult|Senior|Child)\b[^\n$]{0,30}\$(?P<total>\d+(?:\.\d{1,2})?)", re.I)

# Seat checkboxes in the accessibility tree (Playwright aria_snapshot YAML), e.g.
#   - 'checkbox "Seat: A13 - This seat is available."'   (YAML-quoted because of the ": ")
SEAT_LINE_RE = re.compile(
    r'-\s+\'?(?P<role>checkbox|button)\s+"Seat:\s*(?P<seat>[A-Z]{1,3}\s?\d{1,3}[A-Z]?)\s*-\s*(?P<status>[^"]*)"(?P<rest>.*)$',
    re.M,
)
SPECIAL_SEAT_RE = re.compile(r"wheelchair|companion|accessible|ada\b|blocked|unavailable|not available|sold|taken|occupied", re.I)

# Abort any non-GET request to these, whatever happens in the page.
# (Only Fandango's own order endpoints: the seat page also initialises third-party
# payment widgets, which must be left alone or the page may not render.)
FORBIDDEN_POST_RE = re.compile(
    r"^https?://[^/]*fandango\.com/.*(ConfirmOrder|SubmitOrder|PlaceOrder|CompleteOrder|/purchase\b|"
    r"/checkout/complete|/payments?\b)",
    re.I,
)

PAGE_STATE_JS = """() => ({
  html: document.body ? document.body.innerHTML : '',
  text: document.body ? document.body.innerText : '',
  url: location.href,
})"""

FETCH_JS = """async (u) => {
  const r = await fetch(u, {credentials: 'include', headers: {accept: 'application/json, text/plain, */*'}});
  return {status: r.status, body: await r.text()};
}"""


class ChallengeDetected(RuntimeError):
    """Fandango served a CAPTCHA / human-verification page. The run stops."""


@dataclass
class BrowserOptions:
    headed: bool = False
    channel: str | None = None            # e.g. "chrome" or "msedge" to use an installed browser
    executable_path: str | None = None
    load_timeout: float = 25.0             # seconds to wait for a seat map to render
    retry_waits: list[float] = field(default_factory=lambda: [10, 30, 30, 10])
    price_timeout: float = 30.0
    capture_dir: Path | None = None        # save checkoutapi JSON here for debugging
    log: Callable[[str], None] = print


@dataclass
class Seat:
    seat: str
    status: str
    role: str

    @property
    def available(self) -> bool:
        s = self.status.lower()
        return "available" in s and not re.search(r"unavailable|not available", s)

    @property
    def special(self) -> bool:
        return bool(SPECIAL_SEAT_RE.search(self.status.replace("This seat is available", "")))

    @property
    def row(self) -> str:
        return re.match(r"[A-Z]+", self.seat.replace(" ", "")).group(0)

    @property
    def number(self) -> int:
        m = re.search(r"\d+", self.seat)
        return int(m.group(0)) if m else 0


def _row_key(row: str) -> tuple[int, str]:
    return (len(row), row)


def choose_seat(seats: list[Seat], preferred: list[str]) -> Seat | None:
    """Preferred seat if available, else a regular seat near the middle of the front-most row."""
    usable = [s for s in seats if s.available and not s.special]
    if not usable:
        usable = [s for s in seats if s.available]
    if not usable:
        return None
    by_id = {s.seat.replace(" ", ""): s for s in usable}
    for p in preferred:
        if p.replace(" ", "") in by_id:
            return by_id[p.replace(" ", "")]
    front = min((s.row for s in usable), key=_row_key)
    row = sorted((s for s in usable if s.row == front), key=lambda s: s.number)
    mid = row[len(row) // 2].number
    return min(row, key=lambda s: (abs(s.number - mid), s.number))


def parse_seats(aria_snapshot: str) -> list[Seat]:
    return [Seat(seat=m.group("seat").replace(" ", ""), status=m.group("status").strip(), role=m.group("role"))
            for m in SEAT_LINE_RE.finditer(aria_snapshot)]


def parse_prices(text: str) -> dict[str, dict[str, float | None]]:
    """Ticket types from the ticket-type page text -> {"Adult": {"total", "base", "fee"}, ...}."""
    out: dict[str, dict[str, float | None]] = {}
    for m in PRICE_RE.finditer(text):
        name = re.sub(r"\s+", " ", m.group("name")).strip(" *.-")
        if not name or name in out:
            continue
        out[name] = {"total": float(m.group("total")), "base": float(m.group("base")), "fee": float(m.group("fee"))}
    if not out:
        for m in PRICE_TOTAL_ONLY_RE.finditer(text):
            name = m.group("name").title()
            out.setdefault(name, {"total": float(m.group("total")), "base": None, "fee": None})
    return out


def pick_type(prices: dict[str, dict], kind: str) -> dict | None:
    """Find Adult / Senior / Child among the ticket-type names (exact name wins)."""
    if kind in prices:
        return prices[kind]
    for name, p in prices.items():
        if re.search(rf"\b{kind}\b", name, re.I):
            return p
    return None


class Fandango:
    """async with Fandango(opts) as fd: sess = await fd.session(); ..."""

    def __init__(self, opts: BrowserOptions):
        self.opts = opts
        self._pw = None
        self._browser = None

    async def __aenter__(self) -> "Fandango":
        self._pw = await async_playwright().start()
        kw: dict[str, Any] = {"headless": not self.opts.headed}
        if self.opts.channel:
            kw["channel"] = self.opts.channel
        if self.opts.executable_path:
            kw["executable_path"] = self.opts.executable_path
        self._browser = await self._pw.chromium.launch(**kw)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

    async def session(self) -> "Session":
        ctx = await self._browser.new_context(viewport={"width": 1400, "height": 1000}, locale="en-US")
        s = Session(ctx, self.opts)
        await s.setup()
        return s


class Session:
    def __init__(self, ctx, opts: BrowserOptions):
        self.ctx = ctx
        self.opts = opts
        self.log = opts.log
        self.www = None          # page used for www.fandango.com JSON calls
        self.page = None         # page used for the ticketing flow
        self._www_ready_for: str | None = None
        self._capture_seq = 0
        self._capture_tag = "misc"
        self._seatmap_status: int | None = None

    async def setup(self) -> None:
        async def guard(route):
            if route.request.method.upper() != "GET":
                self.log(f"   [guard] blocked {route.request.method} {route.request.url[:120]}")
                await route.abort()
            else:
                await route.continue_()

        await self.ctx.route(FORBIDDEN_POST_RE, guard)
        self.page = await self.ctx.new_page()
        self.page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
        self.page.on("response", self._on_response)

    async def close(self) -> None:
        try:
            await self.ctx.close()
        except PlaywrightError:
            pass

    # ------------------------------------------------------------------ JSON
    async def _ensure_www(self, venue=None) -> None:
        tag = venue.tid if venue is not None else "home"
        if self._www_ready_for == tag and self.www is not None:
            return
        if self.www is None:
            self.www = await self.ctx.new_page()
        url = venue.theater_url if (venue is not None and venue.slug) else WWW + "/"
        await self.www.goto(url, wait_until="domcontentloaded", timeout=60000)
        self._www_ready_for = tag

    async def napi(self, path: str, venue=None) -> Any:
        """GET a www.fandango.com /napi/ JSON endpoint from inside the page (same as the site does)."""
        await self._ensure_www(venue)
        last = None
        for attempt in range(3):
            res = await self.www.evaluate(FETCH_JS, WWW + path)
            if res["status"] == 200:
                return json.loads(res["body"])
            last = f"HTTP {res['status']}: {res['body'][:200]}"
            if CHALLENGE_RE.search(res["body"] or ""):
                raise ChallengeDetected(f"{path}: {last}")
            await asyncio.sleep(3 * (attempt + 1))
        raise RuntimeError(f"{path} failed: {last}")

    async def showtimes(self, venue, date: str) -> dict:
        chain = venue.chain_code or ""
        return await self.napi(
            f"/napi/theaterMovieShowtimes/{venue.tid}?chainCode={chain}&startDate={date}"
            f"&isdesktop=true&partnerRestrictedTicketing=", venue)

    async def calendar(self, venue, start: str) -> dict:
        return await self.napi(f"/napi/theaterCalendar/{venue.tid.lower()}?startdate={start}", venue)

    async def nearby_theaters(self, zip_code: str, limit: int = 40) -> dict:
        return await self.napi(f"/napi/nearbyTheaters?limit={limit}&zipCode={zip_code}")

    # ------------------------------------------------------------ ticketing
    async def _on_response(self, resp) -> None:
        url = resp.url
        if SEATMAP_API_RE.search(url):
            self._seatmap_status = resp.status
        if self.opts.capture_dir and "/checkoutapi/" in url:
            try:
                body = await resp.text()
            except PlaywrightError:
                return
            self._capture_seq += 1
            name = re.sub(r"[^A-Za-z0-9]+", "-", url.split("/checkoutapi/", 1)[1].split("?")[0])[:80]
            d = Path(self.opts.capture_dir)
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{self._capture_tag}-{self._capture_seq:03d}-{resp.status}-{name}.txt").write_text(
                f"{resp.request.method} {url}\n\n{body}", encoding="utf-8")

    async def _state(self) -> dict:
        try:
            return await self.page.evaluate(PAGE_STATE_JS)
        except PlaywrightError:
            return {"html": "", "text": "", "url": ""}

    async def _wait_seat_map(self) -> tuple[str, int | None, int | None]:
        loop = asyncio.get_running_loop()
        end = loop.time() + self.opts.load_timeout
        while loop.time() < end:
            st = await self._state()
            m = SEAT_COUNT_RE.search(st["html"]) or SEAT_COUNT_RE.search(st["text"])
            if m:
                return "ok", int(m.group(1)), int(m.group(2))
            if CHALLENGE_RE.search(st["text"]):
                return "challenge", None, None
            if NOT_FOUND_RE.search(st["text"]) or (self._seatmap_status is not None and self._seatmap_status >= 300):
                return "blocked", None, None
            await asyncio.sleep(1)
        return "timeout", None, None

    async def load_seat_map(self, st: Showtime) -> dict:
        """Open the showtime's seat map. Returns {"ok", "available", "capacity", "attempts", ...}."""
        self._capture_tag = st.key
        self._seatmap_status = None
        attempts = 0
        outcome = "not started"
        try:
            await self.page.goto(st.jump_url, wait_until="domcontentloaded", timeout=60000)
        except PlaywrightError as e:
            outcome = f"navigation error: {e.message.splitlines()[0]}"
        waits = list(self.opts.retry_waits)
        while True:
            attempts += 1
            outcome, avail, cap = await self._wait_seat_map()
            if outcome == "ok":
                return {"ok": True, "available": avail, "capacity": cap, "attempts": attempts,
                        "url": self.page.url}
            if outcome == "challenge":
                raise ChallengeDetected(f"Human-verification page on seat map for {st.title} {st.show_date} {st.start}")
            if not waits:
                break
            wait = waits.pop(0)
            self.log(f"   seat map {outcome} (attempt {attempts}); reloading in {wait:g}s")
            await asyncio.sleep(wait)
            self._seatmap_status = None
            try:
                await self.page.reload(wait_until="domcontentloaded", timeout=60000)
            except PlaywrightError as e:
                self.log(f"   reload error: {e.message.splitlines()[0]}")
        return {"ok": False, "error": f"seat map {outcome} after {attempts} attempts", "attempts": attempts}

    async def _list_seats(self) -> list[Seat]:
        snap = await self.page.locator("body").aria_snapshot(timeout=15000)
        return parse_seats(snap)

    async def _click(self, locator, what: str) -> None:
        try:
            await locator.click(timeout=2500)
        except PlaywrightError:
            # Something (e.g. the privacy banner) is covering it: send the click to the element directly.
            self.log(f"   normal click on {what} failed; dispatching click event")
            await locator.dispatch_event("click")

    async def _wait_text(self, pred, timeout: float) -> dict | None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            st = await self._state()
            if CHALLENGE_RE.search(st["text"]):
                raise ChallengeDetected("Human-verification page during price check")
            if pred(st):
                return st
            await asyncio.sleep(0.5)
        return None

    async def capture_prices(self, st: Showtime, preferred: list[str]) -> dict:
        """Seat map must already be loaded. Select one seat, press NEXT, read ticket-type prices, stop."""
        seats = await self._list_seats()
        if not seats:
            return {"ok": False, "error": "no seat checkboxes found in seat map"}
        seat = choose_seat(seats, preferred)
        if seat is None:
            return {"ok": False, "error": "no available seat to price with"}

        name_re = re.compile(rf"^Seat:\s*{re.escape(seat.seat)}\s+-", re.I)
        seat_loc = self.page.get_by_role(seat.role, name=name_re).first
        await self._click(seat_loc, f"seat {seat.seat}")
        if not await self._wait_text(lambda s: SELECTED_RE.search(s["text"]), 5):
            await seat_loc.dispatch_event("click")
            if not await self._wait_text(lambda s: SELECTED_RE.search(s["text"]), 5):
                return {"ok": False, "error": f"could not select seat {seat.seat}", "seat": seat.seat}

        next_btn = self.page.get_by_role("button", name=re.compile(r"^\s*next\b", re.I)).first
        try:
            await next_btn.wait_for(state="attached", timeout=8000)
        except PlaywrightError:
            return {"ok": False, "error": "NEXT button not found after selecting seat", "seat": seat.seat}
        await self._click(next_btn, "NEXT")

        got = await self._wait_text(
            lambda s: PRICE_RE.search(s["text"]) or NOT_FOUND_RE.search(s["text"]), self.opts.price_timeout)
        if got is None or not PRICE_RE.search(got["text"]):
            # one more look in case only totals are shown
            got = got or await self._state()
            prices = parse_prices(got["text"])
            if not prices:
                why = "ticket-type page showed 'not found'" if got and NOT_FOUND_RE.search(got["text"]) else \
                    "ticket-type prices did not appear"
                return {"ok": False, "error": why, "seat": seat.seat}
        else:
            prices = parse_prices(got["text"])

        text = got["text"]
        result = {
            "ok": True,
            "seat": seat.seat,
            "types": prices,
            "matinee_banner": bool(MATINEE_RE.search(text)),
            "on_ticket_types_route": bool(TICKET_TYPES_ROUTE_RE.search(got.get("url", ""))),
        }
        # Leave the purchase flow right away.
        try:
            await self.page.goto("about:blank")
        except PlaywrightError:
            pass
        return result
