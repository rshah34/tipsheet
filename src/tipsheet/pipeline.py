"""Daily live pipeline: sequence the existing agents into the game-day runs.

Each step is isolated — a flaky nba_api / odds / Claude call is logged and the
run continues, so an unattended scheduled job never dies on one bad step. Two
kinds of run make up the day:

* morning — settle what finished and read the injuries and news, then predict
          tonight's games, buy the spreads, and text any spread picks. Early on
          purpose: spreads move toward the model before the afternoon, so by then
          the move is gone.
* daily — mid-afternoon: catch up again, price the props, choose any prop picks,
          and text the day's card. Late on purpose: props are won on knowing who
          plays, which firms up through the day.
* close — near tip: re-read the rosters and the injury report and text an update
          if they undercut a pick, then re-capture game lines and the prop markets we hold, which
          become the closing prices CLV is measured against.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from tipsheet import digest, notify, picks
from tipsheet.agents import (
    analysis_agent,
    betting_agent,
    data_agent,
    evaluation_agent,
    news_agent,
    props_agent,
)
from tipsheet.db.models import NOT_STARTED, REAL_GAMES, Game
from tipsheet.features.props import load_props_data

log = logging.getLogger("tipsheet.pipeline")


def summarize_run(result: dict) -> dict:
    """Collapse a run result to {step: ok} for at-a-glance monitoring."""
    return {k: bool(v.get("ok")) for k, v in result.items() if isinstance(v, dict)}


def append_run_log(phase: str, result: dict, log_dir: str | Path = "logs") -> dict:
    """Append a one-line JSON run summary to logs/pipeline-runs.jsonl.

    Gives an unattended scheduler a durable record of what ran and whether every
    step succeeded, without needing to parse full console logs.
    """
    steps = summarize_run(result)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "phase": phase,
        "ok": all(steps.values()) if steps else False,
        "steps": steps,
    }
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "pipeline-runs.jsonl").open("a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def _step(session: Session, name: str, fn) -> dict:
    try:
        result = fn()
        log.info("%s ✓ %s", name, result)
        return {"ok": True, "result": result}
    except Exception as exc:  # noqa: BLE001 — isolate steps so one failure doesn't abort the run
        log.exception("%s FAILED", name)
        if session is not None:
            # A failed statement leaves the transaction aborted; without this every
            # later step would fail on the same session.
            session.rollback()
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _slate_teams(session: Session, on: date) -> set[int]:
    """Teams with a game still to be played on the date. Empty means there is
    nothing to price."""
    stmt = select(Game.home_team_id, Game.away_team_id).where(
        Game.game_date == on, REAL_GAMES, Game.status == "scheduled", NOT_STARTED)
    return {team for row in session.execute(stmt) for team in row}


def _catch_up(session: Session) -> dict:
    """Everything since the last run that costs nothing: results, settlement, rosters,
    the schedule, and new articles (fetched, not yet read)."""
    return {
        # Finals and box scores for the games since the last run, tonight's schedule,
        # and the current injury report.
        "ingest": _step(session, "ingest", lambda: data_agent.run_nightly(session)),
        # Who is on each team today: trades, signings and waivers since yesterday.
        "rosters": _step(session, "rosters", lambda: data_agent.sync_rosters(session)),
        # The rest of the season's fixtures: the league adds and moves games as it goes.
        "schedule": _step(session, "schedule", lambda: data_agent.sync_schedule(session)),
        "mark_closing": _step(session, "mark-closing", lambda: data_agent.mark_closing_lines(session)),
        "evaluate": _step(session, "evaluate", lambda: evaluation_agent.run_evaluation(session)),
        # Settle paper bets: CLV vs. the closing line + P&L on the outcome.
        "settle_bets": _step(session, "settle-bets", lambda: betting_agent.settle_bets(session)),
        "settle_props": _step(session, "settle-props", lambda: props_agent.settle_prop_bets(session)),
        "news": _step(session, "news", lambda: news_agent.sync_news(session)),
    }


def _choose(session: Session, on: date, data, **kinds) -> dict:
    result = picks.make_picks(session, on, data=data, **kinds)
    result["picks"] = [digest.pick_label(c) for c in result["picks"]]
    result["leans"] = [digest.pick_label(c) for c in result["leans"]]
    return result


def run_morning(session: Session, on: date | None = None) -> dict:
    """Catch up so the site has last night by breakfast, then the spreads: read the
    news about tonight's teams, predict the games, buy the lines, and text any spread
    picks (nothing is sent when there are none)."""
    on = on or date.today()
    steps = _catch_up(session)
    teams = _slate_teams(session, on)
    if not teams:
        return steps
    data = load_props_data(session)
    steps |= {
        "signals": _step(
            session, "news-signals", lambda: news_agent.extract_signals(session, team_ids=teams)),
        "predict": _step(session, "predict", lambda: [
            p.game_id for p in analysis_agent.run_predictions(session, on, data=data)]),
        # Prices last, so they are as fresh as they can be when the picks are made.
        "odds": _step(session, "ingest-odds", lambda: data_agent.sync_odds(session)),
        "picks": _step(session, "picks", lambda: _choose(session, on, data, props=False)),
    }
    if (steps["picks"].get("result") or {}).get("placed"):
        steps["notify"] = _step(session, "notify", lambda: _send_digest(session, on))
    return steps


def run_daily(session: Session, on: date | None = None) -> dict:
    """Catch up, then the props: results → settlement → news → prop prices → any prop
    picks → the day's card, spreads from the morning included."""
    on = on or date.today()
    steps = _catch_up(session)
    teams = _slate_teams(session, on)
    if not teams:
        # Nothing to price: don't fetch odds or pay a model to read news nobody will use.
        return steps

    data = load_props_data(session)  # one read of the box-score history, last night's included
    steps |= {
        "signals": _step(
            session, "news-signals", lambda: news_agent.extract_signals(session, team_ids=teams)),
        "prop_odds": _step(session, "prop-odds", lambda: props_agent.sync_prop_odds(session, data=data)),
        "picks": _step(session, "picks", lambda: _choose(session, on, data, games=False)),
    }
    new = bool((steps["picks"].get("result") or {}).get("placed"))
    steps["notify"] = _step(session, "notify", lambda: _send_digest(session, on, quiet=not new))
    return steps


