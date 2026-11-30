"""Game-day report, 90 minutes before each kickoff, when the inactives come out.

For every game entering that window (inactives posted for both teams, or 60
minutes to kickoff) it writes one card to data/game_day.json and publishes,
so the Props page shows it without anyone at the keyboard:

  inactives  players with a line who are inactive / Out / IR are dropped
  weather    Open-Meteo at the stadium, kickoff to +3 hours; domes and
             retractable roofs (ESPN venue.indoor) don't count. Bad = wind
             15+ mph, rain/snow chance 60%+, or any real snow
  total      the game's over/under (ESPN)
  players    every QB / RB / WR / TE yardage line, plus QB attempts: floor,
             typical (trimmed), ceiling, how many games went over the line

Calls follow the rules Chris and Claude worked out from graded weeks
(Obsidian: ClosingLine/Props Betting Rules):

  yardage OVER   3+ games, typical >= line, over the line in 60%+ of games
                 QB / WR: not in bad weather, not when the total is 40.5 or less
                 TE: not when the total is 40.5 or less (short throws survive weather)
                 RB: team must be favored (underdogs are shown as "watch")
  attempts UNDER the tested rule: favored QB facing a worst-8 pass D, line 3+
                 above starters' trimmed attempts vs those Ds (favorites 16-5)

After each game is final, the actual numbers are filled in. Runs every 10
minutes from launchd; each game is reported once.

  python3 scripts/game_day.py [--no-publish] [--now ISO] [--game EVENT_ID]
"""
import csv
import gzip
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "systems"))
import final_check as fc  # noqa: E402
import grade_props as gp  # noqa: E402
import props_week as pw  # noqa: E402

OUT = os.path.join(ROOT, "data", "game_day.json")
ROSTER_URL = ("https://github.com/nflverse/nflverse-data/releases/download/rosters/"
              "roster_{season}.csv")
METEO = "https://api.open-meteo.com/v1/forecast"
# open-air home stadiums (lat, lon); covered stadiums are skipped via ESPN venue.indoor
OPEN_AIR = {"BUF": (42.774, -78.787), "GB": (44.501, -88.062), "CHI": (41.862, -87.617),
            "CLE": (41.506, -81.699), "PIT": (40.447, -80.016), "NE": (42.091, -71.264),
            "NYG": (40.814, -74.074), "NYJ": (40.814, -74.074), "DEN": (39.744, -105.020),
            "KC": (39.049, -94.484), "CIN": (39.095, -84.516), "BAL": (39.278, -76.623),
            "PHI": (39.901, -75.168), "WAS": (38.908, -76.864), "SEA": (47.595, -122.332),
            "SF": (37.403, -121.970), "TEN": (36.166, -86.771), "JAX": (30.324, -81.637),
            "MIA": (25.958, -80.239), "TB": (27.976, -82.503), "CAR": (35.226, -80.853)}
MARKETS = [("player_pass_yds", "pass_yds"), ("player_pass_attempts", "pass_attempts"),
           ("player_rush_yds", "rush_yds"), ("player_reception_yds", "rec_yds")]
# a game counts toward a player's range when he had this much volume
VOL = {"pass_yds": ("att", 15), "pass_attempts": ("att", 15),
       "rush_yds": ("car", 5), "rec_yds": ("tgt", 2)}
LOW_TOTAL = 40.5
WINDOW, LATE = fc.WINDOW, fc.LATE


def log(msg):
    gp.log(msg)


def trim(v):
    v = sorted(v)
    v = v[1:-1] if len(v) >= 4 else v
    return sum(v) / len(v)


