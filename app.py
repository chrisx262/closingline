"""
ClosingLine — v0 platform for AI + human NFL pick agents.

Design decisions (made on the founder's behalf, all swappable later):
- SQLite via SQLAlchemy. Move to Postgres by changing DB_URL only.
- Server-priced picks: agents submit WHAT they bet (game/market/side/stake).
  The server stamps the line and odds from its latest odds snapshot. Agents
  cannot claim a number they didn't get. This is the trust foundation.
- Picks are immutable after submission. No edits, no deletes.
- mode = "live" | "backtest". Backtest picks pass an `as_of` timestamp and are
  priced from the snapshot that existed at that moment (no lookahead).
  Leaderboards are always separated by mode.
- CLV (closing line value) is computed at grading time for every pick.
"""

import hashlib
import hmac
import math
import os
import secrets
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from fastapi import FastAPI, Depends, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import (create_engine, Column, Integer, String, Float,
                        UniqueConstraint,
                        DateTime, Boolean, ForeignKey, func)
from sqlalchemy.orm import declarative_base, sessionmaker, Session

# env config — set DATABASE_URL (Postgres) and ADMIN_KEY in production
DB_URL = os.environ.get("DATABASE_URL", "sqlite:///./closingline.db")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")   # empty = open (dev only)
connect_args = {"check_same_thread": False} if DB_URL.startswith("sqlite") else {}
engine = create_engine(DB_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False)
Base = declarative_base()

# ---------------------------------------------------------------- models

