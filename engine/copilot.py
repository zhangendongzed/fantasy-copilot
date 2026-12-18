#!/usr/bin/env python3
"""Fantasy Copilot engine for Fantasy Premier League, v0.

Projects expected points (xP) for every player over the next few gameweeks
from FPL's own public data (xG, xA, minutes, defensive actions, saves,
fixtures, injury flags), then searches transfers for one team and explains
the best moves.

    python3 -I copilot.py --team 123456            advice for one team
    python3 -I copilot.py --team 123456 --ft 2     override free transfers
    python3 -I copilot.py --top                    best players by position
    python3 -I copilot.py --backtest 8 15          test the model on past weeks

Public endpoints only; no login.
"""
import argparse
import datetime as dt
import itertools
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

API = "https://fantasy.premierleague.com/api/"
POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
DC_THRESHOLD = {2: 10, 3: 12, 4: 12}   # defensive actions needed for +2 points
CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free Hit", "bboost": "Bench Boost",
              "3xc": "Triple Captain"}
FIRST_HALF_END = 19                    # first set of chips expires after this gameweek
DECAY = 0.85                           # weight of each later gameweek vs the one before
FT_VALUE = 1.2                         # points a banked free transfer is worth next week
HIT = 4
PLAN_CLOSE = 1.5                       # plans this close (8-week points) are shown side by side
MOVE_MARGIN = 0.4                      # points each change must clear: the search picks moves whose
                                       # estimates look best, so their real gain is usually a bit lower
