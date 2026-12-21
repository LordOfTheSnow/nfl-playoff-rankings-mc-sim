"""CP-SAT based clinching/elimination solver.

Uses Google OR-Tools CP-SAT to determine whether an NFL team has
mathematically clinched or been eliminated from playoff contention.

1. The real standings engine plays out a few seasons chosen to contradict a
   clinch or elimination. Finding one settles the question.
2. Otherwise CP-SAT tries to prove the claim on a model of how the playoff
   field is filled, including the first tiebreakers. The model allows every
   outcome that is really possible (and some that aren't), so a status is
   only reported when it is proven; anything else stays "alive".
"""

from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from itertools import combinations
from multiprocessing import Pool
from typing import Any

from src.data_client import Game, GameStatus, derive_season_weeks
from src.nfl_teams import ALL_TEAMS, NFL_TEAMS, get_team_conference
from src.standings import compute_standings, determine_playoff_bracket

logger = logging.getLogger(__name__)

# OR-Tools import guard: the package is an optional dependency.
# All non-CP-solver endpoints remain operational when ortools is not installed.
try:
    from ortools.sat.python import cp_model  # noqa: F401

    ORTOOLS_AVAILABLE = True
except ImportError:
    ORTOOLS_AVAILABLE = False


class ClinchStatus(Enum):
    """Clinch/elimination status for a team."""

    CLINCHED = "clinched"
    ELIMINATED = "eliminated"
    ALIVE = "alive"
    INCONCLUSIVE = "inconclusive"


@dataclass
class CPSolverResult:
    """Result from the CP solver for a single team.

    Attributes:
        team: Team name.
        status: Clinch/elimination status.
        clinched: True if team has clinched a playoff spot.
        eliminated: True if team is eliminated from contention.
        clinched_division: True if team has clinched their division title.
        clinched_homefield: True if team has clinched the #1 seed (homefield advantage).
        exhaustive: True if the solver completed all record groups.
        solve_time_ms: Wall-clock solve time in milliseconds.
        num_variables: Number of CP-SAT variables in the model.
        minimum_seed: Minimum possible seed (1-7) if clinched, None otherwise.
        magic_number: Wins needed to clinch (if alive and derivable), None otherwise.
        error: Error message if solver timed out or failed, None otherwise.
        record_groups_completed: How many record groups were fully processed.
        record_groups_total: Total number of record groups to process.
    """

    team: str
    status: ClinchStatus = ClinchStatus.ALIVE
    clinched: bool = False
    eliminated: bool = False
    clinched_division: bool = False
    clinched_homefield: bool = False
    exhaustive: bool = True
    solve_time_ms: int = 0
    num_variables: int = 0
    minimum_seed: int | None = None
    magic_number: int | None = None
    error: str | None = None
    record_groups_completed: int = 0
    record_groups_total: int = 0


@dataclass
class CPSolverConfig:
    """Configuration for the CP solver.

    Attributes:
        time_limit: Maximum wall-clock seconds for the solver (1-300).
        enumeration_threshold: Max remaining games for exhaustive search.
    """

    time_limit: int = 30
    enumeration_threshold: int = 13


# Bump whenever a change to this module or to the tiebreakers in standings.py
# can alter a result: cached rows written by a different version are ignored (see Cache.get_cp_result).
SOLVER_VERSION = 5

# Seasons simulated per question while looking for a counterexample before
# attempting a proof (see _find_counterexamples).
_COUNTEREXAMPLE_TRIALS = 24

# A cross-division tie only uses the common-games step with at least this many.
_MIN_COMMON_OPPONENTS = 4

# Valid team names set for O(1) lookup
_VALID_TEAMS: frozenset[str] = frozenset(ALL_TEAMS)


def _is_open(game: Game, cutoff_week: int) -> bool:
    """True if the game's result is still undecided as of cutoff_week.

    A cancelled game is never made up, so it isn't open (nor does it count).
    """
    if game.status == GameStatus.CANCELLED:
        return False
    return game.week > cutoff_week or game.status != GameStatus.COMPLETED


