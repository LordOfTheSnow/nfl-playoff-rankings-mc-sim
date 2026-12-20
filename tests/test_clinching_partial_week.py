"""Clinching solver during a partly played cutoff week: games of that week that
haven't been played yet are still remaining, as in the Monte Carlo simulation."""

from datetime import date

from src.clinching import compute_clinching_scenarios, estimate_clinching, get_relevant_games
from src.data_client import Game, GameStatus


def _game(game_id: str, week: int, away: str, home: str, status: GameStatus) -> Game:
    scores = {}
    if status == GameStatus.COMPLETED:
        scores = dict(home_score=20, away_score=10, home_points=20, away_points=10)
    return Game(game_id=game_id, week=week, date=date(2026, 12, 20),
                home_team=home, away_team=away, status=status, **scores)


GAMES = [
    _game("early", 17, "Jets", "Bills", GameStatus.COMPLETED),
    _game("thursday", 18, "Texans", "Jaguars", GameStatus.COMPLETED),
    _game("colts", 18, "Colts", "Titans", GameStatus.SCHEDULED),
    _game("live", 18, "Broncos", "Chiefs", GameStatus.IN_PROGRESS),
    _game("cancelled", 18, "Browns", "Ravens", GameStatus.CANCELLED),
]


def test_unplayed_games_of_the_cutoff_week_are_remaining() -> None:
    contenders = ["Texans", "Jaguars", "Broncos", "Chiefs", "Browns", "Ravens", "Bills", "Jets"]
    team_games, other_games = get_relevant_games("Colts", GAMES, 18, contenders)
    assert [g.game_id for g in team_games] == ["colts"]
    assert [g.game_id for g in other_games] == ["live"]


def test_completed_games_after_the_cutoff_are_remaining() -> None:
    _, other_games = get_relevant_games("Colts", GAMES, 17, ["Jaguars", "Chiefs"])
    assert [g.game_id for g in other_games] == ["thursday", "live"]


def test_solver_and_estimate_include_the_teams_unplayed_game() -> None:
    result = compute_clinching_scenarios("Colts", GAMES, 18, num_workers=1)
    assert {(rg.wins, rg.losses, rg.ties) for rg in result.record_groups} == {(1, 0, 0), (0, 1, 0), (0, 0, 1)}
    estimate = estimate_clinching("Colts", GAMES, 18)
    assert estimate["team_games"] == 1
    assert estimate["team_record_combos"] == 3
