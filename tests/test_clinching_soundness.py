"""Every clinching scenario must guarantee the spot: the team makes the
playoffs whatever happens in every open game the scenario doesn't name, for
every way of reaching its record group's W-L-T that fits the team's own-game
conditions.

Two ways this used to fail:

- Scenarios were reduced by flipping one game at a time in a single
  qualifying season, which drops results that only matter together (a rival
  winning out). Colts 2026 at week 14 got "Steelers lose out, Jaguars beat
  the Texans" -- and still missed the playoffs if the Raiders won out.
- A scenario found for one way of reaching a record ("3-1, losing to the
  Jets") was shown for the whole record. Patriots 2026 at week 14 need to
  beat the Chiefs for some 3-1 scenarios; losing to them instead breaks them.
"""

import itertools
import json
import random
from datetime import date
from functools import cache
from pathlib import Path

import pytest

import src.clinching as clinching
from src.cp_solver import ScenarioProver, _is_open
from src.data_client import Game, GameStatus
from src.nfl_teams import NFL_TEAMS, get_team_conference
from src.team_strength import TeamStrengthCalculator

Outcome = tuple[str, str | None, bool]
Record = tuple[int, int, int]

CUTOFF = 14


@cache
def _season(name: str) -> tuple[Game, ...]:
    """A real season from tests/fixtures (same format as test_cp_solver)."""
    path = Path(__file__).parent / "fixtures" / f"season_{name}.json"
    return tuple(
        Game(
            game_id=str(i), week=week, date=date(2026, 9, 1),
            home_team=home, away_team=away, status=GameStatus(status),
            home_score=home_score, away_score=away_score,
            home_points=home_score, away_points=away_score,
        )
        for i, (week, away, home, status, away_score, home_score)
        in enumerate(json.loads(path.read_text()))
    )


def _own_assignments(
    team: str, games: list[Game], fixed: list[Outcome], record: Record,
) -> list[list[Outcome]]:
    """Every result of the team's open games not in `fixed` that, together
    with `fixed`, gives exactly `record`."""
    fixed_by_id = {game_id: (winner, is_tie) for game_id, winner, is_tie in fixed}
    own = [g for g in games if _is_open(g, CUTOFF) and team in (g.home_team, g.away_team)]
    free = [g for g in own if g.game_id not in fixed_by_id]

    def tally(results: list[tuple[str | None, bool]]) -> Record:
        wins = sum(not tie and winner == team for winner, tie in results)
        ties = sum(tie for _, tie in results)
        return wins, len(results) - wins - ties, ties

    assignments = []
    for combo in itertools.product(range(3), repeat=len(free)):
        outcomes = [
            (g.game_id, g.home_team, True) if k == 2
            else (g.game_id, team if k == 0 else (g.away_team if g.home_team == team else g.home_team), False)
            for g, k in zip(free, combo)
        ]
        results = [fixed_by_id[g.game_id] for g in own if g.game_id in fixed_by_id]
        results += [(winner, tie) for _, winner, tie in outcomes]
        if tally(results) == record:
            assignments.append(outcomes)
    return assignments


def _counterexample(
    team: str, games: list[Game], fixed: list[Outcome], record: Record, trials: int = 200,
) -> list[Outcome] | None:
    """A completion of the open games not in `fixed`, keeping the team's
    record, in which the team misses the playoffs (by the real tiebreakers),
    or None if none was found.

    Tries each rival winning all its free games, then random completions."""
    rng = random.Random(f"{team}-{record}-{sorted(fixed)}")
    own = _own_assignments(team, games, fixed, record)
    assert own, "the fixed results don't fit the record"
    fixed_ids = {game_id for game_id, _, _ in fixed}
    free = [
        g for g in games
        if _is_open(g, CUTOFF) and g.game_id not in fixed_ids
        and team not in (g.home_team, g.away_team)
    ]
    rivals = [
        t for division in NFL_TEAMS[get_team_conference(team)].values()
        for t in division if t != team
    ]

    def random_outcome(g: Game) -> Outcome:
        roll = rng.random()
        if roll < 0.05:
            return (g.game_id, g.home_team, True)
        return (g.game_id, g.home_team if roll < 0.525 else g.away_team, False)

    def completions():
        for rival in rivals:
            yield rng.choice(own) + [
                (g.game_id, rival, False) if rival in (g.home_team, g.away_team)
                else random_outcome(g)
                for g in free
            ]
        for _ in range(trials):
            yield rng.choice(own) + [random_outcome(g) for g in free]

    for completion in completions():
        if not clinching._check_universe_full(team, games, [], fixed + completion):
            return completion
    return None


