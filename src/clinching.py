"""Clinching scenarios solver for NFL playoff qualification.

Finds minimal sets of game-outcome conditions that guarantee a team makes
the playoffs, each proven with CP-SAT (see ScenarioProver). Replaces both the old Playoff Path Analysis (Monte Carlo)
and the Guaranteed Path Solver (combinatorial).

Algorithm (hybrid):
1. Identify contenders: same-conference teams not mathematically eliminated
2. Prune to relevant games: any remaining game with at least one contender
3. Group by the target team's own remaining record (4-0, 3-1, 2-2, etc.)
4. For each team record:
   a. If relevant other games <= 13: full enumeration (3 outcomes: W/L/T)
   b. If > 13: Monte Carlo fallback (10,000 strength-weighted samples)
5. Extract qualifying universes (team makes playoffs)
6. Shrink each to a proven, minimal condition set (ScenarioProver; capped
   at MAX_PROOF_ATTEMPTS universes per record combo)
7. Sort by fewest conditions first

Available once MIN_WEEKS_REMAINING_FOR_CLINCHING weeks remain before the
season ends (hard gate) — week 14 for the modern 18-week season, but this
scales with actual season length (e.g. week 13 for a pre-2021 17-week
season) rather than a fixed absolute week.

IMPORTANT: All functions use cutoff_week purely by week number. Games in
weeks <= cutoff are "fixed" (their results count). Games in weeks > cutoff
are "remaining" and must be simulated — regardless of their actual GameStatus.
This allows the solver to work on completed seasons with a retroactive cutoff.
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import time
import random
from dataclasses import dataclass, field
from multiprocessing import Pool
from typing import Any, TYPE_CHECKING

from src.cp_solver import ScenarioProver, _is_open
from src.data_client import Game, GameStatus, derive_season_weeks
from src.nfl_teams import NFL_TEAMS, get_team_conference
from src.simulator import SimulationConfig, _simulate_game_standalone
from src.standings import compute_standings, determine_playoff_bracket

if TYPE_CHECKING:
    from src.cache import Cache

logger = logging.getLogger(__name__)

# Maximum relevant games for full enumeration.
# 3^9 = 19K × team_combos is tractable (~30s with 4 cores).
# Above this, use Monte Carlo sampling instead.
ENUMERATION_THRESHOLD = 9

# Number of Monte Carlo samples when enumeration is infeasible
MC_SAMPLES = 10_000

# Max qualifying universes to process for minimality reduction per record.
# Minimality testing is expensive: 2 standings calls per condition per universe.
MAX_QUALIFYING_FOR_MINIMALITY = 200

# Max universes per record that are shrunk with the CP prover (each costs
# about ten solves of ~0.1-0.2 s). Universes a scenario already found holds in
# are skipped without counting, so this caps the scenarios per record, which
# matters for long shots: they have many distinct, long scenarios.
MAX_PROOF_ATTEMPTS = 5

# Tie probability and default noise for strength-weighted sampling — sourced
# from SimulationConfig so this solver can't silently drift from the main
# Monte Carlo simulator's values.
TIE_PROBABILITY = SimulationConfig.tie_probability
SAMPLING_NOISE = SimulationConfig.noise

# Clinching scenarios need few enough remaining weeks to be tractable — the
# gate is expressed as "weeks remaining before the season ends", not an
# absolute week number, so it holds regardless of season length (14 for the
# modern 18-week season, 13 for a pre-2021 17-week season, etc.).
MIN_WEEKS_REMAINING_FOR_CLINCHING = 4


def min_cutoff_week_for_clinching(season_weeks: int) -> int:
    """Earliest cutoff_week at which clinching scenarios become available
    for a season of this length — see MIN_WEEKS_REMAINING_FOR_CLINCHING."""
    return season_weeks - MIN_WEEKS_REMAINING_FOR_CLINCHING


@dataclass
class ClinchingCondition:
    """A single game-outcome condition within a clinching scenario.

    Attributes:
        game_id: Unique game identifier.
        week: Game week number.
        home_team: Home team name.
        away_team: Away team name.
        required_winner: Winning team name, or None if tie required.
        is_tie: True if the required outcome is a tie.
    """

    game_id: str
    week: int
    home_team: str
    away_team: str
    required_winner: str | None
    is_tie: bool


@dataclass
class ClinchingScenario:
    """A minimal set of conditions that guarantees playoff qualification.

    Proven to hold whatever happens in every other open game, for every way
    of reaching the record group's W-L-T that fits `team_conditions`; every
    condition is needed, in that without any one of them the guarantee can't
    be proven.

    Attributes:
        conditions: Required outcomes of other teams' games.
        team_conditions: Required outcomes of the team's own games -- only
            those that matter; the rest of the record can come from any of
            the team's other games.
        num_conditions: Number of conditions of both kinds (for sorting).
    """

    conditions: list[ClinchingCondition] = field(default_factory=list)
    num_conditions: int = 0
    team_conditions: list[ClinchingCondition] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.num_conditions = len(self.conditions) + len(self.team_conditions)


def _scenario_fingerprint(scenario: ClinchingScenario) -> frozenset[tuple[str, int]]:
    """(game_id, 0 = home win / 1 = away win / 2 = tie) of every condition."""
    return frozenset(
        (c.game_id, 2 if c.is_tie else (0 if c.required_winner == c.home_team else 1))
        for c in scenario.team_conditions + scenario.conditions
    )


@dataclass
class RecordGroup:
    """Clinching scenarios for a specific team remaining record.

    Attributes:
        wins: Number of remaining wins for the team.
        losses: Number of remaining losses for the team.
        ties: Number of remaining ties for the team.
        team_games: The team's specific game outcomes (win/loss/tie per game).
        scenarios: Clinching scenarios for this record.
        no_path: True if no path to playoffs exists with this record.
    """

    wins: int
    losses: int
    ties: int
    team_games: list[ClinchingCondition] = field(default_factory=list)
    scenarios: list[ClinchingScenario] = field(default_factory=list)
    no_path: bool = False


@dataclass
class ClinchingResult:
    """Complete clinching analysis result for a team.

    Attributes:
        team: Team name analyzed.
        record_groups: Results grouped by team's own remaining record.
        method: "enumeration" or "sampling".
        exhaustive: True if enumeration was used (results are complete).
        relevant_games_count: Number of relevant other games identified.
        total_evals: Total universe evaluations performed by the solver.
        contenders: List of same-conference contender team names.
        error: Error message if analysis could not be performed.
    """

    team: str
    record_groups: list[RecordGroup] = field(default_factory=list)
    method: str = "enumeration"
    exhaustive: bool = True
    relevant_games_count: int = 0
    total_evals: int = 0
    contenders: list[str] = field(default_factory=list)
    error: str | None = None


def _team_in_playoffs(team: str, bracket: Any) -> bool:
    """Check if a team is in the playoff bracket."""
    for seeds_list in (bracket.afc_seeds, bracket.nfc_seeds):
        for standing in seeds_list:
            if standing.team == team:
                return True
    return False


def _get_conference_teams(conference: str) -> list[str]:
    """Get all teams in a conference."""
    teams = []
    if conference in NFL_TEAMS:
        for division_teams in NFL_TEAMS[conference].values():
            teams.extend(division_teams)
    return teams


def _get_max_possible_wins(team: str, remaining_games: list[Game]) -> int:
    """Calculate maximum wins a team can achieve from remaining games."""
    team_games = [g for g in remaining_games if g.home_team == team or g.away_team == team]
    return len(team_games)


def identify_contenders(
    team: str,
    all_games: list[Game],
    cutoff_week: int,
) -> list[str]:
    """Identify same-conference teams that could still affect playoff race.

    A contender is a same-conference team that is not mathematically
    eliminated (max possible wins could still earn a playoff spot).

    Args:
        team: Target team name.
        all_games: All season games.
        cutoff_week: Week number cutoff. Games in weeks <= cutoff are fixed.

    Returns:
        List of contender team names (excluding the target team).
    """
    team_conf = get_team_conference(team)
    if not team_conf:
        return []

    conf_teams = _get_conference_teams(team_conf)

    # Compute standings from fixed games only (weeks <= cutoff)
    fixed_games = [g for g in all_games if g.week <= cutoff_week]
    standings = compute_standings(fixed_games)
    standing_map = {s.team: s for s in standings}

    # Remaining games = weeks after cutoff (regardless of actual game status)
    # plus games up to the cutoff that haven't been played yet
    remaining_games = [g for g in all_games if _is_open(g, cutoff_week)]

    # Calculate max possible wins for each conference team
    current_wins = []
    for t in conf_teams:
        s = standing_map.get(t)
        if s:
            max_wins = s.wins + _get_max_possible_wins(t, remaining_games)
            current_wins.append((t, s.wins, max_wins))

    # Sort by max_wins descending — 7th team's max_wins is the threshold
    current_wins.sort(key=lambda x: -x[2])

    contenders = []
    if len(current_wins) >= 7:
        # Use a generous threshold: could they tie the 7th-best team's current wins?
        seventh_current = sorted(
            [(t, standing_map[t].wins) for t in conf_teams if t in standing_map],
            key=lambda x: -x[1]
        )[6][1] if len(conf_teams) >= 7 else 0

        for t, cur_wins, max_wins in current_wins:
            if t == team:
                continue
            # Include if max possible wins >= 7th-best team's current wins
            if max_wins >= seventh_current:
                contenders.append(t)
    else:
        contenders = [t for t in conf_teams if t != team]

    return contenders


def get_relevant_games(
    team: str,
    all_games: list[Game],
    cutoff_week: int,
    contenders: list[str],
) -> tuple[list[Game], list[Game]]:
    """Partition remaining games into team games and relevant other games.

    Relevant = any remaining game where at least one team is a contender.
    "Remaining" means week > cutoff_week, regardless of actual game status, or
    not played yet (a partly played cutoff week) -- the same split the Monte
    Carlo simulation and the CP solver use.

    Args:
        team: Target team.
        all_games: All season games.
        cutoff_week: Completed games in weeks <= cutoff_week are fixed.
        contenders: List of contender team names.

    Returns:
        Tuple of (team_remaining_games, relevant_other_games).
    """
    remaining_games = [g for g in all_games if _is_open(g, cutoff_week)]

    team_games = [
        g for g in remaining_games
        if g.home_team == team or g.away_team == team
    ]

    contender_set = set(contenders)
    other_games = [
        g for g in remaining_games
        if g.home_team != team and g.away_team != team
        and (g.home_team in contender_set or g.away_team in contender_set)
    ]

    return team_games, other_games


def _generate_team_records(
    team: str,
    team_games: list[Game],
) -> list[tuple[list[tuple[str, str | None, bool]], int, int, int]]:
    """Generate all game-level combos for the team's remaining games.

    Different combos with the same W-L-T record can produce different
    tiebreaker outcomes (division games, head-to-head), so we test all of them.
    With 3 remaining games that's 27 combos; with 4 it's 81 — both manageable.

    Returns:
        List of (simulated_outcomes, wins, losses, ties) for each combo.
    """
    if not team_games:
        return [([], 0, 0, 0)]

    results = []

    for combo in itertools.product(range(3), repeat=len(team_games)):
        outcomes: list[tuple[str, str | None, bool]] = []
        wins = losses = ties = 0
        for i, outcome in enumerate(combo):
            game = team_games[i]
            if outcome == 0:  # team wins
                outcomes.append((game.game_id, team, False))
                wins += 1
            elif outcome == 1:  # team loses
                opponent = game.away_team if game.home_team == team else game.home_team
                outcomes.append((game.game_id, opponent, False))
                losses += 1
            else:  # tie
                outcomes.append((game.game_id, team, True))
                ties += 1

        results.append((outcomes, wins, losses, ties))

    return results


def _check_universe(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_outcomes: list[tuple[str, str | None, bool]],
) -> bool:
    """Check if the team makes the playoffs in this universe (fast path).

    Uses simplified tiebreaker resolution (win% + alphabetical) for speed.
    Suitable for brute-force enumeration where performance matters.

    Args:
        team: Target team name.
        fixed_games: ALL season games (the lookup needs all game_ids).
            The simulated outcomes override results for remaining games.
        team_outcomes: Simulated outcomes for the team's remaining games.
        other_outcomes: Simulated outcomes for other remaining games.
    """
    combined = team_outcomes + other_outcomes
    standings = compute_standings(fixed_games, combined)
    bracket = determine_playoff_bracket(standings)
    return _team_in_playoffs(team, bracket)


def _check_universe_full(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_outcomes: list[tuple[str, str | None, bool]],
) -> bool:
    """Check if the team makes the playoffs in this universe (full tiebreakers).

    Uses the complete NFL tiebreaker procedure (H2H, division record,
    conference record, SoV, SoS, etc.). Slower but accurate for cases
    where the team can only qualify by winning tiebreakers.

    Args:
        team: Target team name.
        fixed_games: ALL season games (the lookup needs all game_ids).
            The simulated outcomes override results for remaining games.
        team_outcomes: Simulated outcomes for the team's remaining games.
        other_outcomes: Simulated outcomes for other remaining games.
    """
    combined = team_outcomes + other_outcomes
    standings = compute_standings(fixed_games, combined)
    bracket = determine_playoff_bracket(
        standings, all_games=fixed_games, simulated_outcomes=combined,
    )
    return _team_in_playoffs(team, bracket)


def _outcome_for_game(game: Game, outcome_idx: int) -> tuple[str, str | None, bool]:
    """Convert a numeric outcome index to a simulated outcome tuple.

    0 = home wins, 1 = away wins, 2 = tie.
    """
    if outcome_idx == 0:
        return (game.game_id, game.home_team, False)
    elif outcome_idx == 1:
        return (game.game_id, game.away_team, False)
    else:
        return (game.game_id, game.home_team, True)


def _enumerate_qualifying_universes(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_games: list[Game],
) -> list[list[tuple[str, str | None, bool]]]:
    """Enumerate all other-game outcome combinations and return those where team qualifies.

    Full enumeration: 3^len(other_games) universes.

    Returns:
        List of other_outcomes lists for qualifying universes.
    """
    qualifying: list[list[tuple[str, str | None, bool]]] = []
    n = len(other_games)

    for combo in itertools.product(range(3), repeat=n):
        other_outcomes = [
            _outcome_for_game(other_games[i], combo[i])
            for i in range(n)
        ]
        if _check_universe(team, fixed_games, team_outcomes, other_outcomes):
            qualifying.append(other_outcomes)

    return qualifying


def _sample_qualifying_universes(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_games: list[Game],
    strengths: dict[str, float],
    num_samples: int = MC_SAMPLES,
    noise: float = SAMPLING_NOISE,
    rng: random.Random | None = None,
    tie_prob: float = TIE_PROBABILITY,
) -> list[list[tuple[str, str | None, bool]]]:
    """Strength-weighted Monte Carlo sampling of other-game outcomes.

    Uses team strength ratings to generate realistic game outcomes via
    simulator.py's shared per-game outcome function. This ensures qualifying
    universes are found at roughly the same rate as in the main simulation.

    Args:
        noise: Per-game strength noise sigma — should match the main
            simulation's noise setting for consistent results.
        rng: Random instance to use. Defaults to a fresh, unseeded instance.
        tie_prob: Probability of a tie — should match the main simulation's
            effective tie probability for consistent results.

    Returns:
        List of other_outcomes lists for qualifying universes found by sampling.
    """
    rng = rng if rng is not None else random.Random()
    qualifying: list[list[tuple[str, str | None, bool]]] = []

    for _ in range(num_samples):
        other_outcomes = [
            (game.game_id, *_simulate_game_standalone(
                game.home_team, game.away_team, strengths,
                tie_prob, noise, rng,
            ))
            for game in other_games
        ]
        if _check_universe(team, fixed_games, team_outcomes, other_outcomes):
            qualifying.append(other_outcomes)

    return qualifying


def _enumerate_qualifying_universes_full(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_games: list[Game],
) -> list[list[tuple[str, str | None, bool]]]:
    """Enumerate all other-game outcome combinations using full tiebreakers.

    Same as _enumerate_qualifying_universes but uses _check_universe_full
    for accurate tiebreaker resolution. Only called as a second pass when
    the fast path found no qualifying universes but the MC simulation
    indicates a non-zero playoff probability.

    Returns:
        List of other_outcomes lists for qualifying universes.
    """
    qualifying: list[list[tuple[str, str | None, bool]]] = []
    n = len(other_games)

    for combo in itertools.product(range(3), repeat=n):
        other_outcomes = [
            _outcome_for_game(other_games[i], combo[i])
            for i in range(n)
        ]
        if _check_universe_full(team, fixed_games, team_outcomes, other_outcomes):
            qualifying.append(other_outcomes)

    return qualifying


def _sample_qualifying_universes_full(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_games: list[Game],
    strengths: dict[str, float],
    num_samples: int = MC_SAMPLES,
    noise: float = SAMPLING_NOISE,
    rng: random.Random | None = None,
    tie_prob: float = TIE_PROBABILITY,
) -> list[list[tuple[str, str | None, bool]]]:
    """Strength-weighted Monte Carlo sampling using full tiebreakers.

    Same as _sample_qualifying_universes but uses _check_universe_full
    for accurate tiebreaker resolution. Only called as a second pass when
    the fast path found no qualifying universes but the MC simulation
    indicates a non-zero playoff probability.

    Args:
        noise: Per-game strength noise sigma — should match the main
            simulation's noise setting for consistent results.
        rng: Random instance to use. Defaults to a fresh, unseeded instance.
        tie_prob: Probability of a tie — should match the main simulation's
            effective tie probability for consistent results.

    Returns:
        List of other_outcomes lists for qualifying universes found by sampling.
    """
    rng = rng if rng is not None else random.Random()
    qualifying: list[list[tuple[str, str | None, bool]]] = []

    for _ in range(num_samples):
        other_outcomes = [
            (game.game_id, *_simulate_game_standalone(
                game.home_team, game.away_team, strengths,
                tie_prob, noise, rng,
            ))
            for game in other_games
        ]
        if _check_universe_full(team, fixed_games, team_outcomes, other_outcomes):
            qualifying.append(other_outcomes)

    return qualifying


def _outcome_key(game: Game, outcome: tuple[str, str | None, bool]) -> tuple[str, int]:
    """(game_id, 0 = home win / 1 = away win / 2 = tie) for comparing outcomes."""
    _, winner, is_tie = outcome
    return (game.game_id, 2 if is_tie else (0 if winner == game.home_team else 1))


def _extract_minimal_scenarios(
    team: str,
    fixed_games: list[Game],
    team_outcomes: list[tuple[str, str | None, bool]],
    other_games: list[Game],
    qualifying_universes: list[list[tuple[str, str | None, bool]]],
    prover: ScenarioProver,
    known: list[frozenset[tuple[str, int]]] | None = None,
) -> list[ClinchingScenario]:
    """Reduce qualifying universes to proven, minimal condition sets.

    A scenario must *guarantee* the spot: the team qualifies whatever happens
    in every game it doesn't name. Testing a universe one flipped game at a
    time can't show that -- results that only matter together (a rival
    winning out) would all be dropped -- so each universe is shrunk with
    ScenarioProver: a result is dropped only if the rest is still proven to
    suffice for every outcome of all other open games. A universe the prover
    can't certify yields no scenario at all, so no guarantee is ever claimed
    that isn't proven.

    The team's own results are shrunk the same way: `prover` must be built
    for this combo's record, so leaving one of them open still keeps the
    record. A scenario then holds for every way of reaching the record that
    fits its `team_conditions` -- which is what its record group shows.

    Before asking the prover, a result of another game is kept without a
    solve if flipping it alone already makes the team miss under the full
    tiebreakers: the prover could (practically) never drop it either. This
    can only add conditions, never a false guarantee -- the final set is
    still proven as a whole.

    Scenarios found for the record's other own-result combinations (`known`,
    shared by the caller and extended here) often hold for this one too: one
    that holds in a universe is tried first, and if it is proven, only it is
    shrunk -- a few solves instead of a whole universe's worth.

    Args:
        team: Target team name.
        fixed_games: All season games.
        team_outcomes: Simulated outcomes for the team's remaining games.
        other_games: Relevant other remaining games, in universe order.
        qualifying_universes: List of qualifying other-outcome combinations.
        prover: ScenarioProver for this team, cutoff and combo's record.
        known: Scenarios (as _outcome_key sets) found so far for the same
            record; new ones are appended.

    Returns:
        List of unique ClinchingScenario objects, sorted by fewest conditions.
        A scenario without any condition means the record clinches regardless.
    """
    if known is None:
        known = []
    game_lookup = {g.game_id: g for g in fixed_games}
    team_games = [game_lookup[game_id] for game_id, _, _ in team_outcomes]
    team_ids = {g.game_id for g in team_games}
    found: list[frozenset[tuple[str, int]]] = []
    scenarios: list[ClinchingScenario] = []
    attempts = 0

    def condition(game: Game, outcome: tuple[str, str | None, bool]) -> ClinchingCondition:
        return ClinchingCondition(
            game_id=game.game_id,
            week=game.week,
            home_team=game.home_team,
            away_team=game.away_team,
            required_winner=outcome[1] if not outcome[2] else None,
            is_tie=outcome[2],
        )

    def add(kept: list[tuple[str, str | None, bool]], pairs: list[tuple[Game, Any]]) -> None:
        kept_ids = {game_id for game_id, _, _ in kept}
        chosen = [(g, o) for g, o in pairs if o[0] in kept_ids]
        fingerprint = frozenset(_outcome_key(g, o) for g, o in chosen)
        if fingerprint in found:
            return
        found.append(fingerprint)
        if fingerprint not in known:
            known.append(fingerprint)
        scenarios.append(ClinchingScenario(
            conditions=[condition(g, o) for g, o in chosen if g.game_id not in team_ids],
            team_conditions=[condition(g, o) for g, o in chosen if g.game_id in team_ids],
        ))

    for universe in qualifying_universes[:MAX_QUALIFYING_FOR_MINIMALITY]:
        pairs = list(zip(team_games, team_outcomes)) + list(zip(other_games, universe))
        by_key = {_outcome_key(g, o): o for g, o in pairs}
        # A scenario already found holds in this universe: shrinking it would
        # mostly rediscover the same scenario, at the cost of many solves.
        if any(f <= by_key.keys() for f in found):
            continue

        reused = next((
            candidate for candidate in known
            if candidate <= by_key.keys()
            and prover.guarantees([by_key[k] for k in candidate])
        ), None)
        if reused is not None:
            kept = prover.minimal_guarantee([], [by_key[k] for k in reused])
            if kept is not None:
                add(kept, pairs)
                continue

        if attempts == MAX_PROOF_ATTEMPTS:
            break
        attempts += 1
        # Fails fast (one solve) on a universe the prover can't certify,
        # before the single-flip checks below.
        if not prover.guarantees(team_outcomes + universe):
            continue

        needed: list[tuple[str, str | None, bool]] = []
        optional: list[tuple[str, str | None, bool]] = list(team_outcomes)
        for i, (game, outcome) in enumerate(zip(other_games, universe)):
            flips = (_outcome_for_game(game, k) for k in range(3))
            if any(
                _outcome_key(game, alt) != _outcome_key(game, outcome)
                and not _check_universe_full(
                    team, fixed_games, team_outcomes, universe[:i] + [alt] + universe[i + 1:],
                )
                for alt in flips
            ):
                needed.append(outcome)
            else:
                optional.append(outcome)

        kept = prover.minimal_guarantee(needed, optional)
        if kept is not None:
            add(needed + kept, pairs)

    scenarios.sort(key=lambda s: s.num_conditions)
    return scenarios


def _remove_dominated_scenarios(scenarios: list[ClinchingScenario]) -> list[ClinchingScenario]:
    """Remove scenarios whose conditions are a strict superset of another scenario.

    If scenario A has conditions {X} and scenario B has conditions {X, Y, Z},
    then B is redundant — A already guarantees the playoff spot with fewer
    requirements.

    Assumes scenarios are already sorted by num_conditions ascending.

    Returns:
        Filtered list with dominated scenarios removed.
    """
    if len(scenarios) <= 1:
        return scenarios

    fps = [_scenario_fingerprint(s) for s in scenarios]

    # Check each scenario against all simpler ones (fewer conditions)
    keep: list[bool] = [True] * len(scenarios)
    for i in range(len(scenarios)):
        if not keep[i]:
            continue
        for j in range(i + 1, len(scenarios)):
            if not keep[j]:
                continue
            # If fps[i] is a subset of fps[j], then j is dominated
            if fps[i] <= fps[j]:
                keep[j] = False

    return [s for s, k in zip(scenarios, keep) if k]


def _process_team_record_batch(args: tuple) -> list[dict[str, Any]]:
    """Worker function for parallel processing of team record groups.

    Args:
        args: Tuple of (team, fixed_games, team_record_combos, other_games,
              use_sampling, strengths, num_samples, playoff_probability, noise,
              tie_probability, cutoff_week)

    Returns:
        List of serialized RecordGroup dicts.
    """
    team, fixed_games, team_record_combos, other_games, use_sampling, strengths, num_samples, playoff_probability, noise, tie_probability, cutoff_week = args
    results = []

    # One prover per record, built on first use: every guarantee reported
    # below must be proven by it. Proofs cover every way of reaching the
    # record, since that's how a record group presents its scenarios.
    provers: dict[tuple[int, int, int], ScenarioProver] = {}
    # Scenarios found so far per record, tried first for its next combos
    known: dict[tuple[int, int, int], list[frozenset[tuple[str, int]]]] = {}

    def get_prover(record: tuple[int, int, int]) -> ScenarioProver:
        if record not in provers:
            provers[record] = ScenarioProver(team, fixed_games, cutoff_week, record=record)
        return provers[record]

    # One RNG per worker for strength-weighted sampling. Unseeded is safe
    # under multiprocessing: CPython reseeds the global `random` instance
    # from fresh OS entropy on fork (see doc/clinching-solver-consolidation.md).
    rng = random.Random()

    # The maximum possible wins (every remaining game), to limit expensive
    # full-tiebreaker retries to only the best records. Only the
    # highest-win records have a realistic chance of qualifying via
    # tiebreakers. Taken from the games rather than this batch's combos,
    # which may hold only lower records.
    max_combo_wins = max((w + l + t for _, w, l, t in team_record_combos), default=0)

    for team_outcomes, wins, losses, ties in team_record_combos:
        used_full_tiebreakers = False

        if use_sampling:
            qualifying = _sample_qualifying_universes(
                team, fixed_games, team_outcomes, other_games, strengths, num_samples, noise, rng, tie_probability
            )
        else:
            qualifying = _enumerate_qualifying_universes(
                team, fixed_games, team_outcomes, other_games
            )

        if not qualifying and playoff_probability > 0 and wins >= max_combo_wins - 1:
            # Fast path found no qualifying universes, but the MC simulation
            # indicates this team has a non-zero playoff probability. Retry
            # with full NFL tiebreaker resolution (H2H, division record,
            # conference record, SoV, SoS) which is slower but accurate.
            # Only retry for the team's best records (max wins or 1 fewer)
            # since lower records are extremely unlikely to qualify via
            # tiebreakers alone.
            logger.info(
                "Retrying %s (%d-%d-%d) with full tiebreakers (MC prob=%.1f%%)",
                team, wins, losses, ties, playoff_probability,
            )
            used_full_tiebreakers = True
            if use_sampling:
                qualifying = _sample_qualifying_universes_full(
                    team, fixed_games, team_outcomes, other_games, strengths, num_samples, noise, rng, tie_probability
                )
            else:
                qualifying = _enumerate_qualifying_universes_full(
                    team, fixed_games, team_outcomes, other_games
                )

        # Check if team clinches regardless of other outcomes:
        # - For enumeration: all possible universes qualified
        # - For sampling: all samples qualified (strong indicator, not proof)
        if not use_sampling:
            total_universes = 3 ** len(other_games) if other_games else 1
            clinches_regardless = (len(qualifying) == total_universes)
        else:
            # If every single sample qualified, it's very likely a true clinch
            clinches_regardless = (len(qualifying) == num_samples)

        # If fast path claims "clinches regardless" but the MC simulation
        # shows < 100% probability, the simplified tiebreakers are too
        # generous. Re-verify with full tiebreakers.
        if clinches_regardless and not used_full_tiebreakers and playoff_probability > 0 and playoff_probability < 100.0:
            logger.info(
                "Verifying clinch for %s (%d-%d-%d) with full tiebreakers (MC prob=%.1f%%)",
                team, wins, losses, ties, playoff_probability,
            )
            if use_sampling:
                qualifying = _sample_qualifying_universes_full(
                    team, fixed_games, team_outcomes, other_games, strengths, num_samples, noise, rng, tie_probability
                )
                clinches_regardless = (len(qualifying) == num_samples)
            else:
                qualifying = _enumerate_qualifying_universes_full(
                    team, fixed_games, team_outcomes, other_games
                )
                clinches_regardless = (len(qualifying) == total_universes)
            used_full_tiebreakers = True

        # Sampling (or enumerating only the relevant games) can't show that
        # the team qualifies whatever happens, so the claim needs a proof:
        # then the only scenario is the own results that matter. If none do,
        # the whole record clinches regardless.
        record = (wins, losses, ties)
        own_scenario: ClinchingScenario | None = None
        if clinches_regardless:
            clinches_regardless = False
            kept = get_prover(record).minimal_guarantee([], team_outcomes)
            if kept == []:
                clinches_regardless = True
            elif kept is not None:
                own_scenario = _extract_minimal_scenarios(
                    team, fixed_games, team_outcomes, [], [[]], get_prover(record),
                    known.setdefault(record, []),
                )[0]

        # Checked after the verification above, which can rule out every universe
        if not qualifying:
            results.append({
                "wins": wins, "losses": losses, "ties": ties,
                "team_outcomes": team_outcomes,
                "scenarios": [],
                "no_path": True,
                "clinches_regardless": False,
                "_used_full_tiebreakers": used_full_tiebreakers,
            })
            continue

        if clinches_regardless:
            # No need for minimality reduction — team clinches no matter what
            results.append({
                "wins": wins, "losses": losses, "ties": ties,
                "team_outcomes": team_outcomes,
                "scenarios": [],
                "no_path": False,
                "clinches_regardless": True,
                "_used_full_tiebreakers": used_full_tiebreakers,
            })
            continue

        if own_scenario is not None:
            scenarios = [own_scenario]
        else:
            scenarios = _extract_minimal_scenarios(
                team, fixed_games, team_outcomes, other_games, qualifying,
                get_prover(record), known.setdefault(record, []),
            )

        results.append({
            "wins": wins, "losses": losses, "ties": ties,
            "team_outcomes": team_outcomes,
            "scenarios": scenarios,
            "no_path": False,
            "clinches_regardless": False,
            "_used_full_tiebreakers": used_full_tiebreakers,
        })

    return results


def compute_clinching_scenarios(
    team: str,
    all_games: list[Game],
    cutoff_week: int,
    num_workers: int | None = None,
    enumeration_threshold: int | None = None,
    num_samples: int | None = None,
    playoff_probability: float = 0.0,
    noise: float | None = None,
    tie_probability: float | None = None,
) -> ClinchingResult:
    """Compute all clinching scenarios for a team.

    Main entry point for the clinching solver.

    Args:
        team: Team name to analyze.
        all_games: All season games.
        cutoff_week: Games up to this week are fixed (completed).
        num_workers: Number of worker processes (None = auto-detect).
        enumeration_threshold: Max other games for brute-force enumeration.
        num_samples: Number of MC samples when using sampling method.
        playoff_probability: MC simulation playoff probability for this team
            (0.0 to 100.0). When > 0 and the fast path finds no qualifying
            universes, a second pass with full NFL tiebreakers is triggered.
        noise: Per-game strength noise sigma for sampling (None = use
            SAMPLING_NOISE). Callers should pass the same noise value used
            for the main Monte Carlo simulation so clinching scenarios are
            found at a consistent rate. Only affects the sampling method —
            enumeration is exhaustive and noise-independent.
        tie_probability: Probability of a tie for sampling (None = use
            TIE_PROBABILITY). Callers should pass the same effective tie
            probability used for the main Monte Carlo simulation — see
            src.simulator.resolve_tie_probability. Only affects the sampling
            method — enumeration is exhaustive and tie-probability-independent.

    Returns:
        ClinchingResult with all scenarios grouped by team record.
    """
    sampling_noise = noise if noise is not None else SAMPLING_NOISE
    sampling_tie_probability = tie_probability if tie_probability is not None else TIE_PROBABILITY
    min_cutoff = min_cutoff_week_for_clinching(derive_season_weeks(all_games) or 18)
    if cutoff_week < min_cutoff:
        return ClinchingResult(
            team=team,
            error=f"Clinching scenarios are only available after week {min_cutoff}.",
        )

    team_conf = get_team_conference(team)
    if not team_conf:
        return ClinchingResult(team=team, error=f"Unknown team: {team}")

    # Identify contenders and relevant games
    contenders = identify_contenders(team, all_games, cutoff_week)
    team_games, other_games = get_relevant_games(
        team, all_games, cutoff_week, contenders
    )

    threshold = enumeration_threshold if enumeration_threshold is not None else ENUMERATION_THRESHOLD
    samples = num_samples if num_samples is not None else MC_SAMPLES
    use_sampling = len(other_games) > threshold
    method = "sampling" if use_sampling else "enumeration"

    if use_sampling:
        logger.info(
            "Clinching analysis for %s: %d team games, %d relevant other games, method=%s, iterations=%d",
            team, len(team_games), len(other_games), method, samples,
        )
    else:
        logger.info(
            "Clinching analysis for %s: %d team games, %d relevant other games, method=%s, enumeration_threshold=%d",
            team, len(team_games), len(other_games), method, threshold,
        )

    # Generate all game-level combos (different combos with same W-L-T matter for tiebreakers)
    team_record_combos = _generate_team_records(team, team_games)

    # Compute team strengths from fixed games for strength-weighted sampling
    fixed_games = [g for g in all_games if g.week <= cutoff_week]
    strengths: dict[str, float] = {}
    if use_sampling:
        from src.team_strength import TeamStrengthCalculator
        from src.nfl_teams import ALL_TEAMS
        calculator = TeamStrengthCalculator()
        completed_fixed = [g for g in fixed_games if g.status == GameStatus.COMPLETED]
        if completed_fixed:
            strengths = calculator.calculate(completed_fixed)
        # Ensure all teams have a strength rating
        for t in ALL_TEAMS:
            if t not in strengths:
                strengths[t] = 1.0

    # Determine workers
    if num_workers is None:
        num_workers = os.cpu_count() or 1

    # All combos of a record go to the same worker, which proves them with
    # one ScenarioProver and reuses their scenarios across them. Records are
    # handed out largest first to the least loaded worker.
    by_record: dict[tuple[int, int, int], list[Any]] = {}
    for combo in team_record_combos:
        by_record.setdefault(combo[1:], []).append(combo)
    num_workers = max(1, min(num_workers, len(by_record)))
    batches_combos: list[list[Any]] = [[] for _ in range(num_workers)]
    for combos in sorted(by_record.values(), key=len, reverse=True):
        min(batches_combos, key=len).extend(combos)

    # Pass all_games to the worker (compute_standings needs game_id lookup for
    # all games; simulated_outcomes override results for post-cutoff games).
    def batch_args(batch: list[Any]) -> tuple:
        return (team, all_games, batch, other_games, use_sampling, strengths, samples, playoff_probability, sampling_noise, sampling_tie_probability, cutoff_week)

    if num_workers == 1:
        raw_results = _process_team_record_batch(batch_args(team_record_combos))
    else:
        with Pool(processes=num_workers) as pool:
            batch_results = pool.map(
                _process_team_record_batch, [batch_args(b) for b in batches_combos],
            )
        raw_results = [r for batch in batch_results for r in batch]

    # Build RecordGroup objects, grouping by (wins, losses, ties). Every
    # scenario was proven for its whole record, so they can simply be pooled;
    # a clinch regardless (no condition at all) from any combo holds for all.
    record_map: dict[tuple[int, int, int], RecordGroup] = {}
    record_clinches: dict[tuple[int, int, int], bool] = {}

    for result in raw_results:
        key = (result["wins"], result["losses"], result["ties"])

        if key not in record_map:
            team_game_conditions = []
            for game_id, winner, is_tie in result["team_outcomes"]:
                game = next(
                    (g for g in team_games if g.game_id == game_id), None
                )
                if game:
                    team_game_conditions.append(ClinchingCondition(
                        game_id=game_id,
                        week=game.week,
                        home_team=game.home_team,
                        away_team=game.away_team,
                        required_winner=winner if not is_tie else None,
                        is_tie=is_tie,
                    ))

            record_map[key] = RecordGroup(
                wins=result["wins"],
                losses=result["losses"],
                ties=result["ties"],
                team_games=team_game_conditions,
                no_path=True,
            )
            record_clinches[key] = False

        existing = record_map[key]
        record_clinches[key] |= result.get("clinches_regardless", False) or any(
            s.num_conditions == 0 for s in result["scenarios"]
        )
        if not result["no_path"]:
            existing.no_path = False
            existing_fps = {_scenario_fingerprint(s) for s in existing.scenarios}
            for scenario in result["scenarios"]:
                fp = _scenario_fingerprint(scenario)
                if fp not in existing_fps:
                    existing.scenarios.append(scenario)
                    existing_fps.add(fp)

    record_groups = sorted(
        record_map.values(),
        key=lambda rg: (-rg.wins, rg.losses, rg.ties),
    )

    for rg in record_groups:
        key = (rg.wins, rg.losses, rg.ties)
        if record_clinches[key]:
            rg.no_path = False
            rg.scenarios = [ClinchingScenario(conditions=[], num_conditions=0)]
        else:
            rg.scenarios.sort(key=lambda s: s.num_conditions)
            # Remove scenarios that are strict supersets of simpler ones.
            # If scenario A's conditions are a subset of scenario B's,
            # then B is redundant (A already guarantees the outcome).
            rg.scenarios = _remove_dominated_scenarios(rg.scenarios)

    # Compute total_evals for external timing calculation.
    # This counts all universe evaluations performed, including full-tiebreaker
    # retries triggered by the two-pass logic.
    if use_sampling:
        base_evals = len(team_record_combos) * samples
    else:
        base_evals = len(team_record_combos) * (3 ** len(other_games))

    # Count additional evaluations from full-tiebreaker second passes.
    # These occur when: (a) fast path found no qualifying universes but MC sim
    # indicates a chance, or (b) fast path claimed clinch but MC sim < 100%.
    retry_count = 0
    max_combo_wins = max((w for _, w, _, _ in team_record_combos), default=0)
    for result_entry in raw_results:
        # The batch function retried this combo if it used full tiebreakers
        # and wasn't already on the fast-path result
        if result_entry.get("_used_full_tiebreakers", False):
            retry_count += 1

    if use_sampling:
        total_evals = base_evals + retry_count * samples
    else:
        total_evals = base_evals + retry_count * (3 ** len(other_games))

    return ClinchingResult(
        team=team,
        record_groups=record_groups,
        method=method,
        exhaustive=not use_sampling,
        relevant_games_count=len(other_games),
        contenders=contenders,
        total_evals=total_evals,
    )


# Cached benchmark result: milliseconds per clinching evaluation
_benchmark_ms_per_eval: float | None = None
_benchmark_timestamp: float = 0.0
_BENCHMARK_TTL = 86400  # 24 hours


def run_benchmark(all_games: list[Game]) -> float:
    """Run a benchmark measuring the full clinching evaluation pipeline.

    Simulates what the actual clinching solver does per iteration:
    _check_universe (compute_standings + determine_playoff_bracket + overhead).

    Measures single-core ms/eval. Result is cached for 24 hours.
    """
    global _benchmark_ms_per_eval, _benchmark_timestamp

    # Check if cached result is still valid
    now = time.time()
    if _benchmark_ms_per_eval is not None and (now - _benchmark_timestamp) < _BENCHMARK_TTL:
        return _benchmark_ms_per_eval

    if not all_games:
        _benchmark_ms_per_eval = 5.0  # fallback default
        _benchmark_timestamp = now
        return _benchmark_ms_per_eval

    # Simulate the full _check_universe pipeline
    remaining = [g for g in all_games if g.week > 14][:16]
    team_outcomes = [(remaining[0].game_id, remaining[0].home_team, False)] if remaining else []
    other_games = remaining[1:12] if len(remaining) > 1 else []

    # Warm up
    for i in range(5):
        other_outcomes = [
            _outcome_for_game(other_games[j], (i + j) % 3)
            for j in range(len(other_games))
        ]
        _check_universe("Bills", all_games, team_outcomes, other_outcomes)

    # Benchmark — measure _check_universe which is the actual per-iteration cost
    n_iterations = 100
    start = time.perf_counter()
    for i in range(n_iterations):
        other_outcomes = [
            _outcome_for_game(other_games[j], (i + j) % 3)
            for j in range(len(other_games))
        ]
        _check_universe("Bills", all_games, team_outcomes, other_outcomes)
    elapsed = time.perf_counter() - start

    _benchmark_ms_per_eval = (elapsed / n_iterations) * 1000
    _benchmark_timestamp = now

    logger.info("Clinching benchmark: %.2f ms/eval (%d iterations in %.2fs)",
                _benchmark_ms_per_eval, n_iterations, elapsed)

    return _benchmark_ms_per_eval


def get_ms_per_eval(all_games: list[Game] | None = None, cache: "Cache | None" = None) -> float:
    """Get ms/eval from historical data or fall back to benchmark."""
    global _benchmark_ms_per_eval

    if cache is not None:
        timings = cache.get_solver_timings()
        if timings:
            total = sum(t["ms_per_eval"] for t in timings)
            return total / len(timings)

    # Fallback: existing behavior
    if _benchmark_ms_per_eval is not None:
        return _benchmark_ms_per_eval
    if all_games:
        return run_benchmark(all_games)
    return 2.0  # conservative default


def estimate_clinching(
    team: str,
    all_games: list[Game],
    cutoff_week: int,
    cache: "Cache | None" = None,
) -> dict[str, Any]:
    """Lightweight preflight estimate for the clinching solver.

    Returns the method, relevant game count, and estimated runtime
    without actually running the solver.

    Args:
        team: Team name.
        all_games: All season games.
        cutoff_week: Week number cutoff.

    Returns:
        Dict with keys: team, relevant_games, team_games, method,
        estimated_seconds, available (bool), reason (if not available).
    """
    min_cutoff = min_cutoff_week_for_clinching(derive_season_weeks(all_games) or 18)
    if cutoff_week < min_cutoff:
        return {
            "team": team,
            "available": False,
            "reason": f"Clinching scenarios are only available after week {min_cutoff}.",
        }

    team_conf = get_team_conference(team)
    if not team_conf:
        return {"team": team, "available": False, "reason": f"Unknown team: {team}"}

    contenders = identify_contenders(team, all_games, cutoff_week)
    team_games, other_games = get_relevant_games(
        team, all_games, cutoff_week, contenders
    )

    n_other = len(other_games)
    n_team = len(team_games)
    use_sampling = n_other > ENUMERATION_THRESHOLD
    method = "sampling" if use_sampling else "enumeration"

    # Number of game-level combos: 3^n_team (all tested for tiebreaker accuracy)
    n_team_combos = 3 ** n_team

    cpu_count = os.cpu_count() or 1
    ms_per_eval = get_ms_per_eval(all_games, cache=cache)

    if use_sampling:
        total_evals = n_team_combos * MC_SAMPLES
    else:
        total_evals = n_team_combos * (3 ** n_other)

    est_seconds = (total_evals * ms_per_eval / 1000) / cpu_count

    est_seconds = max(1.0, min(est_seconds, 300.0))

    return {
        "team": team,
        "available": True,
        "relevant_games": n_other,
        "team_games": n_team,
        "team_record_combos": n_team_combos,
        "method": method,
        "estimated_seconds": round(est_seconds, 1),
        "ms_per_eval": round(ms_per_eval, 2),
        "cpu_count": cpu_count,
        "contenders": contenders,
    }