def logs(pbp, week):
    """{(pbp name, team, week): {att, pass_yds, pass_attempts, car, rush_yds, tgt, rec_yds}}"""
    g = defaultdict(lambda: defaultdict(float))
    with gzip.open(pbp, "rt") as fh:
        for p in csv.DictReader(fh):
            if (p["season_type"] != "REG" or int(p["week"]) >= week
                    or p.get("two_point_attempt") == "1"):
                continue
            wk, off = int(p["week"]), p["posteam"]
            if p["pass_attempt"] == "1" and p["sack"] != "1":
                if p["passer_player_name"]:
                    k = g[(p["passer_player_name"], off, wk)]
                    k["att"] += 1; k["pass_attempts"] += 1
                    k["pass_yds"] += float(p["passing_yards"] or 0)
                if p["receiver_player_name"]:
                    k = g[(p["receiver_player_name"], off, wk)]
                    k["tgt"] += 1; k["rec_yds"] += float(p["receiving_yards"] or 0)
            elif (p["rush_attempt"] == "1" and p.get("qb_kneel") != "1"
                  and p["rusher_player_name"]):
                k = g[(p["rusher_player_name"], off, wk)]
                k["car"] += 1; k["rush_yds"] += float(p["rushing_yards"] or 0)
    return g


def positions(season):
    path = os.path.join(fc.CACHE, f"roster_{season}.csv")
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 24 * 3600:
        r = requests.get(ROSTER_URL.format(season=season), timeout=120)
        r.raise_for_status()
        open(path, "wb").write(r.content)
    return {r["full_name"]: r["position"] for r in csv.DictReader(open(path))}


def weather(home, kick, indoor):
    if indoor:
        return {"indoor": True, "bad": False, "text": "indoors"}
    if home not in OPEN_AIR:
        return {"indoor": False, "bad": False, "text": "no forecast for this stadium"}
    lat, lon = OPEN_AIR[home]
    day = kick.strftime("%Y-%m-%d")
    end = (kick + timedelta(hours=4)).strftime("%Y-%m-%d")
    h = requests.get(METEO, params={
        "latitude": lat, "longitude": lon, "timezone": "UTC",
        "hourly": "temperature_2m,wind_speed_10m,wind_gusts_10m,precipitation_probability,snowfall",
        "wind_speed_unit": "mph", "temperature_unit": "fahrenheit",
        "start_date": day, "end_date": end}, timeout=30).json()["hourly"]
    hours = [i for i, t in enumerate(h["time"])
             if kick - timedelta(minutes=59) <= datetime.fromisoformat(t).replace(
                 tzinfo=timezone.utc) <= kick + timedelta(hours=3)]
    pick = lambda k: [h[k][i] for i in hours if h[k][i] is not None]
    temp, wind = min(pick("temperature_2m")), max(pick("wind_speed_10m"))
    gust, rain = max(pick("wind_gusts_10m")), max(pick("precipitation_probability"))
    snow = sum(pick("snowfall"))
    bad = wind >= 15 or rain >= 60 or snow >= 1
    text = (f"{temp:.0f}°F, wind {wind:.0f} mph (gusts {gust:.0f}), "
            f"rain/snow chance {rain:.0f}%" + (f", snow {snow:.1f} cm" if snow else ""))
    return {"indoor": False, "bad": bad, "text": text, "wind": round(wind),
            "rain": rain, "snow": round(snow, 1), "temp": round(temp)}


def scoreboard(season, week):
    r = requests.get(f"{gp.ESPN}/scoreboard", params={
        "dates": season, "seasontype": 2, "week": week}, timeout=30)
    r.raise_for_status()
    out = []
    for ev in r.json().get("events", []):
        c = ev["competitions"][0]
        home = next(x for x in c["competitors"] if x["homeAway"] == "home")
        fix = lambda a: gp.ESPN_TEAM.get(a, a)
        out.append({"id": ev["id"], "name": ev["shortName"],
                    "kick": datetime.fromisoformat(ev["date"].replace("Z", "+00:00")),
                    "state": c["status"]["type"]["state"],
                    "final": c["status"]["type"].get("completed", False),
                    "teams": {fix(x["team"]["abbreviation"]): x["team"]["id"]
                              for x in c["competitors"]},
                    "home": fix(home["team"]["abbreviation"]),
                    "indoor": bool(c.get("venue", {}).get("indoor")),
                    "total": (c.get("odds") or [{}])[0].get("overUnder")})
    return out


