"""Cache layer for NFL data with SQLite persistence and TTL policies.

This module provides the Cache class that stores fetched game data locally
with configurable time-to-live policies based on game status.

Note: Full implementation is in task 3.1. This file provides the interface
that DataClient depends on.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, TYPE_CHECKING

from src.nfl_teams import expected_total_games

if TYPE_CHECKING:
    from src.cp_solver import CPSolverResult
    from src.data_client import Game

logger = logging.getLogger(__name__)


def _parse_kickoff(value: str | None) -> datetime | None:
    """Parse a stored kickoff ISO string (UTC) back to an aware datetime."""
    if value is None:
        return None
    kickoff = datetime.fromisoformat(value)
    return kickoff if kickoff.tzinfo is not None else kickoff.replace(tzinfo=UTC)


class CachePolicy:
    """TTL policies for cached game data based on game status."""

    SCHEDULE_TTL: timedelta = timedelta(hours=24)
    IN_PROGRESS_TTL: timedelta = timedelta(seconds=60)
    COMPLETED_TTL: timedelta | None = None  # Never expires


class Cache:
    """SQLite-based cache for NFL game data with TTL policies.

    Stores game data with UTC timestamps and provides freshness checks
    based on game status-specific TTL policies.
    """

    def __init__(self, db_path: str = "nfl_cache.db") -> None:
        """Initialize the cache with SQLite database.

        Args:
            db_path: Path to the SQLite database file. Use ":memory:" for testing.
        """
        self._db_path = db_path
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._create_tables()

    @property
    def db_path(self) -> str:
        """Path to the underlying SQLite database file."""
        return self._db_path

    def _create_tables(self) -> None:
        """Create database tables and indexes if they don't exist."""
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS games (
                game_id TEXT PRIMARY KEY,
                year INTEGER NOT NULL,
                week INTEGER NOT NULL,
                game_date TEXT NOT NULL,
                home_team TEXT NOT NULL,
                away_team TEXT NOT NULL,
                status TEXT NOT NULL,
                home_score INTEGER,
                away_score INTEGER,
                home_points INTEGER,
                away_points INTEGER,
                quarter TEXT,
                clock TEXT,
                fetched_at TEXT NOT NULL,
                kickoff TEXT,
                kickoff_time_valid INTEGER NOT NULL DEFAULT 1
            );

            CREATE INDEX IF NOT EXISTS idx_games_year_week ON games(year, week);
            CREATE INDEX IF NOT EXISTS idx_games_home_team ON games(home_team);
            CREATE INDEX IF NOT EXISTS idx_games_away_team ON games(away_team);
            CREATE INDEX IF NOT EXISTS idx_games_status ON games(status);

            CREATE TABLE IF NOT EXISTS fetch_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                year INTEGER NOT NULL,
                week INTEGER,
                fetched_at TEXT NOT NULL,
                games_count INTEGER NOT NULL,
                success INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS weekly_strengths (
                year INTEGER NOT NULL,
                week INTEGER NOT NULL,
                team TEXT NOT NULL,
                strength REAL NOT NULL,
                PRIMARY KEY (year, week, team)
            );

            CREATE TABLE IF NOT EXISTS cp_solver_cache (
                team TEXT NOT NULL,
                cutoff_week INTEGER NOT NULL,
                season INTEGER NOT NULL,
                result_json TEXT NOT NULL,
                computed_at TEXT NOT NULL,
                PRIMARY KEY (team, cutoff_week, season)
            );

            CREATE TABLE IF NOT EXISTS solver_timing (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ms_per_eval REAL NOT NULL,
                method TEXT NOT NULL,
                relevant_games_count INTEGER NOT NULL,
                total_evals INTEGER NOT NULL,
                num_workers INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS run_counters (
                name TEXT PRIMARY KEY,
                total INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS tie_stats (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                games INTEGER NOT NULL,
                ties INTEGER NOT NULL,
                season_count INTEGER NOT NULL,
                excluded_season INTEGER NOT NULL,
                computed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS teaser_baseline (
                season INTEGER PRIMARY KEY,
                cutoff_week INTEGER NOT NULL,
                saved_at TEXT NOT NULL,
                probabilities TEXT NOT NULL
            );
        """)
        self._conn.commit()

        # Migrations: add columns to existing tables if missing
        self._migrate()

    def _migrate(self) -> None:
        """Apply schema migrations for existing databases."""
        # Add num_workers column to solver_timing if it doesn't exist
        cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(solver_timing)").fetchall()
        }
        if "num_workers" not in cols:
            self._conn.execute(
                "ALTER TABLE solver_timing ADD COLUMN num_workers INTEGER NOT NULL DEFAULT 0"
            )
            self._conn.commit()

        # Add kickoff columns to games. Existing rows get a NULL kickoff,
        # which is_fresh treats as stale so the next fetch backfills them —
        # completed games would otherwise never be re-fetched.
        game_cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(games)").fetchall()
        }
        if "kickoff" not in game_cols:
            self._conn.execute("ALTER TABLE games ADD COLUMN kickoff TEXT")
            self._conn.commit()
        if "kickoff_time_valid" not in game_cols:
            self._conn.execute(
                "ALTER TABLE games ADD COLUMN kickoff_time_valid INTEGER NOT NULL DEFAULT 1"
            )
            self._conn.commit()

    def store_games(self, games: list[Game], year: int) -> None:
        """Store games in the cache with current UTC timestamp.

        Args:
            games: List of Game objects to store.
            year: The season year for these games.
        """
        from src.data_client import Game  # noqa: F811

        now = datetime.now(UTC).isoformat()
        for game in games:
            self._conn.execute(
                """INSERT OR REPLACE INTO games
                   (game_id, year, week, game_date, home_team, away_team, status,
                    home_score, away_score, home_points, away_points, quarter, clock, fetched_at,
                    kickoff, kickoff_time_valid)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    game.game_id,
                    year,
                    game.week,
                    game.date.isoformat(),
                    game.home_team,
                    game.away_team,
                    game.status.value,
                    game.home_score,
                    game.away_score,
                    game.home_points,
                    game.away_points,
                    game.quarter,
                    game.clock,
                    now,
                    game.kickoff.isoformat() if game.kickoff is not None else None,
                    1 if game.kickoff_time_valid else 0,
                ),
            )
        self._conn.commit()

        # Log the fetch
        if games:
            weeks = set(g.week for g in games)
            for week in weeks:
                week_games = [g for g in games if g.week == week]
                self._conn.execute(
                    """INSERT INTO fetch_log (year, week, fetched_at, games_count, success)
                       VALUES (?, ?, ?, ?, 1)""",
                    (year, week, now, len(week_games)),
                )
            self._conn.commit()

    def log_fetch_failure(self, year: int, week: int) -> None:
        """Record a failed fetch attempt for a given year/week.

        Args:
            year: The NFL season year.
            week: The week number that failed to fetch.
        """
        now = datetime.now(UTC).isoformat()
        self._conn.execute(
            """INSERT INTO fetch_log (year, week, fetched_at, games_count, success)
               VALUES (?, ?, ?, 0, 0)""",
            (year, week, now),
        )
        self._conn.commit()

    def get_fetch_log(self, limit: int = 20) -> list[dict[str, Any]]:
        """Retrieve the most recent fetch attempts, successful or failed.

        Args:
            limit: Maximum number of records to return (default 20).

        Returns:
            List of dicts with keys: year, week, fetched_at, games_count,
            success (bool). Ordered by insertion order, most recent first.
        """
        rows = self._conn.execute(
            "SELECT year, week, fetched_at, games_count, success "
            "FROM fetch_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "year": row["year"],
                "week": row["week"],
                "fetched_at": row["fetched_at"],
                "games_count": row["games_count"],
                "success": bool(row["success"]),
            }
            for row in rows
        ]

    def get_games(self, year: int, week: int | None = None) -> list[Game]:
        """Retrieve cached games filtered by year and optional week.

        Args:
            year: The season year.
            week: Optional week number to filter by.

        Returns:
            List of Game objects from the cache.
        """
        from src.data_client import Game, GameStatus
        from datetime import date as date_type

        if week is not None:
            rows = self._conn.execute(
                "SELECT * FROM games WHERE year = ? AND week = ?", (year, week)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM games WHERE year = ?", (year,)
            ).fetchall()

        games = []
        for row in rows:
            games.append(
                Game(
                    game_id=row["game_id"],
                    week=row["week"],
                    date=date_type.fromisoformat(row["game_date"]),
                    home_team=row["home_team"],
                    away_team=row["away_team"],
                    status=GameStatus(row["status"]),
                    home_score=row["home_score"],
                    away_score=row["away_score"],
                    home_points=row["home_points"],
                    away_points=row["away_points"],
                    quarter=int(row["quarter"]) if row["quarter"] is not None else None,
                    clock=row["clock"],
                    kickoff=_parse_kickoff(row["kickoff"]),
                    kickoff_time_valid=bool(row["kickoff_time_valid"]),
                )
            )
        return games

    def get_team_games(self, year: int, team: str) -> list[Game]:
        """Retrieve all games for a specific team.

        Args:
            year: The season year.
            team: Team name to filter by.

        Returns:
            List of Game objects involving the specified team.
        """
        from src.data_client import Game, GameStatus
        from datetime import date as date_type

        rows = self._conn.execute(
            "SELECT * FROM games WHERE year = ? AND (home_team = ? OR away_team = ?)",
            (year, team, team),
        ).fetchall()

        games = []
        for row in rows:
            games.append(
                Game(
                    game_id=row["game_id"],
                    week=row["week"],
                    date=date_type.fromisoformat(row["game_date"]),
                    home_team=row["home_team"],
                    away_team=row["away_team"],
                    status=GameStatus(row["status"]),
                    home_score=row["home_score"],
                    away_score=row["away_score"],
                    home_points=row["home_points"],
                    away_points=row["away_points"],
                    quarter=int(row["quarter"]) if row["quarter"] is not None else None,
                    clock=row["clock"],
                    kickoff=_parse_kickoff(row["kickoff"]),
                    kickoff_time_valid=bool(row["kickoff_time_valid"]),
                )
            )
        return games

    def store_weekly_strengths(self, year: int, week: int, strengths: dict[str, float]) -> None:
        """Store pre-computed team strengths for a given cutoff week.

        Args:
            year: Season year.
            week: Cutoff week (strengths computed from games 1..week).
            strengths: Mapping of team name to strength rating.
        """
        for team, strength in strengths.items():
            self._conn.execute(
                """INSERT OR REPLACE INTO weekly_strengths (year, week, team, strength)
                   VALUES (?, ?, ?, ?)""",
                (year, week, team, strength),
            )
        self._conn.commit()

    def get_weekly_strengths(self, year: int) -> dict[int, dict[str, float]]:
        """Retrieve all pre-computed weekly strengths for a season.

        Args:
            year: Season year.

        Returns:
            Mapping of week -> {team -> strength}.
        """
        cursor = self._conn.execute(
            "SELECT week, team, strength FROM weekly_strengths WHERE year = ?",
            (year,),
        )
        result: dict[int, dict[str, float]] = {}
        for row in cursor:
            week = row[0]
            if week not in result:
                result[week] = {}
            result[week][row[1]] = row[2]
        return result

    def store_tie_stats(self, games: int, ties: int, season_count: int, excluded_season: int) -> None:
        """Persist the pooled tie-probability stats across complete prior seasons.

        Singleton row (id=1), overwritten on every call. Recomputed whenever
        data is fetched or the active season changes, since either can change
        which seasons are "complete" or which season is excluded from the pool.

        Args:
            games: Total completed games pooled across eligible seasons.
            ties: Total tied games within that pool.
            season_count: Number of complete seasons contributing to the pool.
            excluded_season: The season year excluded from the pool (the one
                currently being simulated) — used to detect staleness if the
                active season changes without a refresh.
        """
        self._conn.execute(
            """INSERT OR REPLACE INTO tie_stats
               (id, games, ties, season_count, excluded_season, computed_at)
               VALUES (1, ?, ?, ?, ?, ?)""",
            (games, ties, season_count, excluded_season, datetime.now(UTC).isoformat()),
        )
        self._conn.commit()

    def get_tie_stats(self) -> dict[str, Any] | None:
        """Retrieve the persisted pooled tie-probability stats, if computed.

        Returns:
            Dict with keys games/ties/season_count/excluded_season/computed_at,
            or None if never computed (e.g. fresh database, no fetch yet).
        """
        row = self._conn.execute(
            "SELECT games, ties, season_count, excluded_season, computed_at FROM tie_stats WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "games": row["games"],
            "ties": row["ties"],
            "season_count": row["season_count"],
            "excluded_season": row["excluded_season"],
            "computed_at": row["computed_at"],
        }

    def store_teaser_baseline(self, season: int, cutoff_week: int, probabilities: dict[str, float]) -> dict[str, Any]:
        """Save the playoff probabilities a teaser image will be compared against.

        One row per season, overwritten on every call. Written only on an
        explicit "Save baseline" action, so the week-over-week deltas stay
        pinned to the exact numbers that were published instead of drifting
        with each new simulation run.

        Args:
            season: Season year the probabilities belong to.
            cutoff_week: Cutoff week the simulation was run at.
            probabilities: Team short name -> playoff probability (0-100).

        Returns:
            The stored baseline, as returned by get_teaser_baseline().
        """
        saved_at = datetime.now(UTC).isoformat()
        self._conn.execute(
            """INSERT OR REPLACE INTO teaser_baseline
               (season, cutoff_week, saved_at, probabilities)
               VALUES (?, ?, ?, ?)""",
            (season, cutoff_week, saved_at, json.dumps(probabilities, sort_keys=True)),
        )
        self._conn.commit()
        return {
            "season": season,
            "cutoff_week": cutoff_week,
            "saved_at": saved_at,
            "probabilities": probabilities,
        }

    def get_teaser_baseline(self, season: int) -> dict[str, Any] | None:
        """Retrieve the saved teaser baseline for a season, if one was saved.

        Returns:
            Dict with keys season/cutoff_week/saved_at/probabilities, or None.
        """
        row = self._conn.execute(
            "SELECT cutoff_week, saved_at, probabilities FROM teaser_baseline WHERE season = ?",
            (season,),
        ).fetchone()
        if row is None:
            return None
        return {
            "season": season,
            "cutoff_week": row["cutoff_week"],
            "saved_at": row["saved_at"],
            "probabilities": json.loads(row["probabilities"]),
        }

    def is_fresh(self, year: int, week: int) -> bool:
        """Check if cached data for a given year/week is still fresh.

        Freshness is determined by the game status-specific TTL policy:
        - Completed games: always fresh (never expire)
        - In-progress games: fresh if fetched within 60 seconds
        - Scheduled games (kickoff in the future): fresh if fetched within 24 hours
        - Scheduled games (kickoff passed): always stale — game may have been played
        - Any game without a stored kickoff (cached before that column
          existed): stale, so the next fetch backfills it

        Args:
            year: The season year.
            week: The week number.

        Returns:
            True if cached data is fresh, False if stale or missing.
        """
        rows = self._conn.execute(
            "SELECT status, fetched_at, kickoff FROM games WHERE year = ? AND week = ?",
            (year, week),
        ).fetchall()

        if not rows:
            return False

        now = datetime.now(UTC)
        for row in rows:
            kickoff = _parse_kickoff(row["kickoff"])
            if kickoff is None:
                return False
            status = row["status"]
            fetched_at = datetime.fromisoformat(row["fetched_at"])
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=UTC)

            age = now - fetched_at

            if status == "completed":
                continue  # Never expires
            elif status == "in-progress":
                if age > CachePolicy.IN_PROGRESS_TTL:
                    return False
            else:
                # A scheduled game whose kickoff has passed may have been played —
                # always re-fetch so completed results aren't missed within the 24h TTL.
                if kickoff <= now:
                    return False
                if age > CachePolicy.SCHEDULE_TTL:
                    return False

        return True

    def get_cache_status(self) -> dict:
        """Return cache status information.

        Returns:
            Dictionary with last_fetch_time and games_cached count.
        """
        row = self._conn.execute(
            "SELECT MAX(fetched_at) as last_fetch FROM games"
        ).fetchone()

        count_row = self._conn.execute("SELECT COUNT(*) as cnt FROM games").fetchone()

        return {
            "last_fetch_time": row["last_fetch"] if row else None,
            "games_cached": count_row["cnt"] if count_row else 0,
        }

    def get_seasons_summary(self) -> list[dict[str, Any]]:
        """Return per-season data completeness, most recent season first.

        `season_weeks`/`expected_games` are derived per season from the
        highest cached week number for that season (see
        `src.server._derive_season_weeks`), not a single shared constant —
        different cached seasons can have different real lengths (16g/17w
        pre-2021 vs. 17g/18w from 2021 on).

        Returns:
            List of dicts with keys: year, games_cached, completed_games,
            weeks_with_data, season_weeks, expected_games, last_fetch_time.
        """
        years = [
            row["year"]
            for row in self._conn.execute(
                "SELECT DISTINCT year FROM games ORDER BY year DESC"
            ).fetchall()
        ]

        summary = []
        for year in years:
            total_row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM games WHERE year = ?", (year,)
            ).fetchone()
            completed_row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM games WHERE year = ? AND status = 'completed'",
                (year,),
            ).fetchone()
            weeks_row = self._conn.execute(
                "SELECT COUNT(DISTINCT week) as cnt, MAX(week) as max_week "
                "FROM games WHERE year = ?",
                (year,),
            ).fetchone()
            last_fetch_row = self._conn.execute(
                "SELECT MAX(fetched_at) as last_fetch FROM games WHERE year = ?", (year,)
            ).fetchone()
            season_weeks = weeks_row["max_week"] if weeks_row else None
            summary.append({
                "year": year,
                "games_cached": total_row["cnt"] if total_row else 0,
                "completed_games": completed_row["cnt"] if completed_row else 0,
                "weeks_with_data": weeks_row["cnt"] if weeks_row else 0,
                "season_weeks": season_weeks,
                "expected_games": expected_total_games(season_weeks),
                "last_fetch_time": last_fetch_row["last_fetch"] if last_fetch_row else None,
            })
        return summary

    def get_last_fetch_time(self) -> datetime | None:
        """Return the timestamp of the most recent fetch, or None if no data cached."""
        row = self._conn.execute(
            "SELECT MAX(fetched_at) as last_fetch FROM games"
        ).fetchone()
        if row and row["last_fetch"]:
            return datetime.fromisoformat(row["last_fetch"])
        return None

    def store_cp_result(self, team: str, cutoff_week: int, season: int, result: CPSolverResult) -> None:
        """Store a CP solver result in the cache.

        Serializes the CPSolverResult to JSON and stores it keyed by
        (team, cutoff_week, season). Uses INSERT OR REPLACE to handle
        re-storing.

        Args:
            team: Team name.
            cutoff_week: The cutoff week used for the solve.
            season: The season year.
            result: The CPSolverResult to cache.
        """
        from src.cp_solver import SOLVER_VERSION

        result_dict = {
            "solver_version": SOLVER_VERSION,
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
        result_json = json.dumps(result_dict)
        now = datetime.now(UTC).isoformat()

        self._conn.execute(
            """INSERT OR REPLACE INTO cp_solver_cache
               (team, cutoff_week, season, result_json, computed_at)
               VALUES (?, ?, ?, ?, ?)""",
            (team, cutoff_week, season, result_json, now),
        )
        self._conn.commit()

    def get_cp_result(self, team: str, cutoff_week: int, season: int) -> CPSolverResult | None:
        """Retrieve a cached CP solver result.

        Deserializes the stored JSON back into a CPSolverResult.
        Returns None if no cached result exists for the given key, or if it
        was computed by a different solver version.

        Args:
            team: Team name.
            cutoff_week: The cutoff week used for the solve.
            season: The season year.

        Returns:
            The cached CPSolverResult, or None if not found.
        """
        from src.cp_solver import SOLVER_VERSION, ClinchStatus, CPSolverResult

        row = self._conn.execute(
            "SELECT result_json FROM cp_solver_cache WHERE team = ? AND cutoff_week = ? AND season = ?",
            (team, cutoff_week, season),
        ).fetchone()

        if row is None:
            return None

        data = json.loads(row["result_json"])
        if data.get("solver_version") != SOLVER_VERSION:
            # Written by a solver that may have answered differently. Treat as
            # a miss, or the outdated status would be served until the next
            # data fetch (for past seasons: forever).
            return None
        return CPSolverResult(
            team=data["team"],
            status=ClinchStatus(data["status"]),
            clinched=data["clinched"],
            eliminated=data["eliminated"],
            clinched_division=data["clinched_division"],
            clinched_homefield=data["clinched_homefield"],
            exhaustive=data["exhaustive"],
            solve_time_ms=data["solve_time_ms"],
            num_variables=data["num_variables"],
            minimum_seed=data["minimum_seed"],
            magic_number=data["magic_number"],
            error=data["error"],
            record_groups_completed=data["record_groups_completed"],
            record_groups_total=data["record_groups_total"],
        )

    def invalidate_cp_cache(self, season: int) -> None:
        """Delete all cached CP solver results for a given season.

        Args:
            season: The season year whose cached results should be removed.
        """
        self._conn.execute(
            "DELETE FROM cp_solver_cache WHERE season = ?",
            (season,),
        )
        self._conn.commit()

    def store_solver_timing(
        self,
        ms_per_eval: float,
        method: str,
        relevant_games_count: int,
        total_evals: int,
        num_workers: int = 0,
    ) -> None:
        """Store a solver timing measurement with the current UTC timestamp.

        After inserting, prunes records beyond the 50 most recent to maintain
        a rolling window.

        Args:
            ms_per_eval: Milliseconds per evaluation.
            method: Solver method used (e.g., "enumeration", "sampling").
            relevant_games_count: Number of relevant games in the solve.
            total_evals: Total number of evaluations performed.
            num_workers: Number of parallel workers used for this run.
        """
        now = datetime.now(UTC).isoformat()
        self._conn.execute(
            "INSERT INTO solver_timing (ms_per_eval, method, relevant_games_count, total_evals, num_workers, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ms_per_eval, method, relevant_games_count, total_evals, num_workers, now),
        )
        # Prune records beyond the 50 most recent
        self._conn.execute(
            "DELETE FROM solver_timing WHERE id NOT IN "
            "(SELECT id FROM solver_timing ORDER BY recorded_at DESC LIMIT 50)"
        )
        self._conn.commit()

    def get_solver_timings(self, limit: int = 50) -> list[dict[str, Any]]:
        """Retrieve the most recent solver timing measurements.

        Args:
            limit: Maximum number of records to return (default 50).

        Returns:
            List of dicts with keys: ms_per_eval, method,
            relevant_games_count, total_evals, recorded_at.
            Ordered by recorded_at descending.
        """
        rows = self._conn.execute(
            "SELECT ms_per_eval, method, relevant_games_count, total_evals, num_workers, recorded_at "
            "FROM solver_timing ORDER BY recorded_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "ms_per_eval": row["ms_per_eval"],
                "method": row["method"],
                "relevant_games_count": row["relevant_games_count"],
                "total_evals": row["total_evals"],
                "num_workers": row["num_workers"],
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def increment_counter(self, name: str, amount: int = 1) -> None:
        """Add `amount` to a named lifetime run counter, creating it if absent.

        Args:
            name: Counter identifier (e.g. "simulation_trials_total").
            amount: Amount to add (default 1).
        """
        self._conn.execute(
            "INSERT INTO run_counters (name, total) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET total = total + excluded.total",
            (name, amount),
        )
        self._conn.commit()

    def get_counters(self) -> dict[str, int]:
        """Return all lifetime run counters as a name -> total dict."""
        rows = self._conn.execute("SELECT name, total FROM run_counters").fetchall()
        return {row["name"]: row["total"] for row in rows}

    def reset_counters(self, names: list[str]) -> None:
        """Zero the given lifetime run counters, persisting immediately.

        Args:
            names: Counter identifiers to reset (e.g. ["games_simulated_total"]).
        """
        self._conn.executemany(
            "INSERT INTO run_counters (name, total) VALUES (?, 0) "
            "ON CONFLICT(name) DO UPDATE SET total = 0",
            [(name,) for name in names],
        )
        self._conn.commit()

    def close(self) -> None:
        """Close the database connection."""
        self._conn.close()
