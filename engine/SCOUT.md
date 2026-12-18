# Weekly scout pass (news research)

The engine reads numbers. This pass reads the news that numbers miss, and hands the engine
a `notes.json` that overrides its minutes and availability guesses.

## When

Twice per FPL deadline: about 24 hours before (after most press conferences) and about
3 hours before (late fitness news). Deadlines are on the FPL API (`events[].deadline_time`).

## Who to check

1. Every player in the squad.
2. The engine's top 30 transfer targets and top 5 captain options
   (`python3 -I copilot.py --team <ID> --top`).

## What to look for

- Manager press-conference quotes on injuries, illness, fitness and likely line-ups.
- Rotation risk: a midweek European or cup match right before or after the gameweek.
- Suspensions, including players one yellow card away from a ban.
- Penalty-taker or set-piece changes.
- New signings and players returning from long injuries (minutes will be managed).

Good sources: club websites and press conferences, the Premier League's own news, major
outlets (BBC Sport, Sky Sports, The Athletic), FPL's own news field. Skip betting sites.

## Output: `notes.json`

```json
{
  "generated": "2026-12-19T03:00:00Z",
  "gameweek": 16,
  "players": {
    "381": {
      "name": "Saka",
      "avail": {"16": 0.0, "17": 0.5},
      "minutes": 0.8,
      "note": "Arteta says he is not ready for Saturday; may return on Boxing Day.",
      "source": "https://www.arsenal.com/..."
    }
  }
}
```

- `avail` (optional): chance he is available, per gameweek. Overrides FPL's flag.
- `minutes` (optional): multiplier on his usual minutes, e.g. 0.7 for rotation risk.
- `note`: one short sentence a young player can read. Shown next to the player.
- `source`: the link the note came from.

## Rules

- No source, no entry. A guess is worse than leaving FPL's own flag in place.
- Report what was said, not what you hope. If quotes are vague ("we'll see"), say so and
  leave `avail` out.
- Keep it to players whose numbers would change; no padding.
