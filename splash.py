"""Splash survivor helper for Chris and Mark's two entries -- served at
/survivor/splash.

The contest (Tambo and Hoop's $150K Bloody Survivor on Splash): pick 2 winners
straight up every week, never the same team twice per entry; one loss is out.
Last entry standing takes the prize; if everyone left dies in the same week, or
several survive the final week, they split it.

So each entry needs 2 picks in each of weeks 14-18 from the teams it has not
used. The plan that gives an entry its best chance to get through all of it is
an assignment problem: maximise the product of the win probabilities. It is
solved exactly here by branch and bound (22 teams, 10 slots -- small).

Win probabilities come from /data/survivor: the de-vigged moneyline where a
book has priced the game (look-ahead lines for later weeks), a power-rating
spread otherwise. Week 18 lines are the shakiest -- teams that have clinched
rest starters -- and the page says so.
"""

import heapq
import json
import math
import os
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

ENTRIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                       "splash_entries.json")


def load_entries():
    return json.load(open(ENTRIES))


def on_slate(g):
    """The Saturday, Sunday and Monday games (Splash takes Saturday picks --
    Entry 2 used SEA on a Saturday in week 15); Thursday and Friday games are
    left out until confirmed."""
    k = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00"))
    if k.tzinfo is None:
        k = k.replace(tzinfo=ZoneInfo("UTC"))
    return k.astimezone(ET).weekday() in (5, 6, 0)


def week_options(weeks, used, first_week):
    """{week: [(team, opp, p), ...]} for slate games not yet started, best
    first. A team on a bye (or playing off the slate) has no row that week."""
    out = {}
    for w in weeks:
        if w["week"] < first_week:
            continue
        rows = []
        for g in w["games"]:
            if g["final"] or g["home_wp"] is None or not on_slate(g):
                continue
            for team, opp, p in ((g["home"], g["away"], g["home_wp"]),
                                 (g["away"], g["home"], g["away_wp"])):
                if team not in used:
                    rows.append((team, opp, p))
        out[w["week"]] = sorted(rows, key=lambda r: -r[2])
    return out


def best_paths(options, per_week=2, k=1):
    """The k most likely ways to get through every week in `options`: per_week
    winners a week, no team twice. Returns [(prob, {week: [(team, opp, p)]})].

    Branch and bound on log-probability. The bound for the weeks still to fill
    is each week's best pair among the teams still unused, ignoring that two
    weeks might want the same team -- never below the truth, so nothing
    better is ever cut."""
    weeks = sorted(options)
    if not weeks:
        return [(1.0, {})]
    pairs = {}
    for w in weeks:
        rows = options[w]
        ps = []
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i], rows[j]
                if a[1] == b[0]:          # both sides of one game: one must lose
                    continue
                ps.append((math.log(a[2]) + math.log(b[2]), a, b))
        pairs[w] = sorted(ps, key=lambda x: -x[0])

    def bound(i, used):
        tot = 0.0
        for w in weeks[i:]:
            for lp, a, b in pairs[w]:
                if a[0] not in used and b[0] not in used:
                    tot += lp
                    break
            else:
                return -math.inf
        return tot

    top = []                                # min-heap of (logp, n, path)
    n = [0]

    def go(i, used, lp, path):
        if i == len(weeks):
            n[0] += 1
            item = (lp, n[0], dict(path))
            if len(top) < k:
                heapq.heappush(top, item)
            elif lp > top[0][0]:
                heapq.heapreplace(top, item)
            return
        floor = top[0][0] if len(top) == k else -math.inf
        if lp + bound(i, used) <= floor:
            return
        w = weeks[i]
        for plp, a, b in pairs[w]:
            if a[0] in used or b[0] in used:
                continue
            if len(top) == k and lp + plp + bound(i + 1, used | {a[0], b[0]}) <= top[0][0]:
                continue
            path[w] = [a, b]
            go(i + 1, used | {a[0], b[0]}, lp + plp, path)
            del path[w]

    go(0, frozenset(), 0.0, {})
    return [(math.exp(lp), path) for lp, _, path in sorted(top, reverse=True)]


def picks_of(path):
    return {(w, t[0]) for w, ts in path.items() for t in ts}


def both_survive(p1, p2):
    """P(both entries get through), the games being independent. Picking
    opposite sides of the same game means one of them must lose."""
    a, b = picks_of(p1), picks_of(p2)
    opp = {(w, t[1]) for w, ts in p1.items() for t in ts}
    if b & opp:
        return 0.0
    prob = {(w, t[0]): t[2] for path in (p1, p2) for w, ts in path.items() for t in ts}
    out = 1.0
    for key in a | b:
        out *= prob[key]
    return out


