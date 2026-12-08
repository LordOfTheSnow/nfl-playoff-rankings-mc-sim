"""Tests for the CP solver module."""

import json
from datetime import date
from functools import cache
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cp_solver import (
    ClinchStatus,
    CPSolverConfig,
    CPSolverResult,
    _solve_clinch_worker,
    solve_clinch,
    solve_clinch_all,
)
from src.data_client import Game, GameStatus
from src.nfl_teams import ALL_TEAMS, NFL_TEAMS, get_team_conference
from src.standings import compute_standings, determine_playoff_bracket


def _make_game(week: int, home: str = "Bills", away: str = "Chiefs") -> Game:
    """Helper to create a simple scheduled game for testing."""
    return Game(
        game_id=f"game_{week}_{home}_{away}",
        week=week,
        date=date(2024, 12, 1),
        home_team=home,
        away_team=away,
        status=GameStatus.SCHEDULED,
    )


class TestSolveClincWorker:
    """Tests for _solve_clinch_worker helper."""

    def test_returns_team_and_result_tuple(self):
        """Worker returns (team_name, CPSolverResult) tuple."""
        # Use a minimal game set that causes solve_clinch to run briefly
        games = [_make_game(18, "Bills", "Dolphins")]
        config = CPSolverConfig(time_limit=5)
        result = _solve_clinch_worker(("Bills", games, 17, config))
        assert isinstance(result, tuple)
        assert len(result) == 2
        assert result[0] == "Bills"
        assert isinstance(result[1], CPSolverResult)
        assert result[1].team == "Bills"

    def test_exception_returns_inconclusive(self):
        """Worker catches exceptions and returns INCONCLUSIVE status."""
        # Pass invalid data that will cause an error during solving
        config = CPSolverConfig(time_limit=1)
        with patch("src.cp_solver.solve_clinch", side_effect=RuntimeError("test error")):
            team, result = _solve_clinch_worker(("Bills", [], 17, config))
        assert team == "Bills"
        assert result.status == ClinchStatus.INCONCLUSIVE
        assert "test error" in result.error


class TestSolveClincAll:
    """Tests for solve_clinch_all bulk solver."""

    def test_returns_dict_with_all_32_teams(self):
        """solve_clinch_all returns results for all 32 teams."""
        # Create a minimal game set - just enough for the function to run
        # We'll use a very short time limit so it finishes quickly
        games = [_make_game(18, "Bills", "Dolphins")]
        config = CPSolverConfig(time_limit=2)
        results = solve_clinch_all(games, cutoff_week=17, config=config)
        assert isinstance(results, dict)
        assert len(results) == 32
        for team in ALL_TEAMS:
            assert team in results
            assert isinstance(results[team], CPSolverResult)
            assert results[team].team == team

    def test_individual_failures_do_not_affect_others(self):
        """_solve_clinch_worker catches exceptions so other teams still get results.

        Since multiprocessing spawns separate processes that don't inherit mocks,
        we test the worker function directly to verify error isolation.
        """
        config = CPSolverConfig(time_limit=2)

        # Test the worker function directly with a mock that raises
        with patch("src.cp_solver.solve_clinch", side_effect=RuntimeError("Simulated failure")):
            team, result = _solve_clinch_worker(("Bills", [], 17, config))

        # The worker should catch the exception and return INCONCLUSIVE
        assert team == "Bills"
        assert result.status == ClinchStatus.INCONCLUSIVE
        assert "Simulated failure" in result.error

        # Other teams still work fine (using real solve_clinch)
        games = [_make_game(18, "Bills", "Dolphins")]
        team2, result2 = _solve_clinch_worker(("Chiefs", games, 17, config))
        assert team2 == "Chiefs"
        assert isinstance(result2, CPSolverResult)
        # Chiefs result is independent — it's not INCONCLUSIVE from Bills' failure
        assert result2.team == "Chiefs"

    def test_result_values_have_valid_status(self):
        """All results have a valid ClinchStatus."""
        games = [_make_game(18, "Bills", "Dolphins")]
        config = CPSolverConfig(time_limit=2)
        results = solve_clinch_all(games, cutoff_week=17, config=config)
        valid_statuses = {
            ClinchStatus.CLINCHED,
            ClinchStatus.ELIMINATED,
            ClinchStatus.ALIVE,
            ClinchStatus.INCONCLUSIVE,
        }
        for team, result in results.items():
            assert result.status in valid_statuses, (
                f"Team {team} has invalid status: {result.status}"
            )

    def test_results_can_be_grouped_by_conference(self):
        """Results include teams from both conferences that can be grouped."""
        games = [_make_game(18, "Bills", "Dolphins")]
        config = CPSolverConfig(time_limit=2)
        results = solve_clinch_all(games, cutoff_week=17, config=config)

        afc_results = {
            team: r for team, r in results.items()
            if get_team_conference(team) == "AFC"
        }
        nfc_results = {
            team: r for team, r in results.items()
            if get_team_conference(team) == "NFC"
        }

        assert len(afc_results) == 16
        assert len(nfc_results) == 16

        # Verify alphabetical sorting works
        afc_sorted = sorted(afc_results.keys())
        nfc_sorted = sorted(nfc_results.keys())
        assert len(afc_sorted) == 16
        assert len(nfc_sorted) == 16

    def test_raises_runtime_error_when_ortools_unavailable(self):
        """solve_clinch_all raises RuntimeError if OR-Tools not installed."""
        games = [_make_game(18, "Bills", "Dolphins")]
        with patch("src.cp_solver.ORTOOLS_AVAILABLE", False):
            with pytest.raises(RuntimeError, match="OR-Tools is not installed"):
                solve_clinch_all(games, cutoff_week=17)