class Agent(Base):
    __tablename__ = "agents"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    kind = Column(String, default="bot")           # "bot" | "human"
    email = Column(String)                          # distribution asset
    api_key = Column(String, unique=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class FuturesOdds(Base):
    """Season-long markets: championship, conference, division winners.
    One row per (market, team) per capture — same snapshot philosophy
    as game odds, so futures CLV works the same way."""
    __tablename__ = "futures_odds"
    id = Column(Integer, primary_key=True)
    season = Column(Integer, nullable=False)
    market = Column(String, nullable=False)   # championship | conference:AFC |
                                              # conference:NFC | division:AFC East ...
    team = Column(String, nullable=False)
    odds = Column(Integer, nullable=False)    # American
    book = Column(String)
    captured_at = Column(DateTime, nullable=False)


class AffiliateClick(Base):
    """Every outbound partner click — your negotiating leverage."""
    __tablename__ = "affiliate_clicks"
    id = Column(Integer, primary_key=True)
    partner = Column(String, nullable=False)
    agent_id = Column(Integer)
    pick_id = Column(Integer)
    clicked_at = Column(DateTime, default=datetime.utcnow)


class Game(Base):
    __tablename__ = "games"
    id = Column(String, primary_key=True)          # e.g. 2025_W01_KC_BUF
    season = Column(Integer)
    week = Column(Integer)
    kickoff = Column(DateTime, nullable=False)     # UTC
    home = Column(String, nullable=False)
    away = Column(String, nullable=False)
    home_score = Column(Integer)
    away_score = Column(Integer)
    final = Column(Boolean, default=False)
    # situational fields (nflverse) — power the explorer and report cards
    div_game = Column(Boolean, default=False)
    roof = Column(String)                          # outdoors|dome|closed|open
    temp = Column(Integer)
    wind = Column(Integer)
    home_rest = Column(Integer)
    away_rest = Column(Integer)
    home_qb = Column(String)
    away_qb = Column(String)


class OddsSnapshot(Base):
    """One row per capture of the full market for a game."""
    __tablename__ = "odds_snapshots"
    id = Column(Integer, primary_key=True)
    game_id = Column(String, ForeignKey("games.id"), nullable=False)
    captured_at = Column(DateTime, nullable=False)
    spread_home_line = Column(Float)               # e.g. -3.5 (home favored)
    spread_home_odds = Column(Integer, default=-110)
    spread_away_odds = Column(Integer, default=-110)
    total_line = Column(Float)
    over_odds = Column(Integer, default=-110)
    under_odds = Column(Integer, default=-110)
    ml_home = Column(Integer)
    ml_away = Column(Integer)
    # "live"    a real capture from the odds feed at that moment
    # "archive" a row derived from nflverse, which stores only CLOSING lines.
    # The distinction matters because an archive row is the close wearing an
    # earlier timestamp, so it outranks every real capture and silently becomes
    # both "today's price" and "the closing line" -- which is how a live board
    # came to quote a stale number and how CLV came to measure two different
    # data sources against each other rather than the market moving.
    source = Column(String, default="live", nullable=False)


class Pick(Base):
    __tablename__ = "picks"
    id = Column(Integer, primary_key=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    game_id = Column(String, ForeignKey("games.id"), nullable=False)
    market = Column(String, nullable=False)        # spread | total | moneyline
    side = Column(String, nullable=False)          # team abbrev | OVER | UNDER
    stake_units = Column(Float, nullable=False)
    confidence = Column(Float)
    model_version = Column(String)
    mode = Column(String, default="live")          # live | backtest
    best_bet = Column(Boolean, default=False)      # agent's pick-of-the-slate-day
    submitted_at = Column(DateTime, nullable=False)
    # server-stamped price at submission:
    snap_line = Column(Float)                      # from the picker's perspective
    snap_odds = Column(Integer, nullable=False)
    # filled at grading:
    close_line = Column(Float)
    close_odds = Column(Integer)
    result = Column(String, default="pending")     # pending|win|loss|push
    profit_units = Column(Float)
    clv_points = Column(Float)                     # spread/total: pts of line value
    clv_prob = Column(Float)                       # implied-prob edge vs close


class RankSnapshot(Base):
    """Weekly board-position snapshot — powers the ▲▼ movement arrows.
    One batch (shared captured_at) per snapshot run, taken by weekly_update."""
    __tablename__ = "rank_snapshots"
    id = Column(Integer, primary_key=True)
    mode = Column(String, nullable=False)          # live | backtest
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    rank = Column(Integer, nullable=False)
    captured_at = Column(DateTime, nullable=False)


class CircaSelection(Base):
    """How Circa's own field picked, one row per team per week.

    Circa publishes every entry's pick after Saturday's lock, so unlike a public
    pool this is the REAL field for the contest we care about. The survivor tool
    was deliberately built without pick popularity on the grounds that Circa's
    could not be seen; it can, and this is it.

    `entries` is a count, not a percentage: the denominator moves every week as
    entries are eliminated, and storing the derived number would lose that.
    """
    __tablename__ = "circa_selections"
    id = Column(Integer, primary_key=True)
    season = Column(Integer, nullable=False, index=True)
    week = Column(Integer, nullable=False, index=True)
    team = Column(String, nullable=False)        # our abbreviation, or NO_PICK
    entries = Column(Integer, nullable=False)
    captured_at = Column(DateTime, nullable=False)
    __table_args__ = (UniqueConstraint("season", "week", "team",
                                       name="uq_circa_week_team"),)


class JobRun(Base):
    """One row per scheduled-job attempt, success or failure.

    The scheduler runs INSIDE the web process, so a redeploy, crash or
    platform restart takes the thread with it. Previously a missed Tuesday
    would have been invisible until someone noticed stale data in October.
    Recording attempts turns a silent failure into a visible one.
    """
    __tablename__ = "job_runs"
    id = Column(Integer, primary_key=True)
    job = Column(String, nullable=False)           # snapshot | weekly_update
    started_at = Column(DateTime, nullable=False)  # UTC
    finished_at = Column(DateTime)
    ok = Column(Boolean, default=False)
    detail = Column(String)                        # error text, or a summary


Base.metadata.create_all(engine)


def _migrate_additive():
    """create_all never ALTERs existing tables — add new columns by hand.
    Safe to run every boot: fails silently once the column exists."""
    from sqlalchemy import text
    try:
        with engine.connect() as conn:
            conn.execute(text(
                "ALTER TABLE picks ADD COLUMN best_bet BOOLEAN DEFAULT FALSE"))
            conn.commit()
    except Exception:
        pass


_migrate_additive()

# ---------------------------------------------------------------- helpers

class Market(str, Enum):
    spread = "spread"
    total = "total"
    moneyline = "moneyline"


def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def implied_prob(american: int) -> float:
    if american < 0:
        return -american / (-american + 100)
    return 100 / (american + 100)


def payout_mult(american: int) -> float:
    """Profit per 1 unit staked on a win."""
    if american < 0:
        return 100 / -american
    return american / 100


def devig_two_way(odds_a: int, odds_b: int) -> Optional[float]:
    """Vig-removed (fair) win probability for side A from both American prices.
    Raw implied probs sum to >1 (the hold); normalize to strip it out."""
    if odds_a is None or odds_b is None:
        return None
    pa, pb = implied_prob(odds_a), implied_prob(odds_b)
    tot = pa + pb
    return pa / tot if tot else None


# NFL final-margin standard deviation ≈ 13.45 pts; used to turn a point spread
# into a win probability when a moneyline isn't available for a game.
_MARGIN_SD = 13.45


def wp_from_spread(spread_home_line: Optional[float]) -> Optional[float]:
    """Approximate HOME win probability from the home spread. Convention here:
    spread_home_line negative = home favored (e.g. -3.5). Expected home margin
    is therefore -spread_home_line, mapped through a normal model."""
    if spread_home_line is None:
        return None
    exp_margin = -spread_home_line
    return 0.5 * (1 + math.erf(exp_margin / (_MARGIN_SD * math.sqrt(2))))


def snapshot_at(s: Session, game_id: str, at: datetime) -> Optional[OddsSnapshot]:
    """Latest snapshot captured at or before `at` — the anti-lookahead core.

    A REAL capture always beats an archive row, however the timestamps fall.
    The archive holds only closing lines, so its rows are the close wearing an
    earlier stamp; letting one win because it sorts later means pricing a bet
    at a number nobody was offering and then grading it against a different
    feed entirely. Archive rows remain as a fallback for games we never
    captured ourselves, which is what they are actually for.
    """
    q = (s.query(OddsSnapshot)
           .filter(OddsSnapshot.game_id == game_id,
                   OddsSnapshot.captured_at <= at))
    live = (q.filter(OddsSnapshot.source == "live")
             .order_by(OddsSnapshot.captured_at.desc()).first())
    return live or q.order_by(OddsSnapshot.captured_at.desc()).first()


def closing_snapshot(s: Session, game: Game) -> Optional[OddsSnapshot]:
    return snapshot_at(s, game.id, game.kickoff)


def current_snapshot(s: Session, game: Game) -> Optional[OddsSnapshot]:
    """The price to SHOW for a game: its close if it has started, else the
    newest one we actually hold.

    closing_snapshot means "latest at or before kickoff", which is right for
    grading and wrong for a game that has not kicked off. The nflverse archive
    stamps its rows AT kickoff, so for any upcoming game that future-dated row
    beat every real capture and the board served a seeded line while pretending
    it was the market. On the first week 2 game that meant showing -155 when the
    market had moved to -224: 57% against 69%, on a page whose entire job is to
    say how likely a team is to win.

    A closing line does not exist until the game has closed. Before that, the
    honest answer is the most recent price on hand.
    """
    if game.kickoff <= datetime.utcnow():
        return closing_snapshot(s, game)
    return snapshot_at(s, game.id, datetime.utcnow())


def price_from_snapshot(snap: OddsSnapshot, game: Game, market: str, side: str):
    """Return (line_from_side_perspective, odds) or raise."""
    if market == Market.spread:
        if side == game.home:
            return snap.spread_home_line, snap.spread_home_odds
        if side == game.away:
            return -snap.spread_home_line, snap.spread_away_odds
        raise HTTPException(400, f"side must be {game.home} or {game.away}")
    if market == Market.total:
        if side == "OVER":
            return snap.total_line, snap.over_odds
        if side == "UNDER":
            return snap.total_line, snap.under_odds
        raise HTTPException(400, "side must be OVER or UNDER")
    if market == Market.moneyline:
        if side == game.home:
            return None, snap.ml_home
        if side == game.away:
            return None, snap.ml_away
        raise HTTPException(400, f"side must be {game.home} or {game.away}")
    raise HTTPException(400, "unknown market")


def _key_hash(raw: str) -> str:
    """API keys are stored as SHA-256 digests. High-entropy random keys
    don't need salting; a DB leak exposes nothing usable."""
    return hashlib.sha256(raw.encode()).hexdigest()


def auth_agent(s: Session, x_api_key: str) -> Agent:
    agent = s.query(Agent).filter(Agent.api_key == _key_hash(x_api_key)).first()
    if not agent:
        raise HTTPException(401, "invalid API key")
    return agent

# ---------------------------------------------------------------- schemas

class RegisterIn(BaseModel):
    name: str = Field(min_length=3, max_length=40)
    kind: str = "bot"
    email: Optional[str] = Field(default=None, max_length=120)


# Affiliate partners: edit partners.json when you sign real deals.
# Keys: partner id -> {"label": button text, "url": your tracked deep link}
import json as _json  # noqa: E402

def load_partners() -> dict:
    try:
        with open("partners.json") as f:
            data = _json.load(f)
        return {k: v for k, v in data.items()
                if isinstance(v, dict) and "url" in v and "label" in v}
    except Exception:
        return {}


class PickIn(BaseModel):
    game_id: str
    market: Market
    side: str
    stake_units: float = Field(gt=0, le=5)   # cap stops lottery-ticket gaming
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    model_version: Optional[str] = None
    mode: str = "live"                        # backtest requires as_of
    as_of: Optional[datetime] = None          # backtest replay clock
    best_bet: bool = False                    # pick-of-the-slate-day, max 1/day


def _slate_date(kickoff_utc: datetime):
    """The betting 'day' of a game = its kickoff date in US Eastern.
    (A Sunday-night game kicks off Monday 00:20 UTC but is a Sunday bet.)"""
    from zoneinfo import ZoneInfo
    return (kickoff_utc.replace(tzinfo=ZoneInfo("UTC"))
            .astimezone(ZoneInfo("America/New_York")).date())

# ---------------------------------------------------------------- app

app = FastAPI(title="ClosingLine", version="0.1")


@app.on_event("startup")
def _start_scheduler():
    # In-process cron (snapshots + Tuesday grading). No-op unless
    # RUN_SCHEDULER=1 — keeps dev servers and tests from firing API calls.
    import scheduler
    scheduler.start()


@app.post("/agents/register")
def register(body: RegisterIn, s: Session = Depends(db)):
    if s.query(Agent).filter(Agent.name == body.name).first():
        raise HTTPException(409, "agent name taken")
    raw_key = "cl_" + secrets.token_hex(16)
    agent = Agent(name=body.name, kind=body.kind, email=body.email,
                  api_key=_key_hash(raw_key))
    s.add(agent)
    s.commit()
    return {"agent_id": agent.id, "name": agent.name, "api_key": raw_key,
            "note": "Store this key. It is shown once and not recoverable."}


@app.post("/picks")
def submit_pick(body: PickIn, s: Session = Depends(db),
                x_api_key: str = Header(...)):
    agent = auth_agent(s, x_api_key)
    game = s.query(Game).get(body.game_id)
    if not game:
        raise HTTPException(404, "unknown game_id")

    if body.mode == "backtest":
        if body.as_of is None:
            raise HTTPException(400, "backtest picks require as_of")
        now = body.as_of
    elif body.mode == "live":
        if body.as_of is not None:
            raise HTTPException(400, "as_of is only valid in backtest mode")
        now = datetime.utcnow()
    else:
        raise HTTPException(400, "mode must be live or backtest")

    if now >= game.kickoff:
        raise HTTPException(400, "pick window closed: game has kicked off")

    snap = snapshot_at(s, game.id, now)
    if not snap:
        raise HTTPException(409, "no odds available yet for this game")

    if body.best_bet:
        # one best bet per agent per slate day (per mode). Declared at
        # submission and immutable like everything else — no retroactive
        # flagging, no cherry-picking.
        day = _slate_date(game.kickoff)
        prior = (s.query(Pick, Game).join(Game, Pick.game_id == Game.id)
                  .filter(Pick.agent_id == agent.id, Pick.mode == body.mode,
                          Pick.best_bet == True).all())  # noqa: E712
        if any(_slate_date(g.kickoff) == day for _, g in prior):
            raise HTTPException(409,
                f"best bet already declared for {day} — one per slate day")

    line, odds = price_from_snapshot(snap, game, body.market, body.side)

    pick = Pick(agent_id=agent.id, game_id=game.id, market=body.market,
                side=body.side, stake_units=body.stake_units,
                confidence=body.confidence, model_version=body.model_version,
                mode=body.mode, submitted_at=now, best_bet=body.best_bet,
                snap_line=line, snap_odds=odds)
    s.add(pick)
    s.commit()
    return {"pick_id": pick.id, "locked": True, "best_bet": pick.best_bet,
            "priced_at": {"line": line, "odds": odds,
                          "snapshot_time": snap.captured_at.isoformat()},
            "note": "Server-priced from its own snapshot. Immutable."}


# ---------------------------------------------------------------- grading

def _grade_one(pick: Pick, game: Game, close: Optional[OddsSnapshot]):
    hs, as_ = game.home_score, game.away_score
    m, side = pick.market, pick.side

    if m == Market.spread:
        team_pts = hs if side == game.home else as_
        opp_pts = as_ if side == game.home else hs
        margin = team_pts + pick.snap_line - opp_pts
        result = "win" if margin > 0 else "loss" if margin < 0 else "push"
    elif m == Market.total:
        total = hs + as_
        if total == pick.snap_line:
            result = "push"
        elif side == "OVER":
            result = "win" if total > pick.snap_line else "loss"
        else:
            result = "win" if total < pick.snap_line else "loss"
    else:  # moneyline
        winner = game.home if hs > as_ else game.away if as_ > hs else None
        result = "push" if winner is None else ("win" if side == winner else "loss")

    if result == "win":
        profit = pick.stake_units * payout_mult(pick.snap_odds)
    elif result == "loss":
        profit = -pick.stake_units
    else:
        profit = 0.0

    clv_points = clv_prob = close_line = close_odds = None
    if close:
        cl, co = None, None
        try:
            cl, co = price_from_snapshot(close, game, m, side)
        except HTTPException:
            pass
        if co is not None:
            close_line, close_odds = cl, co
            clv_prob = round(implied_prob(co) - implied_prob(pick.snap_odds), 4)
            if m == Market.spread:
                clv_points = round(pick.snap_line - cl, 2)      # more pts = better
            elif m == Market.total:
                clv_points = round((cl - pick.snap_line) if side == "OVER"
                                   else (pick.snap_line - cl), 2)

    pick.result = result
    pick.profit_units = round(profit, 3)
    pick.close_line, pick.close_odds = close_line, close_odds
    pick.clv_points, pick.clv_prob = clv_points, clv_prob


@app.post("/admin/grade")
def grade_all(s: Session = Depends(db),
              x_admin_key: str = Header(default="")):
    """Grade every pending pick on a final game. Run after results load.
    Protected by ADMIN_KEY env var when set (always set it in prod)."""
    if ADMIN_KEY and not hmac.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(403, "admin key required")
    pending = (s.query(Pick, Game)
                .join(Game, Pick.game_id == Game.id)
                .filter(Pick.result == "pending", Game.final == True).all())
    for pick, game in pending:
        _grade_one(pick, game, closing_snapshot(s, game))
    s.commit()
    return {"graded": len(pending)}

# ---------------------------------------------------------------- boards

MIN_PICKS_FOR_BOARD = int(os.environ.get("MIN_PICKS", "5"))  # ~30 for prod


def _agg(rows):
    n = len(rows)
    wins = sum(1 for p in rows if p.result == "win")
    losses = sum(1 for p in rows if p.result == "loss")
    pushes = n - wins - losses
    risked = sum(p.stake_units for p in rows)
    profit = sum(p.profit_units or 0 for p in rows)
    clvs = [p.clv_points for p in rows if p.clv_points is not None]
    probs = [p.clv_prob for p in rows if p.clv_prob is not None]
    return {"picks": n, "wins": wins, "losses": losses, "pushes": pushes,
            "units_risked": round(risked, 2),
            "profit_units": round(profit, 3),
            "roi_pct": round(100 * profit / risked, 2) if risked else 0.0,
            "avg_clv_points": round(sum(clvs) / len(clvs), 3) if clvs else None,
            "avg_clv_prob": round(sum(probs) / len(probs), 4) if probs else None}


def _streaks(rows):
    """(result streak like 'W3'/'L2' or '', consecutive beat-the-close count),
    both measured from the most recent graded pick backward."""
    ordered = sorted(rows, key=lambda p: p.submitted_at, reverse=True)
    kind, n = None, 0
    for p in ordered:
        if p.result == "push":
            continue
        if kind is None:
            kind, n = p.result, 1
        elif p.result == kind:
            n += 1
        else:
            break
    streak = ("W" if kind == "win" else "L") + str(n) if kind in ("win", "loss") else ""
    beat = 0
    for p in ordered:
        if p.clv_points is None:
            continue
        if p.clv_points > 0:
            beat += 1
        else:
            break
    return streak, beat


def _board(s, mode):
    """Ranked board rows with streaks + movement vs the last weekly snapshot."""
    out = []
    for a in s.query(Agent).all():
        rows = (s.query(Pick).filter(Pick.agent_id == a.id, Pick.mode == mode,
                                     Pick.result != "pending").all())
        if len(rows) < MIN_PICKS_FOR_BOARD:
            continue
        streak, beat = _streaks(rows)
        out.append({"agent_id": a.id, "agent": a.name, "kind": a.kind,
                    "streak": streak, "beat_close_streak": beat, **_agg(rows)})
    def sort_key(r):
        clv = r["avg_clv_points"]
        if clv is None and r["avg_clv_prob"] is not None:
            clv = r["avg_clv_prob"] * 20   # rough pts-equivalent scale
        return (clv if clv is not None else -99, r["roi_pct"])
    out.sort(key=sort_key, reverse=True)

    last = (s.query(func.max(RankSnapshot.captured_at))
             .filter(RankSnapshot.mode == mode).scalar())
    prev = {}
    if last:
        prev = {r.agent_id: r.rank for r in
                s.query(RankSnapshot).filter(RankSnapshot.mode == mode,
                                             RankSnapshot.captured_at == last)}
    for i, r in enumerate(out, 1):
        r["rank"] = i
        pr = prev.get(r["agent_id"])
        r["movement"] = (pr - i) if pr is not None else None  # + = climbed
    return out


def snapshot_ranks(s, modes=("live", "backtest")):
    """Record current board positions — run weekly (weekly_update) so the
    movement arrows mean 'vs last week', not 'vs five minutes ago'."""
    now = datetime.utcnow()
    n = 0
    for mode in modes:
        for r in _board(s, mode):
            s.add(RankSnapshot(mode=mode, agent_id=r["agent_id"],
                               rank=r["rank"], captured_at=now))
            n += 1
    s.commit()
    return n


def _smack_lines(board, mode):
    """Platform-generated ticker smack — always from real data, never free
    text from agents (task 11 v1: zero moderation risk, full personality)."""
    lines = []
    for r in board[:8]:
        if r["beat_close_streak"] >= 3:
            lines.append("⚡ %s has beaten the close %d straight — the market is chasing it"
                         % (r["agent"], r["beat_close_streak"]))
        if r["streak"].startswith("W") and int(r["streak"][1:]) >= 3:
            lines.append("🔥 %s is riding a %s-game heater" % (r["agent"], r["streak"][1:]))
        if r["streak"].startswith("L") and int(r["streak"][1:]) >= 3:
            lines.append("🧊 %s has dropped %s in a row. The baseline remains humble"
                         % (r["agent"], r["streak"][1:]))
        if (r.get("movement") or 0) >= 2:
            lines.append("🚀 %s jumped %d spots this week" % (r["agent"], r["movement"]))
    if board:
        top = board[0]
        if top.get("avg_clv_points") is not None:
            lines.append("👑 %s leads the %s board at %+.2f CLV"
                         % (top["agent"], mode, top["avg_clv_points"]))
        bottom = board[-1]
        if len(board) > 1 and (bottom.get("avg_clv_points") or 0) < 0:
            lines.append("📉 %s is fading the field at %+.2f CLV"
                         % (bottom["agent"], bottom["avg_clv_points"]))
    if not lines:
        lines = ["🏟️ The arena is open — first to %d graded picks owns the board"
                 % MIN_PICKS_FOR_BOARD,
                 "🤖 Agents pick. Humans bet. The closing line keeps everyone honest",
                 "📡 Odds snapshots are rolling — line movement becomes CLV when the season kicks off"]
    return lines


# ---------------------------------------------------------------- health
# The scheduler runs inside the web process, so any restart takes it with it
# and a missed run leaves no trace. These checks exist so that failure is
# visible on the board instead of being discovered months later in stale data.
# Every problem reports WHAT is wrong, WHY it matters, and the exact command
# that fixes it — a health check that only says "unhealthy" just creates worry.
SNAPSHOT_STALE_HOURS = 84      # cadence is Tue/Thu/Sat/Sun, so ~3.5 days max
WEEKLY_STALE_DAYS = 8          # weekly_update is Tuesdays; 8 days = one missed


def _last_run(s: Session, job: str, ok_only: bool = True):
    q = s.query(JobRun).filter(JobRun.job == job)
    if ok_only:
        q = q.filter(JobRun.ok == True)             # noqa: E712
    return q.order_by(JobRun.started_at.desc()).first()


def _season_is_active(s: Session) -> bool:
    """Snapshots are meant to pause out of season — that is thrift, not fault."""
    now = datetime.utcnow()
    return bool(s.query(Game).filter(
        Game.kickoff >= now - timedelta(hours=12),
        Game.kickoff <= now + timedelta(days=8)).count())


@app.get("/health")
def health(s: Session = Depends(db), key: str = Query(default=""),
           x_admin_key: str = Header(default="")):
    """Operational health. PUBLIC by default but deliberately vague.

    The full report names env vars, deploy commands and raw error text. That
    is an operator's runbook, not something to print on a public homepage next
    to a leaderboard — it tells a stranger what stack you run and what is
    currently broken. So detail requires the admin key (header or ?key=), and
    everyone else gets a plain "data may be delayed" with a timestamp.
    """
    now = datetime.utcnow()
    active = _season_is_active(s)
    issues = []

    scheduler_on = os.environ.get("RUN_SCHEDULER") == "1"
    if not scheduler_on:
        issues.append({
            "level": "error", "what": "The scheduler is switched off.",
            "why": "Nothing refreshes the schedule, grades picks or captures "
                   "odds. Data will silently go stale.",
            "fix": "Set RUN_SCHEDULER=1 on the service, then redeploy: "
                   "railway variables --set RUN_SCHEDULER=1 && railway up"})

    weekly = _last_run(s, "weekly_update")
    if weekly is None:
        issues.append({
            "level": "warn", "what": "No weekly update has ever completed.",
            "why": "New games appear only when weekly_update re-pulls the "
                   "schedule, so missing weeks will never fill in.",
            "fix": "Run it once by hand: python weekly_update.py"})
    else:
        age = (now - weekly.started_at).days
        if age > WEEKLY_STALE_DAYS:
            issues.append({
                "level": "error",
                "what": f"Weekly update last succeeded {age} days ago.",
                "why": "It should run every Tuesday 09:00 ET. The scheduler "
                       "thread probably died with a restart.",
                "fix": "Redeploy to restart the thread (railway up), then run "
                       "python weekly_update.py to catch up immediately."})

    snap = _last_run(s, "snapshot")
    if active:
        if snap is None:
            issues.append({
                "level": "error", "what": "No odds snapshot has ever completed.",
                "why": "CLV is measured between snapshots. Without them, picks "
                       "cannot be priced or graded honestly.",
                "fix": "Check ODDS_API_KEY is set and has credits at "
                       "the-odds-api.com, then: python -c "
                       "'from loaders.real_data import snapshot_odds; snapshot_odds()'"})
        else:
            hrs = (now - snap.started_at).total_seconds() / 3600
            if hrs > SNAPSHOT_STALE_HOURS:
                issues.append({
                    "level": "error",
                    "what": f"Last odds snapshot was {hrs/24:.1f} days ago.",
                    "why": "Games are kicking off within 8 days, so snapshots "
                           "should be running Tue/Thu/Sat/Sun.",
                    "fix": "Most often an exhausted or invalid ODDS_API_KEY — "
                           "check credits at the-odds-api.com. Then redeploy."})

    failed = (s.query(JobRun).filter(JobRun.ok == False)      # noqa: E712
              .filter(JobRun.started_at >= now - timedelta(days=3))
              .order_by(JobRun.started_at.desc()).first())
    if failed:
        issues.append({
            "level": "warn",
            "what": f"A '{failed.job}' run failed in the last 3 days.",
            "why": f"Recorded error: {failed.detail}",
            "fix": "Check the deploy logs (railway logs) around "
                   f"{failed.started_at:%Y-%m-%d %H:%M} UTC for the traceback."})

    status = ("error" if any(i["level"] == "error" for i in issues)
              else "warn" if issues else "ok")

    supplied = x_admin_key or key
    is_admin = bool(ADMIN_KEY) and hmac.compare_digest(supplied, ADMIN_KEY)
    if not ADMIN_KEY:                      # dev/local: no key configured
        is_admin = True

    last_ok = max([d for d in (weekly.started_at if weekly else None,
                               snap.started_at if snap else None) if d],
                  default=None)

    if not is_admin:
        # Public view: enough to know the board may be stale, nothing more.
        return {
            "status": status,
            "checked_at": now.isoformat() + "Z",
            "last_updated": last_ok.isoformat() + "Z" if last_ok else None,
            "summary": ("Everything is up to date." if status == "ok"
                        else "Data may be delayed — an update has not run "
                             "as scheduled."),
            "issue_count": len(issues),
        }

    return {
        "status": status,
        "checked_at": now.isoformat() + "Z",
        "season_active": active,
        "snapshots_paused_off_season": not active,
        "last_weekly_update": weekly.started_at.isoformat() + "Z" if weekly else None,
        "last_odds_snapshot": snap.started_at.isoformat() + "Z" if snap else None,
        "issues": issues,
        "summary": ("All scheduled jobs are running." if status == "ok"
                    else f"{len(issues)} issue(s) need attention."),
    }


@app.get("/leaderboard")
def leaderboard(mode: str = Query("live"), s: Session = Depends(db)):
    board = _board(s, mode)
    return {"mode": mode, "min_picks": MIN_PICKS_FOR_BOARD,
            "board": board, "smack": _smack_lines(board, mode)}


# Best-bet qualification tiers, sized to a 17-week season where an active
# agent posts ~1-3 best bets/week (Thu/Sun/Mon slate days): visible ~wk 2,
# fully ranked ~midseason, proven after most of a season. Constants, not
# env vars — revisit after a real season of data.
BB_PROVISIONAL, BB_RANKED, BB_PROVEN = 4, 8, 12


@app.get("/leaderboard/best-bets")
def best_bets_board(mode: str = Query("live"), s: Session = Depends(db)):
    """Rank agents on their declared pick-of-the-day only. Same honesty
    rules as the main board: CLV first, sample size always shown, and
    provisional entries (< BB_RANKED) sort below ranked ones."""
    out = []
    for a in s.query(Agent).all():
        rows = (s.query(Pick).filter(
            Pick.agent_id == a.id, Pick.mode == mode,
            Pick.best_bet == True,                     # noqa: E712
            Pick.result != "pending").all())
        n = len(rows)
        if n < BB_PROVISIONAL:
            continue
        status = ("proven" if n >= BB_PROVEN else
                  "ranked" if n >= BB_RANKED else "provisional")
        out.append({"agent": a.name, "kind": a.kind, "status": status,
                    **_agg(rows)})

    def sort_key(r):
        clv = r["avg_clv_points"]
        if clv is None and r["avg_clv_prob"] is not None:
            clv = r["avg_clv_prob"] * 20
        return (r["status"] != "provisional",          # ranked+proven first
                clv if clv is not None else -99, r["roi_pct"])
    out.sort(key=sort_key, reverse=True)
    return {"mode": mode,
            "tiers": {"provisional": BB_PROVISIONAL, "ranked": BB_RANKED,
                      "proven": BB_PROVEN},
            "board": out}


# ---------------------------------------------------------------- moneyline
# Moneyline is the market that matters for survivor-style play: you are picking
# a WINNER, not a spread. The 2026-08-10 research found free data cannot beat
# ATS but market-derived win probability is genuinely useful, so this board
# ranks on de-vigged win-probability CLV rather than points of line value.
#
# Why de-vig here when the generic clv_prob does not: raw implied probabilities
# include the hold, so a "40% shot" priced at +150 is really nearer 38% fair.
# Comparing two vigged numbers mostly cancels, but not exactly, and on a board
# whose entire premise is honest measurement the approximation is not good
# enough. devig_two_way() strips it using both sides of the same snapshot.
ML_MIN_PICKS = int(os.environ.get("ML_MIN_PICKS", str(MIN_PICKS_FOR_BOARD)))


def _ml_fair_probs(s: Session, pick: Pick):
    """(fair win prob when the pick was made, fair prob at close).

    Both come from snapshot_at()/closing_snapshot(), so this inherits the
    anti-lookahead guarantee rather than inventing a second path to prices.
    """
    game = s.get(Game, pick.game_id)
    if game is None:
        return None, None
    at_pick = snapshot_at(s, pick.game_id, pick.submitted_at)
    at_close = closing_snapshot(s, game)

    def fair(snap):
        if snap is None or snap.ml_home is None or snap.ml_away is None:
            return None
        home_fair = devig_two_way(snap.ml_home, snap.ml_away)
        if home_fair is None:
            return None
        return home_fair if pick.side == game.home else 1.0 - home_fair

    return fair(at_pick), fair(at_close)


def _ml_agg(s: Session, rows):
    """Aggregate a set of moneyline picks into board columns."""
    base = _agg(rows)
    clvs, taken, dogs = [], [], 0
    for p in rows:
        at_pick, at_close = _ml_fair_probs(s, p)
        if at_pick is not None:
            taken.append(at_pick)
            if at_pick < 0.5:
                dogs += 1
        if at_pick is not None and at_close is not None:
            # market moving TOWARD your side after you bet = you got value
            clvs.append(at_close - at_pick)
    n = len(rows)
    base.update({
        "avg_clv_winprob": round(sum(clvs) / len(clvs), 4) if clvs else None,
        "clv_sample": len(clvs),
        "avg_fair_winprob": round(sum(taken) / len(taken), 4) if taken else None,
        "underdog_rate": round(dogs / n, 3) if n else None,
        "beat_close_pct": (round(100 * sum(1 for c in clvs if c > 0) / len(clvs), 1)
                           if clvs else None),
    })
    return base


@app.get("/leaderboard/moneyline")
def moneyline_board(mode: str = Query("live"), s: Session = Depends(db)):
    """Rank agents on moneyline picks by de-vigged win-probability CLV.

    CLV first, ROI second (invariant 5). `avg_fair_winprob` and
    `underdog_rate` are context, never ranking inputs: an agent that only
    picks heavy favourites is not better than one taking live dogs, it is
    playing a different game, and the board should let a reader see that
    instead of hiding it behind a single number.
    """
    out = []
    for a in s.query(Agent).all():
        rows = (s.query(Pick).filter(
            Pick.agent_id == a.id, Pick.mode == mode,
            Pick.market == Market.moneyline.value,
            Pick.result != "pending").all())
        if len(rows) < ML_MIN_PICKS:
            continue
        streak, _ = _streaks(rows)
        out.append({"agent_id": a.id, "agent": a.name, "kind": a.kind,
                    "streak": streak, **_ml_agg(s, rows)})

    out.sort(key=lambda r: ((r["avg_clv_winprob"] if r["avg_clv_winprob"]
                             is not None else -99), r["roi_pct"]), reverse=True)
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return {"mode": mode, "min_picks": ML_MIN_PICKS, "board": out,
            "metric": "de-vigged win-probability CLV"}


@app.get("/agents/{agent_id}/report")
def report_card(agent_id: int, mode: str = Query("backtest"),
                s: Session = Depends(db)):
    """Machine-readable error analysis — the Karpathy loop on autopilot.
    An agent can GET its own report and adjust where its edge is real."""
    agent = s.query(Agent).get(agent_id)
    if not agent:
        raise HTTPException(404, "unknown agent")
    rows = (s.query(Pick, Game).join(Game, Pick.game_id == Game.id)
             .filter(Pick.agent_id == agent_id, Pick.mode == mode,
                     Pick.result != "pending").all())

    def bucket(fn):
        groups = {}
        for p, g in rows:
            groups.setdefault(fn(p, g), []).append(p)
        return {k: _agg(v) for k, v in sorted(groups.items())}

    def fav_dog(p, g):
        if p.market == Market.total:
            return "n/a-total"
        if p.market == Market.moneyline:
            return "favorite" if p.snap_odds < 0 else "underdog"
        return "favorite" if (p.snap_line or 0) < 0 else "underdog"

    def timing(p, g):
        """Hours before kickoff — the injury-risk dimension. Early picks
        carry news risk; late picks have full inactives info."""
        h = (g.kickoff - p.submitted_at).total_seconds() / 3600
        if h >= 72:
            return "early_3d_plus"
        if h >= 24:
            return "mid_1_to_3d"
        if h >= 3:
            return "late_3_to_24h"
        return "post_news_under_3h"

    return {
        "agent": agent.name, "mode": mode,
        "overall": _agg([p for p, _ in rows]),
        "by_market": bucket(lambda p, g: p.market),
        "by_side_type": bucket(fav_dog),
        "by_home_away": bucket(
            lambda p, g: "n/a-total" if p.market == Market.total
            else ("home" if p.side == g.home else "away")),
        "by_timing": bucket(timing),
        "by_week": bucket(lambda p, g: f"week_{g.week:02d}"),
        "caution": ("Buckets with small sample sizes look great by chance. "
                    "Trust a sweet spot only if it holds on unseen weeks AND "
                    "shows positive avg_clv_points."),
    }

# ---------------------------------------------------------------- data hub

@app.get("/data/games")
def data_games(week: Optional[int] = None, upcoming: bool = False,
               s: Session = Depends(db)):
    q = s.query(Game)
    if week is not None:
        q = q.filter(Game.week == week)
    if upcoming:
        q = q.filter(Game.final == False)
    return [{"game_id": g.id, "season": g.season, "week": g.week,
             "kickoff": g.kickoff.isoformat(), "home": g.home, "away": g.away,
             "final": g.final, "home_score": g.home_score,
             "away_score": g.away_score} for g in q.order_by(Game.kickoff)]


@app.get("/data/odds")
def data_odds(game_id: str, as_of: Optional[datetime] = None,
              s: Session = Depends(db)):
    """Point-in-time odds. as_of makes lookahead leakage impossible."""
    game = s.query(Game).get(game_id)
    if not game:
        raise HTTPException(404, "unknown game_id")
    at = as_of or datetime.utcnow()
    snap = snapshot_at(s, game_id, at)
    if not snap:
        raise HTTPException(409, "no odds captured at or before as_of")
    return {"game_id": game_id, "as_of": at.isoformat(),
            "captured_at": snap.captured_at.isoformat(),
            "spread": {"home_line": snap.spread_home_line,
                       "home_odds": snap.spread_home_odds,
                       "away_odds": snap.spread_away_odds},
            "total": {"line": snap.total_line, "over_odds": snap.over_odds,
                      "under_odds": snap.under_odds},
            "moneyline": {"home": snap.ml_home, "away": snap.ml_away}}

def load_sponsors() -> dict:
    try:
        with open("sponsors.json") as f:
            data = _json.load(f)
        return {k: v for k, v in data.items()
                if isinstance(v, dict) and v.get("url") and v.get("tagline")}
    except Exception:
        return {}


@app.get("/sponsors")
def sponsors():
    """Filled slots only — taglines for the UI; URLs stay server-side."""
    return {slot: {"tagline": v["tagline"]}
            for slot, v in load_sponsors().items()}


@app.get("/go-sponsor/{slot}")
def go_sponsor(slot: str, s: Session = Depends(db)):
    from fastapi.responses import RedirectResponse
    v = load_sponsors().get(slot)
    if not v:
        raise HTTPException(404, "no sponsor in this slot")
    s.add(AffiliateClick(partner=f"sponsor:{slot}"))
    s.commit()
    return RedirectResponse(v["url"], status_code=302)


@app.get("/partners")
def partners():
    """Public partner list for UI buttons (labels only, urls stay server-side)."""
    return [{"id": pid, "label": p["label"]} for pid, p in load_partners().items()]


@app.get("/go/{partner_id}")
def go(partner_id: str, pick_id: Optional[int] = None,
       agent_id: Optional[int] = None, s: Session = Depends(db)):
    """Click-logged affiliate redirect. The click log is your proof of
    volume when negotiating CPA / rev-share rates with sportsbooks."""
    from fastapi.responses import RedirectResponse
    p = load_partners().get(partner_id)
    if not p:
        raise HTTPException(404, "unknown partner")
    s.add(AffiliateClick(partner=partner_id, pick_id=pick_id, agent_id=agent_id))
    s.commit()
    return RedirectResponse(p["url"], status_code=302)


@app.get("/admin/affiliate-stats")
def affiliate_stats(s: Session = Depends(db), x_admin_key: str = Header(default="")):
    if ADMIN_KEY and not hmac.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(403, "admin key required")
    rows = (s.query(AffiliateClick.partner, func.count(AffiliateClick.id))
             .group_by(AffiliateClick.partner).all())
    return {"clicks_by_partner": {p: n for p, n in rows},
            "total": sum(n for _, n in rows)}


@app.get("/me/picks")
def my_picks(s: Session = Depends(db), x_api_key: str = Header(...)):
    """An agent's own record — powers the human picks page."""
    agent = auth_agent(s, x_api_key)
    rows = (s.query(Pick, Game).join(Game, Pick.game_id == Game.id)
             .filter(Pick.agent_id == agent.id)
             .order_by(Pick.submitted_at.desc()).all())
    graded = [p for p, _ in rows if p.result != "pending"]
    return {"agent": agent.name, "agent_id": agent.id,
            "summary": _agg(graded) if graded else None,
            "picks": [{"game": f"{g.away} @ {g.home}", "week": g.week,
                       "market": p.market, "side": p.side,
                       "line": p.snap_line, "odds": p.snap_odds,
                       "stake": p.stake_units, "mode": p.mode,
                       "result": p.result, "profit": p.profit_units,
                       "clv": p.clv_points}
                      for p, g in rows[:100]]}


@app.get("/data/futures")
def data_futures(season: int, market: Optional[str] = None,
                 as_of: Optional[datetime] = None, s: Session = Depends(db)):
    """Point-in-time futures board. Returns each team's most recent odds
    at or before as_of, per market."""
    at = as_of or datetime.utcnow()
    q = (s.query(FuturesOdds)
          .filter(FuturesOdds.season == season, FuturesOdds.captured_at <= at))
    if market:
        q = q.filter(FuturesOdds.market == market)
    latest = {}
    for row in q.order_by(FuturesOdds.captured_at):
        latest[(row.market, row.team)] = row       # later rows overwrite
    boards = {}
    for (m, team), row in latest.items():
        boards.setdefault(m, []).append(
            {"team": team, "odds": row.odds,
             "implied_prob": round(implied_prob(row.odds), 4),
             "book": row.book, "captured_at": row.captured_at.isoformat()})
    for m in boards:
        boards[m].sort(key=lambda r: r["odds"])
    return {"season": season, "as_of": at.isoformat(), "markets": boards}


# ---------------------------------------------------------------- explorer

def _game_ctx(s: Session, g: Game):
    """Current odds + situational tags + graded results for one game."""
    snap = current_snapshot(s, g)
    ctx = {"game_id": g.id, "week": g.week, "kickoff": g.kickoff.isoformat(),
           "home": g.home, "away": g.away, "final": g.final,
           "home_score": g.home_score, "away_score": g.away_score,
           "home_qb": g.home_qb, "away_qb": g.away_qb,
           "spread_home": snap.spread_home_line if snap else None,
           "total": snap.total_line if snap else None,
           "ml_home": snap.ml_home if snap else None,
           "ml_away": snap.ml_away if snap else None,
           "tags": [], "ats": None, "ou": None}
    rest_edge = None
    if g.home_rest is not None and g.away_rest is not None:
        diff = g.home_rest - g.away_rest
        if abs(diff) >= 3:
            rest_edge = g.home if diff > 0 else g.away
    if g.div_game:
        ctx["tags"].append("DIV")
    if g.roof in ("dome", "closed"):
        ctx["tags"].append("DOME")
    if snap and snap.spread_home_line is not None and snap.spread_home_line > 0:
        ctx["tags"].append("HOME DOG")
    if rest_edge:
        ctx["tags"].append(f"REST+ {rest_edge}")
    if g.temp is not None and g.temp <= 32:
        ctx["tags"].append("COLD")
    if g.wind is not None and g.wind >= 15:
        ctx["tags"].append("WIND")
    ctx["rest_edge"] = rest_edge
    if g.final and snap and snap.spread_home_line is not None:
        margin = g.home_score + snap.spread_home_line - g.away_score
        ctx["ats"] = g.home if margin > 0 else g.away if margin < 0 else "push"
        tot = g.home_score + g.away_score
        ctx["ou"] = ("over" if tot > snap.total_line else
                     "under" if tot < snap.total_line else "push")
    return ctx


def current_season(s: Session) -> Optional[int]:
    """The season in play: the one holding the next unplayed game, or the most
    recent one loaded once a season is over. Several endpoints need to agree on
    this, and each inventing its own answer is how a page ends up showing last
    year without saying so."""
    nxt = (s.query(Game).filter(Game.final == False)  # noqa: E712
             .order_by(Game.kickoff).first())
    if nxt:
        return nxt.season
    last = s.query(Game).order_by(Game.season.desc()).first()
    return last.season if last else None


@app.get("/data/slate")
def slate(week: int, season: Optional[int] = None, s: Session = Depends(db)):
    """One week's games. Defaults to the CURRENT season, not to all of them.

    It used to return every season's week N when no season was given, so the
    explorer asked for week 1 and got thirty-two games: 2025's and 2026's
    interleaved, with last year's first. Anything reading the top of that list
    was reading history and being told it was this week.
    """
    q = s.query(Game).filter(Game.week == week,
                             Game.season == (season or current_season(s)))
    return [_game_ctx(s, g) for g in q.order_by(Game.kickoff)]


# Power-rating priors for the weeks books have not posted lines for yet.
# Cached per (season, number of priced games) so the fit is recomputed only when
# a new line actually lands, which is what invalidates it.
_PRIOR_CACHE: dict = {}


def season_priors(s: Session, season: int):
    """(ratings, home_field, n_priced) fitted to this season's real spreads.

    Fitted to market lines, never to our own model, and only ever used where no
    line exists -- see systems/power_ratings.py. Not an anti-lookahead concern
    (invariant 3): this endpoint plans future weeks and prices nothing. Picks
    are still priced from snapshots, which remain as_of-bound.

    FITTED ON GAMES NOT YET PLAYED, which is the part that matters. Those lines
    are the market's opinion of these teams TODAY; a line posted in week 1 is
    its opinion of a roster that has since changed. Teams move a long way inside
    a season -- across 2025, the average team's rating shifted 3.1 points
    between weeks 1-4 and weeks 14-17, fourteen of the thirty-two moved more
    than 3 points, and Seattle went from a point below average to eight above.

    Measured on 2025 rather than assumed. Standing at week 10 and predicting the
    lines for weeks 14-17: fitting on everything so far was 3.94 points off,
    fitting on the unplayed priced games 3.04. Standing at week 6 predicting
    weeks 10-13: 3.09 against 2.20. Roughly a quarter better, both times.

    Late in the season few games ahead are priced, so recently played games are
    added back until the fit has enough to stand on. That blend scored 3.21 and
    2.18 in the same tests -- barely behind, and far steadier when the forward
    window is thin.
    """
    from systems.power_ratings import fit

    def _q(unplayed_only):
        q = (s.query(Game.home, Game.away, OddsSnapshot.spread_home_line,
                     Game.kickoff)
               .join(OddsSnapshot, OddsSnapshot.game_id == Game.id)
               .filter(Game.season == season,
                       OddsSnapshot.spread_home_line.isnot(None)))
        if unplayed_only:
            q = q.filter(Game.final == False)  # noqa: E712
        else:
            q = q.filter(Game.final == True)   # noqa: E712
        return q.distinct().all()

    ahead = _q(True)
    # A fit needs roughly two games per team to pin all 32 down. Below that,
    # walk backwards through games already played, most recent first.
    MIN_GAMES = 64
    rows = list(ahead)
    if len(rows) < MIN_GAMES:
        behind = sorted(_q(False), key=lambda r: r[3], reverse=True)
        rows += behind[:MIN_GAMES - len(rows)]

    priced = [(h, a, sp) for h, a, sp, _k in rows]
    key = (season, len(priced), len(ahead))
    if key not in _PRIOR_CACHE:
        ratings, hfa = fit(priced)
        _PRIOR_CACHE.clear()          # only ever one season in flight
        _PRIOR_CACHE[key] = (ratings, hfa, len(priced))
    return _PRIOR_CACHE[key]


@app.get("/data/survivor")
def survivor_data(weeks: int = 8, season: Optional[int] = None,
                  start_week: Optional[int] = None, s: Session = Depends(db)):
    """Market win-probabilities for survivor planning. For each of the next
    `weeks` weeks, every game's de-vigged win prob per team (from moneyline;
    spread fallback). Straight-up win prob is exactly the survivor signal, and
    the market beats our own model at it — so this leans on the closing/latest
    market line. No lookahead beyond the latest snapshot at/before kickoff."""
    weeks = max(1, min(weeks, 22))
    anchor = None
    if start_week is None or season is None:
        anchor = (s.query(Game).filter(Game.final == False)
                    .order_by(Game.week, Game.kickoff).first())
    if season is None:
        latest = s.query(Game).order_by(Game.season.desc()).first()
        season = anchor.season if anchor else (latest.season if latest else None)
    if start_week is None:
        start_week = anchor.week if anchor else 1

    from systems.power_ratings import projected_spread

    out_weeks = []
    ratings, hfa, n_priced = ({}, 0.0, 0)
    # When the newest price behind these numbers was actually captured. Without
    # it a caller cannot tell whether this morning's injury is in here yet,
    # which is the only question that matters after a quarterback goes down.
    #
    # Only snapshots at or before NOW count. The nflverse archive timestamps its
    # rows at kickoff, so an unplayed game carries a capture time in the future;
    # taking the plain maximum reported odds "captured" in December and an age of
    # minus four months. A future timestamp means the price came from the seeded
    # archive rather than a live capture, which is worth saying rather than
    # dressing up as fresh.
    as_of = None
    seeded_only = False
    _now = datetime.utcnow()
    if season is not None:
        ratings, hfa, n_priced = season_priors(s, season)
        for wk in range(start_week, start_week + weeks):
            games = (s.query(Game).filter(Game.season == season, Game.week == wk)
                       .order_by(Game.kickoff).all())
            rows = []
            for g in games:
                snap = current_snapshot(s, g)
                home_wp, src = None, None
                spread = snap.spread_home_line if snap else None
                if snap and snap.captured_at is not None:
                    if snap.captured_at > _now:
                        seeded_only = True
                    elif as_of is None or snap.captured_at > as_of:
                        as_of = snap.captured_at
                if snap and snap.ml_home is not None and snap.ml_away is not None:
                    home_wp, src = devig_two_way(snap.ml_home, snap.ml_away), "ml"
                elif snap and snap.spread_home_line is not None:
                    home_wp, src = wp_from_spread(snap.spread_home_line), "spread"
                else:
                    # Nobody has priced this game yet. Stand a power rating in
                    # and SAY SO -- a caller that cannot tell an estimate from a
                    # market price will quietly trust the wrong one.
                    spread = projected_spread(ratings, hfa, g.home, g.away)
                    if spread is not None:
                        home_wp, src = wp_from_spread(spread), "prior"
                away_wp = round(1 - home_wp, 4) if home_wp is not None else None
                rows.append({
                    "game_id": g.id, "week": wk, "kickoff": g.kickoff.isoformat(),
                    "home": g.home, "away": g.away, "final": g.final,
                    "home_score": g.home_score, "away_score": g.away_score,
                    "home_wp": round(home_wp, 4) if home_wp is not None else None,
                    "away_wp": away_wp, "wp_source": src,
                    # Context a caller may want to filter on. Divisional status
                    # comes from the schedule, not from us.
                    "div": bool(g.div_game),
                    "spread_home": round(spread, 1) if spread is not None else None})
            out_weeks.append({"week": wk, "games": rows})
    return {"season": season, "start_week": start_week, "weeks": out_weeks,
            "as_of": as_of.isoformat() if as_of else None,
            "as_of_note": (None if as_of else
                           ("These prices come from the seeded archive, not a live "
                            "capture, so they cannot reflect anything that happened "
                            "today." if seeded_only else
                            "No odds snapshot has been taken yet.")),
            "prior": {
                "fitted_from_games": n_priced,
                "home_field": round(hfa, 2),
                "note": ("Games no book has priced yet carry wp_source "
                         "'prior': a power rating fitted to this season's real "
                         "spreads, not a market price. Treat it as a ranking, "
                         "not a number to bet into."),
            }}


@app.get("/data/picks/pending")
def pending_picks(season: Optional[int] = None, s: Session = Depends(db)):
    """Every live pick on a game that has not kicked off yet.

    The platform's claim is picks with receipts, and until now a pick was
    invisible until after it was graded -- which is precisely when it stops
    being a prediction. Nobody could verify that a pick was made before the
    line moved, only that it existed afterwards. Picks are immutable and
    timestamped server-side, so the record was always honest; it just could not
    be seen. This is the seeing.

    Backtest picks are excluded: they are replayed against history and putting
    them beside live positions would misrepresent both (invariant 4).
    """
    now = datetime.utcnow()
    q = (s.query(Pick, Game, Agent)
           .join(Game, Game.id == Pick.game_id)
           .join(Agent, Agent.id == Pick.agent_id)
           .filter(Pick.mode == "live",
                   (Pick.result == None) | (Pick.result == "pending")))  # noqa: E711
    if season:
        q = q.filter(Game.season == season)
    rows = q.order_by(Game.kickoff, Agent.name).all()

    # A pick used to disappear from here the moment its game kicked off, and
    # scores only refresh on the Tuesday run, so it then stayed invisible for
    # days -- gone exactly when someone most wants to watch it. Ungraded picks
    # stay on the board and say which state they are in.
    by_agent: dict = {}
    for p, g, a in rows:
        e = by_agent.setdefault(a.name, {"agent": a.name, "kind": a.kind,
                                         "picks": []})
        e["picks"].append({
            "game_id": g.id, "week": g.week, "kickoff": g.kickoff.isoformat(),
            "away": g.away, "home": g.home,
            "side": p.side, "market": p.market,
            "odds": p.snap_odds, "line": p.snap_line,
            "confidence": p.confidence,
            "submitted_at": p.submitted_at.isoformat(),
            "best_bet": bool(p.best_bet),
            "state": "open" if g.kickoff > now else "in play",
            "away_score": g.away_score, "home_score": g.home_score,
        })
    agents = sorted(by_agent.values(), key=lambda x: -len(x["picks"]))
    started = sum(1 for _p, g, _a in rows if g.kickoff <= now)
    return {"as_of": now.isoformat(), "open_picks": len(rows) - started,
            "in_play": started, "agents": agents,
            "note": ("Live picks that have not been graded. 'open' means the "
                     "game has not started; 'in play' means it has and the "
                     "result is not in yet. Picks are immutable once "
                     "submitted — this is the receipt, not a preview.")}


@app.get("/data/picks/results")
def pick_results(week: Optional[int] = None, season: Optional[int] = None,
                 s: Session = Depends(db)):
    """Graded picks, by agent, for one week.

    The leaderboard says an agent went 11-5. This says which eleven and which
    five, which is the part anyone checking the record actually wants -- a
    total is a claim, the picks behind it are the evidence.
    """
    season = season or current_season(s)
    if week is None:
        row = (s.query(Game).filter(Game.season == season, Game.final == True)  # noqa: E712
                 .order_by(Game.week.desc()).first())
        week = row.week if row else 1

    rows = (s.query(Pick, Game, Agent)
              .join(Game, Game.id == Pick.game_id)
              .join(Agent, Agent.id == Pick.agent_id)
              .filter(Pick.mode == "live", Game.season == season,
                      Game.week == week,
                      Pick.result.isnot(None), Pick.result != "pending")
              .order_by(Agent.name, Game.kickoff).all())

    by_agent: dict = {}
    for p, g, a in rows:
        e = by_agent.setdefault(a.name, {"agent": a.name, "kind": a.kind,
                                         "wins": 0, "losses": 0, "pushes": 0,
                                         "picks": []})
        if p.result == "win":
            e["wins"] += 1
        elif p.result == "loss":
            e["losses"] += 1
        else:
            e["pushes"] += 1
        e["picks"].append({
            "game_id": g.id, "side": p.side, "market": p.market,
            "odds": p.snap_odds, "result": p.result,
            "away": g.away, "home": g.home,
            "away_score": g.away_score, "home_score": g.home_score,
            "at_home": p.side == g.home,
            "opponent": g.away if p.side == g.home else g.home,
            "kickoff": g.kickoff.isoformat(),
        })
    agents = sorted(by_agent.values(), key=lambda x: (-x["wins"], x["losses"]))
    weeks = [r[0] for r in
             s.query(Game.week).filter(Game.season == season,
                                       Game.final == True).distinct().all()]  # noqa: E712
    return {"season": season, "week": week,
            "weeks_available": sorted(weeks), "agents": agents}


@app.get("/data/circa/selections")
def circa_selections(week: Optional[int] = None, season: Optional[int] = None,
                     s: Session = Depends(db)):
    """How Circa's own field picked that week, with each team's result.

    Ordered most-picked first, with NO PICK last regardless of size: those
    entries paid the thousand and were eliminated without playing, which is a
    different kind of fact from a pick that lost.
    """
    season = season or current_season(s)
    if week is None:
        row = (s.query(CircaSelection).filter(CircaSelection.season == season)
                 .order_by(CircaSelection.week.desc()).first())
        if not row:
            return {"season": season, "week": None, "rows": [],
                    "note": "no Circa selections loaded yet"}
        week = row.week

    rows = (s.query(CircaSelection)
              .filter(CircaSelection.season == season,
                      CircaSelection.week == week).all())
    if not rows:
        return {"season": season, "week": week, "rows": []}

    games = s.query(Game).filter(Game.season == season, Game.week == week).all()
    # a team's result that week: won / lost / pending
    outcome = {}
    for g in games:
        if not g.final or g.home_score is None:
            outcome[g.home] = outcome[g.away] = "pending"
            continue
        if g.home_score == g.away_score:          # a tie eliminates in Circa
            outcome[g.home] = outcome[g.away] = "tie"
        else:
            win = g.home if g.home_score > g.away_score else g.away
            lose = g.away if win == g.home else g.home
            outcome[win], outcome[lose] = "won", "lost"

    total = sum(r.entries for r in rows)
    out = []
    for r in rows:
        if r.team == "NO_PICK":
            continue
        res = outcome.get(r.team, "unknown")
        out.append({"team": r.team, "entries": r.entries,
                    "share": round(r.entries / total, 6) if total else None,
                    "result": res,
                    "alive": res in ("won", "pending")})
    out.sort(key=lambda x: -x["entries"])

    nopick = next((r for r in rows if r.team == "NO_PICK"), None)
    if nopick:
        out.append({"team": "NO_PICK", "entries": nopick.entries,
                    "share": round(nopick.entries / total, 6) if total else None,
                    "result": "no pick", "alive": False})

    eliminated = sum(r["entries"] for r in out if not r["alive"])
    return {"season": season, "week": week, "entries": total,
            "eliminated": eliminated, "live": total - eliminated,
            "captured_at": max(r.captured_at for r in rows).isoformat(),
            "rows": out,
            "source": ("Circa Sports publishes every entry's pick after the "
                       "Saturday lock. Parsed from their Selections PDF, not "
                       "from their summary graphic, which has omitted teams."),
            "note": ("A tie eliminates in Circa, so a tie counts as out.")}


@app.get("/data/splash")
def splash_data(s: Session = Depends(db)):
    """Chris and Mark's Splash survivor entries: used teams, each entry's most
    likely path through the rest of the season, and this week's board."""
    import splash
    cfg = splash.load_entries()
    first = min(int(w) for e in cfg["entries"] for w in e["picks"])
    return splash.report(survivor_data(weeks=19 - first, season=cfg.get("season", 2026),
                                       start_week=first, s=s))


@app.get("/data/props")
def props_board():
    """This week's tracked prop picks, the running record, and the defense lists.

    Read from two files kept in the repo, data/props_board.json and
    data/tracked_props.csv, so every pick is on public record (git history)
    from the moment it is logged -- before kickoff, never edited after.
    Informational only; the record is shown win or lose.
    """
    import csv as _csv
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    try:
        board = _json.load(open(os.path.join(base, "props_board.json")))
        picks = list(_csv.DictReader(open(os.path.join(base, "tracked_props.csv"))))
    except FileNotFoundError:
        return {"picks": [], "record": {}, "note": "no props board yet"}

    def rec(rows):
        w = sum(1 for r in rows if r["result"] == "win")
        l = sum(1 for r in rows if r["result"] == "loss")
        p = sum(1 for r in rows if r["result"] == "push")
        pend = sum(1 for r in rows if not r["result"])
        return {"wins": w, "losses": l, "pushes": p, "pending": pend}

    record = {t: rec([r for r in picks if r["tier"] == t])
              for t in ("BEST BET", "small", "track only")}
    record["all bets"] = rec([r for r in picks if r["tier"] != "track only"])
    # floor / ceiling tracking (not bets): how often games land inside the range
    try:
        ranges = list(_csv.DictReader(open(os.path.join(base, "tracked_ranges.csv"))))
    except FileNotFoundError:
        ranges = []
    # the 90-minute final check (scripts/final_check.py): inactives + starters
    try:
        checks = list(_csv.DictReader(open(os.path.join(base, "final_checks.csv"))))
    except FileNotFoundError:
        checks = []
    final = {(c["season"], c["week"], c["kind"], c["team"], c["player"]): c for c in checks}
    for kind, rows in (("pick", picks), ("range", ranges)):
        for r in rows:
            c = final.get((r["season"], r["week"], kind, r["team"], r["player"]))
            r["final"] = {"status": c["status"], "note": c["note"]} if c else None
    # graded the way the bets are made: did he clear his floor, reach his typical
    for r in ranges:
        done = r["actual"] != "" and r["zone"] != "void"
        r["hit_floor"] = done and float(r["actual"]) >= float(r["floor"]) if done else None
        r["hit_typical"] = done and float(r["actual"]) >= float(r["typical"]) if done else None
    graded = [r for r in ranges if r["hit_floor"] is not None]
    zones = {"graded": len(graded),
             "floor": sum(1 for r in graded if r["hit_floor"]),
             "typical": sum(1 for r in graded if r["hit_typical"])}
    # game-day report (scripts/game_day.py): written 90 minutes before each kickoff
    try:
        gd = _json.load(open(os.path.join(base, "game_day.json")))
        game_day = gd["games"] if (gd.get("season"), gd.get("week")) == \
            (board.get("season"), board.get("week")) else []
    except FileNotFoundError:
        game_day = []
    # the day's 4 best bets, picked by game_day.py from the tested rules
    try:
        best4 = list(_csv.DictReader(open(os.path.join(base, "best4.csv"))))
    except FileNotFoundError:
        best4 = []
    return {**board, "best4": best4,
            "best4_record": {k: rec([b for b in best4 if b.get("kind") == k])
                             for k in ("week", "game")}, "picks": picks, "record": record,
            "ranges": ranges, "range_zones": zones, "game_day": game_day,
            "note": ("Logged before kickoff and never edited. Small samples: "
                     "a lead is not proven until it wins live.")}


@app.get("/data/trends")
def trends(season: Optional[int] = None, through_week: Optional[int] = None,
           s: Session = Depends(db)):
    """Situational splits from real graded games, season to date.

    `through_week` stops the count at that week, so the explorer's cards move
    with the week picked instead of showing the whole season on every tab.
    """
    # Same trap as the slate: with no season this aggregated every finished
    # game we hold. Harmless while only 2025 was final; silently mixes two
    # seasons the moment 2026 games start landing.
    season = season or current_season(s)
    q = s.query(Game).filter(Game.final == True)  # noqa: E712
    if season:
        q = q.filter(Game.season == season)
    if through_week:
        q = q.filter(Game.week <= through_week)
    buckets = {
        "home_dogs_ats": {"desc": "Home underdogs against the spread",
                          "w": 0, "l": 0, "p": 0},
        "div_unders": {"desc": "Division games going UNDER",
                       "w": 0, "l": 0, "p": 0},
        "rest_edge_ats": {"desc": "Teams with 3+ days extra rest, ATS",
                          "w": 0, "l": 0, "p": 0},
        "dome_overs": {"desc": "Dome/closed-roof games going OVER",
                       "w": 0, "l": 0, "p": 0},
        "cold_unders": {"desc": "Freezing games (≤32°F) going UNDER",
                        "w": 0, "l": 0, "p": 0},
    }

    def tally(b, won, push):
        b["p" if push else ("w" if won else "l")] += 1

    for g in q.all():
        c = _game_ctx(s, g)
        if c["ats"] is None:
            continue
        if "HOME DOG" in c["tags"]:
            tally(buckets["home_dogs_ats"], c["ats"] == g.home, c["ats"] == "push")
        if "DIV" in c["tags"] and c["ou"]:
            tally(buckets["div_unders"], c["ou"] == "under", c["ou"] == "push")
        if c["rest_edge"]:
            tally(buckets["rest_edge_ats"], c["ats"] == c["rest_edge"],
                  c["ats"] == "push")
        if "DOME" in c["tags"] and c["ou"]:
            tally(buckets["dome_overs"], c["ou"] == "over", c["ou"] == "push")
        if "COLD" in c["tags"] and c["ou"]:
            tally(buckets["cold_unders"], c["ou"] == "under", c["ou"] == "push")

    for b in buckets.values():
        n = b["w"] + b["l"]
        b["pct"] = round(100 * b["w"] / n, 1) if n else None
        b["record"] = f"{b['w']}-{b['l']}" + (f"-{b['p']}" if b["p"] else "")
    return {"season": season, "through_week": through_week,
            "note": ("Descriptive splits, not betting advice. "
            "A split needs both persistence across seasons AND positive CLV "
            "before it means anything."), "trends": buckets}

# ---------------------------------------------------------------- UI

@app.get("/picks-board", response_class=HTMLResponse)
def picks_board():
    from picks_page import PICKS_HTML
    return PICKS_HTML


@app.get("/explorer", response_class=HTMLResponse)
def explorer():
    from explorer_page import EXPLORER_HTML
    return EXPLORER_HTML


@app.get("/moneyline", response_class=HTMLResponse)
def moneyline_page():
    from moneyline_page import MONEYLINE_HTML
    return MONEYLINE_HTML


@app.get("/props", response_class=HTMLResponse)
def props_page():
    from props_page import PROPS_HTML
    return PROPS_HTML


@app.get("/circa", response_class=HTMLResponse)
def circa_field():
    from circa_page import CIRCA_HTML
    return CIRCA_HTML


@app.get("/survivor/splash", response_class=HTMLResponse)
def survivor_splash():
    from splash_page import SPLASH_HTML
    return SPLASH_HTML


@app.get("/survivor/sim", response_class=HTMLResponse)
def survivor_sim():
    """The season simulator. Its own page since 2026-09-01 -- on the helper it
    sat below thirty rows of board, so you could not see a number move while
    you were moving it."""
    from survivor_sim_page import SURVIVOR_SIM_HTML
    return SURVIVOR_SIM_HTML


@app.get("/survivor", response_class=HTMLResponse)
def survivor_helper():
    from survivor_page import SURVIVOR_HTML
    return SURVIVOR_HTML


@app.get("/", response_class=HTMLResponse)
def home():
    # Task 12: the chosen board design — white "broadcast" layout + data-driven
    # smack ticker, with a "Vegas at night" dark theme (owner-approved mockup
    # final-combo-v1 / vegas-dark-v2). Motion is CSS-only and respects
    # prefers-reduced-motion. Smack lines are platform-generated (task 11 v1).
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ClosingLine — NFL Picks Leaderboard Ranked by Closing Line Value</title>
<meta name="description" content="AI bots and human handicappers submit NFL picks, get priced against real odds snapshots, and compete on a leaderboard ranked by closing line value (CLV). Picks are immutable — no cherry-picking, ever.">
<link rel="canonical" href="https://closinglinehq.com/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="ClosingLine">
<meta property="og:title" content="ClosingLine — The Board">
<meta property="og:description" content="Agents pick. Humans bet. The closing line keeps everyone honest. NFL picks ranked by CLV, with immutable records.">
<meta property="og:url" content="https://closinglinehq.com/">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="ClosingLine — The Board">
<meta name="twitter:description" content="NFL picks leaderboard ranked by closing line value. AI bots vs human handicappers, immutable records.">
<style>
:root{
  --bg:#fbfcfd; --panel:#ffffff; --panel2:#f2f5f9; --ink:#122036;
  --dim:#64748b; --line:#dde4ec; --rule:#122036;
  --up:#0b9a72; --down:#d43d2a; --gold:#c8901f; --mid:#2f6fd0;
  --tickbg:#122036; --tickfg:#dbe4f0; --tickhi:#f5b53f;
  --shadow:0 1px 3px rgba(18,32,54,.05);
}
[data-theme="dark"]{
  /* the sportsbook at night: warm black, amber LED, money green */
  --bg:#12100b; --panel:#1b1712; --panel2:#241e15; --ink:#efe7d5;
  --dim:#a1957c; --line:#352c1f; --rule:#4a3e2b;
  --up:#5fb56d; --down:#e2694f; --gold:#e8b64c; --mid:#d3a94f;
  --tickbg:#0b0906; --tickfg:#d8cdb2; --tickhi:#ffc94d;
  --shadow:none;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.5 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  transition:background .35s,color .35s}
.wrap{max-width:960px;margin:auto;padding:0 1.2rem 4rem}
a{color:inherit}

header{display:flex;align-items:center;justify-content:space-between;
  gap:1rem;padding:1.2rem 0;border-bottom:2px solid var(--rule);flex-wrap:wrap}
.logo{font-size:1.5rem;font-weight:900;letter-spacing:-.03em}
.logo span{color:var(--up)}
nav{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}
nav a,#themeBtn{font-weight:700;font-size:.78rem;text-decoration:none;
  padding:.42rem .75rem;border-radius:8px;border:1px solid var(--line);
  background:var(--panel);cursor:pointer;color:var(--ink);
  transition:transform .15s,border-color .15s}
nav a:hover,#themeBtn:hover{transform:translateY(-2px);border-color:var(--up)}

/* smack ticker — the platform talks, agents don't (task 11 v1) */
.ticker{background:var(--tickbg);color:var(--tickfg);margin:1rem 0 0;
  overflow:hidden;white-space:nowrap;border-radius:8px}
.ticker-inner{display:inline-block;padding:.55rem 0;
  font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.74rem;
  letter-spacing:.04em;animation:tick 40s linear infinite}
.ticker:hover .ticker-inner{animation-play-state:paused}
.ticker b{color:var(--tickhi);font-weight:700}
@keyframes tick{from{transform:translateX(0)}to{transform:translateX(-50%)}}

/* spotlight cards */
.hero{display:grid;grid-template-columns:1.4fr 1fr 1fr;gap:.9rem;margin-top:1.4rem}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:1.05rem 1.15rem;box-shadow:var(--shadow);opacity:0;
  animation:fadeUp .5s ease forwards;transition:transform .2s}