class _PlayoffFieldModel:
    """CP-SAT model of how one conference's playoff field is filled.

    Follows the NFL procedure: each division is put in order (first place is
    the champion), then three wild cards are picked one at a time, each time
    comparing only the best team left in every division.

    The model is a *relaxation*: every real final table is a solution, but a
    solution may be impossible in reality, because only the first tiebreakers
    are modeled (division ties: head-to-head, division, common-games and
    conference record; conference ties: head-to-head, conference and
    common-games record). Ties that survive those may go either way. So
    INFEASIBLE is a proof, while FEASIBLE proves nothing.

    Records are compared as points (win 2, tie 1) relative to games played,
    i.e. by win percentage, without fractions.
    """

    def __init__(self, conference: str, all_games: list[Game], cutoff_week: int) -> None:
        self.model = cp_model.CpModel()
        self._divisions = {d: list(ts) for d, ts in NFL_TEAMS[conference].items()}
        self._division_of = {t: d for d, ts in self._divisions.items() for t in ts}
        self._teams = list(self._division_of)

        # team -> [(opponent, points expression)]
        self._results: dict[str, list[tuple[str, Any]]] = {t: [] for t in self._teams}
        # open game_id -> (home team, away team, home win, away win, tie literals)
        self._outcomes: dict[str, tuple[str, str, Any, Any, Any]] = {}
        self.num_games = 0
        self._add_games(all_games, cutoff_week)

        self._points = {t: self._record(t, None) for t in self._teams}
        self._conference = {t: self._record(t, set(self._teams)) for t in self._teams}

        self._tied: dict[tuple[str, str], Any] = {}
        self._above: dict[tuple[str, str], Any] = {}
        self._add_record_comparisons()

        # _place[team][i]: team finishes in place i (0 = champion) of its division
        self._place: dict[str, list[Any]] = {}
        for members in self._divisions.values():
            self._add_division_order(members)

        self._may_outrank: dict[tuple[str, str], Any] = {}
        self._wins_two_way_tie: dict[tuple[str, str], Any] = {}
        self._add_conference_tiebreakers()

        champions = {t: self._place[t][0] for t in self._teams}
        top_division = [self.model.new_bool_var(f"top_{d}") for d in self._divisions]
        self._top_seed = self._add_pick(champions, dict(zip(self._divisions, top_division)))
        self._wild_cards = self._add_wild_cards()

    # --- Questions -------------------------------------------------------

    def require_playoffs(self, team: str, makes_it: bool) -> None:
        ways_in = [self._place[team][0]] + [pick[team] for pick in self._wild_cards]
        if makes_it:
            self.model.add_bool_or(ways_in)
        else:
            self.model.add_bool_and([w.negated() for w in ways_in])

    def require_not_champion(self, team: str) -> None:
        self.model.add(self._place[team][0] == 0)

    def require_not_top_seed(self, team: str) -> None:
        self.model.add(self._top_seed[team] == 0)

    def outcome_literal(self, game_id: str, winner: str | None, is_tie: bool) -> Any | None:
        """The literal "this open game ends this way", in the outcome-tuple
        format of compute_standings' simulated_outcomes (a tie names the home
        team as winner). None if the game isn't open or involves no team of
        this conference, so its result can't change the playoff field."""
        literals = self._outcomes.get(game_id)
        if literals is None:
            return None
        home, _, home_win, away_win, tie = literals
        if is_tie:
            return tie
        return home_win if winner == home else away_win

    def require_record(self, team: str, wins: int, losses: int, ties: int) -> None:
        """The team's open games end with exactly this many wins, losses and ties."""
        own = [
            (home_win, away_win, tie) if team == home else (away_win, home_win, tie)
            for home, away, home_win, away_win, tie in self._outcomes.values()
            if team in (home, away)
        ]
        if len(own) != wins + losses + ties:
            raise ValueError(
                f"{team} has {len(own)} open games, not {wins + losses + ties}"
            )
        if own:
            self.model.add(sum(win for win, _, _ in own) == wins)
            self.model.add(sum(tie for _, _, tie in own) == ties)

    # --- Records ---------------------------------------------------------

    def _add_games(self, all_games: list[Game], cutoff_week: int) -> None:
        for game in all_games:
            home, away = game.home_team, game.away_team
            if home not in self._results and away not in self._results:
                continue
            if _is_open(game, cutoff_week):
                home_win, away_win, tie = (
                    self.model.new_bool_var(f"{kind}_{game.game_id}")
                    for kind in ("home", "away", "tie")
                )
                self.model.add_exactly_one(home_win, away_win, tie)
                self._outcomes[game.game_id] = (home, away, home_win, away_win, tie)
                home_points: Any = 2 * home_win + tie
                away_points: Any = 2 * away_win + tie
                self.num_games += 1
            elif game.home_score is None or game.away_score is None:
                continue
            else:
                margin = game.home_score - game.away_score
                home_points = 1 + (margin > 0) - (margin < 0)
                away_points = 2 - home_points
            if home in self._results:
                self._results[home].append((away, home_points))
            if away in self._results:
                self._results[away].append((home, away_points))

    def _record(self, team: str, opponents: set[str] | None) -> tuple[Any, int]:
        """(points, games) of a team, optionally only against some opponents."""
        results = [p for opp, p in self._results[team] if opponents is None or opp in opponents]
        points = self.model.new_int_var(0, 2 * len(results), "")
        self.model.add(points == sum(results))
        # A team without games counts as 0%, as in the standings engine
        return points, max(len(results), 1)

    def _common_opponents(self, teams: list[str]) -> set[str]:
        opponent_sets = [{opp for opp, _ in self._results[t]} for t in teams]
        return set.intersection(*opponent_sets) - set(teams)

    def _add_record_comparisons(self) -> None:
        for a, b in combinations(self._teams, 2):
            (pa, na), (pb, nb) = self._points[a], self._points[b]
            above, below, tied = (self.model.new_bool_var("") for _ in range(3))
            self.model.add_exactly_one(above, below, tied)
            self.model.add(pa * nb > pb * na).only_enforce_if(above)
            self.model.add(pa * nb < pb * na).only_enforce_if(below)
            self.model.add(pa * nb == pb * na).only_enforce_if(tied)
            self._above[a, b], self._above[b, a] = above, below
            self._tied[a, b] = self._tied[b, a] = tied

    def _require_tiebreak_win(
        self,
        team: str,
        rivals: list[str],
        steps: list[dict[str, tuple[Any, int]]],
        conditions: list[Any],
    ) -> None:
        """If conditions hold, team must survive steps against tied rivals.

        At the first step that separates anyone, team has to be (one of) the
        best. With several rivals the rest of the procedure after a partial
        separation is left open, which keeps this a relaxation.
        """
        active = list(conditions)
        for step in steps:
            points, games = step[team]
            all_level = self.model.new_bool_var("")
            separated = [all_level]
            for rival in rivals:
                rival_points, rival_games = step[rival]
                mine, theirs = points * rival_games, rival_points * games
                self.model.add(mine >= theirs).only_enforce_if(active)
                self.model.add(mine == theirs).only_enforce_if(all_level)
                better = self.model.new_bool_var("")
                self.model.add(mine > theirs).only_enforce_if(better)
                separated.append(better)
            self.model.add_bool_or(separated).only_enforce_if(active)
            active.append(all_level)

    def _head_to_head(self, teams: list[str]) -> dict[str, tuple[Any, int]] | None:
        """Head-to-head records, or None unless all the teams play each other."""
        for a, b in combinations(teams, 2):
            if not any(opp == b for opp, _ in self._results[a]):
                return None
        return {t: self._record(t, set(teams)) for t in teams}

    # --- Division order --------------------------------------------------

    def _add_division_order(self, members: list[str]) -> None:
        model = self.model
        size = len(members)
        place = {t: [model.new_bool_var(f"place{i}_{t}") for i in range(size)] for t in members}
        for t in members:
            model.add_exactly_one(place[t])
        for i in range(size):
            model.add_exactly_one(place[t][i] for t in members)
        self._place.update(place)

        ahead: dict[tuple[str, str], Any] = {}
        for a, b in combinations(members, 2):
            a_first = model.new_bool_var("")
            place_a = sum(i * v for i, v in enumerate(place[a]))
            place_b = sum(i * v for i, v in enumerate(place[b]))
            model.add(place_a < place_b).only_enforce_if(a_first)
            model.add(place_a > place_b).only_enforce_if(a_first.negated())
            ahead[a, b], ahead[b, a] = a_first, a_first.negated()

        division = set(members)
        division_record = {t: self._record(t, division) for t in members}

        for team in members:
            rivals = [t for t in members if t != team]
            # beats_tied[r]: r is level with team on record but placed behind it
            beats_tied = {}
            for rival in rivals:
                model.add_implication(ahead[team, rival], self._above[rival, team].negated())
                both = model.new_bool_var("")
                model.add_bool_and(ahead[team, rival], self._tied[team, rival]).only_enforce_if(both)
                model.add_bool_or(
                    ahead[team, rival].negated(), self._tied[team, rival].negated(), both
                )
                beats_tied[rival] = both

            # The tiebreakers depend on exactly who is tied, so handle each
            # possible group of tied rivals separately.
            for count in range(1, len(rivals) + 1):
                for group in combinations(rivals, count):
                    tied_teams = [team, *group]
                    steps = []
                    head_to_head = self._head_to_head(tied_teams)
                    if head_to_head:
                        steps.append(head_to_head)
                    steps.append({t: division_record[t] for t in tied_teams})
                    common = self._common_opponents(tied_teams)
                    if common:
                        steps.append({t: self._record(t, common) for t in tied_teams})
                    steps.append({t: self._conference[t] for t in tied_teams})
                    exactly_this_group = [
                        beats_tied[r] if r in group else beats_tied[r].negated() for r in rivals
                    ]
                    self._require_tiebreak_win(team, list(group), steps, exactly_this_group)

    # --- Conference comparisons ------------------------------------------

    def _add_conference_tiebreakers(self) -> None:
        """Conditions for picking one team over another from another division."""
        model = self.model
        for a in self._teams:
            for b in self._teams:
                if self._division_of[a] == self._division_of[b]:
                    continue
                head_to_head = self._head_to_head([a, b])

                # In a tie of any size, a can only be picked over b if it has
                # at least b's conference record, or beat b: before the
                # conference-record step a team only drops out by losing to
                # every team still tied, which includes the eventual pick.
                reasons = [self._above[a, b]]
                better_conference = model.new_bool_var("")
                (pa, na), (pb, nb) = self._conference[a], self._conference[b]
                model.add(pa * nb >= pb * na).only_enforce_if(better_conference)
                reasons.append(better_conference)
                if head_to_head:
                    beat = model.new_bool_var("")
                    model.add(
                        head_to_head[a][0] > head_to_head[b][0]
                    ).only_enforce_if(beat)
                    reasons.append(beat)
                may_outrank = model.new_bool_var("")
                model.add_implication(may_outrank, self._above[b, a].negated())
                model.add_bool_or(reasons).only_enforce_if(may_outrank)
                self._may_outrank[a, b] = may_outrank

                # With only these two tied, the steps apply in strict order.
                steps = [head_to_head] if head_to_head else []
                steps.append({t: self._conference[t] for t in (a, b)})
                common = self._common_opponents([a, b])
                if len(common) >= _MIN_COMMON_OPPONENTS:
                    steps.append({t: self._record(t, common) for t in (a, b)})
                wins_tie = model.new_bool_var("")
                self._require_tiebreak_win(a, [b], steps, [wins_tie])
                self._wins_two_way_tie[a, b] = wins_tie

    def _add_pick(self, leaders: dict[str, Any], picked_division: dict[str, Any]) -> dict[str, Any]:
        """Pick the best of the division leaders (exactly one per division).

        Args:
            leaders: team -> literal "is its division's leader for this pick".
            picked_division: division -> literal "the pick comes from here".

        Returns:
            team -> literal "is the pick".
        """
        model = self.model
        model.add_exactly_one(picked_division.values())
        picks = {}
        for t in self._teams:
            from_division = picked_division[self._division_of[t]]
            pick = model.new_bool_var("")
            model.add_implication(pick, leaders[t])
            model.add_implication(pick, from_division)
            model.add_bool_or(leaders[t].negated(), from_division.negated(), pick)
            picks[t] = pick

        # level[d]: division d's leader has the same record as the pick
        level = {d: model.new_bool_var("") for d in self._divisions}
        for a in self._teams:
            for b in self._teams:
                div_a, div_b = self._division_of[a], self._division_of[b]
                if div_a == div_b:
                    continue
                compared = [picks[a], leaders[b]]
                tied = self._tied[a, b]
                model.add_bool_and(self._may_outrank[a, b]).only_enforce_if(compared)
                model.add_bool_and(level[div_b]).only_enforce_if([*compared, tied])
                model.add_bool_and(level[div_b].negated()).only_enforce_if(
                    [*compared, tied.negated()]
                )
                nobody_else = [
                    level[d].negated() for d in self._divisions if d not in (div_a, div_b)
                ]
                model.add_bool_and(self._wins_two_way_tie[a, b]).only_enforce_if(
                    [*compared, tied, *nobody_else]
                )
        return picks

    def _add_wild_cards(self) -> list[dict[str, Any]]:
        """Three successive picks among the best team left in each division."""
        model = self.model
        # next_place[d][i]: the best team left in division d finished in place i
        next_place = {}
        for d, members in self._divisions.items():
            next_place[d] = [model.new_constant(int(i == 1)) for i in range(len(members))]

        picks = []
        for _ in range(3):
            leaders = {}
            for d, members in self._divisions.items():
                for t in members:
                    leaders[t] = model.new_bool_var("")
                    for i, is_next in enumerate(next_place[d]):
                        place = self._place[t][i]
                        model.add_bool_or(is_next.negated(), place.negated(), leaders[t])
                        model.add_bool_or(is_next.negated(), place, leaders[t].negated())
            picked_division = {d: model.new_bool_var("") for d in self._divisions}
            picks.append(self._add_pick(leaders, picked_division))

            following = {}
            for d, members in self._divisions.items():
                size = len(members)
                following[d] = [model.new_bool_var("") for _ in range(size)]
                model.add_at_most_one(following[d])
                for i, is_next in enumerate(next_place[d]):
                    picked = picked_division[d]
                    model.add_bool_or(is_next.negated(), picked, following[d][i])
                    if i + 1 < size:
                        model.add_bool_or(
                            is_next.negated(), picked.negated(), following[d][i + 1]
                        )
            next_place = following
        return picks