@cache
def _season(year: int) -> tuple[Game, ...]:
    """A real season from tests/fixtures (2026: as of week 13)."""
    path = Path(__file__).parent / "fixtures" / f"season_{year}.json"
    return tuple(
        Game(
            game_id=str(i), week=week, date=date(year, 9, 1),
            home_team=home, away_team=away, status=GameStatus(status),
            home_score=home_score, away_score=away_score,
            home_points=home_score, away_points=away_score,
        )
        for i, (week, away, home, status, away_score, home_score)
        in enumerate(json.loads(path.read_text()))
    )


@cache
def _solve_season(year: int, cutoff_week: int) -> dict[str, CPSolverResult]:
    return solve_clinch_all(list(_season(year)), cutoff_week)


def _teams_with(results: dict[str, CPSolverResult], status: ClinchStatus) -> set[str]:
    return {team for team, result in results.items() if result.status == status}


class TestRealSeasons:
    """Statuses the earlier, wins-only solver got wrong, on real schedules."""

    def test_2026_week_13_eliminations_decided_by_tiebreakers(self):
        """Titans and Cardinals can still tie for the last spot, but lose the tie.

        Titans (best case 7-10) can't match the Patriots' conference record.
        Cardinals (best case 8-9) need a three-way tie with the Seahawks and
        Rams, which the Seahawks win on head-to-head among the three.
        """
        results = _solve_season(2026, 13)
        assert _teams_with(results, ClinchStatus.ELIMINATED) == {
            "Dolphins", "Chargers", "Titans", "Cardinals",
        }
        assert _teams_with(results, ClinchStatus.CLINCHED) == set()

    @pytest.mark.parametrize(("year", "cutoff_week", "team"), [
        (2020, 16, "Cardinals"),  # really missed the playoffs
        (2020, 16, "Bears"),
        (2020, 15, "Buccaneers"),
        (2025, 15, "Seahawks"),
    ])
    def test_not_clinched_while_weak_division_winners_can_take_spots(
        self, year, cutoff_week, team
    ):
        """Four teams ahead can be enough to miss out, not seven: division
        winners get in even with a worse record."""
        result = solve_clinch(team, list(_season(year)), cutoff_week)
        assert result.status == ClinchStatus.ALIVE

    def test_not_eliminated_while_a_tied_game_keeps_the_team_level(self):
        """Colts 2022: ties count as half a win when comparing records."""
        result = solve_clinch("Colts", list(_season(2022)), 15)
        assert result.status == ClinchStatus.ALIVE

    @pytest.mark.parametrize(("year", "cutoff_week"), [(2020, 16), (2022, 17), (2025, 17)])
    def test_consistent_with_how_the_season_ended(self, year, cutoff_week):
        """Covers a 16-game season (2020) and one with a cancelled game (2022)."""
        games = list(_season(year))
        bracket = determine_playoff_bracket(compute_standings(games), all_games=games)
        seeds = {s.team: s.seed for s in bracket.afc_seeds + bracket.nfc_seeds}

        results = _solve_season(year, cutoff_week)
        assert _teams_with(results, ClinchStatus.CLINCHED)
        assert _teams_with(results, ClinchStatus.CLINCHED) <= seeds.keys()
        assert _teams_with(results, ClinchStatus.ELIMINATED).isdisjoint(seeds)
        for team, result in results.items():
            if result.clinched_division:
                assert seeds[team] <= 4
            if result.clinched_homefield:
                assert seeds[team] == 1
        for divisions in NFL_TEAMS.values():
            for members in divisions.values():
                assert sum(results[t].clinched_division for t in members) <= 1

    def test_future_results_do_not_leak_into_an_earlier_cutoff(self):
        """Scores of games after the cutoff must not affect the answer."""
        games = list(_season(2025))
        hidden = [
            g if g.week <= 16 else Game(
                game_id=g.game_id, week=g.week, date=g.date, home_team=g.home_team,
                away_team=g.away_team, status=GameStatus.SCHEDULED,
            )
            for g in games
        ]
        for team in ("Seahawks", "Rams", "Titans"):
            assert (
                solve_clinch(team, games, 16).status == solve_clinch(team, hidden, 16).status
            )