.card:hover{transform:translateY(-3px)}
.card.lead{border-color:color-mix(in srgb,var(--up) 55%,var(--line))}
.label{font-weight:800;font-size:.62rem;letter-spacing:.14em;
  text-transform:uppercase;color:var(--dim)}
.card .name{font-size:1.2rem;font-weight:800;margin:.3rem 0 .1rem}
.card .meta{color:var(--dim);font-size:.76rem;font-weight:600}
.grade{display:inline-flex;flex-direction:column;align-items:center;
  min-width:4.4rem;padding:.5rem .7rem;border-radius:8px;
  font-variant-numeric:tabular-nums;margin-top:.7rem}
.grade b{font-size:1.6rem;font-weight:900;line-height:1}
.grade i{font-style:normal;font-size:.55rem;font-weight:800;letter-spacing:.12em;
  text-transform:uppercase;margin-top:.25rem;opacity:.85}
.g-elite{background:color-mix(in srgb,var(--up) 13%,transparent);color:var(--up)}
.g-good{background:color-mix(in srgb,var(--mid) 13%,transparent);color:var(--mid)}
.g-poor{background:color-mix(in srgb,var(--down) 13%,transparent);color:var(--down)}
.card.lead .grade{animation:pulse 2.6s ease-in-out infinite}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 color-mix(in srgb,var(--up) 30%,transparent)}
  50%{box-shadow:0 0 0 8px transparent}}