@dataclass
class _Counterexamples:
    """Claims about a team refuted by an actual simulated final table."""

    makes_playoffs: bool = False
    misses_playoffs: bool = False
    misses_division: bool = False
    misses_top_seed: bool = False


def _find_counterexamples(
    team: str, conference: str, all_games: list[Game], cutoff_week: int
) -> _Counterexamples:
    """Look for final tables that rule out a clinch or elimination.

    Plays out the season with the team winning (then losing) all its open
    games and everything else following a random power ranking, and runs the
    real standings engine on the result. This settles most teams without any
    solving, and ensures no status is reported that a table found here
    contradicts. The random source is seeded, so results are reproducible.
    """
    found = _Counterexamples()
    rng = random.Random(f"{team}-{cutoff_week}")
    open_games = [g for g in all_games if _is_open(g, cutoff_week)]
    # Drop any result an open game already has, so tiebreakers can't see it
    games = [
        replace(
            g, status=GameStatus.SCHEDULED,
            home_score=None, away_score=None, home_points=None, away_points=None,
        ) if _is_open(g, cutoff_week) else g
        for g in all_games
    ]

    def final_seed(wins_out: bool) -> int | None:
        power = {t: rng.random() for t in ALL_TEAMS}
        power[team] = 2.0 if wins_out else -1.0
        outcomes = [
            (
                g.game_id,
                max(g.home_team, g.away_team, key=lambda t: power.get(t, 0.0)),
                False,
            )
            for g in open_games
        ]
        bracket = determine_playoff_bracket(
            compute_standings(games, simulated_outcomes=outcomes),
            all_games=games, simulated_outcomes=outcomes, rng=rng,
        )
        seeds = bracket.afc_seeds if conference == "AFC" else bracket.nfc_seeds
        return next((s.seed for s in seeds if s.team == team), None)

    for wins_out in (True, False):
        for _ in range(_COUNTEREXAMPLE_TRIALS):
            seed = final_seed(wins_out)
            found.makes_playoffs |= seed is not None
            found.misses_playoffs |= seed is None
            found.misses_division |= seed is None or seed > 4
            found.misses_top_seed |= seed != 1
            if found.makes_playoffs if wins_out else found.misses_playoffs:
                break
    return found