def _send_digest(session: Session, on: date, quiet: bool = False) -> dict:
    """The day's message; one with nothing new (no bets, or only the morning's spreads
    again) goes out quietly."""
    text = digest.best_bets(session, on)
    return {"text": notify.send(text, quiet=quiet or digest.NO_BETS in text)}


def _game_odds(session: Session, on: date) -> dict:
    """Game-line snapshot — skipped on a day with nothing left to play, when it
    would spend credits pricing games we aren't betting."""
    if not _slate_teams(session, on):
        return {"skipped": "no games left today"}
    return data_agent.sync_odds(session)


# Each pre-game run prices only the games tipping soon, so with runs two hours apart
# (3:45, 5:45 PM Pacific) a game is bought once, by the run nearest its tip. The extra
# quarter hour lets the last run reach the 8 PM tip-offs.
_CLOSE_WINDOW_HOURS = 2.25


def run_close(session: Session, on: date | None = None) -> dict:
    """Near tip: the latest news, the late-scratch check, then the snapshots that
    become the closing prices. Cheap: the injury report and the feeds are free, Claude
    reads only articles new since the last run about teams still to play, game lines
    are one request, and props re-price only the markets we hold bets in."""
    on = on or date.today()
    teams = _slate_teams(session, on)

    def recheck() -> dict:
        updates = picks.recheck(session, on)
        sent = notify.send(digest.pick_update(on, updates), kind="update") if updates else None
        return {"updates": updates, "text": sent}

    steps = {
        "rosters": _step(session, "rosters", lambda: data_agent.sync_rosters(session)),
        "injuries": _step(session, "injuries", lambda: data_agent.sync_injuries(session)),
        "news": _step(session, "news", lambda: news_agent.sync_news(session)),
    }
    if teams:
        # Read before the re-check, so a reporter's late scratch can stop a pick.
        steps["signals"] = _step(
            session, "news-signals", lambda: news_agent.extract_signals(session, team_ids=teams))
    return steps | {
        "recheck": _step(session, "recheck", recheck),
        "odds": _step(session, "ingest-odds", lambda: _game_odds(session, on)),
        "prop_odds": _step(
            session, "prop-odds", lambda: props_agent.sync_prop_odds(
                session, only_open_bets=True, window_hours=_CLOSE_WINDOW_HOURS)
        ),
    }