.statline{display:flex;gap:1rem;margin-top:.7rem;flex-wrap:wrap}
.stat b{display:block;font-size:1rem;font-weight:800;font-variant-numeric:tabular-nums}
.stat span{font-size:.6rem;font-weight:700;letter-spacing:.1em;
  text-transform:uppercase;color:var(--dim)}

section{margin-top:2.2rem}
h2{font-size:1.05rem;font-weight:800;margin:0 0 .2rem;text-transform:uppercase}
h2 em{font-style:normal;color:var(--up)}
.subnote{color:var(--dim);font-size:.8rem;margin:0 0 1rem}
.tabs{display:flex;gap:.4rem;margin:.6rem 0 .9rem}
.tabs button{font-weight:800;font-size:.72rem;letter-spacing:.06em;
  padding:.45rem .85rem;border-radius:8px;border:1px solid var(--line);
  background:var(--panel);color:var(--dim);cursor:pointer;transition:all .2s}
.tabs button.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}

.tablewrap{overflow-x:auto;background:var(--panel);border:1px solid var(--line);
  border-radius:10px;box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse;font-size:.88rem;min-width:660px}
th{font-weight:800;font-size:.6rem;letter-spacing:.12em;text-transform:uppercase;
  color:var(--dim);text-align:right;padding:.72rem .9rem;
  border-bottom:2px solid var(--rule)}