def _scenarios_for_combo(team: str, combo_index: int, max_universes: int):
    """Clinching scenarios for one of the team's own-result combos, with
    seeded sampling so the test is reproducible."""
    games = list(_season("2026_week14"))
    contenders = clinching.identify_contenders(team, games, CUTOFF)
    team_games, other_games = clinching.get_relevant_games(team, games, CUTOFF, contenders)
    team_outcomes, *record = clinching._generate_team_records(team, team_games)[combo_index]
    completed = [g for g in games if g.week <= CUTOFF and g.status == GameStatus.COMPLETED]
    strengths = TeamStrengthCalculator().calculate(completed)
    qualifying = clinching._sample_qualifying_universes_full(
        team, games, team_outcomes, other_games, strengths, 1000, 0.34,
        random.Random(f"{team}-{combo_index}"), 0.0033,
    )
    scenarios = clinching._extract_minimal_scenarios(
        team, games, team_outcomes, other_games, qualifying[:max_universes],
        ScenarioProver(team, games, CUTOFF, record=tuple(record)),
    )
    return games, tuple(record), scenarios


def _as_outcomes(conditions: list[clinching.ClinchingCondition]) -> list[Outcome]:
    return [
        (c.game_id, c.home_team if c.is_tie else c.required_winner, c.is_tie)
        for c in conditions
    ]


class TestColts2026Week14:
    TEAM = "Colts"
    WIN_OUT = (4, 0, 0)

    def test_reported_scenario_is_not_a_guarantee(self):
        """Colts win out, Steelers lose out, Jaguars beat the Texans: the
        Raiders can still win out and finish ahead of the 8-9 Colts."""
        games = list(_season("2026_week14"))
        fixed = []
        for g in games:
            if not _is_open(g, CUTOFF) or self.TEAM in (g.home_team, g.away_team):
                continue
            if "Steelers" in (g.home_team, g.away_team):
                winner = g.away_team if g.home_team == "Steelers" else g.home_team
                fixed.append((g.game_id, winner, False))
            elif {g.home_team, g.away_team} == {"Texans", "Jaguars"}:
                fixed.append((g.game_id, "Jaguars", False))

        assert _counterexample(self.TEAM, games, fixed, self.WIN_OUT) is not None
        prover = ScenarioProver(self.TEAM, games, CUTOFF, record=self.WIN_OUT)
        assert not prover.guarantees(fixed)

    def test_every_scenario_holds_for_all_other_results(self):
        games, record, scenarios = _scenarios_for_combo(self.TEAM, 0, max_universes=20)
        assert record == self.WIN_OUT
        for scenario in scenarios:
            fixed = _as_outcomes(scenario.team_conditions + scenario.conditions)
            assert _counterexample(self.TEAM, games, fixed, record) is None, scenario


class TestPatriots2026Week14OwnResults:
    """3-1 is reached four ways; which game is lost can matter."""

    TEAM = "Patriots"

    def test_scenario_names_the_own_result_it_needs(self):
        games, record, scenarios = _scenarios_for_combo(self.TEAM, 3, max_universes=20)
        assert record == (3, 1, 0)
        beat_chiefs = [
            s for s in scenarios
            if any(c.home_team == "Chiefs" or c.away_team == "Chiefs" for c in s.team_conditions)
        ]
        assert beat_chiefs, scenarios
        for scenario in beat_chiefs:
            # Without "beat the Chiefs", losing to them instead breaks it
            others = _as_outcomes(scenario.conditions)
            assert _counterexample(self.TEAM, games, others, record) is not None, scenario
            assert _counterexample(
                self.TEAM, games, _as_outcomes(scenario.team_conditions) + others, record,
            ) is None, scenario


@pytest.mark.slow
@pytest.mark.parametrize(("team", "combo_index"), [
    ("Patriots", 0),  # win out: scenarios with one or two conditions
    ("Patriots", 3),  # 3-1
    ("Patriots", 4),  # 2-2
    ("Raiders", 0),
])
def test_scenarios_are_sound_and_minimal(team: str, combo_index: int):
    """No scenario can be beaten by the rest of the season (keeping the
    record), and none still holds with a condition removed (as far as the
    prover can tell)."""
    games, record, scenarios = _scenarios_for_combo(team, combo_index, max_universes=20)
    prover = ScenarioProver(team, games, CUTOFF, record=record)
    for scenario in scenarios:
        outcomes = _as_outcomes(scenario.team_conditions + scenario.conditions)
        assert outcomes
        assert _counterexample(team, games, outcomes, record) is None, scenario
        for i in range(len(outcomes)):
            assert not prover.guarantees(outcomes[:i] + outcomes[i + 1:]), scenario