def call(stat, pos, row, wx, total, fav, att_line_gap, worst_opp):
    """(call, why). Call is 'OVER' / 'UNDER' / 'watch' / ''."""
    n, typ, line, rate = row["n"], row["typical"], row["line"], row["over_rate"]
    if n < 3:
        return "", "fewer than 3 games"
    if stat == "pass_attempts":
        if worst_opp and att_line_gap is not None and att_line_gap >= 3:
            if fav > 0:
                return "UNDER", "favored vs a worst-8 pass D, line 3+ above typical (tested 16-5)"
            return "watch", "underdog - trailing teams keep throwing"
        return "", ""
    if typ < line or rate < 0.6:
        return "", ""
    low = total is not None and float(total) <= LOW_TOTAL
    if pos == "RB" or stat == "rush_yds":
        if stat == "rush_yds" and fav <= 0:
            return "watch", "underdog - teams that fall behind stop running"
        return "OVER", f"typical {typ:.0f}, over in {row['over']}/{n}"
    if low:
        return "", f"low game total ({total})"
    if wx["bad"] and pos != "TE":
        return "", "bad weather - passing game"
    return "OVER", f"typical {typ:.0f}, over in {row['over']}/{n}"


def build_card(g, season, week, pbp_logs, pos_of, spreads, lists, att_proj):
    out_by_team = fc.inactives(g["id"])
    unavailable = set().union(*[v[0] for v in out_by_team.values()]) if out_by_team else set()
    wx = weather(g["home"], g["kick"], g["indoor"])
    oid, spread = spreads.get(frozenset(g["teams"]), (None, {}))
    odds = {}
    if oid:
        r = requests.get(f"{pw.ODDS}/events/{oid}/odds", params={
            "apiKey": pw.KEY, "regions": "us", "oddsFormat": "american",
            "markets": ",".join(m for m, _ in MARKETS)}, timeout=30)
        odds = r.json() if r.status_code == 200 else {}
    names = sorted({(m["key"], o.get("description", "")) for b in odds.get("bookmakers", [])
                    for m in b["markets"] for o in m["outcomes"]})
    rows, dropped = [], set()
    for mk, stat in MARKETS:
        for _, player in [x for x in names if x[0] == mk]:
            if any(gp.same(u, player) for u in unavailable):
                dropped.add(player); continue
            ln = pw.line(odds, mk, player)
            vol, mn = VOL[stat]
            # a QB traded mid-season keeps his starts for the old team (Brissett,
            # Cousins wk 12); others stay team-only, since short names collide
            # ("J.Williams" is Jameson and Javonte)
            here = {k[0] for k in pbp_logs if k[1] in g["teams"] and gp.same(player, k[0])}
            keys = sorted((k for k in pbp_logs if k[0] in here and pbp_logs[k][vol] >= mn
                           and (k[1] in g["teams"] or stat in ("pass_yds", "pass_attempts"))),
                          key=lambda k: k[2])
            if not ln or not keys:
                continue
            team = keys[-1][1]
            opp = next(t for t in g["teams"] if t != team)
            pos = pos_of.get(player) or {"pass_yds": "QB", "pass_attempts": "QB",
                                         "rush_yds": "RB"}.get(stat, "WR")
            if stat == "rush_yds" and pos == "QB":
                continue                    # QB scramble yards: not something we bet
            v = [pbp_logs[k][stat] for k in keys]
            row = {"player": player, "pos": pos, "team": team, "opp": opp, "stat": stat,
                   "line": ln[0], "over_price": ln[1], "n": len(v),
                   "floor": round(min(v)), "typical": round(trim(v), 1), "ceiling": round(max(v)),
                   "last3": [round(x) for x in v[-3:]], "over": sum(x > ln[0] for x in v),
                   "over_rate": round(sum(x > ln[0] for x in v) / len(v), 2), "actual": None}
            fav = spread.get(team, 0)
            worst = [n for n in ("ours", "eric") if opp in lists[n]]
            gap = ln[0] - min(att_proj[n] for n in worst) if worst else None
            row["call"], row["why"] = call(stat, pos, row, wx, g["total"], fav, gap, bool(worst))
            row["fav_by"] = fav
            rows.append(row)
    order = {"QB": 0, "RB": 1, "WR": 2, "TE": 3}
    rows.sort(key=lambda r: (order.get(r["pos"], 4), r["team"], -r["line"]))
    return {"id": g["id"], "game": g["name"], "kick": g["kick"].isoformat(),
            "spread": spread, "total": g["total"], "weather": wx,
            "out": sorted(dropped), "rows": rows, "graded": False,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}


