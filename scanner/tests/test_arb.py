import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from arb_scanner import find_arbs, split_stakes

HERE = os.path.dirname(os.path.dirname(__file__))

def load():
    with open(os.path.join(HERE, "sample_odds.json")) as f:
        return json.load(f)

def test_stakes_equalise_payout():
    stakes = split_stakes([2.65, 2.60], 100, round_to=0)
    pays = [s * p for s, p in zip(stakes, [2.65, 2.60])]
    assert abs(pays[0] - pays[1]) < 1e-9 and abs(sum(stakes) - 100) < 1e-9

def test_finds_expected_arbs():
    arbs = find_arbs(load(), ["h2h", "spreads", "totals"], round_to=0)
    found = {(a.event, a.market) for a in arbs}
    # Celtics 1.55 (DK) + Heat 2.90 (FD): 1/1.55+1/2.90 = 0.9901 -> arb
    assert ("Miami Heat @ Boston Celtics", "h2h") in found
    # Over 2.05 (FD) + Under 2.02 (DK): 0.9829 -> arb
    assert ("Miami Heat @ Boston Celtics", "totals") in found
    # Spreads 1.91 / 1.95: 1.0364 -> no arb
    assert ("Miami Heat @ Boston Celtics", "spreads") not in found
    # Soccer 3-way: 1/2.30+1/3.60+1/3.70 = 0.9851 -> arb
    soccer = [a for a in arbs if a.sport == "EPL"]
    assert len(soccer) == 1 and len(soccer[0].legs) == 3
    for a in arbs:
        assert a.guaranteed_return() > 100

def test_spread_lines_pair_opposite_points():
    ev = {"home_team": "A", "away_team": "B", "bookmakers": [
        {"key": "x", "markets": [{"key": "spreads", "outcomes": [{"name": "A", "price": 2.2, "point": -3.5}]}]},
        {"key": "y", "markets": [{"key": "spreads", "outcomes": [{"name": "B", "price": 2.2, "point": 3.5},
                                                                  {"name": "B", "price": 5.0, "point": -3.5}]}]}]}
    arbs = find_arbs([ev], ["spreads"])
    assert len(arbs) == 1 and arbs[0].line == "A -3.5"

def test_mixed_2way_3way_h2h_skipped():
    ev = {"home_team": "A", "away_team": "B", "bookmakers": [
        {"key": "x", "markets": [{"key": "h2h", "outcomes": [{"name": "A", "price": 2.5}, {"name": "B", "price": 2.5}]}]},
        {"key": "y", "markets": [{"key": "h2h", "outcomes": [{"name": "A", "price": 2.0}, {"name": "B", "price": 4.0},
                                                              {"name": "Draw", "price": 3.0}]}]}]}
    assert find_arbs([ev], ["h2h"]) == []

def test_exclude_books():
    arbs = find_arbs(load(), ["h2h"], exclude_books={"draftkings"})
    assert all(l.bookmaker != "draftkings" for a in arbs for l in a.legs)

def test_include_books():
    arbs = find_arbs(load(), ["h2h", "totals"], include_books={"fanduel", "draftkings"})
    assert arbs and all(l.bookmaker in {"fanduel", "draftkings"} for a in arbs for l in a.legs)
