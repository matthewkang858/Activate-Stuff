"""Orchestrates a run: schedule -> seat maps / prices -> state.json."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from .browser import BrowserOptions, ChallengeDetected, Fandango, Session, pick_type
from .config import Config, Venue
from .schedule import Showtime, parse_showtimes, tracked
from .state import RunState, now


@dataclass
class RunOptions:
    dates: list[str]
    price_mode: str = "every"      # "every": price each showtime; "group": one per price group
    group_seats: bool = False      # in group mode, still load every seat map for seat counts
    workers: int = 1
    delay: float = 3.0             # pause between showtimes (per worker), seconds
    second_pass: bool = True
    max_shows: int | None = None
    refresh: bool = False          # redo showtimes already captured in state.json
    refresh_schedule: bool = False
    block_streak: int = 3          # this many blocked seat maps in a row -> cool down
    cooldown: float = 300.0        # first cool-down (seconds); doubles each time
    max_cooldowns: int = 4         # then stop the run (resume later)


async def fetch_schedules(sess: Session, cfg: Config, venues: list[Venue], ropts: RunOptions,
                          state: RunState, log: Callable[[str], None]) -> None:
    for v in venues:
        try:
            cal = await sess.calendar(v, min(ropts.dates))
            posted = list(cal.get("showtimeDates") or [])
            state.data["calendar"][v.tid] = {"fetched_at": now(), "dates": posted}
        except RuntimeError as e:
            log(f"! calendar for {v.name} failed: {e}")
            posted = []
        for d in ropts.dates:
            if posted and d not in posted:
                log(f"- {v.name} {d}: no showtimes posted on Fandango (last posted {posted[-1]})")
                state.set_schedule(v.tid, d, [])
                continue
            if state.has_schedule(v.tid, d) and not ropts.refresh_schedule:
                continue
            payload = await sess.showtimes(v, d)
            shows = parse_showtimes(payload, v, d, cfg)
            state.set_schedule(v.tid, d, shows)
            prem = tracked(shows)
            log(f"- {v.name} {d}: {len(shows)} showtimes, {len(prem)} premium with a Buy link")
            await asyncio.sleep(1.0)
        state.save()


def _describe(st: Showtime) -> str:
    return f"{st.show_date} {st.start} {st.title} [{st.format_label}]"


def _price_summary(p: dict) -> str:
    a = pick_type(p.get("types", {}), "Adult") or {}
    return f"Adult {a.get('base')} (seat {p.get('seat')}){' matinee' if p.get('matinee_banner') else ''}"


def plan_jobs(shows: list[Showtime], ropts: RunOptions, state: RunState) -> list[list[Showtime]]:
    """Each job is a list of candidate showtimes; the job is done when one of them is priced.
    In "every" mode each showtime is its own job."""
    if ropts.price_mode == "every":
        return [[s] for s in shows if ropts.refresh or not state.price_ok(s.key)]
    groups: "OrderedDict[str, list[Showtime]]" = OrderedDict()
    for s in shows:
        groups.setdefault(s.price_group(), []).append(s)
    jobs = []
    for g in groups.values():
        if ropts.refresh or not any(state.price_ok(s.key) for s in g):
            jobs.append(g[:3])
    return jobs


def seat_only_jobs(shows: list[Showtime], ropts: RunOptions, state: RunState) -> list[list[Showtime]]:
    if ropts.price_mode != "group" or not ropts.group_seats:
        return []
    return [[s] for s in shows if ropts.refresh or not state.seat_ok(s.key)]


async def _do_job(sess: Session, venues: dict[str, Venue], job: list[Showtime], want_price: bool,
                  state: RunState, log: Callable[[str], None], run_started: str = "") -> bool:
    for st in job:
        venue = venues[st.tid]
        if not want_price and state.seat_ok(st.key) and state.result(st.key)["seat"].get("at", "") >= run_started:
            return True  # seat map already loaded earlier in this run (while pricing)
        log(f"  {venue.name}: {_describe(st)}")
        seat = await sess.load_seat_map(st)
        state.set_part(st.key, "seat", seat)
        if not seat["ok"]:
            log(f"   x {seat['error']}")
            state.save()
            continue
        log(f"   seats {seat['available']}/{seat['capacity']}")
        if not want_price:
            state.save()
            return True
        price = await sess.capture_prices(st, venue.preferred_seats(st.title, st.format_label))
        state.set_part(st.key, "price", price)
        state.save()
        if price["ok"]:
            log(f"   {_price_summary(price)}")
            return True
        log(f"   x price: {price['error']}")
    return False


async def run_scrape(cfg: Config, venues: list[Venue], bopts: BrowserOptions, ropts: RunOptions,
                     state: RunState, log: Callable[[str], None] = print, schedule_only: bool = False) -> dict:
    by_tid = {v.tid: v for v in venues}
    run_started = now()
    summary = {"jobs": 0, "done": 0, "failed": [], "stopped": None}
    async with Fandango(bopts) as fd:
        sess = await fd.session()
        log("Fetching schedules ...")
        await fetch_schedules(sess, cfg, venues, ropts, state, log)
        if schedule_only:
            await sess.close()
            return summary

        shows = tracked(state.showtimes(list(by_tid), ropts.dates))
        shows.sort(key=lambda s: ([v.tid for v in venues].index(s.tid), s.show_date, s.start, s.title))
        if ropts.max_shows:
            shows = shows[: ropts.max_shows]
        price_jobs = plan_jobs(shows, ropts, state)
        seat_jobs = seat_only_jobs(shows, ropts, state)
        queue: list[tuple[list[Showtime], bool]] = [(j, True) for j in price_jobs] + [(j, False) for j in seat_jobs]
        summary["jobs"] = len(queue)
        log(f"{len(shows)} premium showtimes in scope; {len(price_jobs)} to price"
            + (f", {len(seat_jobs)} seat-count only" if seat_jobs else "")
            + f" (price mode: {ropts.price_mode}).")

        stop = asyncio.Event()
        failed: list[tuple[list[Showtime], bool]] = []
        counter = {"n": 0}
        health = {"streak": 0, "cooldowns": 0, "until": 0.0}
        loop = asyncio.get_running_loop()

        async def back_off_if_blocked() -> None:
            """After several blocked seat maps in a row, pause everyone instead of pressing on."""
            if health["streak"] < ropts.block_streak:
                if health["until"] > loop.time():
                    await asyncio.sleep(health["until"] - loop.time())
                return
            if health["cooldowns"] >= ropts.max_cooldowns:
                summary["stopped"] = (f"{ropts.block_streak}+ seat maps in a row were blocked even after "
                                      f"{ropts.max_cooldowns} cool-downs; stopping to let Fandango's limits reset")
                log(f"!! STOPPING: {summary['stopped']}")
                stop.set()
                return
            wait = ropts.cooldown * (2 ** health["cooldowns"])
            health["cooldowns"] += 1
            health["streak"] = 0
            health["until"] = loop.time() + wait
            log(f"~~ {ropts.block_streak} blocked in a row: cooling down {wait / 60:.0f} min "
                f"(cool-down {health['cooldowns']}/{ropts.max_cooldowns})")
            await asyncio.sleep(wait)

        async def worker(sess: Session, items: list) -> None:
            while items and not stop.is_set():
                await back_off_if_blocked()
                if stop.is_set():
                    return
                job, want_price = items.pop(0)
                counter["n"] += 1
                log(f"[{counter['n']}/{len(queue)}] {now()[11:]}")
                try:
                    ok = await _do_job(sess, by_tid, job, want_price, state, log, run_started)
                    seat_loaded = any(state.seat_ok(s.key) and state.result(s.key)["seat"].get("at", "") >= run_started
                                      for s in job)
                    if seat_loaded:
                        health["streak"], health["cooldowns"] = 0, 0
                    else:
                        health["streak"] += 1
                except ChallengeDetected as e:
                    summary["stopped"] = str(e)
                    log(f"!! STOPPING: {e}. Fandango asked for human verification; not attempting to bypass it.")
                    stop.set()
                    return
                except Exception as e:  # keep going on unexpected page errors
                    log(f"   x unexpected error: {type(e).__name__}: {e}")
                    ok = False
                if ok:
                    summary["done"] += 1
                else:
                    failed.append((job, want_price))
                if items and not stop.is_set():
                    await asyncio.sleep(ropts.delay)

        async def drain(items: list, first: Session | None) -> None:
            sessions = [first or await fd.session()]
            for _ in range(max(1, ropts.workers) - 1):
                sessions.append(await fd.session())
            await asyncio.gather(*(worker(s, items) for s in sessions))
            for s in sessions:
                await s.close()

        items = list(queue)
        await drain(items, sess)

        if failed and ropts.second_pass and not stop.is_set():
            retry = list(failed)
            failed.clear()
            log(f"Second pass for {len(retry)} showtime(s) that did not load, with a fresh browser session ...")
            counter["n"] = 0
            await asyncio.sleep(max(ropts.delay, 10))
            await drain(retry, None)

        summary["failed"] = [_describe(j[0]) for j, _ in failed]
    state.save()
    return summary