def solve_clinch(
    team: str,
    all_games: list[Game],
    cutoff_week: int,
    config: CPSolverConfig | None = None,
) -> CPSolverResult:
    """Determine clinch/elimination status for a team.

    Each status is a proof by contradiction on _PlayoffFieldModel: a team is
    eliminated if "it makes the playoffs" is infeasible, has clinched if "it
    misses the playoffs" is infeasible, and likewise for the division title
    and the #1 seed. A claim refuted by _find_counterexamples isn't tried.

    Args:
        team: Team name to analyze (must be a valid NFL team name).
        all_games: All season games (list of Game objects).
        cutoff_week: Completed games in weeks <= cutoff are fixed, all others
            are open. Must be within the season's actual week range, derived
            from all_games.
        config: Solver configuration (uses defaults if None).

    Returns:
        CPSolverResult with clinch/elimination determination.

    Raises:
        RuntimeError: If OR-Tools is not installed.
    """
    if not ORTOOLS_AVAILABLE:
        raise RuntimeError(
            "OR-Tools is not installed. Install with: pip install ortools>=9.9"
        )

    if config is None:
        config = CPSolverConfig()

    if team not in _VALID_TEAMS:
        return CPSolverResult(
            team=team, status=ClinchStatus.ALIVE,
            error=f"Unknown team: '{team}'. Valid teams: {sorted(_VALID_TEAMS)}",
        )

    season_weeks = derive_season_weeks(all_games) or 18
    if not isinstance(cutoff_week, int) or cutoff_week < 1 or cutoff_week > season_weeks:
        return CPSolverResult(
            team=team, status=ClinchStatus.ALIVE,
            error=f"cutoff_week must be between 1 and {season_weeks}, got: {cutoff_week}",
        )

    if (
        not isinstance(config.time_limit, int)
        or config.time_limit < 1
        or config.time_limit > 300
    ):
        return CPSolverResult(
            team=team, status=ClinchStatus.ALIVE,
            error=f"time_limit must be between 1 and 300 seconds, got: {config.time_limit}",
        )

    start_time = time.perf_counter()
    conference = get_team_conference(team)
    result = CPSolverResult(team=team, status=ClinchStatus.ALIVE)

    def finish() -> CPSolverResult:
        result.clinched = result.status == ClinchStatus.CLINCHED
        result.eliminated = result.status == ClinchStatus.ELIMINATED
        result.solve_time_ms = int((time.perf_counter() - start_time) * 1000)
        return result

    # No completed games: everything is undetermined
    if all(_is_open(g, cutoff_week) for g in all_games):
        return finish()

    # No open games in this conference: just read off the final bracket
    if not any(
        _is_open(g, cutoff_week)
        and conference in (get_team_conference(g.home_team), get_team_conference(g.away_team))
        for g in all_games
    ):
        bracket = determine_playoff_bracket(compute_standings(all_games), all_games=all_games)
        seeds = bracket.afc_seeds if conference == "AFC" else bracket.nfc_seeds
        standing = next((s for s in seeds if s.team == team), None)
        if standing is None:
            result.status = ClinchStatus.ELIMINATED
        else:
            result.status = ClinchStatus.CLINCHED
            result.clinched_division = standing.is_division_champion
            result.clinched_homefield = standing.seed == 1
        return finish()

    counterexamples = _find_counterexamples(team, conference, all_games, cutoff_week)
    timed_out = False

    def is_impossible(require: Callable[[_PlayoffFieldModel], None]) -> bool:
        nonlocal timed_out
        remaining_time = config.time_limit - (time.perf_counter() - start_time)
        field_model = _PlayoffFieldModel(conference, all_games, cutoff_week)
        result.num_variables = field_model.num_games
        require(field_model)
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = max(remaining_time, 1.0)
        status = solver.solve(field_model.model)
        timed_out |= status == cp_model.UNKNOWN
        return status == cp_model.INFEASIBLE

    if not counterexamples.makes_playoffs and is_impossible(
        lambda m: m.require_playoffs(team, True)
    ):
        result.status = ClinchStatus.ELIMINATED
    elif not counterexamples.misses_playoffs and is_impossible(
        lambda m: m.require_playoffs(team, False)
    ):
        result.status = ClinchStatus.CLINCHED
        result.clinched_division = not counterexamples.misses_division and is_impossible(
            lambda m: m.require_not_champion(team)
        )
        result.clinched_homefield = (
            result.clinched_division
            and not counterexamples.misses_top_seed
            and is_impossible(lambda m: m.require_not_top_seed(team))
        )
    elif timed_out:
        result.status = ClinchStatus.INCONCLUSIVE
        result.exhaustive = False
        result.error = "Solver timed out"
    return finish()


