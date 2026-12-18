# Fantasy Copilot

Weekly transfer advice for one Fantasy Premier League team (UCL Fantasy next), shown
in a home-screen web app on an iPhone. The player makes the moves himself in the official app; the
copilot lists them as a checklist ("guided swaps").

## Engine (works today)

`engine/copilot.py` — one file, Python 3.9+, standard library only. Public FPL data, no login.

```
python3 -I engine/copilot.py --team <FPL team ID>          # this week's advice
python3 -I engine/copilot.py --team <ID> --ft 2            # if the free-transfer estimate is off
python3 -I engine/copilot.py --top                         # best players by position
python3 -I engine/copilot.py --backtest 8 15               # model vs what actually happened
```

How it thinks, in brief:

1. **Team strength** from expected goals for and against in every match so far, recent
   matches weighted more, adjusted for home advantage.
2. **Player rates** per 90 minutes: expected goals and assists (FPL's own Opta numbers,
   calibrated to how FPL actually awards goals and assists), bonus, saves, cards, and how
   often he hits the defensive-contribution threshold (10 for defenders, 12 otherwise).
   Small samples are pulled toward what similar-priced players in his position do.
3. **Minutes**: recent minutes weighted most, plus FPL's injury and suspension flags and
   "expected back" dates.
4. **Expected points** per fixture, using FPL's scoring rules from the API, for the next
   five gameweeks.
5. **Transfers**: a beam search over 0 to 5 changes, best XI and captain each week, minus
   4-point hits, the value of keeping banked free transfers, and a small margin per change
   (the search picks the moves whose estimates look best, so their real gain is usually a
   bit lower).
6. **Chips**: every way of giving the remaining chips their own gameweek, played out over a
   longer view (to the chip deadline plus five weeks), together with how many transfers to
   make this week. Banked free transfers survive a Wildcard or Free Hit.

Backtest GW8–15 (players who played): correlation with actual points 0.19–0.37, beating
"last four weeks' form" in 7 of 8 weeks; its top 40 picks averaged 4.6 points vs 4.1.

## App (`app/`)

Static web app, added to the iPhone home screen from Safari. It reads `data/advice.enc.json`:
the engine's JSON, encrypted by `engine/seal.py` (AES-256-CBC + HMAC-SHA256, via openssl).
The phone gets the key once from a setup link (`https://<site>/#k=<key>`); the part after
"#" is never sent to the web server. Wrong key or no key shows a setup screen.

Local test: `python3 -I engine/copilot.py --team <ID> --json app/data/advice.json`, then
serve `app/` (`python3 -m http.server`); with no key stored, the app reads the plain file.

## Publishing (`.github/workflows/advice.yml`)

Every 3 hours (and on pushes to `notes/`, `engine/`, `app/`): run the engine with the team ID
from the `FC_TEAM` secret, encrypt with `FC_KEY`, deploy `app/` plus the ciphertext to GitHub
Pages. The plain advice never leaves the build machine. Before each deadline a news pass
(`engine/SCOUT.md`) writes `notes/latest.json`, which the engine reads with `--notes`.
