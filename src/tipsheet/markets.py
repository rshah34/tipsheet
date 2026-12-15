"""Market math: convert betting odds to fair (de-vigged) probabilities and a
consensus line across sportsbooks. Shared by the Analysis Agent (edge at
prediction time) and the Evaluation Agent (closing-line value / CLV).
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import NormalDist

from tipsheet.db.models import Odds
from tipsheet.features.games import MARGIN_SD


def american_to_implied_prob(odds: int) -> float:
    """Convert American moneyline odds to an implied win probability (incl. vig)."""
    if odds < 0:
        return -odds / (-odds + 100)
    return 100 / (odds + 100)


def devig_two_way(p_home: float, p_away: float) -> tuple[float, float]:
    """Normalize a two-way implied-probability pair to remove the bookmaker vig."""
    total = p_home + p_away
    if total <= 0:
        return 0.5, 0.5
    return p_home / total, p_away / total


def latest_spreads(odds_rows: list[Odds], closing_only: bool = False) -> dict[str, tuple[float, float, float]]:
    """sportsbook -> (home line, home decimal, away decimal) from each book's newest spread."""
    rows = [r for r in odds_rows if r.spread_home is not None
            and r.spread_home_price is not None and r.spread_away_price is not None
            and (r.is_closing_line or not closing_only)]
    latest: dict[str, Odds] = {}
    for r in rows:
        if r.sportsbook not in latest or r.captured_at > latest[r.sportsbook].captured_at:
            latest[r.sportsbook] = r
    return {book: (float(r.spread_home), 1 / american_to_implied_prob(r.spread_home_price),
                   1 / american_to_implied_prob(r.spread_away_price))
            for book, r in latest.items()}


def cover_prob(home_margin: float, home_line: float) -> float:
    """P(home covers `home_line`) when results spread normally around `home_margin`."""
    return NormalDist().cdf((home_margin + home_line) / MARGIN_SD)


def market_margin(spreads: dict[str, tuple[float, float, float]]) -> float | None:
    """The home margin the market expects: each book's line and de-vigged price read as
    a margin, averaged. Books hang different lines, so they are compared in points."""
    if not spreads:
        return None
    inv = NormalDist().inv_cdf
    return sum(-line + MARGIN_SD * inv(devig_two_way(1 / h, 1 / a)[0])
               for line, h, a in spreads.values()) / len(spreads)


@dataclass
class MarketLine:
    home_win_prob: float | None  # de-vigged, consensus across books
    home_margin: float | None  # positive = home favored by N points
    n_books: int


def market_line_from_odds(odds_rows: list[Odds]) -> MarketLine:
    """Consensus market view from a set of odds snapshots (latest per book).

    Averages de-vigged moneyline probabilities and the point spread across books.
    Spread is expressed as home margin (positive = home favored), i.e. -spread_home.
    With no moneylines (only spreads are bought now), the win probability is read
    off the spread.
    """
    latest_by_book: dict[str, Odds] = {}
    for row in odds_rows:
        cur = latest_by_book.get(row.sportsbook)
        if cur is None or row.captured_at > cur.captured_at:
            latest_by_book[row.sportsbook] = row

    probs: list[float] = []
    margins: list[float] = []
    for row in latest_by_book.values():
        if row.home_moneyline is not None and row.away_moneyline is not None:
            p_home = american_to_implied_prob(row.home_moneyline)
            p_away = american_to_implied_prob(row.away_moneyline)
            probs.append(devig_two_way(p_home, p_away)[0])
        if row.spread_home is not None:
            margins.append(-float(row.spread_home))

    if not probs:
        margin = market_margin(latest_spreads(odds_rows))
        if margin is not None:
            probs = [cover_prob(margin, 0.0)]
    return MarketLine(
        home_win_prob=sum(probs) / len(probs) if probs else None,
        home_margin=sum(margins) / len(margins) if margins else None,
        n_books=len(latest_by_book),
    )