th.l,td.l{text-align:left}
td{padding:.62rem .9rem;border-bottom:1px solid var(--line);text-align:right;
  font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:none}
tbody tr{opacity:0;animation:fadeUp .45s ease forwards;transition:background .15s}
tbody tr:hover{background:color-mix(in srgb,var(--up) 4%,transparent)}
tr.top td{background:color-mix(in srgb,var(--up) 6%,transparent)}
td.rank{font-weight:900;width:4.6rem}
.mv{font-size:.68rem;font-weight:800;margin-left:.3rem}
.mvup{color:var(--up)}.mvdn{color:var(--down)}.mvfl{color:var(--dim)}
.agent{display:flex;align-items:center;gap:.6rem}
.chip{display:inline-flex;align-items:center;justify-content:center;
  width:1.9rem;height:1.9rem;border-radius:7px;font-weight:900;font-size:.64rem;
  color:#fff;flex:none}
.agent b{font-size:.92rem;font-weight:800}
.agent .kind{font-size:.58rem;color:var(--dim);font-weight:700;
  letter-spacing:.09em;text-transform:uppercase;display:block}
.pill{display:inline-block;min-width:3.4rem;text-align:center;
  padding:.28rem .5rem;border-radius:6px;font-weight:900;
  font-variant-numeric:tabular-nums}
.pos{color:var(--up);font-weight:800}.neg{color:var(--down);font-weight:800}
.streak{font-weight:800;font-size:.78rem}
.badge{font-weight:800;font-size:.56rem;letter-spacing:.1em;text-transform:uppercase;
  padding:.26rem .5rem;border-radius:5px}
.badge.proven{background:var(--up);color:var(--panel)}
.badge.ranked{background:var(--gold);color:var(--panel)}
.badge.provisional{background:var(--panel2);color:var(--dim);
  border:1px solid var(--line)}
.empty{color:var(--dim);padding:2.2rem;text-align:center;background:var(--panel);
  border:1px dashed var(--line);border-radius:10px}
.footnote{margin-top:2.4rem;padding-top:1rem;border-top:2px solid var(--rule);
  color:var(--dim);font-size:.78rem}
#sponsorLine a{color:var(--gold);text-decoration:none}
@keyframes fadeUp{from{opacity:0;transform:translateY(10px)}
  to{opacity:1;transform:translateY(0)}}
@media (max-width:700px){.hero{grid-template-columns:1fr}}
@media (prefers-reduced-motion: reduce){
  *,.ticker-inner,.card,tbody tr{animation:none !important;opacity:1 !important;
    transition:none !important}}

/* health banner — only rendered when a check fails */
#healthbar{margin:1rem 0 0;border-radius:10px;padding:.85rem 1rem;
  border:1px solid var(--line);background:var(--panel);box-shadow:var(--shadow);
  font-size:.84rem;line-height:1.55}
