"""EPA per play rankings for the props board (Chris, 2026-12-24).

Defenses: EPA allowed per pass play and per run play -> 8 worst of each.
Offenses: EPA per pass play and per run play -> every team ranked 1-32.
Matchups: this week's offenses that face a worst-8 defense, best offense first.

Pass plays = dropbacks (completions, incompletions, sacks, scrambles),
run plays = designed runs; kneels, spikes, 2-pt tries and penalties-only
plays are out. Regular season only. A defense with a known roster change
(props_board.json roster_changes) is ranked on its games since that week.

  python3 systems/props_epa.py SEASON WEEK [--write]   # ranks on weeks < WEEK
  python3 systems/props_epa.py --check                 # EPA vs yards/play test
"""
import csv
import gzip
import json
import os
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
BOARD = os.path.join(ROOT, "data", "props_board.json")
N = 8


def plays(path):
    """yield (week, game, off, def, kind, epa, yards) for every counted snap"""
    with gzip.open(path, "rt") as fh:
        for r in csv.DictReader(fh):
            if r["season_type"] != "REG" or not r["epa"] or r["epa"] == "NA":
                continue
            if "1" in (r["qb_kneel"], r["qb_spike"], r["two_point_attempt"]):
                continue
            kind = "pass" if r["pass"] == "1" else "run" if r["rush"] == "1" else None
            if not kind or not r["posteam"] or not r["defteam"]:
                continue
            yds = float(r["yards_gained"]) if r.get("yards_gained") not in (None, "", "NA") else 0.0
            yield int(r["week"]), r["game_id"], r["posteam"], r["defteam"], kind, float(r["epa"]), yds


def rank(ps, week, since=None, stat=5):
    """per-play averages before `week`: {('def'|'off', kind): {team: value}}"""
    since = since or {}
    acc = defaultdict(lambda: [0, 0.0])
    for p in ps:
        if p[0] >= week:
            continue
        acc[("off", p[4], p[2])][0] += 1; acc[("off", p[4], p[2])][1] += p[stat]
        if p[0] >= since.get(p[3], 0):
            acc[("def", p[4], p[3])][0] += 1; acc[("def", p[4], p[3])][1] += p[stat]
    out = defaultdict(dict)
    for (side, kind, team), (n, s) in acc.items():
        out[(side, kind)][team] = s / n
    return out


def schedule(season, week):
    url = ("https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
           f"?seasontype=2&week={week}&dates={season}")
    import requests
    ev = requests.get(url, timeout=20).json()["events"]
    fix = {"WSH": "WAS", "LAR": "LA"}
    games = []
    for e in ev:
        t = [fix.get(c["team"]["abbreviation"], c["team"]["abbreviation"])
             for c in e["competitions"][0]["competitors"]]
        games.append(t)
    return games


def build(season, week, since):
    import final_check as fc
    ps = list(plays(fc.pbp_path(season)))
    r = rank(ps, week, since)
    worst = {k: sorted(r[("def", k)], key=r[("def", k)].get)[-N:][::-1] for k in ("pass", "run")}
    off_rank = {k: sorted(r[("off", k)], key=r[("off", k)].get, reverse=True) for k in ("pass", "run")}
    matchups = {"pass": [], "run": []}
    for a, b in schedule(season, week):
        for off, de in ((a, b), (b, a)):
            for k in ("pass", "run"):
                if de in worst[k]:
                    matchups[k].append({
                        "offense": off, "off_rank": off_rank[k].index(off) + 1,
                        "off_epa": round(r[("off", k)][off], 3),
                        "defense": de, "def_rank": 32 - sorted(r[("def", k)], key=r[("def", k)].get).index(de),
                        "def_epa": round(r[("def", k)][de], 3)})
    for k in matchups:
        matchups[k].sort(key=lambda m: -(m["off_epa"] + m["def_epa"]))
    return {"through_week": week - 1,
            "worst_defense": {k: [{"team": t, "epa": round(r[("def", k)][t], 3)} for t in worst[k]]
                              for k in worst},
            "offense_rank": {k: [{"team": t, "epa": round(r[("off", k)][t], 3)} for t in off_rank[k]]
                             for k in off_rank},
            "matchups": matchups,
            "basis": "EPA per play (pass = dropbacks incl. sacks/scrambles; run = designed runs)"}


def check():
    """Which ranking better predicts next week's yards per play allowed:
    season-to-date EPA/play or season-to-date yards/play?"""
    import final_check as fc
    from statistics import correlation
    for season in (2025, 2026):
        ps = list(plays(fc.pbp_path(season)))
        last = max(p[0] for p in ps if p[0] <= 18)
        for kind in ("pass", "run"):
            res = {"epa": [0, 0], "yds": [0, 0]}
            xs = {"epa": [], "yds": []}; ys = []
            for wk in range(5, last + 1):
                e, y = rank(ps, wk, stat=5), rank(ps, wk, stat=6)
                nxt = defaultdict(lambda: [0, 0.0])
                for p in ps:
                    if p[0] == wk and p[4] == kind:
                        nxt[p[3]][0] += 1; nxt[p[3]][1] += p[6]
                for t, (n, s) in nxt.items():
                    if t in e[("def", kind)]:
                        xs["epa"].append(e[("def", kind)][t]); xs["yds"].append(y[("def", kind)][t]); ys.append(s / n)
                for nm, rr in (("epa", e), ("yds", y)):
                    w8 = sorted(rr[("def", kind)], key=rr[("def", kind)].get)[-N:]
                    for t in w8:
                        if t in nxt:
                            res[nm][0] += nxt[t][1]; res[nm][1] += nxt[t][0]
            print(f"{season} {kind}: corr with next-week yds/play  EPA {correlation(xs['epa'], ys):.3f}"
                  f"  yds/play {correlation(xs['yds'], ys):.3f} | worst-8 next-week yds/play"
                  f"  EPA list {res['epa'][0]/res['epa'][1]:.2f}  yds list {res['yds'][0]/res['yds'][1]:.2f}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check(); sys.exit()
    season, week = int(sys.argv[1]), int(sys.argv[2])
    board = json.load(open(BOARD))
    since = {t: c["since"] for t, c in board.get("roster_changes", {}).items()}
    out = build(season, week, since)
    for k in ("pass", "run"):
        print(f"\n8 worst {k.upper()} D by EPA/play:", ", ".join(f"{d['team']} {d['epa']:+.2f}" for d in out["worst_defense"][k]))
        print(f"Top 10 {k} offenses:", ", ".join(f"{o['team']} {o['epa']:+.2f}" for o in out["offense_rank"][k][:10]))
        print(f"Week {week} {k} matchups vs worst 8:")
        for m in out["matchups"][k]:
            print(f"  {m['offense']} (#{m['off_rank']} {k} O, {m['off_epa']:+.2f}) vs {m['defense']} "
                  f"(#{m['def_rank']} worst, {m['def_epa']:+.2f})")
    if "--write" in sys.argv:
        board["epa"] = out
        json.dump(board, open(BOARD, "w"), indent=2)
        print("\nwrote props_board.json -> epa")
