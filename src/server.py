"""HTTP server and REST API for the NFL Playoff Rankings Monte Carlo Simulator.

Provides a local web server that serves the frontend static files and
exposes REST API endpoints for data fetching, simulation, standings,
and team schedule retrieval.

Runnable with: python -m src.server --port 8080 --season 2024

Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 8.11, 8.12
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from src import export, teaser, wildcard
from src.cache import Cache
from src.cp_solver import ORTOOLS_AVAILABLE, CPSolverConfig, solve_clinch, solve_clinch_all
from src.data_client import DataClient, FetchResult, Game, GameStatus, derive_season_weeks
from src.nfl_teams import ALL_TEAMS, expected_total_games, get_team_abbreviation, get_team_conference
from src.simulator import (
    SimulationCancelled,
    SimulationConfig,
    Simulator,
    SimulationResult,
    _auto_detect_cutoff_week,
    compute_prior_seasons_tie_pool,
    resolve_tie_probability,
)
from src.standings import (
    Conference,
    _get_common_opponents,
    _get_games_against_opponents,
    _net_points,
    _points_scored_and_allowed,
    _record_in_common_games,
    _standing_tie_key,
    _strength_of_schedule,
    _strength_of_victory,
    compute_standings,
    determine_playoff_bracket,
    resolve_tie_order,
)
from src.team_strength import data_confidence_label

logger = logging.getLogger(__name__)

# Names of lifetime run counters persisted via Cache.increment_counter().
COUNTER_GAMES_SIMULATED = "games_simulated_total"
COUNTER_CLINCHING_RESOLVER_EVALS = "clinching_resolver_evals_total"

# How long a finished (completed/cancelled/failed) simulation job stays in
# the registry before being pruned on the next job's creation -- long enough
# for a client to poll once more and see the terminal state, short enough
# that repeated Simulate clicks don't leak memory over a long-running server.
SIMULATION_JOB_RETENTION_SECONDS = 600


class SimulationJob:
    """Tracks one background POST /api/simulate run.

    Created by _handle_post_simulate and mutated from the background thread
    that actually runs the simulation; polled via GET
    /api/simulate/status/{job_id} and stopped (best-effort) via POST
    /api/simulate/cancel/{job_id}. Held in NFLSimulatorServer.simulation_jobs,
    guarded by NFLSimulatorServer.jobs_lock.
    """

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.status = "running"  # running | completed | cancelled | failed
        self.phase = "Starting…"
        self.progress_done = 0
        self.progress_total = 0
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.created_at = time.time()
        self.cancel_event = threading.Event()


def _prune_finished_jobs(jobs: dict[str, SimulationJob]) -> None:
    """Drop completed/cancelled/failed jobs older than the retention window.

    Called (under NFLSimulatorServer.jobs_lock) whenever a new job is
    created, so the registry doesn't grow unbounded over a long-running
    server -- a still-running job is never pruned regardless of age.
    """
    cutoff = time.time() - SIMULATION_JOB_RETENTION_SECONDS
    stale = [
        job_id for job_id, job in jobs.items()
        if job.status != "running" and job.created_at < cutoff
    ]
    for job_id in stale:
        del jobs[job_id]


def _json_error(code: int, message: str, details: str = "") -> tuple[int, dict[str, Any]]:
    """Create a consistent JSON error response.

    Args:
        code: HTTP status code.
        message: Human-readable error description.
        details: Additional error details.

    Returns:
        Tuple of (status_code, error_dict).
    """
    return code, {
        "error": True,
        "message": message,
        "code": code,
        "details": details,
    }


def _kickoff_iso(kickoff: datetime | None) -> str | None:
    """UTC kickoff -> ISO 8601 string ("2026-10-23T00:15:00+00:00"), or None."""
    return kickoff.isoformat() if kickoff is not None else None


def _pct_or_none(fraction: float | None) -> float | None:
    """0-1 fraction -> 0-100 percent with one decimal; None passes through."""
    return None if fraction is None else round(fraction * 100, 1)


def _serialize_simulation_result(
    result: SimulationResult,
    games: list[Game] | None = None,
) -> dict[str, Any]:
    """Serialize a SimulationResult to a JSON-compatible dictionary.

    Args:
        result: The simulation result to serialize.
        games: Optional list of all games for the season. When provided,
            current team records (W-L-T) are computed from completed games
            up to the simulation's cutoff week and included in each team entry.

    Returns:
        Dictionary suitable for JSON serialization.
    """
    # Compute current team records from completed games (up to cutoff week)
    team_records: dict[str, str] = {}
    if games is not None:
        standings = compute_standings(
            [g for g in games if g.week <= result.cutoff_week]
        )
        for ts in standings:
            team_records[ts.team] = f"{ts.wins}-{ts.losses}-{ts.ties}"

    team_results: list[dict[str, Any]] = []
    for team_name, tr in result.team_results.items():
        seed_probs: dict[str, float] = {}
        for seed, prob in tr.seed_distribution.items():
            seed_probs[str(seed)] = round(prob * 100, 1)

        team_results.append({
            "team": tr.team,
            "conference": tr.conference,
            "division": tr.division,
            "record": team_records.get(tr.team, "0-0-0"),
            "playoff_probability": round(tr.playoff_probability * 100, 1),
            "seed_probabilities": seed_probs,
            "strength_rating": round(tr.strength_rating, 4),
        })

    scenarios: list[dict[str, Any]] = []
    for scenario in result.scenarios:
        afc_seeds: list[str] = []
        nfc_seeds: list[str] = []
        for team, seed in sorted(scenario.bracket, key=lambda x: x[1]):
            # Determine conference for this team
            from src.nfl_teams import get_team_conference
            conf = get_team_conference(team)
            if conf == "AFC":
                afc_seeds.append(team)
            else:
                nfc_seeds.append(team)
        # Sort by seed within each conference
        afc_entries = [(t, s) for t, s in scenario.bracket if get_team_conference(t) == "AFC"]
        nfc_entries = [(t, s) for t, s in scenario.bracket if get_team_conference(t) == "NFC"]
        afc_seeds = [t for t, s in sorted(afc_entries, key=lambda x: x[1])]
        nfc_seeds = [t for t, s in sorted(nfc_entries, key=lambda x: x[1])]

        scenarios.append({
            "afc_seeds": afc_seeds,
            "nfc_seeds": nfc_seeds,
            "probability": round(scenario.probability * 100, 2),
        })

    team_strengths: dict[str, float] = {
        team: round(strength, 4)
        for team, strength in result.team_strengths.items()
    }

    next_week_matchups: list[dict[str, Any]] = [
        {
            "game_id": m.game_id,
            "week": m.week,
            "date": m.date.isoformat(),
            "home_team": m.home_team,
            "away_team": m.away_team,
            "home_win_probability": _pct_or_none(m.home_win_probability),
            "away_win_probability": _pct_or_none(m.away_win_probability),
            "tie_probability": _pct_or_none(m.tie_probability),
            "completed": m.completed,
            "home_score": m.home_score,
            "away_score": m.away_score,
            "kickoff": _kickoff_iso(m.kickoff),
            "kickoff_time_valid": m.kickoff_time_valid,
        }
        for m in result.next_week_matchups
    ]

    return {
        "team_results": team_results,
        "top_scenarios": scenarios,
        "iterations_run": result.iterations_run,
        "cutoff_week_used": result.cutoff_week,
        "low_confidence": result.low_confidence,
        "convergence_achieved": True,
        "team_strengths": team_strengths,
        "fixed_games": result.fixed_games_count,
        "simulated_games": result.simulated_games_count,
        "data_driven_pct": round(result.data_driven_share * 100, 1),
        "data_confidence": data_confidence_label(result.data_driven_share),
        "next_week_matchups": next_week_matchups,
        "matchups_week": result.matchups_week,
    }


def _build_schedule_grid(games: list[Game], all_teams: list[str]) -> list[dict[str, Any]]:
    """Build schedule grid data from raw game list.

    Args:
        games: All games for a season (from cache).
        all_teams: List of all 32 team names.

    Returns:
        List of 32 team entries, each containing:
        - team: full team name (e.g., "Bills")
        - abbreviation: short ID (e.g., "BUF")
        - weeks: list of `season_weeks` entries (index 0 = week 1, see
          `derive_season_weeks`), each null for a true bye (no game
          scheduled that week) or:
          - opponent: abbreviation of opponent
          - home: boolean (true = home game)
          - status: "scheduled" | "in-progress" | "completed" | "postponed" | "cancelled"
          - team_score: int | null (null unless status is "completed" or "in-progress")
          - opponent_score: int | null (same)
    """
    # Status mapping from GameStatus enum values to grid API values. Postponed
    # and cancelled games are included (not skipped) so the grid can show
    # them distinctly rather than as a phantom bye week — see e.g. the 2022
    # Week 17 Bills @ Bengals game, which ESPN marks STATUS_CANCELED and
    # never resumed.
    _STATUS_MAP: dict[str, str] = {
        GameStatus.SCHEDULED.value: "scheduled",
        GameStatus.IN_PROGRESS.value: "in-progress",
        GameStatus.COMPLETED.value: "completed",
        GameStatus.POSTPONED.value: "postponed",
        GameStatus.CANCELLED.value: "cancelled",
    }

    # Statuses that carry a meaningful score
    _SCORED_STATUSES = {GameStatus.COMPLETED, GameStatus.IN_PROGRESS}

    # Season length derived from the schedule itself (falls back to 18, the
    # modern max, only when games is empty — callers normally guard against
    # that upstream, e.g. _handle_get_schedule_grid's 404).
    season_weeks = derive_season_weeks(games) or 18

    # Initialize 32 team entries with season_weeks-element weeks arrays (all null)
    grid: dict[str, dict[str, Any]] = {}
    for team in all_teams:
        abbr = get_team_abbreviation(team)
        grid[team] = {
            "team": team,
            "abbreviation": abbr,
            "weeks": [None] * season_weeks,
        }

    # Populate grid from games
    for game in games:
        # Validate week is in range 1-season_weeks
        if game.week < 1 or game.week > season_weeks:
            continue

        week_index = game.week - 1
        status = _STATUS_MAP.get(game.status.value)
        if status is None:
            continue

        is_scored = game.status in _SCORED_STATUSES
        home_score = game.home_score if is_scored else None
        away_score = game.away_score if is_scored else None

        home_abbr = get_team_abbreviation(game.home_team)
        away_abbr = get_team_abbreviation(game.away_team)

        # Populate from home team's perspective
        if game.home_team in grid:
            grid[game.home_team]["weeks"][week_index] = {
                "opponent": away_abbr,
                "home": True,
                "status": status,
                "team_score": home_score,
                "opponent_score": away_score,
            }

        # Populate from away team's perspective
        if game.away_team in grid:
            grid[game.away_team]["weeks"][week_index] = {
                "opponent": home_abbr,
                "home": False,
                "status": status,
                "team_score": away_score,
                "opponent_score": home_score,
            }

    # Sort team entries alphabetically by abbreviation
    entries = list(grid.values())
    entries.sort(key=lambda entry: entry["abbreviation"])
    return entries


_STEP_BADGE_CODES = {
    "H2H": "H2H",
    "Div": "Div",
    "Common": "Common",
    "Conf": "Conf",
    "SoV": "SoV",
    "SoS": "SoS",
    "PtsConf": "Pts (Conf)",
    "PtsAll": "Pts",
    "NetCommon": "Net (Common)",
    "NetAll": "Net",
}

_TIEBREAKER_RULE_SENTENCE_NAMES = {
    "Div": "Division record",
    "Common": "Common games record",
    "Conf": "Conference record",
    "SoV": "Strength of victory",
    "SoS": "Strength of schedule",
    "PtsConf": "Point differential in conference games",
    "PtsAll": "Point differential in all games",
    "NetCommon": "Net points in common games",
    "NetAll": "Net points in all games",
}


def _tiebreaker_value(
    team: dict[str, Any], step: str, games: list[Game], group_names: list[str]
) -> str:
    """Formatted value for one team at one tiebreaker step (e.g. "4-1-0" for
    Div, "0.524" for SoV). Empty string for steps with no single number worth
    displaying (H2H) or where point data is unavailable (simulated games).

    `group_names` scopes "common opponents" for the Common/NetCommon steps —
    pass just the two teams being compared, not a larger tied group, or the
    common-opponent set (and so the value) won't match that comparison.
    """
    name = team["team"]
    if step == "H2H":
        return ""
    if step == "Div":
        return str(team["division_record"])
    if step == "Common":
        common_opps = _get_common_opponents(group_names, games, set())
        w, l, t = _record_in_common_games(name, common_opps, games, set())
        return f"{w}-{l}-{t}"
    if step == "Conf":
        return str(team["conference_record"])
    if step == "SoV":
        return f"{_strength_of_victory(name, games, set()):.3f}"
    if step == "SoS":
        return f"{_strength_of_schedule(name, games, set()):.3f}"
    if step in ("PtsConf", "PtsAll"):
        result = _points_scored_and_allowed(
            name, games, set(), conference_only=(step == "PtsConf")
        )
        if result is None:
            return ""
        pf, pa = result
        return f"{pf - pa:+d}"
    # NetCommon / NetAll
    if step == "NetCommon":
        common_opps = _get_common_opponents(group_names, games, set())
        common_games = _get_games_against_opponents(name, common_opps, games, set())
        net = _net_points(name, common_games, set())
    else:
        net = _net_points(name, games, set())
    return f"{net:+d}" if net is not None else ""


def _tiebreaker_label(
    team: dict[str, Any], step: str, games: list[Game], group_names: list[str]
) -> str:
    """Badge text naming the rule that placed a tied team."""
    code = _STEP_BADGE_CODES[step]
    value = _tiebreaker_value(team, step, games, group_names)
    return f"{code} {value}" if value else code


def _resolve_pair(
    higher: str, lower: str, games: list[Game], context: str
) -> str | None:
    """The tiebreaker step that separates `higher` from `lower` when the two
    are compared directly, if any, and only if that direct comparison agrees
    with `higher` actually outranking `lower`.

    Used to decide whether a pairwise explanation is safe to show: in a 3+
    team tie, eliminating a third team can change who's being compared at a
    given step, so a direct two-team comparison can occasionally disagree
    with (or fail to resolve) how the full group was actually ordered. In
    that case the caller should fall back to a non-comparative explanation
    instead of displaying numbers that look contradictory next to the row's
    actual position.
    """
    ordered, unresolved = resolve_tie_order([higher, lower], games, set(), context)
    if unresolved or ordered[0][0] != higher:
        return None
    return ordered[0][1]


def _tiebreaker_detail_text(
    higher: str,
    lower: str,
    step: str | None,
    by_name: dict[str, dict[str, Any]],
    games: list[Game],
) -> str:
    """Tooltip sentence explaining why `higher` is ranked above `lower`.

    When `step` is given (from `_resolve_pair`), it's the rule that separates
    these two teams directly, so the values shown are computed scoped to
    just this pair -- unlike the badge's historical behavior of labeling
    each team's placement against the full tied group, which can show
    identical-looking values for two teams when the step that actually
    separated them from a third team doesn't distinguish the two of them
    from each other.

    When `step` is None (the pairwise comparison didn't agree with the
    group's actual order), falls back to a non-numeric explanation.
    """
    if step is None:
        return (
            f"{higher} is ranked ahead of {lower} by the NFL's multi-team "
            "tiebreaker procedure; no single rule separates the two of them "
            "head-to-head."
        )
    if step == "H2H":
        return f"Head-to-head: {higher} beat {lower}."

    pair = [higher, lower]
    rule_name = _TIEBREAKER_RULE_SENTENCE_NAMES.get(step, "a tiebreaker rule")
    higher_value = _tiebreaker_value(by_name[higher], step, games, pair)
    lower_value = _tiebreaker_value(by_name[lower], step, games, pair)
    if not higher_value or not lower_value:
        return f"{rule_name}: {higher} ranks ahead of {lower}."
    return f"{rule_name}: {higher} {higher_value} vs {lower} {lower_value}."


class NFLRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the NFL Simulator REST API and static files.

    Handles API routes and serves static frontend files from the configured
    static directory.
    """

    # Suppress default access logging to stderr
    def log_message(self, format: str, *args: Any) -> None:
        """Log HTTP requests using the logging module instead of stderr.

        Skips GET /api/simulate/status/{job_id} specifically -- the frontend
        polls it every ~600ms while a simulation runs (see CHANGELOG), which
        would otherwise flood the log with an identical, uninformative line
        every poll tick for however long the run takes.
        """
        if self.path.startswith("/api/simulate/status/"):
            return
        logger.info(format, *args)

    def _send_json_response(self, status_code: int, data: dict[str, Any]) -> None:
        """Send a JSON response with appropriate headers.

        Args:
            status_code: HTTP status code.
            data: Dictionary to serialize as JSON.
        """
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_response(self, code: int, message: str, details: str = "") -> None:
        """Send a JSON error response.

        Args:
            code: HTTP status code.
            message: Human-readable error description.
            details: Additional error details.
        """
        _, error_body = _json_error(code, message, details)
        self._send_json_response(code, error_body)

    def _send_html_response(self, status_code: int, html: str) -> None:
        """Send a standalone HTML page response (used by the export endpoints).

        Args:
            status_code: HTTP status code.
            html: The full HTML document to send.
        """
        body = html.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_binary_response(
        self, status_code: int, content: bytes, content_type: str, filename: str
    ) -> None:
        """Send a binary file response with a download filename.

        Used by the export ZIP bundle endpoint.

        Args:
            status_code: HTTP status code.
            content: Raw bytes to send.
            content_type: MIME type of the content.
            filename: Filename suggested to the browser via Content-Disposition.
        """
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(content)

    def _capture_json_response(self, handler: Callable[..., None], *args: Any) -> dict[str, Any] | None:
        """Call an existing GET/POST JSON handler and capture its response body
        instead of writing it to the socket.

        Lets the export endpoints (POST /api/export/page, POST /api/export/bundle)
        reuse the exact same standings/statistics/schedule-grid/team-detail
        computation the live API uses, without an HTTP round-trip and without
        duplicating that logic.

        Returns:
            The response dict if the handler sent a 200, else None (e.g. a 409
            "no cached data" — callers treat that the same as the section
            simply not being available).
        """
        captured: dict[str, Any] = {}

        def _capture(status_code: int, data: dict[str, Any]) -> None:
            captured["status"] = status_code
            captured["data"] = data

        original = self._send_json_response
        self._send_json_response = _capture  # type: ignore[method-assign]
        try:
            handler(*args)
        finally:
            self._send_json_response = original  # type: ignore[method-assign]

        if captured.get("status") != 200:
            return None
        return captured["data"]

    def _read_request_body(self) -> bytes:
        """Read the request body based on Content-Length header.

        Returns:
            The raw request body bytes.
        """
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length > 0:
            return self.rfile.read(content_length)
        return b""

    def _parse_json_body(self) -> dict[str, Any] | None:
        """Parse the request body as JSON.

        Returns:
            Parsed JSON dictionary, or None if body is empty or invalid.
        """
        body = self._read_request_body()
        if not body:
            return {}
        try:
            return json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return None

    def do_GET(self) -> None:
        """Handle GET requests for API endpoints and static files."""
        path = unquote(self.path)

        # API routes
        if path == "/api/status":
            self._handle_get_status()
        elif path == "/api/standings" or path.startswith("/api/standings?"):
            self._handle_get_standings(path)
        elif path == "/api/teaser/baseline":
            self._handle_get_teaser_baseline()
        elif path == "/api/statistics":
            self._handle_get_statistics()
        elif path == "/api/schedule-grid":
            self._handle_get_schedule_grid()
        elif path.startswith("/api/cp-clinch-all"):
            self._handle_get_cp_clinch_all(path)
        elif path.startswith("/api/cp-clinch/"):
            self._handle_get_cp_clinch(path)
        elif path.startswith("/api/clinch-estimate"):
            self._handle_get_clinch_estimate()
        elif path.startswith("/api/simulate/status/"):
            self._handle_get_simulate_status(path)
        elif path == "/api/solver-timings":
            self._handle_get_solver_timings()
        elif path == "/api/export-solver-performance":
            self._handle_get_export_solver_performance()
        elif path == "/api/system-info":
            self._handle_get_system_info()
        elif path.startswith("/api/team/"):
            team_name = path[len("/api/team/"):]
            self._handle_get_team(team_name)
        elif path.startswith("/api/"):
            self._send_error_response(404, "Endpoint not found", f"No handler for GET {path}")
        else:
            self._serve_static_file(path)

    def do_POST(self) -> None:
        """Handle POST requests for API endpoints."""
        path = unquote(self.path)

        if path == "/api/fetch-data":
            self._handle_post_fetch_data()
        elif path == "/api/simulate":
            self._handle_post_simulate()
        elif path.startswith("/api/simulate/cancel/"):
            self._handle_post_simulate_cancel(path)
        elif path == "/api/clinching-scenarios":
            self._handle_post_clinching_scenarios()
        elif path == "/api/set-season":
            self._handle_post_set_season()
        elif path == "/api/reset-counters":
            self._handle_post_reset_counters()
        elif path == "/api/export/page":
            self._handle_export_page()
        elif path == "/api/export/bundle":
            self._handle_export_bundle()
        elif path == "/api/wildcard":
            self._handle_post_wildcard()
        elif path == "/api/teaser/baseline":
            self._handle_post_teaser_baseline()
        elif path.startswith("/api/"):
            self._send_error_response(404, "Endpoint not found", f"No handler for POST {path}")
        else:
            self._send_error_response(405, "Method not allowed", "POST is only supported for API endpoints")

    def _handle_get_status(self) -> None:
        """Handle GET /api/status — return cache status."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            cache_status = server.cache.get_cache_status()
            games = server.cache.get_games(server.season_year)

            # Compute game breakdown by status
            completed = sum(1 for g in games if g.status == GameStatus.COMPLETED)
            in_progress = sum(1 for g in games if g.status == GameStatus.IN_PROGRESS)
            scheduled = sum(1 for g in games if g.status == GameStatus.SCHEDULED)
            total = len(games)

            # Determine weeks with data
            weeks_with_games = sorted(set(g.week for g in games)) if games else []

            # Count games per week for the frontend
            games_per_week: dict[int, int] = {}
            for g in games:
                games_per_week[g.week] = games_per_week.get(g.week, 0) + 1

            # Count weeks where all games are completed
            completed_per_week: dict[int, int] = {}
            total_per_week: dict[int, int] = {}
            for g in games:
                total_per_week[g.week] = total_per_week.get(g.week, 0) + 1
                if g.status == GameStatus.COMPLETED:
                    completed_per_week[g.week] = completed_per_week.get(g.week, 0) + 1
            weeks_completed = sum(
                1 for w in total_per_week
                if completed_per_week.get(w, 0) == total_per_week[w]
            )

            # Season length and total expected games, derived from the cached
            # schedule itself (None until data has been fetched — see
            # derive_season_weeks) so this stays correct for pre-2021
            # (16g/17w) seasons without a hardcoded rule.
            season_weeks = derive_season_weeks(games)
            expected_total = expected_total_games(season_weeks)

            # Auto-detected cutoff week (highest week with >=1 completed
            # game) — what an omitted cutoff_week on /api/simulate would
            # actually resolve to; distinct from weeks_completed (count of
            # *fully* completed weeks), which is a separate stat.
            auto_cutoff_week = _auto_detect_cutoff_week(games)

            # Default tie probability the frontend should seed its slider
            # with (empirical estimate if enough data exists, else the
            # hardcoded default) — mirrors what an omitted tie_probability
            # on /api/simulate would resolve to for an auto-detected cutoff
            default_tie_probability = resolve_tie_probability(
                self._resolve_prior_ties_pool(server),
                games,
                auto_cutoff_week,
            )

            response = {
                "version": server.version,
                "last_fetch_time": cache_status.get("last_fetch_time"),
                "games_cached": cache_status.get("games_cached", 0),
                "season_year": server.season_year,
                "completed": completed,
                "in_progress": in_progress,
                "scheduled": scheduled,
                "total_games": total,
                "expected_total": expected_total,
                "season_weeks": season_weeks,
                "weeks_fetched": len(weeks_with_games),
                "weeks_completed": weeks_completed,
                "weeks_with_games": weeks_with_games,
                "games_per_week": games_per_week,
                "completed_per_week": completed_per_week,
                "auto_cutoff_week": auto_cutoff_week,
                "cpu_count": os.cpu_count() or 1,
                "default_tie_probability": default_tie_probability,
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error getting cache status")
            self._send_error_response(500, "Internal server error", str(e))

    def _handle_post_fetch_data(self) -> None:
        """Handle POST /api/fetch-data — trigger ESPN data fetch."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            result: FetchResult = server.data_client.fetch_season_schedule(server.season_year)

            if result.errors:
                # ESPN API failures → 5xx
                self._send_error_response(
                    502,
                    "ESPN API error during data fetch",
                    "; ".join(result.errors),
                )
                return

            # Invalidate cached CP solver results for the active season
            server.cache.invalidate_cp_cache(server.season_year)

            # Pre-compute weekly team strengths for all cutoff weeks
            self._compute_weekly_strengths(server)

            # Refresh the persisted tie-probability pool — new data may
            # change the current season's completeness or its game outcomes
            self._refresh_tie_stats(server)

            response = {
                "games_fetched": len(result.games),
                "warnings": result.warnings,
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error fetching data")
            self._send_error_response(500, "ESPN API failure", str(e))

    def _handle_post_set_season(self) -> None:
        """Handle POST /api/set-season — change the active season year at runtime."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        season = body.get("season")
        if not isinstance(season, int) or season < 2000 or season > 2100:
            self._send_error_response(
                400,
                "Invalid season parameter",
                "season must be an integer between 2000 and 2100",
            )
            return

        server.season_year = season
        logger.info("Season changed to %d", season)

        # The active season is excluded from the tie-probability pool, so
        # switching seasons changes what that pool should contain
        self._refresh_tie_stats(server)

        self._send_json_response(200, {"season_year": season})

    def _handle_get_cp_clinch(self, path: str) -> None:
        """Handle GET /api/cp-clinch/{team} — CP solver clinch/elimination status.

        Args:
            path: Full URL path including query string.
        """
        from urllib.parse import urlparse, parse_qs

        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Parse the URL
        parsed = urlparse(path)
        params = parse_qs(parsed.query)

        # Extract team from path: /api/cp-clinch/{team}
        path_part = parsed.path
        prefix = "/api/cp-clinch/"
        team = unquote(path_part[len(prefix):])

        # Strip trailing slash if present
        team = team.rstrip("/")

        # Validate team name
        if team not in ALL_TEAMS:
            self._send_json_response(400, {
                "error": "Invalid team",
                "valid_teams": sorted(ALL_TEAMS),
            })
            return

        # Check game data exists (before cutoff_week validation, since the
        # valid cutoff_week range is derived from the loaded schedule)
        games = server.cache.get_games(server.season_year)
        if not games:
            self._send_json_response(409, {
                "error": "No game data available. Fetch data first using POST /api/fetch-data",
            })
            return
        season_weeks = derive_season_weeks(games)

        # Parse optional cutoff_week
        cutoff_week: int | None = None
        cutoff_list = params.get("cutoff_week", [])
        if cutoff_list and cutoff_list[0]:
            try:
                cutoff_week = int(cutoff_list[0])
            except (ValueError, TypeError):
                self._send_json_response(400, {
                    "error": "Invalid cutoff_week parameter",
                    "details": f"cutoff_week must be an integer between 1 and {season_weeks}",
                })
                return
            if cutoff_week < 1 or cutoff_week > season_weeks:
                self._send_json_response(400, {
                    "error": "Invalid cutoff_week parameter",
                    "details": f"cutoff_week must be an integer between 1 and {season_weeks}",
                })
                return

        # Parse optional time_limit (default 30)
        time_limit: int = 30
        time_limit_list = params.get("time_limit", [])
        if time_limit_list and time_limit_list[0]:
            try:
                time_limit = int(time_limit_list[0])
            except (ValueError, TypeError):
                self._send_json_response(400, {
                    "error": "Invalid time_limit parameter",
                    "details": "time_limit must be an integer between 1 and 300",
                })
                return
            if time_limit < 1 or time_limit > 300:
                self._send_json_response(400, {
                    "error": "Invalid time_limit parameter",
                    "details": "time_limit must be an integer between 1 and 300",
                })
                return

        # Check OR-Tools availability
        if not ORTOOLS_AVAILABLE:
            self._send_json_response(503, {
                "error": "OR-Tools is required for CP solver. Install with: pip install ortools>=9.9",
            })
            return

        # Auto-detect cutoff_week if omitted
        if cutoff_week is None:
            cutoff_week = _auto_detect_cutoff_week(games)

        # Check cache
        cached_result = server.cache.get_cp_result(team, cutoff_week, server.season_year)
        if cached_result is not None:
            self._send_json_response(200, self._serialize_cp_result(cached_result))
            return

        # Run solver
        try:
            config = CPSolverConfig(time_limit=time_limit)
            result = solve_clinch(team, games, cutoff_week, config)

            # Store result in cache
            server.cache.store_cp_result(team, cutoff_week, server.season_year, result)

            self._send_json_response(200, self._serialize_cp_result(result))
        except Exception as e:
            logger.exception("Error running CP solver for %s", team)
            self._send_error_response(500, "CP solver error", str(e))

    @staticmethod
    def _serialize_cp_result(result: Any) -> dict[str, Any]:
        """Serialize a CPSolverResult to a JSON-compatible dictionary.

        Args:
            result: A CPSolverResult instance.

        Returns:
            Dictionary suitable for JSON serialization.
        """
        return {
            "team": result.team,
            "status": result.status.value,
            "clinched": result.clinched,
            "eliminated": result.eliminated,
            "clinched_division": result.clinched_division,
            "clinched_homefield": result.clinched_homefield,
            "exhaustive": result.exhaustive,
            "solve_time_ms": result.solve_time_ms,
            "num_variables": result.num_variables,
            "minimum_seed": result.minimum_seed,
            "magic_number": result.magic_number,
            "error": result.error,
            "record_groups_completed": result.record_groups_completed,
            "record_groups_total": result.record_groups_total,
        }

    def _handle_get_cp_clinch_all(self, path: str) -> None:
        """Handle GET /api/cp-clinch-all — CP solver clinch/elimination for all teams.

        Returns clinch/elimination status for all 32 teams grouped by conference.

        Args:
            path: Full URL path including query string.
        """
        from urllib.parse import urlparse, parse_qs

        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Parse the URL
        parsed = urlparse(path)
        params = parse_qs(parsed.query)

        # Check game data exists (before cutoff_week validation, since the
        # valid cutoff_week range is derived from the loaded schedule)
        games = server.cache.get_games(server.season_year)
        if not games:
            self._send_json_response(409, {
                "error": "No game data available. Fetch data first using POST /api/fetch-data",
            })
            return
        season_weeks = derive_season_weeks(games)

        # Parse optional cutoff_week
        cutoff_week: int | None = None
        cutoff_list = params.get("cutoff_week", [])
        if cutoff_list and cutoff_list[0]:
            try:
                cutoff_week = int(cutoff_list[0])
            except (ValueError, TypeError):
                self._send_json_response(400, {
                    "error": "Invalid cutoff_week parameter",
                    "details": f"cutoff_week must be an integer between 1 and {season_weeks}",
                })
                return
            if cutoff_week < 1 or cutoff_week > season_weeks:
                self._send_json_response(400, {
                    "error": "Invalid cutoff_week parameter",
                    "details": f"cutoff_week must be an integer between 1 and {season_weeks}",
                })
                return

        # Parse optional time_limit (default 30)
        time_limit: int = 30
        time_limit_list = params.get("time_limit", [])
        if time_limit_list and time_limit_list[0]:
            try:
                time_limit = int(time_limit_list[0])
            except (ValueError, TypeError):
                self._send_json_response(400, {
                    "error": "Invalid time_limit parameter",
                    "details": "time_limit must be an integer between 1 and 300",
                })
                return
            if time_limit < 1 or time_limit > 300:
                self._send_json_response(400, {
                    "error": "Invalid time_limit parameter",
                    "details": "time_limit must be an integer between 1 and 300",
                })
                return

        # Check OR-Tools availability
        if not ORTOOLS_AVAILABLE:
            self._send_json_response(503, {
                "error": "OR-Tools is required for CP solver. Install with: pip install ortools>=9.9",
            })
            return

        # Auto-detect cutoff_week if omitted
        if cutoff_week is None:
            cutoff_week = _auto_detect_cutoff_week(games)

        # Check cache first — only solve teams without cached results
        try:
            config = CPSolverConfig(time_limit=time_limit)
            results: dict[str, Any] = {}
            teams_to_solve: list[str] = []

            for team_name in ALL_TEAMS:
                cached = server.cache.get_cp_result(team_name, cutoff_week, server.season_year)
                if cached is not None:
                    results[team_name] = cached
                else:
                    teams_to_solve.append(team_name)

            # Only run solver for uncached teams
            if teams_to_solve:
                for team_name in teams_to_solve:
                    result = solve_clinch(team_name, games, cutoff_week, config)
                    results[team_name] = result
                    # Cache the result
                    server.cache.store_cp_result(team_name, cutoff_week, server.season_year, result)

            # Group results by conference, sorted alphabetically
            conferences: dict[str, list[dict[str, Any]]] = {"AFC": [], "NFC": []}

            for team_name, result in results.items():
                conf = get_team_conference(team_name)
                if conf not in conferences:
                    continue

                team_entry: dict[str, Any] = {
                    "team": result.team,
                    "status": result.status.value,
                    "clinched_division": result.clinched_division,
                    "clinched_homefield": result.clinched_homefield,
                    "solve_time_ms": result.solve_time_ms,
                    "num_variables": result.num_variables,
                    "minimum_seed": result.minimum_seed,
                    "magic_number": result.magic_number,
                    "record_groups_completed": result.record_groups_completed,
                    "record_groups_total": result.record_groups_total,
                }
                conferences[conf].append(team_entry)

            # Sort alphabetically within each conference
            for conf in conferences:
                conferences[conf].sort(key=lambda entry: entry["team"])

            response = {
                "cutoff_week": cutoff_week,
                "season": server.season_year,
                "conferences": conferences,
            }
            self._send_json_response(200, response)
        except BrokenPipeError:
            # Client disconnected (e.g., page navigated away or fetch aborted)
            pass
        except Exception as e:
            logger.exception("Error running CP solver for all teams")
            try:
                self._send_error_response(500, "CP solver error", str(e))
            except BrokenPipeError:
                pass

    def _handle_get_clinch_estimate(self) -> None:
        """Handle GET /api/clinch-estimate?team=<name> — preflight estimate."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Parse query parameter
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        team_list = params.get("team", [])

        if not team_list or not team_list[0]:
            self._send_error_response(400, "Missing team parameter", "Usage: /api/clinch-estimate?team=Bills")
            return

        team = unquote(team_list[0])
        from src.nfl_teams import ALL_TEAMS
        if team not in ALL_TEAMS:
            self._send_error_response(400, "Invalid team name", f"Valid teams: {', '.join(sorted(ALL_TEAMS))}")
            return

        games = server.cache.get_games(server.season_year)
        if not games:
            self._send_error_response(409, "No cached data available", "Fetch data first.")
            return

        # Use cutoff_week from query param if provided, otherwise auto-detect
        cutoff_list = params.get("cutoff_week", [])
        if cutoff_list and cutoff_list[0]:
            try:
                cutoff_week = int(cutoff_list[0])
            except ValueError:
                cutoff_week = 0
        else:
            cutoff_week = _auto_detect_cutoff_week(games)

        from src.clinching import estimate_clinching
        result = estimate_clinching(team, games, cutoff_week, cache=server.cache)
        result["cutoff_week"] = cutoff_week
        self._send_json_response(200, result)

    def _handle_get_solver_timings(self) -> None:
        """Handle GET /api/solver-timings — return stored timing history."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        timings = server.cache.get_solver_timings()
        count = len(timings)
        avg_ms_per_eval = (
            sum(t["ms_per_eval"] for t in timings) / count if count > 0 else 0.0
        )
        self._send_json_response(200, {
            "timings": timings,
            "count": count,
            "avg_ms_per_eval": round(avg_ms_per_eval, 4),
        })

    def _handle_get_export_solver_performance(self) -> None:
        """Handle GET /api/export-solver-performance — write solver performance to project file.

        Reads existing doc/solver-performance.md (if present), inserts new timing
        entries from the database that aren't already in the file, recalculates
        factors, and writes back. This accumulates results across platforms.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            from src.experience_export import export_timings_to_file
            timings = server.cache.get_solver_timings()
            if not timings:
                self._send_json_response(200, {
                    "status": "no_data",
                    "message": "No timing data to export. Run the clinching solver first.",
                })
                return

            output_path = server.perf_export_path or "doc/solver-performance.md"
            entries_added = export_timings_to_file(timings, output_path)
            self._send_json_response(200, {
                "status": "ok",
                "entries_added": entries_added,
                "output_path": output_path,
            })
        except Exception as e:
            logger.exception("Error exporting solver performance")
            self._send_error_response(500, "Export error", str(e))

    def _handle_get_system_info(self) -> None:
        """Handle GET /api/system-info — return DB metadata and runtime environment info."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            import multiprocessing
            import platform as platform_module

            from src.experience_export import get_cpu_info
            from src.simulator import _mp_context as simulator_mp_context

            cpu_cores, cpu_model = get_cpu_info()

            db_path = server.cache.db_path
            db_size_bytes = (
                os.path.getsize(db_path)
                if db_path != ":memory:" and os.path.exists(db_path)
                else None
            )

            counters = server.cache.get_counters()

            response = {
                "version": server.version,
                "season_year": server.season_year,
                "database": {
                    "path": db_path,
                    "size_bytes": db_size_bytes,
                    "seasons": server.cache.get_seasons_summary(),
                    "recent_fetches": server.cache.get_fetch_log(limit=20),
                },
                "runtime": {
                    "cpu_model": cpu_model,
                    "cpu_cores": cpu_cores,
                    "python_version": platform_module.python_version(),
                    "platform": platform_module.platform(),
                    "simulation_mp_method": simulator_mp_context.get_start_method(),
                    "clinching_resolver_mp_method": multiprocessing.get_context().get_start_method(),
                },
                "lifetime_counters": {
                    "games_simulated_total": counters.get(COUNTER_GAMES_SIMULATED, 0),
                    "clinching_resolver_evals_total": counters.get(COUNTER_CLINCHING_RESOLVER_EVALS, 0),
                },
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error getting system info")
            self._send_error_response(500, "Internal server error", str(e))

    def _handle_post_reset_counters(self) -> None:
        """Handle POST /api/reset-counters — zero the lifetime run counters shown on Settings / Info."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            server.cache.reset_counters([COUNTER_GAMES_SIMULATED, COUNTER_CLINCHING_RESOLVER_EVALS])
            logger.info("Lifetime run counters reset")
            self._send_json_response(200, {
                "games_simulated_total": 0,
                "clinching_resolver_evals_total": 0,
            })
        except Exception as e:
            logger.exception("Error resetting counters")
            self._send_error_response(500, "Internal server error", str(e))

    def _handle_post_clinching_scenarios(self) -> None:
        """Handle POST /api/clinching-scenarios — compute clinching scenarios for a team."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        team = body.get("team")
        from src.nfl_teams import ALL_TEAMS
        if not team or team not in ALL_TEAMS:
            self._send_error_response(400, "Invalid team name", f"Valid teams: {', '.join(sorted(ALL_TEAMS))}")
            return

        games = server.cache.get_games(server.season_year)
        if not games:
            self._send_error_response(409, "No cached data available", "Fetch data first.")
            return

        # Use cutoff_week from body if provided, otherwise auto-detect
        cutoff_week = body.get("cutoff_week")
        if cutoff_week is None:
            cutoff_week = _auto_detect_cutoff_week(games)

        from src.clinching import compute_clinching_scenarios, min_cutoff_week_for_clinching

        season_weeks = derive_season_weeks(games)
        min_cutoff = min_cutoff_week_for_clinching(season_weeks)
        if not isinstance(cutoff_week, int) or cutoff_week < min_cutoff or cutoff_week > season_weeks:
            self._send_error_response(
                400,
                f"Clinching scenarios are only available after week {min_cutoff}.",
                f"cutoff_week must be {min_cutoff}-{season_weeks}, got: {cutoff_week}",
            )
            return

        try:
            enum_threshold = body.get("enumeration_threshold")
            if enum_threshold is not None:
                enum_threshold = int(enum_threshold)
                if enum_threshold < 1 or enum_threshold > 18:
                    enum_threshold = None
            num_samples = body.get("num_samples")
            if num_samples is not None:
                num_samples = int(num_samples)
                if num_samples < 100 or num_samples > 100000:
                    num_samples = None
            num_workers = body.get("num_workers")
            if num_workers is not None:
                num_workers = int(num_workers)
                if num_workers < 1 or num_workers > (os.cpu_count() or 16):
                    num_workers = None
            noise = body.get("noise")
            if noise is not None:
                if not isinstance(noise, (int, float)) or noise < 0.0 or noise > 1.0:
                    noise = None
                else:
                    noise = float(noise)
            tie_probability = body.get("tie_probability")
            if tie_probability is not None:
                if not isinstance(tie_probability, (int, float)) or tie_probability < 0.0 or tie_probability > 1.0:
                    tie_probability = None
                else:
                    tie_probability = float(tie_probability)
            if tie_probability is None:
                # Not passed explicitly — resolve the same empirical estimate
                # the main simulation would use, so both stay in sync
                tie_probability = resolve_tie_probability(
                    self._resolve_prior_ties_pool(server), games, cutoff_week
                )
            start_time = time.perf_counter()
            playoff_probability = body.get("playoff_probability", 0.0)
            if not isinstance(playoff_probability, (int, float)):
                playoff_probability = 0.0
            result = compute_clinching_scenarios(team, games, cutoff_week, num_workers=num_workers, enumeration_threshold=enum_threshold, num_samples=num_samples, playoff_probability=float(playoff_probability), noise=noise, tie_probability=tie_probability)

            if result.error:
                self._send_error_response(400, result.error, "")
                return

            # Serialize result
            response = self._serialize_clinching_result(result)
            response["cutoff_week"] = cutoff_week

            try:
                self._send_json_response(200, response)
            except BrokenPipeError:
                # User cancelled (AbortController abort) — do NOT store timing
                return

            # Successfully delivered response → store timing
            elapsed_seconds = time.perf_counter() - start_time
            if result.total_evals > 0:
                ms_per_eval = (elapsed_seconds * 1000) / result.total_evals
                server.cache.store_solver_timing(
                    ms_per_eval=ms_per_eval,
                    method=result.method,
                    relevant_games_count=result.relevant_games_count,
                    total_evals=result.total_evals,
                    num_workers=num_workers or os.cpu_count() or 1,
                )
                server.cache.increment_counter(COUNTER_CLINCHING_RESOLVER_EVALS, result.total_evals)

        except Exception as e:
            logger.exception("Error computing clinching scenarios")
            self._send_error_response(500, "Clinching analysis error", str(e))

    def _serialize_clinching_result(self, result: Any) -> dict[str, Any]:
        """Serialize a ClinchingResult to a JSON-compatible dictionary."""
        record_groups = []
        for rg in result.record_groups:
            team_games = [
                {
                    "game_id": c.game_id,
                    "week": c.week,
                    "home_team": c.home_team,
                    "away_team": c.away_team,
                    "required_winner": c.required_winner,
                    "is_tie": c.is_tie,
                }
                for c in rg.team_games
            ]
            def serialize_conditions(conditions: list[Any]) -> list[dict[str, Any]]:
                return [
                    {
                        "game_id": c.game_id,
                        "week": c.week,
                        "home_team": c.home_team,
                        "away_team": c.away_team,
                        "required_winner": c.required_winner,
                        "is_tie": c.is_tie,
                    }
                    for c in conditions
                ]

            scenarios = [
                {
                    "team_conditions": serialize_conditions(s.team_conditions),
                    "conditions": serialize_conditions(s.conditions),
                    "num_conditions": s.num_conditions,
                }
                for s in rg.scenarios
            ]
            record_groups.append({
                "wins": rg.wins,
                "losses": rg.losses,
                "ties": rg.ties,
                "team_games": team_games,
                "scenarios": scenarios,
                "no_path": rg.no_path,
            })

        return {
            "team": result.team,
            "record_groups": record_groups,
            "method": result.method,
            "exhaustive": result.exhaustive,
            "relevant_games_count": result.relevant_games_count,
            "contenders": result.contenders,
        }

    def _compute_weekly_strengths(self, server: "NFLSimulatorServer") -> None:
        """Pre-compute and store team strengths for each cutoff week (1-18).

        This allows the team schedule page to show opponent strength at the
        time of each game without recalculating on every page load.
        """
        from src.team_strength import TeamStrengthCalculator

        games = server.cache.get_games(server.season_year)
        if not games:
            return

        calculator = TeamStrengthCalculator()
        completed = [g for g in games if g.status == GameStatus.COMPLETED]

        for week in range(1, 19):
            week_games = [g for g in completed if g.week <= week]
            if not week_games:
                continue
            strengths = calculator.calculate(week_games)
            server.cache.store_weekly_strengths(server.season_year, week, strengths)

        logger.info("Pre-computed weekly strengths for weeks 1-18")

    def _refresh_tie_stats(self, server: "NFLSimulatorServer") -> None:
        """Recompute and persist the prior-seasons tie-probability pool.

        Called after data is fetched and after the active season changes —
        either can change which seasons are complete or which season is
        excluded from the pool (the one currently being simulated).
        """
        games, ties, season_count = compute_prior_seasons_tie_pool(
            server.cache, server.season_year
        )
        server.cache.store_tie_stats(games, ties, season_count, server.season_year)

    def _resolve_prior_ties_pool(
        self, server: "NFLSimulatorServer"
    ) -> tuple[int, int, int] | None:
        """Read the persisted prior-seasons tie pool, if it's still current.

        Returns None if never computed, or if it was computed while a
        different season was active (stale — treated as unavailable rather
        than silently mixing in the wrong season's exclusion).
        """
        stats = server.cache.get_tie_stats()
        if stats is None or stats["excluded_season"] != server.season_year:
            return None
        return stats["games"], stats["ties"], stats["season_count"]

    def _handle_post_simulate(self) -> None:
        """Handle POST /api/simulate — run Monte Carlo simulation."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Parse request body
        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "Request body must be valid JSON")
            return

        # Extract and validate parameters
        iterations = body.get("iterations", 10000)
        cutoff_week = body.get("cutoff_week", None)
        noise = body.get("noise", 0.34)
        num_workers = body.get("num_workers", None)
        tie_probability = body.get("tie_probability", None)

        # Validate iterations
        if not isinstance(iterations, int) or iterations < 100 or iterations > 1_000_000:
            self._send_error_response(
                400,
                "Invalid iterations parameter",
                "iterations must be an integer between 100 and 1,000,000",
            )
            return

        # Check if cached data exists (before cutoff_week validation, since
        # the valid cutoff_week range is derived from the loaded schedule)
        games = server.cache.get_games(server.season_year)
        if not games:
            self._send_error_response(
                409,
                "No cached data available",
                "Data must be fetched first using POST /api/fetch-data",
            )
            return
        season_weeks = derive_season_weeks(games)

        # Validate cutoff_week
        if cutoff_week is not None:
            if not isinstance(cutoff_week, int) or cutoff_week < 1 or cutoff_week > season_weeks:
                self._send_error_response(
                    400,
                    "Invalid cutoff_week parameter",
                    f"cutoff_week must be an integer between 1 and {season_weeks}",
                )
                return

        # Validate noise
        if not isinstance(noise, (int, float)) or noise < 0.0 or noise > 1.0:
            self._send_error_response(
                400,
                "Invalid noise parameter",
                "noise must be a number between 0.0 and 1.0",
            )
            return

        # Validate num_workers
        if num_workers is not None:
            if not isinstance(num_workers, int) or num_workers < 1:
                self._send_error_response(
                    400,
                    "Invalid num_workers parameter",
                    "num_workers must be a positive integer",
                )
                return

        # Validate tie_probability
        if tie_probability is not None:
            if not isinstance(tie_probability, (int, float)) or tie_probability < 0.0 or tie_probability > 1.0:
                self._send_error_response(
                    400,
                    "Invalid tie_probability parameter",
                    "tie_probability must be a number between 0.0 and 1.0",
                )
                return

        # Resolve effective tie probability: explicit override, else the
        # empirical estimate (persisted prior-seasons pool + this season's
        # own completed games up to the resolved cutoff), else the default
        resolved_cutoff_week = cutoff_week if cutoff_week is not None else _auto_detect_cutoff_week(games)
        effective_tie_probability = (
            float(tie_probability) if tie_probability is not None
            else resolve_tie_probability(
                self._resolve_prior_ties_pool(server), games, resolved_cutoff_week
            )
        )

        # Build the config and simulator up front, still in the request
        # thread — so a bad config value like an invalid iterations/cutoff
        # combination is reported synchronously as a 400, and so tests (and
        # any other caller) can observe how the Simulator was constructed
        # without racing the background thread below.
        try:
            config = SimulationConfig(
                iterations=iterations,
                cutoff_week=cutoff_week,
                noise=float(noise),
                tie_probability=effective_tie_probability,
                num_workers=num_workers,
            )
            simulator = Simulator(config)
        except ValueError as e:
            self._send_error_response(400, "Invalid simulation parameters", str(e))
            return

        # Run the simulation in a background thread and hand back a job_id
        # immediately -- this is what makes real progress reporting and
        # cancellation possible (see GET /api/simulate/status/{job_id} and
        # POST /api/simulate/cancel/{job_id}). A large run can take minutes
        # (see CHANGELOG); blocking the request for that long left no way to
        # show progress or stop early.
        job_id = uuid.uuid4().hex
        job = SimulationJob(job_id)
        with server.jobs_lock:
            _prune_finished_jobs(server.simulation_jobs)
            server.simulation_jobs[job_id] = job

        def _run_job() -> None:
            def progress_cb(phase: str, done: int, total: int) -> None:
                job.phase = phase
                job.progress_done = done
                job.progress_total = total

            def cancel_check() -> bool:
                return job.cancel_event.is_set()

            try:
                t0 = time.perf_counter()
                result = simulator.run(games, progress_callback=progress_cb, cancel_check=cancel_check)
                elapsed = time.perf_counter() - t0
                logger.info(
                    "Simulation completed: %d iterations, %d workers, %.2fs (%.1f iter/s)",
                    iterations,
                    num_workers or os.cpu_count() or 1,
                    elapsed,
                    iterations / elapsed if elapsed > 0 else 0,
                )
                job.result = _serialize_simulation_result(result, games=games)
                # Touch shared resources (the cache) before flipping status
                # to "completed" -- a poller must never observe "completed"
                # while this thread still has work left to do.
                server.cache.increment_counter(
                    COUNTER_GAMES_SIMULATED,
                    result.iterations_run * result.simulated_games_count,
                )
                job.status = "completed"
            except SimulationCancelled:
                job.status = "cancelled"
            except ValueError as e:
                job.status = "failed"
                job.error = str(e)
            except Exception as e:
                logger.exception("Error running simulation (job %s)", job_id)
                job.status = "failed"
                job.error = str(e)

        threading.Thread(target=_run_job, daemon=True).start()
        # Always "running" here by construction (the job was just created
        # with that status) -- reading job.status now would race the thread
        # we just started, which for a very fast/mocked run can already
        # have moved on to a terminal state before this line executes.
        self._send_json_response(202, {"job_id": job_id, "status": "running"})

    def _handle_get_simulate_status(self, path: str) -> None:
        """Handle GET /api/simulate/status/{job_id} — poll a background
        simulation job's progress, and its result once complete."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        job_id = path[len("/api/simulate/status/"):]

        with server.jobs_lock:
            job = server.simulation_jobs.get(job_id)

        if job is None:
            self._send_error_response(404, "Job not found", f"No simulation job with id {job_id!r} (it may have finished and been cleaned up)")
            return

        response: dict[str, Any] = {
            "job_id": job.job_id,
            "status": job.status,
            "phase": job.phase,
            "progress_done": job.progress_done,
            "progress_total": job.progress_total,
        }
        if job.status == "completed":
            response["result"] = job.result
        elif job.status == "failed":
            response["error"] = job.error
        self._send_json_response(200, response)

    def _handle_post_simulate_cancel(self, path: str) -> None:
        """Handle POST /api/simulate/cancel/{job_id} — request a running
        simulation job stop. Best-effort: already-dispatched worker batches
        finish rather than being killed, so status may stay "running" for a
        moment after this returns."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        job_id = path[len("/api/simulate/cancel/"):]

        with server.jobs_lock:
            job = server.simulation_jobs.get(job_id)

        if job is None:
            self._send_error_response(404, "Job not found", f"No simulation job with id {job_id!r} (it may have finished and been cleaned up)")
            return

        if job.status == "running":
            job.cancel_event.set()
        self._send_json_response(200, {"job_id": job.job_id, "status": job.status})

    def _handle_get_standings(self, path: str = "/api/standings") -> None:
        """Handle GET /api/standings — compute and return current standings.

        Accepts optional query parameter:
            cutoff_week (int): Only include games from weeks <= cutoff_week,
                within the loaded season's actual week range. If omitted or
                out of range, all games are included.
        """
        from urllib.parse import urlparse, parse_qs

        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        try:
            games = server.cache.get_games(server.season_year)
            if not games:
                self._send_error_response(
                    409,
                    "No cached data available",
                    "Data must be fetched first using POST /api/fetch-data",
                )
                return
            season_weeks = derive_season_weeks(games)

            # Parse optional cutoff_week query param
            parsed = urlparse(path)
            params = parse_qs(parsed.query)
            cutoff_week: int | None = None
            cutoff_list = params.get("cutoff_week", [])
            if cutoff_list and cutoff_list[0]:
                try:
                    cutoff_week = int(cutoff_list[0])
                except (ValueError, TypeError):
                    pass
                else:
                    if cutoff_week < 1 or cutoff_week > season_weeks:
                        cutoff_week = None

            # Filter games to cutoff_week if provided
            if cutoff_week is not None:
                games = [g for g in games if g.week <= cutoff_week]

            standings = compute_standings(games)
            bracket = determine_playoff_bracket(standings, all_games=games)

            # Compute team strengths from completed games
            from src.team_strength import TeamStrengthCalculator
            completed_games = [g for g in games if g.status == GameStatus.COMPLETED]
            calculator = TeamStrengthCalculator()
            team_strengths = calculator.calculate(completed_games)

            # Group standings by conference and division for the frontend
            conferences: dict[str, dict[str, list[dict[str, Any]]]] = {
                "AFC": {"East": [], "North": [], "South": [], "West": []},
                "NFC": {"East": [], "North": [], "South": [], "West": []},
            }

            for s in standings:
                team_data = {
                    "team": s.team,
                    "wins": s.wins,
                    "losses": s.losses,
                    "ties": s.ties,
                    "win_percentage": round(s.win_percentage, 3),
                    "games_behind": s.games_behind,
                    "strength": round(team_strengths.get(s.team, 1.0), 3),
                    "division_record": f"{s.division_record[0]}-{s.division_record[1]}-{s.division_record[2]}",
                    "conference_record": f"{s.conference_record[0]}-{s.conference_record[1]}-{s.conference_record[2]}",
                    "is_division_champion": s.is_division_champion,
                    "is_playoff_team": s.is_playoff_team,
                    "seed": s.seed,
                }
                conf = s.conference.value
                div = s.division.value
                if conf in conferences and div in conferences[conf]:
                    conferences[conf][div].append(team_data)

            # Sort teams within each division using tiebreaker-aware ordering.
            # For tied teams, compute head-to-head records within the division.
            def _division_tiebreak_sort(
                div_teams: list[dict[str, Any]],
            ) -> list[dict[str, Any]]:
                """Sort division teams using the same tiebreaker steps as the playoff bracket.

                Tied groups are ordered by standings.resolve_tie_order. A group no
                step separates is listed alphabetically with a "Coin toss" badge and
                has no division champion, since the coin toss happens outside the app.
                """

                # Sort by record for grouping. Teams are only "tied" when
                # win% and win-loss margin both match (see standings.py's
                # _standing_tie_key), so e.g. a 2-0 team ranks ahead of a 1-0
                # team and a 0-0 team ahead of a 0-1 team instead of feeding
                # them into the tiebreaker cascade — meaningless this early
                # (e.g. SoS keyed off a single early-season opponent) and
                # inconsistent with games_behind and the division champion.
                def _record_key(t: dict[str, Any]) -> tuple[float, int]:
                    return _standing_tie_key(t["win_percentage"], t["wins"], t["losses"])

                div_teams_sorted = sorted(
                    div_teams, key=lambda t: tuple(-v for v in _record_key(t))
                )

                result: list[dict[str, Any]] = []
                i = 0
                while i < len(div_teams_sorted):
                    # Find group of genuinely tied teams
                    rk = _record_key(div_teams_sorted[i])
                    group = []
                    while i < len(div_teams_sorted) and _record_key(div_teams_sorted[i]) == rk:
                        group.append(div_teams_sorted[i])
                        i += 1

                    if len(group) == 1:
                        result.append(group[0])
                    else:
                        by_name = {t["team"]: t for t in group}
                        ordered, unresolved = resolve_tie_order(
                            list(by_name), games, set(), "division"
                        )
                        if not result and not ordered:
                            for t in group:
                                t["is_division_champion"] = False
                        # Full placement order (resolved teams, then any the
                        # cascade couldn't separate) so each resolved team can
                        # be compared against its actual neighbor for the
                        # tooltip — the team ranked just below it, or just
                        # above for the last team in the group.
                        full_order = [name for name, _ in ordered] + sorted(unresolved)
                        for idx, (name, step) in enumerate(ordered):
                            if idx + 1 < len(full_order):
                                higher, lower = name, full_order[idx + 1]
                            elif idx > 0:
                                higher, lower = full_order[idx - 1], name
                            else:
                                higher = lower = None

                            # Prefer a direct pairwise comparison against the
                            # neighbor (see _resolve_pair) so the badge and
                            # tooltip always show the same numbers; fall back
                            # to this team's placement in the full tied group
                            # when the pair disagrees with the actual order.
                            pair_step = (
                                _resolve_pair(higher, lower, games, "division")
                                if higher is not None
                                else None
                            )
                            if pair_step is not None:
                                badge_step, badge_group = pair_step, [higher, lower]
                            else:
                                badge_step, badge_group = step, list(by_name)
                            by_name[name]["tiebreaker"] = _tiebreaker_label(
                                by_name[name], badge_step, games, badge_group
                            )
                            if higher is not None:
                                by_name[name]["tiebreaker_detail"] = _tiebreaker_detail_text(
                                    higher, lower, pair_step, by_name, games
                                )
                            result.append(by_name[name])
                        for name in unresolved:
                            by_name[name]["tiebreaker"] = "Coin toss"
                            result.append(by_name[name])

                return result

            for conf_name in conferences:
                for div_name in conferences[conf_name]:
                    conferences[conf_name][div_name] = _division_tiebreak_sort(
                        conferences[conf_name][div_name]
                    )

            # Serialize bracket
            bracket_data: dict[str, Any] = {
                "afc_seeds": [
                    {"team": s.team, "seed": s.seed} for s in bracket.afc_seeds
                ],
                "nfc_seeds": [
                    {"team": s.team, "seed": s.seed} for s in bracket.nfc_seeds
                ],
            }

            response = {
                "conferences": conferences,
                "bracket": bracket_data,
                "last_updated": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error computing standings")
            self._send_error_response(500, "Error computing standings", str(e))

    def _handle_get_schedule_grid(self) -> None:
        """Handle GET /api/schedule-grid — return league-wide schedule grid data."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        try:
            games = server.cache.get_games(server.season_year)
            if not games:
                self._send_error_response(404, "No schedule data available.")
                return

            grid = _build_schedule_grid(games, list(ALL_TEAMS))
            season_weeks = derive_season_weeks(games)
            self._send_json_response(200, {"teams": grid, "season_weeks": season_weeks})
        except Exception as e:
            logger.exception("Error building schedule grid")
            self._send_error_response(500, "Internal server error", str(e))

    def _handle_get_statistics(self) -> None:
        """Handle GET /api/statistics — return season-wide statistics."""
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        try:
            games = server.cache.get_games(server.season_year)
            if not games:
                self._send_error_response(
                    409,
                    "No cached data available",
                    "Data must be fetched first using POST /api/fetch-data",
                )
                return

            completed = [g for g in games if g.status == GameStatus.COMPLETED
                         and g.home_score is not None and g.away_score is not None]

            total_games = len(completed)
            home_wins = 0
            away_wins = 0
            ties = 0
            total_points = 0
            total_winner_points = 0
            total_loser_points = 0
            decided_games = 0

            for g in completed:
                total_points += (g.home_score or 0) + (g.away_score or 0)
                if g.home_score > g.away_score:
                    home_wins += 1
                    total_winner_points += g.home_score
                    total_loser_points += g.away_score
                    decided_games += 1
                elif g.away_score > g.home_score:
                    away_wins += 1
                    total_winner_points += g.away_score
                    total_loser_points += g.home_score
                    decided_games += 1
                else:
                    ties += 1

            avg_winner_score = total_winner_points / decided_games if decided_games > 0 else 0.0
            avg_loser_score = total_loser_points / decided_games if decided_games > 0 else 0.0

            # Count overtime games (period > 4)
            overtime_games = sum(1 for g in completed if g.quarter is not None and g.quarter > 4)

            # Count one-score games (point differential <= 8)
            one_score_games = sum(1 for g in completed if abs(g.home_score - g.away_score) <= 8)

            # Score margin distribution, bucketed by point differential
            margin_buckets = [
                ("Tie", 0, 0),
                ("1–3", 1, 3),
                ("4–8", 4, 8),
                ("9–13", 9, 13),
                ("14–20", 14, 20),
                ("21–27", 21, 27),
                ("28+", 28, None),
            ]
            margin_distribution = []
            for label, lo, hi in margin_buckets:
                if hi is None:
                    count = sum(1 for g in completed if abs(g.home_score - g.away_score) >= lo)
                else:
                    count = sum(1 for g in completed if lo <= abs(g.home_score - g.away_score) <= hi)
                margin_distribution.append({
                    "label": label,
                    "count": count,
                    "pct": round(count / total_games * 100, 1) if total_games > 0 else 0,
                })

            # Compute streaks per team
            from src.nfl_teams import ALL_TEAMS

            longest_win_streak: list[dict[str, Any]] = []
            longest_lose_streak: list[dict[str, Any]] = []
            best_win_streak = 0
            best_lose_streak = 0

            for team in ALL_TEAMS:
                team_games = sorted(
                    [g for g in completed if g.home_team == team or g.away_team == team],
                    key=lambda g: (g.week, g.date),
                )

                win_streak = 0
                lose_streak = 0
                max_win = 0
                max_lose = 0
                win_start_week = 0
                win_end_week = 0
                lose_start_week = 0
                lose_end_week = 0
                cur_win_start = 0
                cur_lose_start = 0

                for g in team_games:
                    is_home = g.home_team == team
                    if is_home:
                        team_won = g.home_score > g.away_score
                        team_lost = g.home_score < g.away_score
                    else:
                        team_won = g.away_score > g.home_score
                        team_lost = g.away_score < g.home_score

                    if team_won:
                        if win_streak == 0:
                            cur_win_start = g.week
                        win_streak += 1
                        lose_streak = 0
                        if win_streak > max_win:
                            max_win = win_streak
                            win_start_week = cur_win_start
                            win_end_week = g.week
                    elif team_lost:
                        if lose_streak == 0:
                            cur_lose_start = g.week
                        lose_streak += 1
                        win_streak = 0
                        if lose_streak > max_lose:
                            max_lose = lose_streak
                            lose_start_week = cur_lose_start
                            lose_end_week = g.week
                    else:
                        win_streak = 0
                        lose_streak = 0

                if max_win > 0:
                    entry = {"team": team, "streak": max_win, "from_week": win_start_week, "to_week": win_end_week}
                    if max_win > best_win_streak:
                        best_win_streak = max_win
                        longest_win_streak = [entry]
                    elif max_win == best_win_streak:
                        longest_win_streak.append(entry)
                if max_lose > 0:
                    entry = {"team": team, "streak": max_lose, "from_week": lose_start_week, "to_week": lose_end_week}
                    if max_lose > best_lose_streak:
                        best_lose_streak = max_lose
                        longest_lose_streak = [entry]
                    elif max_lose == best_lose_streak:
                        longest_lose_streak.append(entry)

            response = {
                "total_games": total_games,
                "home_wins": home_wins,
                "home_wins_pct": round(home_wins / total_games * 100, 1) if total_games > 0 else 0,
                "away_wins": away_wins,
                "away_wins_pct": round(away_wins / total_games * 100, 1) if total_games > 0 else 0,
                "ties": ties,
                "ties_pct": round(ties / total_games * 100, 1) if total_games > 0 else 0,
                "avg_winner_score": round(avg_winner_score),
                "avg_loser_score": round(avg_loser_score),
                "overtime_games": overtime_games,
                "overtime_pct": round(overtime_games / total_games * 100, 1) if total_games > 0 else 0,
                "one_score_games": one_score_games,
                "one_score_pct": round(one_score_games / total_games * 100, 1) if total_games > 0 else 0,
                "longest_win_streak": longest_win_streak,
                "longest_lose_streak": longest_lose_streak,
                "margin_distribution": margin_distribution,
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error computing statistics")
            self._send_error_response(500, "Error computing statistics", str(e))

    def _handle_get_teaser_baseline(self) -> None:
        """Handle GET /api/teaser/baseline — the saved baseline for the active season.

        Responds with {"baseline": null} when none has been saved yet.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        try:
            baseline = server.cache.get_teaser_baseline(server.season_year)
            self._send_json_response(200, {"baseline": baseline})
        except Exception as e:
            logger.exception("Error loading teaser baseline")
            self._send_error_response(500, "Error loading teaser baseline", str(e))

    def _handle_post_teaser_baseline(self) -> None:
        """Handle POST /api/teaser/baseline — save the playoff probabilities of a simulation run.

        Body: {"simulation_result": <the last completed simulation result>}.
        Only a complete result (a probability for all 32 teams) is accepted.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        probabilities = teaser.extract_baseline_probabilities(body.get("simulation_result"))
        if probabilities is None:
            self._send_error_response(
                400,
                "Invalid simulation result",
                "simulation_result must include a playoff probability for every team; run a simulation first",
            )
            return

        cutoff_week = body["simulation_result"].get("cutoff_week_used")
        if not isinstance(cutoff_week, int) or isinstance(cutoff_week, bool):
            self._send_error_response(400, "Invalid simulation result", "simulation_result.cutoff_week_used must be an integer")
            return

        try:
            baseline = server.cache.store_teaser_baseline(server.season_year, cutoff_week, probabilities)
            self._send_json_response(200, {"baseline": baseline})
        except Exception as e:
            logger.exception("Error saving teaser baseline")
            self._send_error_response(500, "Error saving teaser baseline", str(e))

    def _handle_get_team(self, team_name: str) -> None:
        """Handle GET /api/team/<name> — return team schedule.

        Args:
            team_name: The team name from the URL path.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Validate team name
        if team_name not in ALL_TEAMS:
            self._send_error_response(
                400,
                f"Unknown team: {team_name}",
                f"Valid teams are: {', '.join(sorted(ALL_TEAMS))}",
            )
            return

        try:
            games = server.cache.get_team_games(server.season_year, team_name)

            # Load pre-computed weekly strengths
            weekly_strengths = server.cache.get_weekly_strengths(server.season_year)

            # Compute record
            wins = 0
            losses = 0
            ties = 0
            for game in games:
                if game.status != GameStatus.COMPLETED:
                    continue
                if game.home_score is None or game.away_score is None:
                    continue
                is_home = game.home_team == team_name
                if game.home_score == game.away_score:
                    ties += 1
                elif is_home and game.home_score > game.away_score:
                    wins += 1
                elif not is_home and game.away_score > game.home_score:
                    wins += 1
                else:
                    losses += 1

            # Serialize games
            games_list: list[dict[str, Any]] = []
            for game in sorted(games, key=lambda g: g.week):
                is_home = game.home_team == team_name
                opponent = game.away_team if is_home else game.home_team

                game_data: dict[str, Any] = {
                    "week": game.week,
                    "opponent": opponent,
                    "home": is_home,
                    "status": game.status.value,
                    "date": game.date.isoformat(),
                    "kickoff": _kickoff_iso(game.kickoff),
                    "kickoff_time_valid": game.kickoff_time_valid,
                }

                # Add opponent strength at that point in the season
                week_strengths = weekly_strengths.get(game.week, {})
                opp_strength = week_strengths.get(opponent)
                if opp_strength is not None:
                    game_data["opponent_strength"] = round(opp_strength, 3)

                # Add team's own strength at that point in the season
                team_strength = week_strengths.get(team_name)
                if team_strength is not None:
                    game_data["team_strength"] = round(team_strength, 3)

                if game.status == GameStatus.COMPLETED:
                    game_data["home_score"] = game.home_score
                    game_data["away_score"] = game.away_score
                    # Determine result
                    if game.home_score is not None and game.away_score is not None:
                        if game.home_score == game.away_score:
                            game_data["result"] = "tie"
                        elif (is_home and game.home_score > game.away_score) or \
                             (not is_home and game.away_score > game.home_score):
                            game_data["result"] = "win"
                        else:
                            game_data["result"] = "loss"

                elif game.status == GameStatus.IN_PROGRESS:
                    game_data["home_score"] = game.home_score
                    game_data["away_score"] = game.away_score
                    game_data["quarter"] = game.quarter
                    game_data["clock"] = game.clock

                games_list.append(game_data)

            total = wins + losses + ties
            win_percentage = (wins + 0.5 * ties) / total if total > 0 else 0.0

            response = {
                "team": team_name,
                "games": games_list,
                "record": {
                    "wins": wins,
                    "losses": losses,
                    "ties": ties,
                    "win_percentage": round(win_percentage, 3),
                },
            }
            self._send_json_response(200, response)
        except Exception as e:
            logger.exception("Error getting team schedule")
            self._send_error_response(500, "Error retrieving team schedule", str(e))

    def _handle_export_page(self) -> None:
        """Handle POST /api/export/page — a single standalone HTML page.

        Body: {"simulation_result": {...} | null, "cutoff_week": int | null}.
        The simulation_result is whatever the frontend already has in
        window._simulationResults (results only live in server memory for 10
        minutes per job, with no lookup by cutoff, so the frontend forwards
        them directly rather than the backend trying to look up a job).
        Standings/statistics/schedule-grid are always freshly computed here.
        """
        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        cutoff_week = body.get("cutoff_week") if isinstance(body.get("cutoff_week"), int) else None
        standings_path = self._export_standings_path("/api/export/page", body)

        standings_data = self._capture_json_response(self._handle_get_standings, standings_path)
        if standings_data is None:
            self._send_error_response(
                409,
                "No cached data available",
                "Data must be fetched first using POST /api/fetch-data",
            )
            return
        stats_data = self._capture_json_response(self._handle_get_statistics)
        grid_data = self._capture_json_response(self._handle_get_schedule_grid)
        status_data = self._capture_json_response(self._handle_get_status)
        sim_result = export.validate_simulation_payload(body.get("simulation_result"))
        wildcard_actual, wildcard_simulated = self._compute_export_wildcard_data(body, sim_result)

        css_content = Path(server.static_dir, "css", "styles.css").read_text(encoding="utf-8")
        html = export.render_combined_page(
            conferences=standings_data["conferences"],
            stats=stats_data,
            grid=grid_data["teams"],
            season_weeks=grid_data["season_weeks"],
            sim_result=sim_result,
            season_year=server.season_year,
            css_content=css_content,
            logos=self._load_export_logos(server.static_dir),
            status=status_data,
            cutoff_week=cutoff_week,
            wildcard_actual=wildcard_actual,
            wildcard_simulated=wildcard_simulated,
            cp_results=self._cp_results_by_team(cutoff_week),
        )
        self._send_html_response(200, html)

    def _handle_export_bundle(self) -> None:
        """Handle POST /api/export/bundle — a ZIP of an index page, one page
        per section, and one page per team, all linking to a shared styles.css.

        Same request body as POST /api/export/page.
        """
        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        cutoff_week = body.get("cutoff_week") if isinstance(body.get("cutoff_week"), int) else None
        standings_path = self._export_standings_path("/api/export/bundle", body)

        standings_data = self._capture_json_response(self._handle_get_standings, standings_path)
        if standings_data is None:
            self._send_error_response(
                409,
                "No cached data available",
                "Data must be fetched first using POST /api/fetch-data",
            )
            return
        stats_data = self._capture_json_response(self._handle_get_statistics)
        grid_data = self._capture_json_response(self._handle_get_schedule_grid)
        status_data = self._capture_json_response(self._handle_get_status)
        sim_result = export.validate_simulation_payload(body.get("simulation_result"))
        wildcard_actual, wildcard_simulated = self._compute_export_wildcard_data(body, sim_result)
        team_details = {
            team: self._capture_json_response(self._handle_get_team, team)
            for team in ALL_TEAMS
        }

        css_content = Path(server.static_dir, "css", "styles.css").read_text(encoding="utf-8")
        zip_bytes = export.build_bundle_zip(
            conferences=standings_data["conferences"],
            stats=stats_data,
            grid=grid_data["teams"],
            season_weeks=grid_data["season_weeks"],
            sim_result=sim_result,
            team_details=team_details,
            season_year=server.season_year,
            css_content=css_content,
            logos=self._load_export_logos(server.static_dir),
            status=status_data,
            cutoff_week=cutoff_week,
            wildcard_actual=wildcard_actual,
            wildcard_simulated=wildcard_simulated,
            cp_results=self._cp_results_by_team(cutoff_week),
        )
        filename = export.export_filename(server.season_year, "zip")
        self._send_binary_response(200, zip_bytes, "application/zip", filename)

    def _handle_post_wildcard(self) -> None:
        """Handle POST /api/wildcard — Wild Card Round seeding/matchup data
        for either Actual standings or Simulated (most-likely) seeding.

        Body: {"source": "actual"|"simulated", "cutoff_week": int|null,
               "simulation_result": {...}|null}.

        For "simulated", simulation_result must be the client's current
        window._simulationResults — same client-forwarding pattern as
        POST /api/export/page, since results only live in server memory for
        a few minutes per job with no lookup by cutoff.
        """
        body = self._parse_json_body()
        if body is None:
            self._send_error_response(400, "Invalid JSON in request body", "")
            return

        code, response = self._compute_wildcard_data(body)
        self._send_json_response(code, response)

    def _compute_wildcard_data(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Core of POST /api/wildcard, factored out so the export endpoints
        can reuse it directly for both sources (see _handle_export_page)
        without a fake HTTP round-trip through _capture_json_response, since
        unlike the GET handlers it reuses, this one takes its input from a
        body dict rather than solely from the live request.

        Returns (status_code, response_dict) — response_dict is either the
        success payload or an error body shaped like _json_error's.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]
        source = body.get("source")
        if source not in ("actual", "simulated"):
            return _json_error(400, "Invalid source", "source must be 'actual' or 'simulated'")

        games = server.cache.get_games(server.season_year)
        if not games:
            return _json_error(
                409,
                "No cached data available",
                "Data must be fetched first using POST /api/fetch-data",
            )
        season_weeks = derive_season_weeks(games)

        if source == "simulated":
            sim_result = export.validate_simulation_payload(body.get("simulation_result"))
            if sim_result is None:
                return _json_error(
                    400,
                    "Invalid or missing simulation_result",
                    "source='simulated' requires a valid simulation_result payload",
                )

            cutoff_week = sim_result.get("cutoff_week_used")
            if not isinstance(cutoff_week, int):
                cutoff_week = _auto_detect_cutoff_week(games)
            cutoff_games = [g for g in games if g.week <= cutoff_week]
            cp_status = self._cp_status_by_team(cutoff_week)

            return 200, {
                "source": "simulated",
                "cutoff_week": cutoff_week,
                "iterations": sim_result.get("iterations_run"),
                "conferences": {
                    conf: wildcard.build_simulated_conference(
                        sim_result["team_results"], conf, cutoff_games, cp_status
                    )
                    for conf in ("AFC", "NFC")
                },
            }

        # source == "actual"
        cutoff_week = body.get("cutoff_week")
        if (
            not isinstance(cutoff_week, int)
            or isinstance(cutoff_week, bool)
            or cutoff_week < 1
            or cutoff_week > season_weeks
        ):
            cutoff_week = _auto_detect_cutoff_week(games)
        cutoff_games = [g for g in games if g.week <= cutoff_week]

        try:
            standings = compute_standings(cutoff_games)

            from src.team_strength import TeamStrengthCalculator
            completed_games = [g for g in cutoff_games if g.status == GameStatus.COMPLETED]
            team_strengths = TeamStrengthCalculator().calculate(completed_games)

            eliminated = {
                team: status == "eliminated"
                for team, status in self._cp_status_by_team(cutoff_week).items()
            }

            return 200, {
                "source": "actual",
                "cutoff_week": cutoff_week,
                "conferences": {
                    "AFC": wildcard.build_actual_conference(
                        standings, Conference.AFC, cutoff_games, team_strengths, eliminated
                    ),
                    "NFC": wildcard.build_actual_conference(
                        standings, Conference.NFC, cutoff_games, team_strengths, eliminated
                    ),
                },
            }
        except Exception as e:
            logger.exception("Error computing Wild Card data")
            return _json_error(500, "Error computing Wild Card data", str(e))

    def _cp_results_by_team(self, cutoff_week: int | None) -> dict[str, dict[str, Any]]:
        """CP solver result entry per team at cutoff_week (None: auto-detect),
        via the GET /api/cp-clinch-all handler (and its cache). Empty if the
        solver is unavailable or fails.
        """
        path = "/api/cp-clinch-all"
        if cutoff_week is not None:
            path += f"?cutoff_week={cutoff_week}"
        clinch_data = self._capture_json_response(self._handle_get_cp_clinch_all, path)
        if not clinch_data:
            return {}
        return {
            entry["team"]: entry
            for conf_entries in clinch_data.get("conferences", {}).values()
            for entry in conf_entries
        }

    def _cp_status_by_team(self, cutoff_week: int) -> dict[str, str]:
        """CP solver status ("clinched"/"eliminated"/"alive"/...) per team."""
        return {
            team: entry.get("status")
            for team, entry in self._cp_results_by_team(cutoff_week).items()
        }

    @staticmethod
    def _load_export_logos(static_dir: str) -> dict[str, bytes]:
        """Read every team/conference logo PNG an export might reference
        (see export.ALL_LOGO_IDS) so callers can embed them (single-page:
        base64 CSS classes) or copy them into the bundle's img/logos/."""
        logos_dir = Path(static_dir, "img", "logos")
        result: dict[str, bytes] = {}
        for logo_id in export.ALL_LOGO_IDS:
            path = logos_dir / f"{logo_id}.png"
            if path.is_file():
                result[logo_id] = path.read_bytes()
        return result

    def _compute_export_wildcard_data(
        self, body: dict[str, Any], sim_result: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Wild Card data for both export sections: Actual is always
        attempted (same cutoff_week as the rest of the export), Simulated
        only when a valid simulation_result was supplied. Either half comes
        back None if its underlying POST /api/wildcard call didn't return
        200 (e.g. no cached game data) rather than failing the whole export.
        """
        actual_code, actual_data = self._compute_wildcard_data(
            {"cutoff_week": body.get("cutoff_week"), "source": "actual"}
        )
        wildcard_actual = actual_data if actual_code == 200 else None

        wildcard_simulated = None
        if sim_result is not None:
            sim_code, sim_data = self._compute_wildcard_data(
                {"source": "simulated", "simulation_result": sim_result}
            )
            wildcard_simulated = sim_data if sim_code == 200 else None

        return wildcard_actual, wildcard_simulated

    @staticmethod
    def _export_standings_path(base_path: str, body: dict[str, Any]) -> str:
        """Build the path _handle_get_standings expects, carrying over the
        client's currently-selected cutoff week (if any) so the exported
        standings match what the Standings page currently displays -- the
        same cutoff_week query param convention used by GET /api/standings."""
        cutoff_week = body.get("cutoff_week")
        if isinstance(cutoff_week, int):
            return f"{base_path}?cutoff_week={cutoff_week}"
        return base_path

    def _serve_static_file(self, path: str) -> None:
        """Serve a static file from the configured static directory.

        Maps / to index.html. Sets appropriate Content-Type headers.

        Args:
            path: The URL path requested.
        """
        server: NFLSimulatorServer = self.server  # type: ignore[assignment]

        # Map / to index.html
        if path == "/" or path == "":
            path = "/index.html"

        # Strip query parameters (e.g., ?v=2 for cache busting)
        if "?" in path:
            path = path.split("?")[0]

        # Resolve the file path relative to static_dir
        # Prevent directory traversal
        clean_path = path.lstrip("/")
        file_path = Path(server.static_dir) / clean_path

        # Security: ensure the resolved path is within static_dir
        try:
            resolved = file_path.resolve()
            static_resolved = Path(server.static_dir).resolve()
            if not str(resolved).startswith(str(static_resolved)):
                self._send_error_response(403, "Forbidden", "Access denied")
                return
        except (OSError, ValueError):
            self._send_error_response(400, "Invalid path", "")
            return

        if not file_path.is_file():
            self._send_error_response(404, "File not found", f"No such file: {clean_path}")
            return

        # Determine content type
        content_type = self._get_content_type(str(file_path))

        try:
            with open(file_path, "rb") as f:
                content = f.read()

            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(content)
        except OSError as e:
            self._send_error_response(500, "Error reading file", str(e))

    @staticmethod
    def _get_content_type(file_path: str) -> str:
        """Determine the Content-Type for a file based on its extension.

        Args:
            file_path: Path to the file.

        Returns:
            MIME type string.
        """
        extension_map: dict[str, str] = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".zip": "application/zip",
        }

        ext = Path(file_path).suffix.lower()
        if ext in extension_map:
            return extension_map[ext]

        # Fallback to mimetypes module
        mime_type, _ = mimetypes.guess_type(file_path)
        return mime_type or "application/octet-stream"


class NFLSimulatorServer(ThreadingMixIn, HTTPServer):
    """HTTP server for the NFL Playoff Rankings Monte Carlo Simulator.

    Extends HTTPServer with ThreadingMixIn to handle requests concurrently,
    allowing the CP solver to run in the background while other requests
    (like simulation) are served in parallel.
    """

    daemon_threads = True

    def __init__(
        self,
        port: int = 8080,
        season_year: int | None = None,
        static_dir: str = "frontend",
        db_path: str = "nfl_cache.db",
        perf_export_path: str | None = None,
        host: str = "",
    ) -> None:
        """Initialize the server with configuration.

        Args:
            port: Port number to listen on (default 8080; 0 picks a free port).
            season_year: NFL season year (default: current year).
            static_dir: Directory containing frontend static files (default "frontend").
            db_path: Path to the SQLite cache database file (default "nfl_cache.db").
            perf_export_path: Path for the solver performance export file (default None).
            host: Interface to bind (default "" = all interfaces; the desktop
                launcher passes "127.0.0.1").
        """
        if season_year is None:
            season_year = datetime.now().year

        self.season_year: int = season_year
        self.static_dir: str = static_dir
        self.perf_export_path: str | None = perf_export_path
        self.cache: Cache = Cache(db_path=db_path)
        self.data_client: DataClient = DataClient(self.cache)
        self.simulation_jobs: dict[str, SimulationJob] = {}
        self.jobs_lock: threading.Lock = threading.Lock()

        # Read version from package metadata
        try:
            from importlib.metadata import version
            self.version: str = version("nfl-playoff-rankings-mc-sim")
        except Exception:
            self.version = "unknown"

        server_address = (host, port)
        super().__init__(server_address, NFLRequestHandler)

    def start(self) -> None:
        """Start the HTTP server and print the local URL.

        Blocks until the server is shut down (e.g., via KeyboardInterrupt).
        """
        port = self.server_address[1]
        print(f"http://localhost:{port}")
        logger.info("NFL Playoff Ranking Simulator server v%s started on port %d (season %d)", self.version, port, self.season_year)
        try:
            self.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server...")
        finally:
            self.server_close()
            self.cache.close()
            self.data_client.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the server.

    Args:
        argv: Command-line arguments (defaults to sys.argv[1:]).

    Returns:
        Parsed arguments namespace.
    """
    parser = argparse.ArgumentParser(
        prog="python -m src.server",
        description="NFL Playoff Rankings Monte Carlo Simulator — local web server",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port number to listen on (default: 8080)",
    )
    parser.add_argument(
        "--season",
        type=int,
        default=datetime.now().year,
        help=f"NFL season year (default: {datetime.now().year})",
    )
    parser.add_argument(
        "--static-dir",
        type=str,
        default="frontend",
        help="Directory containing frontend static files (default: frontend)",
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default="nfl_cache.db",
        help="Path to the SQLite cache database file (default: nfl_cache.db)",
    )
    parser.add_argument(
        "--perf-export-path",
        type=str,
        default=None,
        help="Absolute path for the solver performance export file.",
    )

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Main entry point for the server.

    Parses CLI arguments and starts the HTTP server.

    Args:
        argv: Command-line arguments (defaults to sys.argv[1:]).
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        args = parse_args(argv)
    except SystemExit as e:
        # argparse calls sys.exit on error — re-raise to propagate non-zero exit
        raise

    server = NFLSimulatorServer(
        port=args.port,
        season_year=args.season,
        static_dir=args.static_dir,
        db_path=args.db_path,
        perf_export_path=args.perf_export_path,
    )
    server.start()


if __name__ == "__main__":
    main()