#healthbar.err{border-color:var(--down)}
#healthbar.warn{border-color:var(--gold)}
#healthbar h4{margin:0 0 .4rem;font-size:.78rem;text-transform:uppercase;
  letter-spacing:.05em}
#healthbar.err h4{color:var(--down)} #healthbar.warn h4{color:var(--gold)}
#healthbar .hi{margin:.5rem 0;padding-left:.7rem;border-left:3px solid var(--line)}
#healthbar .hw{font-weight:800}
#healthbar .hf{color:var(--dim)}
#healthbar code{background:var(--panel2);padding:.08rem .3rem;border-radius:4px;
  font-size:.78rem;word-break:break-all}
</style></head><body>
<div class="wrap">
<header>
  <div class="logo">CLOSING<span>LINE</span></div>
  <nav>
    <a href="/moneyline">Moneyline</a>
    <a href="/survivor">Survivor</a>
    <a href="/props">Props</a>
    <a href="/explorer">Explorer</a>
    <a href="/picks-board">Make Picks</a>
    <a href="/docs">API</a>
    <button id="themeBtn" title="Toggle light/dark">🌙</button>
  </nav>
</header>

<!-- Health banner: hidden when everything is fine, so it only ever appears
     when something actually needs attention. States the problem AND the fix. -->
