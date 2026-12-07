#!/usr/bin/env python3
"""Read-only sports arbitrage scanner built on The Odds API (v4).

It pulls odds from many bookmakers, finds markets where backing every
outcome at the best available price across books returns more than the
total stake, and prints how much to put on each side.

It never logs in to a sportsbook and never places a bet.

Usage:
    export ODDS_API_KEY=your_key
    python arb_scanner.py --regions us --markets h2h
    python arb_scanner.py --sample sample_odds.json      # offline, no key needed
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable

API_BASE = "https://api.the-odds-api.com/v4"

# Licensed books The Odds API covers, by state. Pass e.g. --bookmakers PA.
# (Up to 10 books = 1 region of credit cost.) Offshore books like Bovada are left out on purpose.
# NC also has bet365 and Underdog, which The Odds API does not cover for the US.
STATE_BOOKS = {
    "NC": "fanduel,draftkings,betmgm,williamhill_us,fanatics,espnbet",
    "PA": "fanduel,draftkings,betmgm,williamhill_us,betrivers,fanatics,espnbet,betparx",
}


# --------------------------------------------------------------------------
# Odds API client
# --------------------------------------------------------------------------
class OddsAPI:
    def __init__(self, api_key: str, timeout: float = 20):
        import requests  # imported lazily so --sample works without it

        self._requests = requests
        self.api_key = api_key
        self.timeout = timeout
        self.remaining: str | None = None
        self.used: str | None = None

    def _get(self, path: str, **params):
        params["apiKey"] = self.api_key
        r = self._requests.get(f"{API_BASE}{path}", params=params, timeout=self.timeout)
        self.remaining = r.headers.get("x-requests-remaining", self.remaining)
        self.used = r.headers.get("x-requests-used", self.used)
        if r.status_code == 401:
            sys.exit("The Odds API rejected the key (401). Check ODDS_API_KEY.")
        if r.status_code == 429:
            sys.exit("The Odds API rate limit or monthly quota was hit (429).")
        r.raise_for_status()
        return r.json()

    def sports(self) -> list[dict]:
        """In-season sports. Free: does not count against the quota."""
        return self._get("/sports")

    def odds(self, sport: str, regions: str, markets: str, bookmakers: str | None = None) -> list[dict]:
        params = dict(markets=markets, oddsFormat="decimal", dateFormat="iso", includeLinks="true")
        if bookmakers:
            params["bookmakers"] = bookmakers
        else:
            params["regions"] = regions
        return self._get(f"/sports/{sport}/odds", **params)


# --------------------------------------------------------------------------
# Arbitrage maths
# --------------------------------------------------------------------------
@dataclass
class Leg:
    outcome: str
    point: float | None
    price: float  # decimal odds
    bookmaker: str
    bookmaker_title: str
    last_update: str | None
    link: str | None = None


@dataclass
class Arb:
    sport: str
    event: str
    commence_time: str
    market: str
    line: str
    legs: list[Leg]
    implied_sum: float
    stakes: list[float] = field(default_factory=list)

    @property
    def profit_pct(self) -> float:
        return (1 / self.implied_sum - 1) * 100

    def guaranteed_return(self) -> float:
        """Smallest payout across outcomes for the computed stakes."""
        return min(s * l.price for s, l in zip(self.stakes, self.legs))


def split_stakes(prices: list[float], total: float, round_to: float = 0.01) -> list[float]:
    """Stake on each outcome so every outcome pays (almost) the same."""
    inv = [1 / p for p in prices]
    s = sum(inv)
    stakes = [total * i / s for i in inv]
    if round_to:
        stakes = [round(round(x / round_to) * round_to, 2) for x in stakes]
    return stakes


def _line_groups(event: dict, market_key: str) -> dict[str, dict[str, list[Leg]]]:
    """Group every bookmaker's prices for one market into comparable lines.

    Returns {line_label: {outcome_label: [Leg, ...]}}.
    For h2h there is one line. For spreads, a line is the home team's handicap
    (away -3.5 is the same line as home +3.5). For totals, a line is the total.
    """
    home = event.get("home_team")
    groups: dict[str, dict[str, list[Leg]]] = {}
    for bm in event.get("bookmakers", []):
        for mk in bm.get("markets", []):
            if mk.get("key") != market_key:
                continue
            for oc in mk.get("outcomes", []):
                name, point, price = oc.get("name"), oc.get("point"), oc.get("price")
                if not price or price <= 1:
                    continue
                if market_key == "spreads":
                    if point is None:
                        continue
                    home_pt = point if name == home else -point
                    line = f"{home} {home_pt:+g}"
                    label = f"{name} {point:+g}"
                elif market_key == "totals":
                    if point is None:
                        continue
                    line = f"total {point:g}"
                    label = f"{name} {point:g}"
                else:
                    line = "moneyline"
                    label = name
                leg = Leg(
                    outcome=label,
                    point=point,
                    price=float(price),
                    bookmaker=bm.get("key", ""),
                    bookmaker_title=bm.get("title", bm.get("key", "")),
                    last_update=mk.get("last_update") or bm.get("last_update"),
                    link=oc.get("link") or mk.get("link") or bm.get("link"),
                )
                groups.setdefault(line, {}).setdefault(label, []).append(leg)
    return groups


def _expected_outcomes(market_key: str, outcomes: dict[str, list[Leg]]) -> bool:
    """Only treat a line as complete if it has every side of the bet."""
    n = len(outcomes)
    if market_key in ("spreads", "totals"):
        return n == 2
    # h2h: 2-way (most US sports) or 3-way (soccer, with Draw).
    # Every bookmaker that priced the market must agree on the outcome count,
    # otherwise e.g. a book's 2-way price could be mixed with 3-way prices.
    return n >= 2


def _h2h_consistent(event: dict) -> bool:
    counts = {
        len(mk.get("outcomes", []))
        for bm in event.get("bookmakers", [])
        for mk in bm.get("markets", [])
        if mk.get("key") == "h2h"
    }
    return len(counts) <= 1


def find_arbs(
    events: Iterable[dict],
    markets: Iterable[str],
    total_stake: float = 100,
    min_profit_pct: float = 0.0,
    max_profit_pct: float = 15.0,
    round_to: float = 0.01,
    exclude_books: set[str] | None = None,
    include_books: set[str] | None = None,
) -> list[Arb]:
    exclude_books = exclude_books or set()
    arbs: list[Arb] = []
    for ev in events:
        if exclude_books or include_books:
            ev = dict(ev, bookmakers=[b for b in ev.get("bookmakers", [])
                                      if b.get("key") not in exclude_books
                                      and (not include_books or b.get("key") in include_books)])
        for mkey in markets:
            if mkey == "h2h" and not _h2h_consistent(ev):
                continue
            for line, outcomes in _line_groups(ev, mkey).items():
                if not _expected_outcomes(mkey, outcomes):
                    continue
                best = [max(legs, key=lambda l: l.price) for legs in outcomes.values()]
                implied = sum(1 / l.price for l in best)
                if implied >= 1:
                    continue
                arb = Arb(
                    sport=ev.get("sport_title") or ev.get("sport_key", ""),
                    event=f"{ev.get('away_team')} @ {ev.get('home_team')}",
                    commence_time=ev.get("commence_time", ""),
                    market=mkey,
                    line=line,
                    legs=best,
                    implied_sum=implied,
                )
                # Very large "arbs" are almost always a stale or mis-keyed price.
                if not (min_profit_pct <= arb.profit_pct <= max_profit_pct):
                    continue
                arb.stakes = split_stakes([l.price for l in best], total_stake, round_to)
                arbs.append(arb)
    arbs.sort(key=lambda a: a.profit_pct, reverse=True)
    return arbs


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
def _american(dec: float) -> str:
    if dec >= 2:
        return f"+{round((dec - 1) * 100)}"
    return f"{round(-100 / (dec - 1))}"


def _age(ts: str | None) -> str:
    if not ts:
        return "?"
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    secs = max(0, int((datetime.now(timezone.utc) - t).total_seconds()))
    return f"{secs}s" if secs < 120 else f"{secs // 60}m"


def print_arbs(arbs: list[Arb], total_stake: float) -> None:
    if not arbs:
        print("No arbitrage opportunities found.")
        return
    for a in arbs:
        print(f"\n{a.profit_pct:5.2f}%  {a.sport}: {a.event}  ({a.commence_time})")
        print(f"        market: {a.market}  [{a.line}]")
        for leg, stake in zip(a.legs, a.stakes):
            print(
                f"        ${stake:>8.2f} on {leg.outcome:<28} @ {leg.price:<6.3f} ({_american(leg.price):>5})"
                f"  {leg.bookmaker_title:<18} updated {_age(leg.last_update)} ago"
            )
        staked, payout = sum(a.stakes), a.guaranteed_return()
        note = "" if payout > staked else "  (rounding wiped out the edge: use --round 0.01)"
        print(f"        stake ${staked:.2f} -> guaranteed payout ${payout:.2f}, profit ${payout - staked:.2f}{note}")


def write_csv(arbs: list[Arb], path: str) -> None:
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["found_at", "profit_pct", "sport", "event", "commence_time", "market", "line",
                        "outcome", "bookmaker", "decimal_odds", "stake", "last_update"])
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for a in arbs:
            for leg, stake in zip(a.legs, a.stakes):
                w.writerow([now, f"{a.profit_pct:.3f}", a.sport, a.event, a.commence_time, a.market, a.line,
                            leg.outcome, leg.bookmaker, leg.price, stake, leg.last_update])


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Read-only arbitrage scanner (The Odds API). Never places bets.")
    p.add_argument("--sports", default="upcoming",
                   help="'upcoming' (live + next games, all sports; cheapest), 'all' (every in-season sport, "
                        "one call each), or a comma list of sport keys like basketball_nba,americanfootball_nfl")
    p.add_argument("--regions", default="us", help="us, us2, uk, eu, au (comma list). Each region multiplies cost.")
    p.add_argument("--bookmakers", default=None,
                   help="Comma list of bookmaker keys you can actually bet at, or a state code like PA "
                        "(overrides --regions)")
    p.add_argument("--exclude", default="", help="Comma list of bookmaker keys to ignore")
    p.add_argument("--markets", default="h2h", help="h2h,spreads,totals. Each market multiplies cost.")
    p.add_argument("--stake", type=float, default=100, help="Total amount to split across the legs")
    p.add_argument("--round", dest="round_to", type=float, default=1.0,
                   help="Round each stake to this amount (1 = whole dollars, 0.01 = cents)")
    p.add_argument("--min-profit", type=float, default=0.0, help="Minimum profit %% to show")
    p.add_argument("--max-profit", type=float, default=15.0, help="Hide 'arbs' above this %% (usually bad data)")
    p.add_argument("--csv", default=None, help="Append results to this CSV file")
    p.add_argument("--watch", type=int, default=0, help="Re-scan every N seconds (watch the quota!)")
    p.add_argument("--sample", default=None, help="Read odds from a JSON file instead of the API (no key needed)")
    p.add_argument("--save-raw", default=None, help="Also save the raw API response (JSON) to this file")
    p.add_argument("--dry-run", action="store_true", help="Show what would be fetched and the credit cost, then stop")
    return p.parse_args(argv)


def _sport_keys(api: OddsAPI, spec: str) -> list[str]:
    if spec == "all":
        return [s["key"] for s in api.sports() if not s.get("has_outrights")]
    return [s.strip() for s in spec.split(",") if s.strip()]


def load_dotenv(path: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")) -> None:
    """Load KEY=value lines from a .env file next to this script (never committed)."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def scan_once(args) -> list[Arb]:
    markets = [m.strip() for m in args.markets.split(",") if m.strip()]
    exclude = {b.strip() for b in args.exclude.split(",") if b.strip()}
    if args.sample:
        with open(args.sample) as f:
            events = json.load(f)
        print(f"Loaded {len(events)} events from {args.sample}")
    else:
        key = os.environ.get("ODDS_API_KEY")
        if not key:
            sys.exit("Set ODDS_API_KEY (free key at https://the-odds-api.com) or use --sample FILE.")
        api = OddsAPI(key)
        sports = _sport_keys(api, args.sports)
        n_regions = (
            max(1, -(-len(args.bookmakers.split(",")) // 10)) if args.bookmakers else len(args.regions.split(","))
        )
        cost = len(sports) * len(markets) * n_regions
        print(f"Scanning {len(sports)} sport(s) x {len(markets)} market(s) x {n_regions} region(s) "
              f"= ~{cost} credits per scan")
        if args.dry_run:
            print("Sports:", ", ".join(sports))
            return []
        events = []
        for sk in sports:
            try:
                events.extend(api.odds(sk, args.regions, ",".join(markets), args.bookmakers))
            except Exception as e:  # keep scanning other sports; never echo the URL (it holds the key)
                print(f"  ! {sk}: {type(e).__name__}: {str(e).replace(key, '***')}", file=sys.stderr)
        if args.save_raw:
            with open(args.save_raw, "w") as f:
                json.dump(events, f, indent=1)
        books = {b["key"] for e in events for b in e.get("bookmakers", [])}
        print(f"Got {len(events)} events from {len(books)} bookmakers. "
              f"Credits used {api.used}, remaining {api.remaining}.")
        if books:
            print("Bookmakers:", ", ".join(sorted(books)))
    if args.include:
        have = sorted({b["key"] for e in events for b in e.get("bookmakers", [])} & args.include)
        print("Comparing your state's books:", ", ".join(have) or "none returned")
    arbs = find_arbs(events, markets, args.stake, args.min_profit, args.max_profit, args.round_to, exclude,
                     args.include)
    print_arbs(arbs, args.stake)
    if args.csv and arbs:
        write_csv(arbs, args.csv)
    return arbs


def main(argv=None):
    args = parse_args(argv)
    load_dotenv()
    args.include = None
    if args.bookmakers and args.bookmakers.upper() in STATE_BOOKS:
        # Fetch the whole region and filter locally: asking the API for a book list that
        # includes a book with no odds up can come back with no odds at all.
        args.include = set(STATE_BOOKS[args.bookmakers.upper()].split(","))
        args.bookmakers = None
    print("Read-only scanner: it never places bets. Always re-check both prices on the books before betting.")
    while True:
        scan_once(args)
        if not args.watch or args.sample or args.dry_run:
            break
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
