"""A record only "clinches regardless" if every checked universe qualifies, for
any number of samples, and after re-verification with full tiebreakers."""

from datetime import date
from unittest.mock import patch

import pytest

import src.clinching as clinching
from src.data_client import Game, GameStatus

GAME = Game(game_id="other", week=18, date=date(2026, 1, 3), home_team="Jets", away_team="Bills",
            status=GameStatus.SCHEDULED)
UNIVERSE = [("other", "Jets", False)]


def _solve(num_samples: int, fast_hits: int, full_hits: int) -> dict:
    """Run one team record with a given number of qualifying samples per pass."""
    with (
        patch.object(clinching, "_sample_qualifying_universes", return_value=[UNIVERSE] * fast_hits),
        patch.object(clinching, "_sample_qualifying_universes_full", return_value=[UNIVERSE] * full_hits),
        patch.object(clinching, "_check_universe", return_value=True),
        patch.object(clinching, "_check_universe_full", return_value=True),
    ):
        return clinching._process_team_record_batch(
            ("Colts", [GAME], [([], 1, 0, 0)], [GAME], True, {}, num_samples, 50.0, 0.34, 0.005)
        )[0]


@pytest.mark.parametrize("num_samples", [100, 2_000, clinching.MC_SAMPLES, 50_000])
class TestClinchesRegardless:
    def test_confirmed_by_full_tiebreakers(self, num_samples: int) -> None:
        result = _solve(num_samples, num_samples, num_samples)
        assert result["clinches_regardless"] is True
        assert result["_used_full_tiebreakers"] is True

    def test_not_when_full_tiebreakers_disagree_in_some_cases(self, num_samples: int) -> None:
        result = _solve(num_samples, num_samples, num_samples // 2)
        assert result["_used_full_tiebreakers"] is True
        assert result["clinches_regardless"] is False
        assert result["no_path"] is False

    def test_no_path_when_full_tiebreakers_never_qualify(self, num_samples: int) -> None:
        result = _solve(num_samples, num_samples, 0)
        assert result["clinches_regardless"] is False
        assert result["no_path"] is True