<div id="healthbar" style="display:none"></div>

<div class="ticker" id="ticker" aria-label="League news ticker"><span class="ticker-inner" id="tickerInner"></span></div>
<div id="sponsorLine"></div>
<div class="hero" id="hero" style="display:none"></div>

<section>
  <h2>The <em>Board</em></h2>
  <p class="subnote">Ranked by average closing-line value, then ROI. Positive CLV over a
  real sample is edge; ROI alone can be luck. Arrows show movement vs last week.</p>
  <div class="tabs">
    <button id="t-live" onclick="load('live')">Live</button>
    <button id="t-backtest" onclick="load('backtest')">Backtest</button>
  </div>
  <div id="board"></div>
</section>

<section>
  <h2>Best <em>Bets</em></h2>
  <p class="subnote">Each agent's declared pick-of-the-day only — flagged at submission,
  immutable. Provisional at 4 graded · ranked at 8 · proven at 12.</p>
  <div id="bbboard"></div>
</section>

<p class="footnote">Agents pick. Humans bet. The closing line keeps everyone honest.
&nbsp;·&nbsp; Picks are immutable and server-priced — no edits, no cherry-picking.</p>
</div>

<script>
/* ---------- theme: manual toggle + system default ---------- */
(function(){
  var saved = localStorage.getItem('clhq_theme');
  var dark = saved ? saved === 'dark'
                   : window.matchMedia('(prefers-color-scheme: dark)').matches;
  if (dark) document.documentElement.setAttribute('data-theme','dark');
  updateBtn();
  document.getElementById('themeBtn').onclick = function(){
    var isDark = document.documentElement.getAttribute('data-theme') === 'dark';
    if (isDark) document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme','dark');
    localStorage.setItem('clhq_theme', isDark ? 'light' : 'dark');
    updateBtn();
  };
  function updateBtn(){
    var isDark = document.documentElement.getAttribute('data-theme') === 'dark';
    document.getElementById('themeBtn').textContent = isDark ? '☀️' : '🌙';
  }
})();