def grade(card):
    b = gp.box(card["id"])
    for r in card["rows"]:
        vals = b.get((r["team"], r["stat"]), {})
        r["actual"] = next((v for n, v in vals.items() if gp.same(n, r["player"])), None)
    card["graded"] = True


def main(now, only=None):
    board = json.load(open(pw.BOARD))
    season, week = board["season"], board["week"]
    data = json.load(open(OUT)) if os.path.exists(OUT) else {}
    if (data.get("season"), data.get("week")) != (season, week):
        data = {"season": season, "week": week, "games": []}
    have = {c["id"]: c for c in data["games"]}
    changed, setup = False, None
    for g in scoreboard(season, week):
        card = have.get(g["id"])
        if card and not card["graded"] and g["final"]:
            grade(card); changed = True
            log(f"{g['name']}: graded"); continue
        if card or g["state"] != "pre" or (only and g["id"] != only):
            continue
        if not only and now < g["kick"] - WINDOW:
            continue
        posted = fc.inactives(g["id"])
        if not only and not all(posted.get(t, (0, False))[1] for t in g["teams"]) \
                and now < g["kick"] - LATE:
            log(f"{g['name']}: inactives not posted yet"); continue
        if setup is None:
            pbp = fc.pbp_path(season)
            lists = board["defenses"]["pass"]
            qb = {k: v for k, v in pw.pb.load(pbp).items() if k[0] < week}
            att_proj = {}
            for n in ("ours", "eric"):
                att = sorted(v[0] for k, v in qb.items()
                             if v[0] >= pw.pb.MIN_ATT and k[4] in lists[n])
                att_proj[n] = sum(att[1:-1]) / len(att[1:-1])
            setup = (logs(pbp, week), positions(season), pw.odds_events(), lists, att_proj)
        card = build_card(g, season, week, *setup)
        data["games"].append(card); changed = True
        log(f"{g['name']}: {len(card['rows'])} lines, "
            f"{sum(1 for r in card['rows'] if r['call'] in ('OVER', 'UNDER'))} calls, "
            f"weather {card['weather']['text']}")
    if changed:
        data["games"].sort(key=lambda c: c["kick"])
        json.dump(data, open(OUT, "w"), indent=1)
    return changed


def publish():
    def run(*cmd):
        for _ in range(3):            # final_check / the grader may hold the git lock
            p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            if "index.lock" not in p.stderr:
                break
            time.sleep(20)
        log(f"$ {' '.join(cmd[:3])} -> {p.returncode} {p.stderr.strip()[-200:]}")
        return p.returncode == 0
    run("git", "add", "data/game_day.json")
    if not run("git", "commit", "-m", "Game-day report\n\n"
               "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"):
        return
    run("git", "push")
    run("railway", "up", "--detach")


if __name__ == "__main__":
    now = datetime.now(timezone.utc)
    if "--now" in sys.argv:
        now = datetime.fromisoformat(sys.argv[sys.argv.index("--now") + 1])
    only = sys.argv[sys.argv.index("--game") + 1] if "--game" in sys.argv else None
    if main(now, only) and "--no-publish" not in sys.argv:
        publish()