SGT = dt.timezone(dt.timedelta(hours=8))
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def fetch(path, cache, ttl):
    """GET an FPL endpoint, cached on disk for ttl seconds."""
    os.makedirs(cache, exist_ok=True)
    fn = os.path.join(cache, re.sub(r"[^A-Za-z0-9]+", "_", path.strip("/")) + ".json")
    if os.path.exists(fn) and time.time() - os.path.getmtime(fn) < ttl:
        with open(fn) as fh:
            return json.load(fh)
    req = urllib.request.Request(API + path, headers={"User-Agent": "Mozilla/5.0"})
    err = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
            with open(fn + ".tmp", "w") as fh:
                json.dump(data, fh)
            os.replace(fn + ".tmp", fn)
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RuntimeError("FPL has no data at %s (wrong team ID?)" % path)
            err = e
        except (OSError, ValueError) as e:
            err = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("could not fetch %s: %s" % (path, err))


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def poisson_floor(lam, k):
    """E[floor(X / k)] for X ~ Poisson(lam), e.g. -1 per 2 goals conceded."""
    if lam <= 0:
        return 0.0
    p, total = math.exp(-lam), 0.0
    for n in range(1, 40):
        p *= lam / n
        total += (n // k) * p
    return total


def when(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def sgt(t):
    return t.astimezone(SGT).strftime("%a %Y-%m-%d %H:%M SGT")


def linfit(xs, ys):
    """Least-squares line y = a + b x; flat mean when there is too little data."""
    n = len(xs)
    if n < 5:
        return (sum(ys) / n if n else 0.0), 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx:
        return my, 0.0
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx, b


def money(tenths):
    return "£%.1fm" % (tenths / 10.0)


class Game:
    """Public data for the current FPL season."""

    def __init__(self, cache):
        self.boot = fetch("bootstrap-static/", cache, 1800)
        self.fixtures = fetch("fixtures/", cache, 1800)
        self.events = self.boot["events"]
        self.cur = next((e["id"] for e in self.events if e["is_current"]), 0)
        self.next = next((e["id"] for e in self.events if e["is_next"]), None) or self.cur
        self.deadline = {e["id"]: when(e["deadline_time"]) for e in self.events}
        self.teams = {t["id"]: t for t in self.boot["teams"]}
        self.players = {p["id"]: p for p in self.boot["elements"] if p["element_type"] in POS}
        self.score = self.boot["game_config"]["scoring"]
        done = {e["id"] for e in self.events if e.get("finished") and e.get("data_checked")}
        gws = list(range(1, self.cur + 1))
        with ThreadPoolExecutor(6) as ex:
            pages = list(ex.map(
                lambda g: fetch("event/%d/live/" % g, cache, 10 ** 9 if g in done else 900), gws))
        self.live = dict(zip(gws, pages))
        self.stats, self.fx_of = {}, {}
        for g, page in self.live.items():
            for el in page["elements"]:
                if el["id"] in self.players:
                    self.stats.setdefault(el["id"], {})[g] = el["stats"]
                    self.fx_of.setdefault(el["id"], {})[g] = [x["fixture"] for x in el.get("explain", [])]
        self.team_fx = {}
        for fx in self.fixtures:
            if fx["event"]:
                for t in (fx["team_h"], fx["team_a"]):
                    self.team_fx.setdefault(t, {}).setdefault(fx["event"], []).append(fx)

    def name(self, pid):
        return self.players[pid]["web_name"]

    def club(self, pid):
        return self.teams[self.players[pid]["team"]]["short_name"]


class Model:
    """Expected FPL points for every player in every upcoming gameweek."""

    def __init__(self, game, as_of=None, use_flags=True, notes=None):
        self.g = game
        self.last = as_of - 1 if as_of else game.cur     # last gameweek with results
        self.first = as_of or game.next                   # first gameweek to project
        self.use_flags = use_flags
        # Scout notes from the weekly news research: {player id: {"avail": {gw: 0..1},
        # "minutes": multiplier, "note": text, "source": url}}. They override FPL's flags.
        self.notes = {int(k): v for k, v in (notes or {}).items()}
        self.today = game.deadline.get(self.first, dt.datetime.now(dt.timezone.utc))
        self._teams()
        self._players()

    # Team strength: xG for and against per match, venue-neutral, recent games weigh more.
    def _teams(self):
        g = self.g
        played = [fx for fx in g.fixtures
                  if fx["event"] and fx["event"] <= self.last and fx["finished"]]
        xg = {fx["id"]: {fx["team_h"]: 0.0, fx["team_a"]: 0.0} for fx in played}
        for pid, per_gw in g.stats.items():
            team = g.players[pid]["team"]
            for gw, st in per_gw.items():
                v = num(st.get("expected_goals"))
                if gw > self.last or not v:
                    continue
                fids = [x for x in g.fx_of[pid].get(gw, []) if x in xg and team in xg[x]]
                for fid in fids:
                    xg[fid][team] += v / len(fids)
        hx = sum(xg[fx["id"]][fx["team_h"]] for fx in played)
        ax = sum(xg[fx["id"]][fx["team_a"]] for fx in played)
        self.h = min(1.15, max(1.0, math.sqrt(hx / ax))) if ax else 1.08
        rows = []
        for fx in played:
            w = 0.92 ** (self.last - fx["event"])
            for team, opp, v, gf, ga in (
                    (fx["team_h"], fx["team_a"], self.h, fx["team_h_score"], fx["team_a_score"]),
                    (fx["team_a"], fx["team_h"], 1 / self.h, fx["team_a_score"], fx["team_h_score"])):
                att = (0.8 * xg[fx["id"]][team] + 0.2 * gf) / v
                dfn = (0.8 * xg[fx["id"]][opp] + 0.2 * ga) * v
                rows.append((team, w, att, dfn))
        self.mu = sum(r[2] for r in rows) / len(rows) if rows else 1.35
        acc = {t: [0.0, 0.0, 0.0] for t in g.teams}
        for team, w, att, dfn in rows:
            a = acc[team]
            a[0] += w
            a[1] += w * att
            a[2] += w * dfn
        k = 4.0   # pseudo-matches pulling every team toward average
        self.att = {t: (a[1] + k * self.mu) / (a[0] + k) for t, a in acc.items()}
        self.dfn = {t: (a[2] + k * self.mu) / (a[0] + k) for t, a in acc.items()}

    def lam(self, team, opp, home):
        """Expected goals for team against opp."""
        v = self.h if home else 1 / self.h
        return self.att[team] * self.dfn[opp] / self.mu * v

    # Player rates per 90 minutes, shrunk toward a price-based prior for small samples.
    def _players(self):
        g = self.g
        tg = txg = ta = txa = 0.0
        for per_gw in g.stats.values():
            for gw, st in per_gw.items():
                if gw <= self.last:
                    tg += st["goals_scored"]
                    txg += num(st["expected_goals"])
                    ta += st["assists"]
                    txa += num(st["expected_assists"])
        self.c_goal = tg / txg if txg else 1.0   # FPL goals per unit of xG, league-wide
        self.c_ast = ta / txa if txa else 1.0    # FPL assists per unit of xA (FPL is generous)
        raw = {pid: self._accumulate(pid) for pid in g.players}
        self.prior = {}
        for pos in POS:
            rows = [(g.players[pid]["now_cost"] / 10.0, r) for pid, r in raw.items()
                    if g.players[pid]["element_type"] == pos and r["min"] >= 600]
            pri = {}
            for key in ("xg", "xa", "bonus", "saves", "yc", "rc"):
                pri[key] = linfit([c for c, _ in rows], [r[key] / r["min"] * 90 for _, r in rows])
            n = sum(r["dc_n"] for _, r in rows)
            pri["dc"] = sum(r["dc_hit"] for _, r in rows) / n if n else 0.0
            self.prior[pos] = pri
        self.rate = {pid: self._shrink(pid, r) for pid, r in raw.items()}

    def _join_gw(self, p):
        try:
            jd = dt.datetime.fromisoformat(p.get("team_join_date") or "").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return 1
        return next((e["id"] for e in self.g.events if self.g.deadline[e["id"]] >= jd), 39)

    def _accumulate(self, pid):
        g = self.g
        p = g.players[pid]
        pos, team = p["element_type"], p["team"]
        per_gw = g.stats.get(pid, {})
        r = dict(min=0.0, xg=0.0, xa=0.0, bonus=0.0, saves=0.0, yc=0.0, rc=0.0, dc_hit=0.0, dc_n=0.0)
        hist = []   # minutes per team fixture, one entry per gameweek his club played
        for gw in range(self._join_gw(p), self.last + 1):
            nfx = sum(1 for fx in g.team_fx.get(team, {}).get(gw, []) if fx["finished"])
            if not nfx:
                continue
            st = per_gw.get(gw)
            m = st["minutes"] if st else 0
            hist.append(m / nfx)
            if not m:
                continue
            w = 0.95 ** (self.last - gw)
            r["min"] += w * m
            r["xg"] += w * (0.85 * self.c_goal * num(st["expected_goals"]) + 0.15 * st["goals_scored"])
            r["xa"] += w * (0.85 * self.c_ast * num(st["expected_assists"]) + 0.15 * st["assists"])
            r["bonus"] += w * st["bonus"]
            r["saves"] += w * st["saves"]
            r["yc"] += w * st["yellow_cards"]
            r["rc"] += w * st["red_cards"]
            if pos in DC_THRESHOLD and nfx == 1 and m >= 45:
                r["dc_n"] += w
                r["dc_hit"] += w * (st.get("defensive_contribution", 0) >= DC_THRESHOLD[pos])
        r["hist"] = hist
        return r

    def _shrink(self, pid, r):
        p = self.g.players[pid]
        pos, price = p["element_type"], p["now_cost"] / 10.0
        out = {}
        m0 = 360.0   # pseudo-minutes of prior
        for key in ("xg", "xa", "bonus", "saves", "yc", "rc"):
            a, b = self.prior[pos][key]
            prior90 = max(0.0, a + b * price)
            out[key] = (r[key] + prior90 * m0 / 90.0) / (r["min"] + m0) * 90.0
        out["dc"] = ((r["dc_hit"] + 3.0 * self.prior[pos]["dc"]) / (r["dc_n"] + 3.0)
                     if pos in DC_THRESHOLD else 0.0)
        out.update(self._minutes(p, r["hist"]))
        return out

    def _minutes(self, p, hist):
        """Expected minutes and chances of playing / playing 60+, before injury flags."""
        if not hist:
            return dict(base=5.0, p60=0.03, pplay=0.08, returning=False)
        recent = hist[-6:]
        ws = [0.8 ** (len(recent) - 1 - i) for i in range(len(recent))]

        def mix(fn):
            rec = sum(w * fn(m) for w, m in zip(ws, recent)) / sum(ws)
            return 0.7 * rec + 0.3 * sum(fn(m) for m in hist) / len(hist)

        base, p60, pplay = mix(lambda m: m), mix(lambda m: m >= 60), mix(lambda m: m > 0)
        played = [m for m in hist if m > 0]
        fit = p["status"] == "a" and p["chance_of_playing_next_round"] in (None, 100)
        # A regular starter who missed the last two games and is now fully fit is
        # probably back from injury or a ban, not dropped: use his usual minutes, discounted.
        returning = bool(self.use_flags and fit and len(hist) >= 4 and hist[-1] == 0
                         and hist[-2] == 0 and len(played) >= 0.6 * len(hist)
                         and sum(m >= 60 for m in played) >= 0.7 * len(played))
        if returning:
            base = 0.75 * sum(played) / len(played)
            p60 = 0.7 * sum(m >= 60 for m in played) / len(played)
            pplay = 0.85
        return dict(base=base, p60=p60, pplay=pplay, returning=returning)

    def back_date(self, p):
        """Return date from FPL news such as 'Expected back 27 Dec' or 'Suspended until 3 Jan'."""
        m = re.search(r"(?:expected back|until|back on)\s+(\d{1,2})\s+([A-Za-z]{3})",
                      p.get("news") or "", re.I)
        if not m or m.group(2).lower() not in MONTHS:
            return None
        ref = self.today.date()
        try:
            d = dt.date(ref.year, MONTHS[m.group(2).lower()], int(m.group(1)))
            if d < ref - dt.timedelta(days=60):
                d = dt.date(ref.year + 1, d.month, d.day)
        except ValueError:
            return None
        return d

    def available(self, pid, gw, kickoff):
        """Chance the player is available for a fixture, from FPL's injury and ban flags."""
        if not self.use_flags:
            return 1.0
        scout = self.notes.get(pid, {}).get("avail", {})
        if str(gw) in scout:
            return float(scout[str(gw)])
        p = self.g.players[pid]
        st, ch = p["status"], p["chance_of_playing_next_round"]
        if st == "a" and ch in (None, 100):
            return 1.0
        if st in ("u", "n"):
            return 0.0
        back = self.back_date(p)
        if back:
            return 1.0 if kickoff.date() >= back else 0.0
        c = (ch if ch is not None else (0 if st in ("i", "s") else 50)) / 100.0
        steps = gw - self.first
        if st == "s":
            return c if steps == 0 else 1.0
        return min(1.0, c + 0.25 * steps)

    def fixture_points(self, pid, fx, gw):
        g, sc = self.g, self.g.score
        p, r = g.players[pid], self.rate[pid]
        pos, team = p["element_type"], p["team"]
        home = fx["team_h"] == team
        opp = fx["team_a"] if home else fx["team_h"]
        kickoff = when(fx["kickoff_time"]) if fx.get("kickoff_time") else g.deadline[gw]
        av = self.available(pid, gw, kickoff)
        if av <= 0:
            return 0.0
        scale = float(self.notes.get(pid, {}).get("minutes", 1.0))   # e.g. 0.7 for rotation risk
        mins, p60, pplay = r["base"] * av * scale, r["p60"] * av * scale, r["pplay"] * av * min(1.0, scale)
        v = self.h if home else 1 / self.h
        att_mult = self.dfn[opp] / self.mu * v              # how leaky the opponent is
        lam_against = self.lam(opp, team, not home)
        k = POS[pos]
        pts = pplay * sc["short_play"] + p60 * (sc["long_play"] - sc["short_play"])
        pts += r["xg"] * att_mult * mins / 90 * sc["goals_scored"][k]
        pts += r["xa"] * att_mult * mins / 90 * sc["assists"]
        cs = math.exp(-lam_against)
        pts += sc["clean_sheets"][k] * cs * p60
        pts += sc["goals_conceded"][k] * poisson_floor(lam_against, 2) * p60
        if pos == 1:
            saves = r["saves"] * (self.att[opp] / self.mu / v) * mins / 90
            pts += sc["saves"] * poisson_floor(saves, 3)
        if pos in DC_THRESHOLD:
            pts += sc["defensive_contribution"][k] * r["dc"] * p60
        bonus_mult = att_mult if pos >= 3 else cs / math.exp(-self.dfn[team])
        pts += r["bonus"] * math.sqrt(bonus_mult) * mins / 90
        pts += (sc["yellow_cards"] * r["yc"] + sc["red_cards"] * r["rc"]) * mins / 90
        return pts

    def project(self, horizon):
        g = self.g
        gws = [gw for gw in range(self.first, self.first + horizon) if gw <= 38]
        xp = {}
        for pid, p in g.players.items():
            fxs = g.team_fx.get(p["team"], {})
            xp[pid] = [sum(self.fixture_points(pid, fx, gw) for fx in fxs.get(gw, [])) for gw in gws]
        return gws, xp


class Team:
    """One manager's squad, bank, free transfers and chips, from public data."""

    def __init__(self, game, tid, cache, ft=None):
        g = self.g = game
        self.id = tid
        self.entry = fetch("entry/%d/" % tid, cache, 300)
        self.hist = fetch("entry/%d/history/" % tid, cache, 300)
        self.transfers = fetch("entry/%d/transfers/" % tid, cache, 300)
        picks = fetch("entry/%d/event/%d/picks/" % (tid, g.cur), cache, 300)
        base = picks
        if picks.get("active_chip") == "freehit" and g.cur > 1:   # Free Hit squads revert
            base = fetch("entry/%d/event/%d/picks/" % (tid, g.cur - 1), cache, 300)
        self.squad = [x["element"] for x in base["picks"]]
        self.bank = base["entry_history"]["bank"]
        self.value = base["entry_history"]["value"]
        # transfers already made for the coming gameweek
        self.pending = sorted([t for t in self.transfers if t["event"] == g.next], key=lambda t: t["time"])
        for t in self.pending:
            if t["element_out"] in self.squad:
                self.squad[self.squad.index(t["element_out"])] = t["element_in"]
                self.bank += t["element_out_cost"] - t["element_in_cost"]
        # purchase prices decide selling prices (FPL keeps half of any rise)
        self.purchase = {}
        for t in sorted(self.transfers, key=lambda t: t["time"]):
            self.purchase[t["element_in"]] = t["element_in_cost"]
        start = self.entry.get("started_event") or 1
        for pid in self.squad:
            if pid in self.purchase:
                continue
            p = g.players[pid]
            if start <= 1:
                self.purchase[pid] = p["now_cost"] - p["cost_change_start"]
            else:
                es = fetch("element-summary/%d/" % pid, cache, 3600)
                row = next((h for h in es["history"] if h["round"] >= start), None)
                self.purchase[pid] = row["value"] if row else p["now_cost"]
        # free transfers: +1 a week, banked up to 5, kept through Wildcard and Free Hit
        chips = {c["event"]: c["name"] for c in self.hist.get("chips", [])}
        made = {h["event"]: h["event_transfers"] for h in self.hist.get("current", [])}
        free = 0
        for gw in range(start, g.next):
            if gw == start:
                free = 1
                continue
            if chips.get(gw) not in ("wildcard", "freehit"):
                free = max(0, free - made.get(gw, 0))
            free = min(5, free + 1)
        self.ft_estimated = ft is None
        self.ft = ft if ft is not None else max(0, free - len(self.pending))
        first_half = g.next <= FIRST_HALF_END
        self.chip_deadline_gw = FIRST_HALF_END if first_half else 38
        lo = 1 if first_half else FIRST_HALF_END + 1
        used = {c["name"] for c in self.hist.get("chips", []) if lo <= c["event"] <= self.chip_deadline_gw}
        self.chips_left = [c for c in CHIP_NAMES if c not in used]

    def selling(self, pid):
        now = self.g.players[pid]["now_cost"]
        buy = self.purchase.get(pid, now)
        return now if now <= buy else buy + (now - buy) // 2


class Advisor:
    """Searches transfers, lineup, captain and chips for one team."""

    def __init__(self, game, model, team, horizon=5):
        self.g, self.m, self.t = game, model, team
        self.gws, self.xp = model.project(horizon)
        self.w = [DECAY ** i for i in range(len(self.gws))]
        self.pos = {pid: p["element_type"] for pid, p in game.players.items()}
        self.club = {pid: p["team"] for pid, p in game.players.items()}
        self.cost = {pid: p["now_cost"] for pid, p in game.players.items()}
        self.hs = {pid: sum(w * x for w, x in zip(self.w, row)) for pid, row in self.xp.items()}

    def lineup(self, squad, i):
        """Best legal XI for gameweek index i, then bench (keeper first)."""
        by = {1: [], 2: [], 3: [], 4: []}
        for pid in squad:
            by[self.pos[pid]].append(pid)
        for k in by:
            by[k].sort(key=lambda pid: -self.xp[pid][i])
        xi = by[1][:1] + by[2][:3] + by[3][:2] + by[4][:1]
        rest = sorted(by[2][3:] + by[3][2:] + by[4][1:], key=lambda pid: -self.xp[pid][i])
        return xi + rest[:4], by[1][1:] + rest[4:]

    def gw_value(self, squad, i):
        xi, bench = self.lineup(squad, i)
        pts = [self.xp[pid][i] for pid in xi]
        cover = 0.1 * sum(self.xp[pid][i] for pid in bench[1:]) + 0.03 * self.xp[bench[0]][i]
        return sum(pts) + max(pts) + cover      # max(pts): the captain scores double

    def value(self, squad, weights=None):
        weights = weights or self.w
        return sum(w * self.gw_value(squad, i) for i, w in enumerate(weights) if w)

    def _pool(self, exclude, top, by_value):
        pool = [pid for pid, p in self.g.players.items()
                if pid not in exclude and p["status"] not in ("u", "n") and p.get("can_transact", True)]
        cand = {}
        for pos in POS:
            ps = [pid for pid in pool if self.pos[pid] == pos]
            best = sorted(ps, key=lambda pid: -self.hs[pid])[:top]
            value = sorted(ps, key=lambda pid: -self.hs[pid] / self.cost[pid])[:by_value]
            cand[pos] = list(dict.fromkeys(best + value))
        return cand

    def _clubs_ok(self, clubs, outs, ins):
        c = Counter(clubs)
        for o in outs:
            c[self.club[o]] -= 1
        for i in ins:
            c[self.club[i]] += 1
        return all(c[self.club[i]] <= 3 for i in ins)

    def _prune(self, states, beam):
        seen, out = set(), []
        for st in sorted(states, key=lambda st: -st[0]):
            key = frozenset(st[1])
            if key not in seen:
                seen.add(key)
                out.append(st)
            if len(out) == beam:
                break
        return out

    def options(self, max_changes=None, beam=8):
        """Transfer plans with 0 to max_changes changes (beam search), scored after hits."""
        t, ft = self.t, self.t.ft
        if max_changes is None:
            max_changes = min(5, max(2, ft + 1))
        sell0 = {pid: t.selling(pid) for pid in t.squad}
        cand = self._pool(t.squad, 30, 10)
        small = {pos: list(dict.fromkeys(c[:12] + c[30:]))[:16] for pos, c in cand.items()}
        base = self.value(t.squad)
        layers = {0: [(base, list(t.squad), t.bank, (), ())]}
        for n in range(max_changes):
            for v0, squad, bank, outs, ins in layers.get(n, []):
                sell = {p: sell0.get(p, self.cost[p]) for p in squad}
                clubs = Counter(self.club[p] for p in squad)
                movable = [o for o in squad if o not in ins]
                singles = []
                for o in movable:
                    for i in cand[self.pos[o]]:
                        if i in squad or i in outs or self.cost[i] > bank + sell[o]:
                            continue
                        if not self._clubs_ok(clubs, (o,), (i,)):
                            continue
                        new = [i if x == o else x for x in squad]
                        singles.append((self.value(new), new, bank + sell[o] - self.cost[i],
                                        outs + (o,), ins + (i,)))
                layers.setdefault(n + 1, []).extend(singles)
                if n + 2 > max_changes:
                    continue
                # pairs let him downgrade one player to afford a bigger upgrade elsewhere
                sellers = list(dict.fromkeys(st[3][-1] for st in sorted(singles, key=lambda st: -st[0])))[:5]
                for a in range(len(sellers)):
                    for b in range(a + 1, len(sellers)):
                        o1, o2 = sellers[a], sellers[b]
                        budget = bank + sell[o1] + sell[o2]
                        for i1 in small[self.pos[o1]]:
                            if i1 in squad or i1 in outs or self.cost[i1] > budget:
                                continue
                            for i2 in small[self.pos[o2]]:
                                if i2 == i1 or i2 in squad or i2 in outs:
                                    continue
                                if self.cost[i1] + self.cost[i2] > budget:
                                    continue
                                if not self._clubs_ok(clubs, (o1, o2), (i1, i2)):
                                    continue
                                new = [i1 if x == o1 else i2 if x == o2 else x for x in squad]
                                layers.setdefault(n + 2, []).append(
                                    (self.value(new), new, budget - self.cost[i1] - self.cost[i2],
                                     outs + (o1, o2), ins + (i1, i2)))
            for k in (n + 1, n + 2):
                if k in layers:
                    layers[k] = self._prune(layers[k], beam)
        moves = []
        for n, states in layers.items():
            for v, squad, bank, outs, ins in states:
                hits = HIT * max(0, n - ft)
                ft_cost = FT_VALUE * (min(5, ft + 1) - min(5, max(0, ft - n) + 1))
                moves.append(dict(outs=outs, ins=ins, gain=v - base, hits=hits, ft_cost=ft_cost,
                                  score=v - base - hits - ft_cost - MOVE_MARGIN * n, squad=squad, bank=bank))
        moves.sort(key=lambda m: -m["score"])
        return moves

    def climb(self, squad, bank, weights, margin=MOVE_MARGIN):
        """Greedy rebuild with unlimited free transfers (Wildcard / Free Hit)."""
        squad = list(squad)
        sell = {pid: self.t.selling(pid) for pid in squad}
        cand = self._pool((), 30, 10)
        small = {pos: c[:12] + c[30:] for pos, c in cand.items()}   # top 12 plus bargains
        cur = self.value(squad, weights)
        for _ in range(25):
            clubs = Counter(self.club[p] for p in squad)
            best = None
            for o in squad:
                for i in cand[self.pos[o]]:
                    if i in squad or self.cost[i] > bank + sell[o]:
                        continue
                    if not self._clubs_ok(clubs, (o,), (i,)):
                        continue
                    v = self.value([i if x == o else x for x in squad], weights)
                    if v > cur + margin and (best is None or v > best[0]):
                        best = (v, (o,), (i,))
            if best is None:   # stuck: try downgrade-one-upgrade-another pairs
                for a in range(15):
                    for b in range(a + 1, 15):
                        o1, o2 = squad[a], squad[b]
                        budget = bank + sell[o1] + sell[o2]
                        for i1 in small[self.pos[o1]]:
                            for i2 in small[self.pos[o2]]:
                                if i1 == i2 or i1 in squad or i2 in squad:
                                    continue
                                if self.cost[i1] + self.cost[i2] > budget:
                                    continue
                                if not self._clubs_ok(clubs, (o1, o2), (i1, i2)):
                                    continue
                                new = [i1 if x == o1 else i2 if x == o2 else x for x in squad]
                                v = self.value(new, weights)
                                if v > cur + 2 * margin and (best is None or v > best[0]):
                                    best = (v, (o1, o2), (i1, i2))
            if best is None:
                break
            cur, outs, ins = best
            for o, i in zip(outs, ins):
                squad[squad.index(o)] = i
                bank += sell.pop(o) - self.cost[i]
                sell[i] = self.cost[i]
        return squad, bank

    def best_single(self, squad, bank, weights, min_gain=0.5):
        """The one transfer that adds most over the weighted weeks, if it is worth making."""
        if not hasattr(self, "_all"):
            self._all = self._pool((), 30, 10)
        clubs = Counter(self.club[p] for p in squad)
        cur, best = self.value(squad, weights), None
        for o in squad:
            sell = self.t.selling(o)
            for i in self._all[self.pos[o]]:
                if i in squad or self.cost[i] > bank + sell or not self._clubs_ok(clubs, (o,), (i,)):
                    continue
                new = [i if x == o else x for x in squad]
                v = self.value(new, weights)
                if best is None or v > best[0]:
                    best = (v, new, bank + sell - self.cost[i])
        if best and best[0] > cur + min_gain:
            return best[1], best[2]
        return list(squad), bank

    def chip_schedule(self, far, starts):
        """Give each remaining chip its own gameweek (FPL allows one chip per week), trying
        every assignment over a longer horizon (far) and every candidate for this week's normal
        transfers (starts: the best plan for 0, 1, 2... transfers). After this week the squad
        makes one good free transfer a week. A Wildcard or Free Hit this week replaces this
        week's transfers, and banked free transfers survive both chips. Triple Captain adds the
        captain once more. Returns (chip list, this week's normal transfers)."""
        t = self.t
        idx = [i for i, gw in enumerate(far.gws) if gw <= t.chip_deadline_gw]
        chips = list(t.chips_left)
        if not chips or not idx:
            return [], starts[0]
        zero = next(s for s in starts if not s["outs"])
        n = len(far.gws)
        memo = {}

        def once(key, fn):
            if key not in memo:
                memo[key] = fn()
            return memo[key]

        def tail(i):
            return [far.w[j] if j >= i else 0.0 for j in range(n)]

        def only(i):
            return [1.0 if j == i else 0.0 for j in range(n)]

        def simulate(plan, start):
            wc, fh = plan.get("wildcard"), plan.get("freehit")
            if wc == 0 or fh == 0:   # the chip replaces this week's transfers; banked ones survive
                start = zero
            n0 = len(start["outs"])
            cost = start["hits"] + MOVE_MARGIN * n0 + start["ft_cost"]
            if 1 in (wc, fh) and n0:
                # a chip next week keeps the bank, so what counts is the bank two weeks out
                two = lambda used: min(5, min(5, max(0, t.ft - used) + 1) + 1)
                cost += FT_VALUE * (two(0) - two(n0)) - start["ft_cost"]
            squad, bank, total = list(start["squad"]), start["bank"], -cost
            notes = {}
            for i in range(n):
                key = (i, frozenset(squad), bank)
                if wc == i:
                    before = squad
                    squad, bank = once(("wc",) + key, lambda: far.climb(before, bank, tail(i)))
                    notes["wildcard"] = dict(outs=[p for p in before if p not in squad],
                                             ins=[p for p in squad if p not in before], squad=list(squad))
                    total -= MOVE_MARGIN * len(notes["wildcard"]["ins"])
                elif i > 0:
                    squad, bank = once(("ft",) + key, lambda: far.best_single(squad, bank, tail(i)))
                used = squad
                if fh == i:
                    used = once(("fh", i, frozenset(squad), bank), lambda: far.climb(squad, bank, only(i)))[0]
                    notes["freehit"] = dict(outs=[p for p in squad if p not in used],
                                            ins=[p for p in used if p not in squad], squad=list(used))
                    total -= MOVE_MARGIN * len(notes["freehit"]["ins"]) * far.w[i]
                pts = far.gw_value(used, i)
                xi, bench = far.lineup(used, i)
                if plan.get("3xc") == i:
                    cap = max(xi, key=lambda p: far.xp[p][i])
                    pts += far.xp[cap][i]
                    notes["3xc"] = dict(captain=cap, xp=far.xp[cap][i])
                if plan.get("bboost") == i:
                    pts += sum(far.xp[p][i] for p in bench)
                    notes["bboost"] = dict(bench=list(bench))
                total += far.w[i] * pts
            return total, notes, start

        def best_start(plan):
            return max((simulate(plan, s) for s in starts), key=lambda r: r[0])

        ranked = []
        k = min(len(chips), len(idx))
        for chosen in itertools.combinations(chips, k):
            for slots in itertools.permutations(idx, k):
                plan = dict(zip(chosen, slots))
                ranked.append((plan,) + best_start(plan))
        ranked.sort(key=lambda r: -r[1])
        self.chip_ranking = [(round(r[1], 2), {c: far.gws[i] for c, i in r[0].items()}, len(r[3]["outs"]))
                             for r in ranked]
        # the best plan for each different thing to do this week (which chip, if any)
        picks, seen = [], set()
        for plan, total, notes, start in ranked:
            now = next((c for c, i in plan.items() if i == 0), None)
            if now in seen:
                continue
            seen.add(now)
            out = []
            for chip, i in sorted(plan.items(), key=lambda kv: kv[1]):
                gain = total - best_start({c: x for c, x in plan.items() if c != chip})[0]
                out.append(dict(chip=chip, gw=far.gws[i], gain=gain, **notes.get(chip, {})))
            picks.append(dict(total=total, chips=out, start=start))
            if len(picks) == 3:
                break
        return picks

    # ---------- explaining ----------
    def fixtures(self, pid):
        team, bits = self.club[pid], []
        for gw in self.gws:
            fxs = self.g.team_fx.get(team, {}).get(gw, [])
            if not fxs:
                bits.append("—")
            for fx in fxs:
                home = fx["team_h"] == team
                opp = self.g.teams[fx["team_a"] if home else fx["team_h"]]["short_name"]
                bits.append(opp.upper() + "(H)" if home else opp.lower() + "(A)")
        return " ".join(bits)

    def card(self, pid):
        p, r = self.g.players[pid], self.m.rate[pid]
        return dict(id=pid, name=p["web_name"], club=self.g.club(pid), pos=POS[p["element_type"]],
                    price=p["now_cost"] / 10.0, next=round(self.xp[pid][0], 2),
                    horizon=round(sum(self.xp[pid]), 2), fixtures=self.fixtures(pid),
                    minutes=round(r["base"]), xg90=round(r["xg"], 2), xa90=round(r["xa"], 2),
                    news=p["news"], owned=p["selected_by_percent"],
                    scout=self.m.notes.get(pid, {}).get("note", ""))

    def reason_out(self, pid):
        c, bits = self.card(pid), []
        if c["scout"]:
            bits.append("scout: " + c["scout"])
        if c["news"]:
            bits.append(c["news"])
        elif c["minutes"] < 55:
            bits.append("only about %d minutes a game lately" % c["minutes"])
        bits.append("%.1f pts next week, %.1f over %d weeks" % (c["next"], c["horizon"], len(self.gws)))
        bits.append(c["fixtures"])
        return "; ".join(bits)

    def reason_in(self, pid):
        c, bits = self.card(pid), []
        bits.append("%.1f pts next week, %.1f over %d weeks" % (c["next"], c["horizon"], len(self.gws)))
        bits.append(c["fixtures"])
        if c["pos"] in ("MID", "FWD"):
            bits.append("%.2f goals + %.2f assists per 90 (expected)" % (c["xg90"], c["xa90"]))
        bits.append("about %d minutes a game" % c["minutes"])
        if c["news"]:
            bits.append("NOTE: " + c["news"])
        if c["scout"]:
            bits.append("scout: " + c["scout"])
        return "; ".join(bits)

    def week_view(self, best, chips, moves):
        """What to do this week for one plan: moves (or the chip's squad), line-up, captain."""
        t = self.t
        now = next((c for c in chips if c["gw"] == self.gws[0]), None)
        squad = best["squad"]
        if now and now["chip"] in ("wildcard", "freehit"):
            squad = now["squad"]
            gain = self.value(squad) - self.value(t.squad) if now["chip"] == "wildcard" \
                else self.gw_value(squad, 0) - self.gw_value(t.squad, 0)
            best = dict(outs=tuple(now["outs"]), ins=tuple(now["ins"]), gain=gain, hits=0, ft_cost=0.0,
                        score=gain, squad=squad, bank=None, chip=now["chip"])
        xi, bench = self.lineup(squad, 0)
        order = sorted(xi, key=lambda pid: -self.xp[pid][0])
        alts, seen = [], {frozenset(best["ins"])}
        if not best.get("chip"):
            for m in moves:
                if frozenset(m["ins"]) not in seen and len(alts) < 3:
                    seen.add(frozenset(m["ins"]))
                    alts.append(m)
        return dict(best=best, alternatives=alts, squad=squad, xi=xi, bench=bench,
                    captain=order[0], vice=order[1], chips=chips, chip_now=now,
                    triple=bool(now and now["chip"] == "3xc"))

    def advise(self, far=None):
        """This week's moves, line-up and captain, plus the chip plan when a longer view (far)
        is given. When another plan for this week is within PLAN_CLOSE points, it comes back
        too, under "plans", so the player can choose."""
        moves = self.options()
        starts = list({len(m["outs"]): m for m in reversed(moves)}.values())   # best per transfer count
        if not far:
            res = self.week_view(moves[0], [], moves)
            res["plans"] = [dict(res, total=None, behind=0.0)]
            return res
        picks = self.chip_schedule(far, starts)
        if not picks:
            res = self.week_view(moves[0], [], moves)
            res["plans"] = [dict(res, total=None, behind=0.0)]
            return res
        plans = []
        for p in picks:
            if p["total"] < picks[0]["total"] - PLAN_CLOSE:
                break
            v = self.week_view(p["start"], p["chips"], moves)
            v.update(total=p["total"], behind=picks[0]["total"] - p["total"])
            plans.append(v)
        res = dict(plans[0])
        res["plans"] = plans
        return res

def chip_text(g, c):
    if c["chip"] == "3xc":
        return "Triple Captain on %s" % g.name(c["captain"])
    if c["chip"] == "wildcard":
        return "Wildcard (%d changes, e.g. in: %s)" % (len(c["ins"]), ", ".join(g.name(p) for p in c["ins"][:4]))
    if c["chip"] == "freehit":
        return "Free Hit (%d changes for one week)" % len(c["ins"])
    return CHIP_NAMES[c["chip"]]


def move_text(g, m):
    if not m["outs"]:
        return "Save the transfer (no move)"
    pairs = ["%s → %s" % (g.name(o), g.name(i)) for o, i in zip(m["outs"], m["ins"])]
    return ", ".join(pairs)


def report(g, t, adv, a):
    gw, lines = g.next, []
    lines.append("FANTASY COPILOT · %s · team %d · GW%d" % (t.entry["name"], t.id, gw))
    lines.append("Deadline %s" % sgt(g.deadline[gw]))
    lines.append("Bank %s · free transfers %d%s%s" % (
        money(t.bank), t.ft, " (estimated, check the FPL app)" if t.ft_estimated else "",
        " · %d transfer(s) already made this week" % len(t.pending) if t.pending else ""))
    if t.chips_left:
        lines.append("Chips still to use: %s. They expire after GW%d (deadline %s)." % (
            ", ".join(CHIP_NAMES[c] for c in t.chips_left), t.chip_deadline_gw,
            sgt(g.deadline[t.chip_deadline_gw])))
    b = a["best"]
    lines.append("")
    if b.get("chip") == "wildcard":
        lines.append("THIS WEEK: play the WILDCARD. All changes are free and your banked free transfers stay.")
    elif b.get("chip") == "freehit":
        lines.append("THIS WEEK: play the FREE HIT. This squad is for one week only; your team comes back after.")
    lines.append("BEST MOVE: %s" % move_text(g, b))
    if b.get("chip") == "freehit":
        lines.append("  Expected gain %.1f pts this week" % b["gain"])
    else:
        lines.append("  Expected gain %.1f pts over %d weeks%s (score after costs %.1f)" % (
            b["gain"], len(adv.gws), ", minus a %d-point hit" % b["hits"] if b["hits"] else "", b["score"]))
    for o, i in zip(b["outs"], b["ins"]):
        lines.append("  Sell %s (%s, sells for %s): %s" % (g.name(o), g.club(o), money(t.selling(o)), adv.reason_out(o)))
        lines.append("  Buy  %s (%s, %s): %s" % (g.name(i), g.club(i), money(adv.cost[i]), adv.reason_in(i)))
    if a["alternatives"]:
        lines.append("")
        lines.append("Other good options:")
        for m in a["alternatives"]:
            lines.append("  %s · gain %.1f%s · score %.1f" % (
                move_text(g, m), m["gain"], " · -%d hit" % m["hits"] if m["hits"] else "", m["score"]))
    lines.append("")
    lines.append("%s: %s (%.1f pts expected) · vice %s (%.1f)" % (
        "TRIPLE CAPTAIN" if a.get("triple") else "CAPTAIN",
        g.name(a["captain"]), adv.xp[a["captain"]][0], g.name(a["vice"]), adv.xp[a["vice"]][0]))
    xi = sorted(a["xi"], key=lambda pid: (adv.pos[pid], -adv.xp[pid][0]))
    lines.append("Starting XI: " + ", ".join("%s %.1f" % (g.name(p), adv.xp[p][0]) for p in xi))
    lines.append("Bench in order: " + ", ".join("%s %.1f" % (g.name(p), adv.xp[p][0]) for p in a["bench"]))
    if a["chips"]:
        lines.append("")
        lines.append("CHIP PLAN (one chip a week; unused chips expire after GW%d):" % t.chip_deadline_gw)
        for c in a["chips"]:
            lines.append("  GW%d %s, about +%.1f pts" % (c["gw"], chip_text(g, c), c["gain"]))
    for k, p in enumerate(a.get("plans", [])[1:], 2):
        lines.append("")
        lines.append("CLOSE CALL, plan %d (%.1f pts behind over the longer view):" % (k, p["behind"]))
        pb = p["best"]
        what = {"wildcard": "Wildcard now: ", "freehit": "Free Hit now: "}.get(pb.get("chip"), "")
        lines.append("  This week: %s%s%s" % (what, move_text(g, pb), "; TRIPLE CAPTAIN " + g.name(p["captain"]) if p["triple"] else ""))
        lines.append("  Captain %s · vice %s" % (g.name(p["captain"]), g.name(p["vice"])))
        lines.append("  Chips: " + "; ".join("GW%d %s" % (c["gw"], chip_text(g, c)) for c in p["chips"]))
    lines.append("")
    lines.append("YOUR SQUAD (xP next week · next %d weeks · fixtures):" % len(adv.gws))
    for pid in sorted(a["squad"], key=lambda pid: (adv.pos[pid], -adv.hs[pid])):
        c = adv.card(pid)
        lines.append("  %-3s %-14s %-4s %4.1f %5.1f  %s%s" % (
            c["pos"], c["name"], c["club"], c["next"], c["horizon"], c["fixtures"],
            "  ⚠ " + c["news"] if c["news"] else "") + ("  ✎ " + c["scout"] if c["scout"] else ""))
    return "\n".join(lines)


def plan_json(g, t, adv, p):
    b = p["best"]
    order = lambda ps: sorted(ps, key=lambda q: (adv.pos[q], -adv.xp[q][0]))
    chips = []
    for c in p["chips"]:
        row = dict(chip=c["chip"], name=CHIP_NAMES[c["chip"]], gw=c["gw"], gain=round(c["gain"], 1),
                   deadline=g.deadline[c["gw"]].isoformat(), text=chip_text(g, c))
        if "captain" in c:
            row["captain"] = c["captain"]
        if c["chip"] in ("wildcard", "freehit"):
            row["outs"], row["ins"] = list(c["outs"]), list(c["ins"])
        chips.append(row)
    chip_now = b.get("chip") or ("3xc" if p["triple"] else None)
    n = len(b["outs"])
    label = {"wildcard": "Wildcard now", "freehit": "Free Hit now"}.get(b.get("chip")) or \
        ("Triple Captain now" if p["triple"] else "No chip") + \
        (", %d transfer%s" % (n, "" if n == 1 else "s") if n else ", save transfers")
    return dict(
        label=label, chip_now=chip_now, behind=round(p.get("behind") or 0.0, 1),
        week=dict(chip=b.get("chip"), triple_captain=p["triple"], gain=round(b["gain"], 1),
                  hits=b["hits"], score=round(b["score"], 1),
                  moves=[dict(out=o, into=i, sell=t.selling(o) / 10.0, buy=adv.cost[i] / 10.0,
                              why_out=adv.reason_out(o), why_in=adv.reason_in(i))
                         for o, i in zip(b["outs"], b["ins"])]),
        captain=p["captain"], vice=p["vice"], xi=order(p["xi"]), bench=list(p["bench"]),
        chips=chips, squad_after=order(p["squad"]),
        alternatives=[dict(moves=[dict(out=o, into=i) for o, i in zip(m["outs"], m["ins"])],
                           gain=round(m["gain"], 1), hits=m["hits"], score=round(m["score"], 1))
                      for m in p["alternatives"]])


def advice_json(g, t, adv, res):
    """Everything the app shows, in one JSON-ready dict (prices in £m, times in UTC)."""
    plans = res.get("plans") or [res]
    ids = set(t.squad)
    for p in plans:
        ids |= set(p["squad"]) | {i for m in p["alternatives"] for i in m["ins"]}
        ids |= {i for c in p["chips"] for i in c.get("ins", [])}
    order = lambda ps: sorted(ps, key=lambda q: (adv.pos[q], -adv.xp[q][0]))
    out = dict(
        generated=dt.datetime.now(dt.timezone.utc).isoformat(), gameweek=g.next,
        deadline=g.deadline[g.next].isoformat(), horizon=len(adv.gws), gws=adv.gws,
        chip_deadline_gw=t.chip_deadline_gw, chip_deadline=g.deadline[t.chip_deadline_gw].isoformat(),
        team=dict(id=t.id, name=t.entry["name"], bank=t.bank / 10.0, free_transfers=t.ft,
                  ft_estimated=t.ft_estimated, chips_left=[CHIP_NAMES[c] for c in t.chips_left],
                  pending=len(t.pending), points=t.entry.get("summary_overall_points"),
                  rank=t.entry.get("summary_overall_rank")),
        squad_now=order(t.squad), plans=[plan_json(g, t, adv, p) for p in plans],
        players={str(p): adv.card(p) for p in ids})
    out.update(out["plans"][0])   # the top plan also sits at the top level
    return out


def top_players(g, adv, n=8):
    lines = ["BEST PLAYERS, next %d weeks (xP · price · fixtures)" % len(adv.gws)]
    for pos in POS:
        ps = sorted([p for p in g.players if adv.pos[p] == pos], key=lambda p: -adv.hs[p])[:n]
        lines.append(POS[pos] + ":")
        for p in ps:
            c = adv.card(p)
            lines.append("  %-14s %-4s %5.1f  %s  %s%s" % (
                c["name"], c["club"], c["horizon"], money(adv.cost[p]), c["fixtures"],
                "  ⚠ " + c["news"] if c["news"] else ""))
    return "\n".join(lines)


def corr(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / math.sqrt(sxx * syy) if sxx and syy else 0.0


def backtest(g, first, last):
    """Project each past gameweek using only earlier data; compare with what happened."""
    pts = {}
    for gw, page in g.live.items():
        for el in page["elements"]:
            pts.setdefault(el["id"], {})[gw] = el["stats"]
    print("GW   players  corr(model)  corr(last-4 form)  avg pts of top 40: model / form")
    for gw in range(first, last + 1):
        m = Model(g, as_of=gw, use_flags=False)
        _, xp = m.project(1)
        ids = [p for p in g.players if pts.get(p, {}).get(gw, {}).get("minutes", 0) > 0]
        act = {p: pts[p][gw]["total_points"] for p in ids}
        form = {p: sum(pts[p].get(k, {}).get("total_points", 0) for k in range(gw - 4, gw)) / 4.0 for p in ids}
        model_top = sorted(ids, key=lambda p: -xp[p][0])[:40]
        form_top = sorted(ids, key=lambda p: -form[p])[:40]
        print("%-4d %-8d %-12.3f %-18.3f %.2f / %.2f" % (
            gw, len(ids), corr([xp[p][0] for p in ids], [act[p] for p in ids]),
            corr([form[p] for p in ids], [act[p] for p in ids]),
            sum(act[p] for p in model_top) / 40.0, sum(act[p] for p in form_top) / 40.0))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--team", type=int, help="FPL team ID (the number in your Points page link)")
    ap.add_argument("--ft", type=int, help="free transfers available, if you know better than the estimate")
    ap.add_argument("--horizon", type=int, default=5, help="gameweeks to look ahead (default 5)")
    ap.add_argument("--cache", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cache"))
    ap.add_argument("--json", help="also write the advice as JSON to this path")
    ap.add_argument("--top", action="store_true", help="print the best players by position")
    ap.add_argument("--notes", help="scout notes JSON from the weekly news research")
    ap.add_argument("--backtest", nargs=2, type=int, metavar=("FROM", "TO"))
    a = ap.parse_args()
    cache = os.path.abspath(a.cache)
    g = Game(cache)
    if a.backtest:
        backtest(g, *a.backtest)
        return
    notes = {}
    if a.notes:
        with open(a.notes) as fh:
            notes = json.load(fh).get("players", {})
    model = Model(g, notes=notes)
    if a.top and not a.team:
        class Blank:
            squad, bank, ft, chips_left, chip_deadline_gw = [], 0, 1, [], FIRST_HALF_END
        print(top_players(g, Advisor(g, model, Blank(), a.horizon)))
        return
    t = Team(g, a.team, cache, a.ft)
    adv = Advisor(g, model, t, a.horizon)
    # chips are planned over a longer view: to the chip deadline plus a few weeks after it
    far = Advisor(g, model, t, max(a.horizon, t.chip_deadline_gw - g.next + 5)) if t.chips_left else None
    res = adv.advise(far)
    print(report(g, t, adv, res))
    if a.top:
        print()
        print(top_players(g, adv))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(advice_json(g, t, adv, res), fh, indent=1, default=str)


if __name__ == "__main__":
    main()