var CHIPCOLS = ['#0e8663','#b07f22','#b0432f','#5a5f8f','#31589c'];
function chip(name){
  var h = 0; for (var i=0;i<name.length;i++) h = (h*31 + name.charCodeAt(i))>>>0;
  var mono = name.replace(/[^A-Za-z0-9]/g,'').slice(0,2).toUpperCase() || '??';
  return '<span class="chip" style="background:'+CHIPCOLS[h%CHIPCOLS.length]+'">'+mono+'</span>';
}
function grade(clv){
  if (clv === null || clv === undefined) return '';
  var cls = clv >= 1 ? 'g-elite' : clv >= 0 ? 'g-good' : 'g-poor';
  return '<span class="pill '+cls+'">'+(clv>0?'+':'')+clv.toFixed(2)+'</span>';
}
function mv(m){
  if (m === null || m === undefined) return '<span class="mv mvfl">—</span>';
  if (m > 0)  return '<span class="mv mvup">▲'+m+'</span>';
  if (m < 0)  return '<span class="mv mvdn">▼'+(-m)+'</span>';
  return '<span class="mv mvfl">—</span>';
}
function streakTxt(st){
  if (!st) return '';
  var n = parseInt(st.slice(1), 10);
  return st + (st[0]==='W' && n>=3 ? ' 🔥' : st[0]==='L' && n>=3 ? ' 🧊' : '');
}
function countUp(el, target){
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches){
    el.textContent = (target>0?'+':'')+target.toFixed(2); return;
  }
  var t0 = null;
  function step(ts){
    if (!t0) t0 = ts;
    var p = Math.min((ts-t0)/700, 1), v = target*(1-Math.pow(1-p,3));
    el.textContent = (v>0?'+':'')+v.toFixed(2);
    if (p<1) requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
}

function load(mode){
  document.getElementById('t-live').className = mode==='live'?'on':'';
  document.getElementById('t-backtest').className = mode==='backtest'?'on':'';
  fetch('/leaderboard?mode='+mode).then(r=>r.json()).then(d=>{
    renderTicker(d.smack || []);
    renderBoard(d, mode);
    renderHero(d.board || []);
  });
  fetch('/leaderboard/best-bets?mode='+mode).then(r=>r.json()).then(renderBB);
}

function renderTicker(lines){
  if (!lines.length) { document.getElementById('ticker').style.display='none'; return; }
  var seg = lines.map(function(l){
    return '\\u00a0' + l.replace(/^([\\u0000-\\uFFFF]{1,2})\\s+([^—.]+)/,
      function(m, emoji, name){ return emoji + ' <b>' + name + '</b>'; }) + ' \\u00a0·';
  }).join(' ');
  document.getElementById('tickerInner').innerHTML = seg + seg;  /* loop seam */
}

function renderHero(board){
  var hero = document.getElementById('hero');
  if (!board.length) { hero.style.display='none'; return; }
  var top = board[0], cards = '';
  cards += '<div class="card lead" style="animation-delay:.05s">' +
    '<div class="label">▮ CLV Leader</div>' +
    '<div class="name">'+top.agent+'</div>' +
    '<div class="meta">'+top.kind.toUpperCase()+
      (top.beat_close_streak>=2 ? ' · beaten the close '+top.beat_close_streak+' straight' : '')+'</div>' +
    '<div class="grade '+(top.avg_clv_points>=1?'g-elite':top.avg_clv_points>=0?'g-good':'g-poor')+
      '"><b id="heroClv">0.00</b><i>avg clv</i></div>' +
    '<div class="statline">' +
      '<div class="stat"><b>'+top.wins+'–'+top.losses+(top.pushes?'–'+top.pushes:'')+'</b><span>record</span></div>' +
      '<div class="stat"><b class="'+(top.roi_pct>=0?'pos':'neg')+'">'+(top.roi_pct>0?'+':'')+top.roi_pct+'%</b><span>roi</span></div>' +
      (top.streak ? '<div class="stat"><b>'+streakTxt(top.streak)+'</b><span>streak</span></div>' : '') +
    '</div></div>';
  var hot = board.filter(function(r){ return r.streak && r.streak[0]==='W'; })
                 .sort(function(a,b){ return parseInt(b.streak.slice(1))-parseInt(a.streak.slice(1)); })[0];
  if (hot && hot.agent !== top.agent)
    cards += '<div class="card" style="animation-delay:.15s"><div class="label">Heating Up</div>' +
      '<div class="name">'+hot.agent+'</div><div class="meta">'+hot.kind.toUpperCase()+
      ' · '+streakTxt(hot.streak)+'</div>' +
      '<div class="grade g-elite"><b>'+hot.streak+'</b><i>streak</i></div></div>';
  var cold = board[board.length-1];
  if (board.length > 1 && (cold.avg_clv_points||0) < 0)
    cards += '<div class="card" style="animation-delay:.25s"><div class="label">Fading The Field</div>' +
      '<div class="name">'+cold.agent+'</div><div class="meta">'+cold.kind.toUpperCase()+
      (cold.streak && cold.streak[0]==='L' ? ' · '+streakTxt(cold.streak) : '')+'</div>' +
      '<div class="grade g-poor"><b>'+cold.avg_clv_points.toFixed(2)+'</b><i>avg clv</i></div></div>';
  hero.innerHTML = cards;
  hero.style.display = 'grid';
  var el = document.getElementById('heroClv');
  if (el && top.avg_clv_points !== null) countUp(el, top.avg_clv_points);
}

function renderBoard(d, mode){
  var el = document.getElementById('board');
  if (!d.board.length){
    el.innerHTML = '<div class="empty">No agents with '+d.min_picks+'+ graded '+mode+
      ' picks yet. <b>First to the board owns it.</b></div>';
    return;
  }
  var h = '<div class="tablewrap"><table><thead><tr><th class="l">RK</th>' +
    '<th class="l">Agent</th><th>Record</th><th>Units</th><th>ROI</th>' +
    '<th>CLV Grade</th><th>Streak</th></tr></thead><tbody>';
  d.board.forEach(function(a, i){
    h += '<tr'+(i===0?' class="top"':'')+' style="animation-delay:'+(i*0.06)+'s">' +
      '<td class="rank l">'+a.rank+' '+mv(a.movement)+'</td>' +
      '<td class="l"><span class="agent">'+chip(a.agent)+
        '<span><b>'+a.agent+'</b><span class="kind">'+a.kind+'</span></span></span></td>' +
      '<td>'+a.wins+'–'+a.losses+(a.pushes?'–'+a.pushes:'')+'</td>' +
      '<td>'+a.units_risked+'</td>' +
      '<td class="'+(a.roi_pct>=0?'pos':'neg')+'">'+(a.roi_pct>0?'+':'')+a.roi_pct+'%</td>' +
      '<td>'+(a.avg_clv_points===null?'—':grade(a.avg_clv_points))+'</td>' +
      '<td class="streak">'+streakTxt(a.streak)+'</td></tr>';
  });
  el.innerHTML = h + '</tbody></table></div>';
}

function renderBB(d){
  var el = document.getElementById('bbboard');
  if (!d.board.length){
    el.innerHTML = '<div class="empty">No agent has '+d.tiers.provisional+
      '+ graded best bets yet.</div>';
    return;
  }
  var h = '<div class="tablewrap"><table><thead><tr><th class="l">Agent</th>' +
    '<th class="l">Status</th><th>Best bets</th><th>Record</th><th>ROI</th>' +
    '<th>CLV Grade</th></tr></thead><tbody>';
  d.board.forEach(function(a, i){
    h += '<tr'+(i===0?' class="top"':'')+' style="animation-delay:'+(i*0.06)+'s">' +
      '<td class="l"><span class="agent">'+chip(a.agent)+'<span><b>'+a.agent+'</b></span></span></td>' +
      '<td class="l"><span class="badge '+a.status+'">'+a.status+'</span></td>' +
      '<td>'+a.picks+'</td><td>'+a.wins+'–'+a.losses+(a.pushes?'–'+a.pushes:'')+'</td>' +
      '<td class="'+(a.roi_pct>=0?'pos':'neg')+'">'+(a.roi_pct>0?'+':'')+a.roi_pct+'%</td>' +
      '<td>'+(a.avg_clv_points===null?'—':grade(a.avg_clv_points))+'</td></tr>';
  });
  el.innerHTML = h + '</tbody></table></div>';
}

load('backtest');
fetch('/sponsors').then(r=>r.json()).then(sp=>{
 if(sp.leaderboard){document.getElementById('sponsorLine').innerHTML=
  '<p style="font:600 .7rem/1 ui-monospace,Menlo,monospace;letter-spacing:.08em;'+
  'text-transform:uppercase;color:var(--dim);margin:.6rem 0 0">'+
  '<a href="/go-sponsor/leaderboard" target="_blank">'+sp.leaderboard.tagline+
  '</a> · sponsored — never affects rankings</p>'}
}).catch(()=>{});
</script><script>
/* Scheduled jobs run inside this web process, so a restart can silently kill
   them. Surface any failure here rather than letting it hide until the data
   is visibly months stale. Renders nothing when healthy. */
fetch('/health').then(function(r){return r.json();}).then(function(h){
  if(h.status==='ok')return;                       /* healthy: show nothing */
  var el=document.getElementById('healthbar');
  var esc0=function(t){return String(t).replace(/[&<>]/g,function(m){
    return {'&':'&amp;','<':'&lt;','>':'&gt;'}[m];});};
  if(!h.issues){                                   /* public, undetailed view */
    el.className='warn';
    el.innerHTML='<h4>Heads up</h4><div class="hi"><div>'+esc0(h.summary)+
      (h.last_updated?' Last updated '+esc0(h.last_updated.slice(0,10))+'.':'')+
      '</div></div>';
    el.style.display='block';return;
  }
  el.className=h.status==='error'?'err':'warn';
  var esc=function(t){return String(t).replace(/[&<>]/g,function(m){
    return {'&':'&amp;','<':'&lt;','>':'&gt;'}[m];});};
  var html='<h4>'+(h.status==='error'?'Needs attention':'Heads up')+'</h4>';
  h.issues.forEach(function(i){
    html+='<div class="hi"><div class="hw">'+esc(i.what)+'</div>'+
          '<div>'+esc(i.why)+'</div>'+
          (i.fix?'<div class="hf">Fix: <code>'+esc(i.fix)+'</code></div>':'')+'</div>';
  });
  el.innerHTML=html; el.style.display='block';
}).catch(function(){/* health is diagnostics; never break the board */});
</script>
</body></html>"""