def plan(survivor, k=60):
    """Everything the page shows: each entry's state, its best path, and the
    pair of paths that gives the best chance at least one entry gets through."""
    cfg = load_entries()
    weeks = survivor["weeks"]
    result = {w["week"]: {} for w in weeks}
    for w in weeks:
        for g in w["games"]:
            if g["final"] and g["home_score"] is not None:
                result[w["week"]][g["home"]] = g["home_score"] > g["away_score"]
                result[w["week"]][g["away"]] = g["away_score"] > g["home_score"]
    first = min((w["week"] for w in weeks
                 if any(not g["final"] for g in w["games"])), default=None)
    entries = []
    for e in cfg["entries"]:
        used = {t for ts in e["picks"].values() for t in ts}
        alive, hist = True, []
        for wk in sorted(e["picks"], key=int):
            res = [result.get(int(wk), {}).get(t) for t in e["picks"][wk]]
            if any(r is False for r in res):
                alive = False
            hist.append({"week": int(wk), "teams": e["picks"][wk], "won": res})
        # a week already picked (made on Splash, games not played) counts as used
        picked_ahead = {int(wk) for wk in e["picks"]}
        opts = week_options(weeks, used, first) if alive and first else {}
        # teams we will not pick against (Mark won't go against his Giants)
        avoid = set(cfg.get("never_against", []))
        opts = {w: [r for r in rs if r[1] not in avoid] for w, rs in opts.items()}
        for wk in picked_ahead:
            opts.pop(wk, None)
        paths = best_paths(opts, k=k) if opts else []
        entries.append({"name": e["name"], "alive": alive, "history": hist,
                        "used": sorted(used),
                        "available": sorted({t for w in weeks for g in w["games"]
                                             for t in (g["home"], g["away"])} - used),
                        "options": opts, "paths": paths})
    # the pair of paths with the best chance that AT LEAST ONE entry survives
    duo = None
    live = [e for e in entries if e["alive"] and e["paths"]]
    if len(live) == 2:
        for p1, a in live[0]["paths"]:
            for p2, b in live[1]["paths"]:
                one = p1 + p2 - both_survive(a, b)
                if duo is None or one > duo[0]:
                    duo = (one, a, b, p1, p2)
    return cfg, entries, duo, first


def report(survivor):
    """JSON for the page."""
    cfg, entries, duo, first = plan(survivor)
    lines = lambda path: [{"week": w, "picks": [{"team": t, "opp": o, "p": round(p, 4)}
                                                for t, o, p in path[w]]}
                          for w in sorted(path)]
    off = [{"week": w["week"], "game": g["away"] + " @ " + g["home"]}
           for w in survivor["weeks"] for g in w["games"]
           if not g["final"] and not on_slate(g)]
    out = {"contest": cfg["contest"], "prize": cfg["prize"], "rules": cfg["rules"],
           "deadline": cfg.get("deadline"), "field": cfg.get("field"),
           "never_against": cfg.get("never_against", []),
           "first_week": first, "as_of": survivor.get("as_of"), "off_slate": off,
           "entries": []}
    for i, e in enumerate(entries):
        best = e["paths"][0] if e["paths"] else None
        chosen = best
        # this week's board for the entry: every unused team with a game, and
        # how much the best path loses if it is forced to use that team now
        board = []
        if best and first in e["options"]:
            for t, o, p in e["options"][first][:12]:
                board.append({"team": t, "opp": o, "p": round(p, 4),
                              "in_plan": t in {x[0] for x in chosen[1][first]}
                              if chosen else False})
        out["entries"].append({
            "name": e["name"], "alive": e["alive"], "history": e["history"],
            "used": e["used"], "available": e["available"],
            "best": {"p": round(best[0], 4), "weeks": lines(best[1])} if best else None,
            "board": board,
            "alt": {"p": round(duo[3 + i], 4), "weeks": lines(duo[1 + i])} if duo else None})
    live = [e for e in entries if e["alive"] and e["paths"]]
    if len(live) == 2:
        a, b = live[0]["paths"][0], live[1]["paths"][0]
        out["at_least_one"] = round(a[0] + b[0] - both_survive(a[1], b[1]), 4)
        out["both"] = round(both_survive(a[1], b[1]), 4)
    out["alt_at_least_one"] = round(duo[0], 4) if duo else None
    return out
