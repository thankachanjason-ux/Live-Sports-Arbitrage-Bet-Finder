# Arbitrage scanner (The Odds API)

A read-only scanner that compares odds across many sportsbooks and flags markets where
betting every outcome at the best available price locks in a profit. It prints the stake
to put on each side. **It never logs in to a sportsbook and never places a bet.**

## Setup

```bash
pip install -r requirements.txt
echo "ODDS_API_KEY=your_key" > .env   # free key: https://the-odds-api.com (.env is gitignored)
```

## Run

```bash
# Try it offline with the bundled sample odds (no key needed)
python arb_scanner.py --sample sample_odds.json --markets h2h,spreads,totals

# Live: next games across all sports, US books, moneylines (1 credit per scan)
python arb_scanner.py

# Pennsylvania-licensed books (FanDuel, DraftKings, BetMGM, Caesars, BetRivers, Fanatics,
# theScore Bet, betPARX), more markets, log to CSV. Or list your own bookmaker keys.
python arb_scanner.py --bookmakers PA \
    --markets h2h,spreads,totals --stake 200 --csv arbs.csv

# See what a scan would cost before spending credits
python arb_scanner.py --sports all --markets h2h,totals --dry-run
```

Each call costs `markets x regions` credits (10 bookmakers count as one region).
`--sports upcoming` is one call; `--sports all` is one call per in-season sport.
The free plan has a monthly credit cap, so be careful with `--watch`.

## Reading the results

- **Profit %** is the guaranteed return on the total stake if every leg is filled at the shown price.
- **updated Xs ago** is how old the bookmaker's price is. Old prices are the main cause of fake arbs.
- Arbs above `--max-profit` (default 15%) are hidden: they are almost always bad data.
- `--round 1` (default) rounds stakes to whole dollars. If rounding wipes out the edge the output says so.

## Caveats

- Prices move. Re-check both prices on the books before betting.
- Books can void obvious pricing errors and limit accounts that arb.
- Only use books that are legal where you are.

## Tests

```bash
pip install pytest && pytest tests
```