Outcome = tuple[str, str | None, bool]


class ScenarioProver:
    """Proves that given results of open games guarantee a team a playoff spot.

    One _PlayoffFieldModel in which the team misses the playoffs is built per
    prover; to test a set of results, a copy gets them as constraints. If that
    is INFEASIBLE, those results put the team in the playoffs whatever happens
    in every other open game -- including games outside the set the caller
    happened to look at. The model is a relaxation, so a proof holds for the
    real rules, while a failed proof (or a timeout) proves nothing: callers
    must then not claim a guarantee.

    Results of games the model doesn't contain (no team of the conference
    plays) can't change the field, so they are never needed.

    Requires OR-Tools.
    """

    def __init__(
        self,
        team: str,
        all_games: list[Game],
        cutoff_week: int,
        time_limit: float = 10.0,
        record: tuple[int, int, int] | None = None,
    ) -> None:
        """With `record` (wins, losses, ties in the team's open games), every
        proof only covers seasons in which the team finishes with that record:
        the team's own results can then be left open like any other, and a
        proof holds for every way of reaching the record that fits them."""
        if not ORTOOLS_AVAILABLE:
            raise RuntimeError(
                "OR-Tools is not installed. Install with: pip install ortools>=9.9"
            )
        self._field = _PlayoffFieldModel(get_team_conference(team), all_games, cutoff_week)
        self._field.require_playoffs(team, False)
        if record is not None:
            self._field.require_record(team, *record)
        self._time_limit = time_limit
        self._outcome_indices = [
            lit.index for *_, home_win, away_win, tie in self._field._outcomes.values()
            for lit in (home_win, away_win, tie)
        ]
        # Fixing more results only makes missing harder, so any superset of a
        # proven set is proven, and any set an earlier solution (a season in
        # which the team misses) agrees with is not: both skip a solve.
        self._proven_sets: list[frozenset[int]] = []
        self._solutions: list[frozenset[int]] = []
        self.solves = 0

    def _literals(self, outcomes: list[Outcome]) -> list[tuple[Outcome, Any]]:
        pairs = []
        for outcome in outcomes:
            literal = self._field.outcome_literal(*outcome)
            if literal is not None:
                pairs.append((outcome, literal))
        return pairs

    def _proven(self, literals: list[Any]) -> bool:
        """True if fixing all these literals makes missing the playoffs infeasible."""
        key = frozenset(lit.index for lit in literals)
        if any(proven <= key for proven in self._proven_sets):
            return True
        if any(key <= solution for solution in self._solutions):
            return False
        # Fixed as constraints of a copy rather than passed as assumptions,
        # so presolve can use them: several times faster.
        model = self._field.model.clone()
        model.add_bool_and([model.get_bool_var_from_proto_index(i) for i in key])
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = self._time_limit
        # Callers already run one prover per worker process.
        solver.parameters.num_workers = 1
        self.solves += 1
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            self._proven_sets.append(key)
            return True
        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            values = solver.response_proto.solution
            self._solutions.append(frozenset(i for i in self._outcome_indices if values[i]))
        return False

    def guarantees(self, outcomes: list[Outcome]) -> bool:
        """True if these results are proven to put the team in the playoffs."""
        return self._proven([lit for _, lit in self._literals(outcomes)])

    def minimal_guarantee(
        self, required: list[Outcome], optional: list[Outcome]
    ) -> list[Outcome] | None:
        """Shrink `optional` to a subset that, with `required`, still provably
        guarantees the spot, or None if even all of `optional` doesn't.

        Uses QuickXplain (divide and conquer: try to do without half of the
        results at once), which needs far fewer solves than dropping them one
        at a time when most results can go. Every result left is needed: the
        prover can't do without any one of them.
        """
        fixed = [lit for _, lit in self._literals(required)]
        candidates = self._literals(optional)
        if not self._proven(fixed + [lit for _, lit in candidates]):
            return None

        def explain(
            background: list[Any], grew: bool, part: list[tuple[Outcome, Any]]
        ) -> list[tuple[Outcome, Any]]:
            """Minimal subset of `part` that, with `background`, is proven
            (given that all of `part` with it is)."""
            if grew and self._proven(background):
                return []
            if len(part) == 1:
                return part
            first, second = part[: len(part) // 2], part[len(part) // 2:]
            from_second = explain(background + [lit for _, lit in first], True, second)
            from_first = explain(
                background + [lit for _, lit in from_second], bool(from_second), first,
            )
            return from_first + from_second

        if not candidates:
            return []
        return [o for o, _ in explain(fixed, True, candidates)]


def _solve_clinch_worker(
    args: tuple[str, list[Game], int, CPSolverConfig],
) -> tuple[str, CPSolverResult]:
    """Worker function for parallel solve_clinch_all processing.

    Args:
        args: Tuple of (team, all_games, cutoff_week, config).

    Returns:
        Tuple of (team_name, result).
    """
    team, all_games, cutoff_week, config = args
    try:
        result = solve_clinch(team, all_games, cutoff_week, config)
    except Exception as e:
        logger.error("CP solver failed for %s: %s", team, e)
        result = CPSolverResult(
            team=team,
            status=ClinchStatus.INCONCLUSIVE,
            error=f"Solver failed: {e}",
        )
    return (team, result)


def solve_clinch_all(
    all_games: list[Game],
    cutoff_week: int,
    config: CPSolverConfig | None = None,
) -> dict[str, CPSolverResult]:
    """Determine clinch/elimination status for all 32 teams.

    Processes teams in parallel using available CPU cores. Individual
    team failures do not affect other teams' results.

    Args:
        all_games: All season games.
        cutoff_week: Games in weeks <= cutoff are fixed. Must be within the
            season's actual week range, derived from all_games (validated
            per-team by solve_clinch).
        config: Solver configuration (uses defaults if None).

    Returns:
        Dict mapping team name to CPSolverResult.

    Raises:
        RuntimeError: If OR-Tools is not installed.
    """
    if not ORTOOLS_AVAILABLE:
        raise RuntimeError(
            "OR-Tools is not installed. Install with: pip install ortools>=9.9"
        )

    if config is None:
        config = CPSolverConfig()

    num_workers = min(os.cpu_count() or 1, len(ALL_TEAMS))

    worker_args = [
        (team, all_games, cutoff_week, config) for team in ALL_TEAMS
    ]

    results: dict[str, CPSolverResult] = {}

    if num_workers <= 1:
        # Single-process fallback
        for args in worker_args:
            team, result = _solve_clinch_worker(args)
            results[team] = result
    else:
        with Pool(processes=num_workers) as pool:
            for team, result in pool.map(_solve_clinch_worker, worker_args):
                results[team] = result

    return results
