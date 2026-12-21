# Algorithms

[← Back to README](../README.md) | [Technical Details](technical.md)

This document describes the core algorithms powering the NFL Playoff Rankings Monte Carlo Simulator.

## Team Strength Ratings

The simulator computes team strength using an iterative strength-of-schedule algorithm. Ratings reflect not just win percentage, but the quality of opponents beaten.

### Algorithm Overview

```
┌─────────────────────────────────────────────────────────┐
│  1. Initialize ratings from win percentages (avg = 1.0) │
└────────────────────────┬────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────┐
│  2. Compute new ratings:                                │
│     rating = Σ(opp_rating for wins) / Σ(all opp_rating) │
│     (ties count as half credit)                         │
└────────────────────────┬────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────┐
│  3. Normalize so league average = 1.0                   │
└────────────────────────┬────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────┐
│  4. Relaxation: blend 50% new + 50% previous            │
└────────────────────────┬────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────┐
│  5. Converged? (max |new − old| < 0.001)                │
│         │ NO                        │ YES               │
│         ▼                           ▼                   │
│     Go to step 2              Apply Bayesian dampening  │
└─────────────────────────────────────────────────────────┘
```

### Iterative Computation

1. Initialize all teams with win-percentage-based ratings (normalized to average 1.0)
2. For each iteration:
   - Compute each team's new rating as a weighted win ratio: wins against strong opponents count more than wins against weak ones
   - Rating = (sum of opponent ratings for wins) / (sum of all opponent ratings)
   - Ties contribute half credit
3. Normalize ratings so the league average stays at 1.0
4. Apply relaxation: blend 50% new ratings with 50% previous ratings to prevent oscillation
5. Check convergence: if max |new - old| < 0.001, stop

The relaxation step is critical. Without it, the interdependent ratings form feedback loops (beating a strong team raises your rating, which raises theirs for having played you) that cause oscillation rather than convergence.

### Bayesian Dampening

After convergence, ratings are dampened toward the league average (1.0) based on sample size:

```
dampened = (games / (games + K)) * raw_rating + (K / (games + K)) * 1.0
```

With K=8 (default):

| Games Played | Weight on Calculated | Weight on Average | Effect |
|:---:|:---:|:---:|---|
| 2 | 20% | 80% | Mostly regression to mean |
| 8 | 50% | 50% | Equal blend |
| 17 (full season) | 68% | 32% | Mostly earned rating |

This prevents unrealistic extreme ratings early in the season when a 2-0 start against weak opponents could otherwise produce inflated playoff probabilities.

#### Data-driven share (reliability indicator)

Because of the dampening, early-season simulations are mostly "everyone is average" plus a small signal from the few games played. To make that visible, every simulation result reports the **data-driven share**: the mean of the weight `n / (n + K)` over all 32 teams (a team with no games or a bye counts as 0) — i.e. how much of the league's ratings is earned from played games rather than assumed. With K=8 and every team having played the same number of games, it is 11% after week 1, 50% after week 8, and tops out at 68% after 17 games. Partial weeks count proportionally — a single game played in the whole league gives only 0.7%. Labels: **Very low** (< 25%), **Low** (< 40%), **Moderate** (< 55%), **Good** (≥ 55%).

This is a heuristic, not a statistical confidence interval: it says how much the ratings can be trusted, not how far a probability could be off (that would need a parameter-uncertainty band or a backtest). It is computed by `TeamStrengthCalculator.data_driven_share` and labelled by `data_confidence_label` in `src/team_strength.py`, returned as `data_driven_pct` / `data_confidence` (see `doc/api.md`), and shown under the "Results" line of the Simulations page and in the HTML export.

### Output

Ratings are normalized so the average across all teams is 1.0. A rating of 1.5 means that team is estimated to be 50% stronger than average; 0.7 means 30% weaker. These ratings are used as inputs to the Monte Carlo simulation to set win probabilities for unplayed games.

---

## Cutoff Week

`cutoff_week` is the boundary between "real results" and "simulated outcomes": for a given request, `_partition_games` (`src/simulator.py`) fixes every game in week 1..`cutoff_week` whose status is `COMPLETED` to its real result, and simulates everything else — games not yet decided within those weeks, plus every game in a week beyond `cutoff_week` regardless of status. This is a per-game check, not a per-week one: a cutoff week can be (and usually is) only partially played, and the games in it that already happened are still used as real results.

### Auto-detection

When a request omits `cutoff_week`, `_auto_detect_cutoff_week` (`src/simulator.py`) resolves it to **the highest week number containing at least one `COMPLETED` game** (0 if none has completed yet). It doesn't require the whole week to be finished — the per-game partitioning above already handles a mixed week correctly, so auto-detection just needs to reach that week at all. This is what lets a single already-decided week-1 game feed into that week's simulation immediately, rather than being ignored until all of that week's games are final.

This is the single shared implementation used everywhere a cutoff needs to be auto-detected: the simulator itself, and the `GET /api/cp-clinch/{team}`, `GET /api/cp-clinch-all`, `GET /api/clinch-estimate`, and `POST /api/clinching-scenarios` endpoints when they're called without an explicit `cutoff_week`.

`GET /api/status` exposes this resolved value as `auto_cutoff_week`, plus a `completed_per_week` breakdown (completed-game count per week) — together these let the frontend show what "Auto" will actually simulate at, and preview exactly how many games that implies, without duplicating the auto-detection logic itself. This is distinct from `weeks_completed` (a count of weeks that are *entirely* finished), which is a separate, coarser stat.

---

## Impact Games & Background Jobs

After the main Monte Carlo run, `Simulator._compute_all_impact_games` (`src/simulator.py`) ranks each team's top 5 remaining games by how much forcing a win vs. a loss in that game would move the team's playoff probability — this is what powers the per-team "impact games" list in the Simulations results panel. For every team with games left, it runs a small forced-outcome mini-simulation (`impact_iterations` trials) for both outcomes of every one of that team's remaining games, each trial resolving the *full* standings/tiebreaker engine — a cost of roughly `teams x games-per-team x 2 x impact_iterations` standings computations. Early in the season, with every team still alive and a long schedule left, this dwarfs the main simulation's own cost by orders of magnitude (it dominates total wall time in practice — see the CHANGELOG for a measured example).

Three things keep this bounded without pre-filtering which games get analyzed (an accuracy/speed trade-off this codebase currently avoids, in favor of always evaluating every remaining game):

1. **Skip mathematically-decided teams** — a team whose main-simulation playoff probability is already exactly 0% or 100% across all `iterations` trials is skipped entirely; forcing one more game's outcome isn't going to move a unanimous result.
2. **A low, mostly-fixed `impact_iterations` cap** (`min(50, iterations)`) — this ranking is already an approximation used only to order a team's top 5 games, not to report precise probabilities, so a small sample is enough.
3. **Per-(team, game) work dispatch, not per-team** — parallel workers process a flat list of individual (team, game) pairs rather than one team's entire remaining schedule as a single unit, so load balances evenly across `num_workers` even when some teams have far more games left than others (the common case early in a season, before anyone is eliminated or has a bye).

### Progress and cancellation

Because a run can still take anywhere from well under a second to several minutes depending on how many teams/games are in play, `POST /api/simulate` runs in a background thread rather than blocking the request — see `POST /api/simulate` in [API Reference](api.md). `Simulator.run()` accepts an optional `progress_callback(phase, done, total)` and `cancel_check()`, threaded down through both the main simulation phase (reported per completed worker batch) and the impact-games phase (reported per completed (team, game) pair, the phase with by far the most individual work units and therefore the finest-grained progress signal). `cancel_check()` is checked at each of these completion points and raises `SimulationCancelled` when honored; cancellation is best-effort and cooperative — already-dispatched worker batches or in-flight impact-game pairs finish rather than being killed outright (a `ProcessPoolExecutor.shutdown(wait=False, cancel_futures=True)` call drops only the *not-yet-started* work), so a cancel request typically lands within a second or two rather than instantly.

Running in a background thread means a simulation's `ProcessPoolExecutor` pools are now created while other request-handling threads (status polls arriving mid-run, among others) are concurrently active — forking a multi-threaded process is a well-known way to deadlock the child (a lock another thread held at the moment of `fork()` can come over into the child already-locked, with no thread left alive there to ever release it), which surfaces as progress silently freezing mid-run and Cancel then unable to do anything either, since the stuck thread never reaches its `cancel_check()`. `_mp_context` (`src/simulator.py`) therefore uses `forkserver` rather than plain `fork` on Unix: children are always forked from a dedicated, single-threaded template process instead of from the (multi-threaded) server process itself, at effectively no measured cost to run time.

---

## Next-Week Matchup Odds

Every trial of the main Monte Carlo run already simulates every remaining game, including the ones in the matchups week (see below) — `_run_trial_batch` (`src/simulator.py`) was already building that per-game outcome to feed into `compute_standings`, it just wasn't being kept afterward. Rather than a separate pass, a small tally (`game_outcome_counts`: `game_id -> {home_wins, away_wins, ties}`) is updated inline in the same loop, scoped to games in the matchups week, and merged across worker batches the same way `playoff_counts`/`seed_counts`/etc. already are (`_merge_batch_results`). Dividing each count by `iterations` gives the three probabilities exposed as `SimulationResult.next_week_matchups` / the API's `next_week_matchups` (see [API Reference](api.md)).

Scoped to a single week rather than every remaining week because that's the only week a "what's coming up" card needs — tallying the rest would cost nothing extra computationally (the outcomes are already simulated regardless) but would mean carrying and merging per-game data for dozens of games nobody asked for.

This is intentionally a live, per-run result, not a persisted snapshot like the teaser baseline (see "Teaser Image" in [API Reference](api.md)): a different cutoff week or iteration count naturally produces a different answer, and there's no notion of "the published numbers" to pin here the way the Movers card's week-over-week deltas need.

**Which week (`_matchups_week`):** the auto-detected cutoff is the highest week with at least one completed game, so it advances as soon as Thursday Night Football is final, while that week's Sunday/Monday games are still to come. A literal `cutoff_week + 1` would then skip those games entirely. So the matchups week is `cutoff_week` itself whenever any of its games is still in `games_to_simulate`, and `cutoff_week + 1` only once the cutoff week is fully played. The same rule applies to an explicit cutoff. `_partition_games` fixes a game's real result only when its week is `<= cutoff_week` *and* it's `COMPLETED`, so in a partially played cutoff week the completed games are fixed inputs. They're reported with their actual score (`completed: true`, no probabilities) instead of being tallied, and the remaining games, including in-progress ones (whose live scores are ignored as everywhere else), are simulated and tallied as usual. When the matchups week is `cutoff_week + 1`, every game in it is simulated from team strength regardless of its real-world status.

**Same-color matchups (frontend only):** the Matchups card (`frontend/js/teaser.js`) draws each matchup as a stacked home/tie/away bar colored by each team's fixed brand color. Two teams in the same color family (the NFL has several red-branded franchises, for instance) would otherwise render as one indistinguishable block, so `_matchupBarColors` converts both teams' colors to HSL and lightens the away segment's fill whenever the two hues are within 30° of each other — the team name/logo still use the stable canonical color regardless (both default to the exact same color as each other when there's no clash). This is purely a rendering concern; the probabilities themselves are unaffected.

**Day grouping (frontend only):** `next_week_matchups` carries each game's UTC `kickoff` so the card can group consecutive games under a day header with its date ("THURSDAY OCT 22, 2026", "SUNDAY OCT 25, 2026", etc.) instead of one undifferentiated list, via `_matchupDayLabel` in `frontend/js/teaser.js`. The day is taken in `America/New_York`, not the viewer's timezone or UTC: NFL broadcast days (Thursday/Sunday/Monday Night Football) are named in Eastern Time, and a night game's UTC date is already the next day. Results without a `kickoff` (simulated before the field existed) fall back to the UTC `date`.

---

## Tie Probability Estimation

Each simulated game is a strength-weighted win/loss draw (see `_simulate_game_standalone` in `src/simulator.py`) — the model has no notion of a score margin, so a tie can't fall out of it on its own. A small slice of the random roll is reserved for "tie" before the win/loss split is computed, controlled by `tie_probability`.

### Default: empirical estimate

Rather than a fixed guess, `tie_probability` defaults to an estimate derived from real game data, pooled from two sources:

1. **Prior complete seasons** — every season in the cache with no games still SCHEDULED or IN_PROGRESS (a POSTPONED/CANCELLED game, e.g. a suspended-and-never-resumed game, counts the season as over too — it just contributes no game/tie count of its own, since it has no score). Pooled across *all* such seasons (not just the two most recent) since NFL ties are rare (~0.5%) and a small sample is dominated by noise. Persisted in the `tie_stats` SQLite table (`Cache.store_tie_stats`/`get_tie_stats`) and recomputed whenever new data is fetched (`POST /api/fetch-data`) or the active season changes (`POST /api/set-season`) — see `compute_prior_seasons_tie_pool` in `src/simulator.py`.
2. **The active season's own completed games, truncated at `cutoff_week`** — added in live per request, never including games beyond the cutoff. This matters for retroactively simulating an already-finished season at an earlier cutoff: only that season's games through the cutoff count, not the full season.

The two are combined as `(prior_ties + current_ties) / (prior_games + current_games)` — see `resolve_tie_probability` in `src/simulator.py`. At least 2 complete prior seasons must be cached before the estimate is trusted; otherwise `tie_probability` falls back to a hardcoded 0.5% (`DEFAULT_TIE_PROBABILITY`).

The active season is excluded from its own persisted pool (step 1) specifically so its cutoff-truncated contribution (step 2) isn't double-counted or leaked past the cutoff.

### Override

Both `POST /api/simulate` and `POST /api/clinching-scenarios` accept an explicit `tie_probability` (0.0-1.0), overriding the empirical estimate entirely — exposed as the Tie Probability slider on the Simulations page, next to Noise. `GET /api/status`'s `default_tie_probability` field reports what the empirical estimate currently resolves to, so the frontend can seed the slider with it.

---

## Clinching Scenarios Solver

When viewing simulation results, clicking a team shows a "Clinching Scenarios" button, unless the CP solver has proven the team clinched or eliminated (a team at "<0.1%" or ">99.9%" is still undecided and gets the button). This computes minimal sets of game-outcome conditions that guarantee the team a playoff spot. Every scenario shown is proven: the team makes the playoffs whatever happens in all the games the scenario doesn't name. Available after week 14 only.

Games up to the cutoff week that haven't been played yet (a partly played week) count as remaining, as in the Monte Carlo simulation and the CP solver. Sampling can miss rare paths, so for a record without a hit it reports "No path found in sampling"; only enumeration reports "No path to playoffs".

### Pipeline

```
┌──────────────────────────────────────────────────────────────────┐
│ 1. Identify contenders (same-conference, not eliminated)         │
└──────────────────────────┬───────────────────────────────────────┘
                           │
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ 2. Prune to relevant games (at least one contender involved)     │
└──────────────────────────┬───────────────────────────────────────┘
                           │
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ 3. Group by target team's own remaining record (e.g., 3-1, 2-2)  │
└──────────────────────────┬───────────────────────────────────────┘
                           │
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ 4. For each possible record, find qualifying universes:          │
│                                                                  │
│    ┌───────────────────────────┐  ┌────────────────────────────┐ │
│    │ other games ≤ 13?         │  │ other games > 13?          │ │
│    │ → Full enumeration        │  │ → Strength-weighted MC     │ │
│    │   (3^N outcomes)          │  │   (10,000 trials/combo)    │ │
│    └───────────────────────────┘  └────────────────────────────┘ │
└──────────────────────────┬───────────────────────────────────────┘
                           │
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ 5. Shrink to proven, minimal condition sets (CP-SAT, see below)  │
│    (every condition is needed — without any one, not proven)     │
└──────────────────────────┬───────────────────────────────────────┘
                           │
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ 6. Deduplicate and sort by fewest conditions first               │
└──────────────────────────────────────────────────────────────────┘
```

### Proving and shrinking scenarios (step 5)

A qualifying universe only shows that the team gets in with *those* results. To turn it into a scenario, results are dropped that aren't needed, and a result may only be dropped if the remaining ones still guarantee the spot **for every outcome of every other open game** — including games outside the relevant set.

Testing one flipped game at a time inside the universe (what the solver used to do) can't show that: results that only matter together all look unnecessary on their own. For example, Colts 2026 after week 14 were shown "Colts win out, Steelers lose out, Jaguars beat the Texans", yet the Raiders winning their four games still put the 8-9 Colts out — no single Raiders game made the difference.

Instead, each universe is shrunk with `ScenarioProver` (`src/cp_solver.py`), built on the CP solver's playoff-field model (next section), with the team required to *miss* the playoffs — and to finish with the record group's W-L-T.

That record constraint is what lets the team's **own results** be shrunk like any other: a record such as 3-1 can be reached several ways (which game is lost), and a scenario is shown for the whole "Finish 3-1" group. So an own result is dropped only if the scenario still holds for every way of reaching 3-1 without it; the ones that matter stay as the scenario's `team_conditions` (e.g. Patriots 2026 after week 14: some 3-1 scenarios need the loss *not* to be against the Chiefs, so they name "Patriots beat Chiefs"). Previously a scenario found for one way of reaching a record was shown for all of them.

1. Other games' results that make the team miss when flipped alone (checked with the full tiebreakers in `standings.py`) are kept without a solve. This can only add conditions; the final set is still proven as a whole.
2. The universe is accepted only if fixing all its results makes "team misses" infeasible. Because the model is a relaxation, that is a proof for the real rules; if it can't be proven (e.g. the spot depends on a tiebreaker the model doesn't encode, like strength of victory), the universe yields no scenario rather than an unproven one.
3. The remaining results are shrunk with QuickXplain (try dropping half of them at once, recurse), keeping a drop only if still proven. Fixing fewer results only makes missing easier, so every result left is needed.

"Clinches regardless" is proven the same way: when every sampled universe of an own-result combination qualifies, its own results are shrunk on their own. If none is needed, the whole record clinches regardless; otherwise the result is a scenario made only of own-game conditions. All sampled universes qualifying is no longer enough.

Each test copies the model and fixes the results as constraints (much faster than solver assumptions, as presolve can use them). Supersets of proven sets and sets an earlier "team misses" solution satisfies are answered without a solve. Universes a scenario already found holds in are skipped, and at most `MAX_PROOF_ATTEMPTS` (5) universes per own-result combination are shrunk from scratch. All combinations of one record run in the same worker with one prover, and scenarios found for the record's other combinations are tried first: if one holds in a universe and is proven, only that small set is shrunk.

### How to Read the Results

- Results are grouped by the team's possible finish (e.g., "Finish 3-1" means the team wins 3 and loses 1 of their remaining games)
- Each scenario within a group lists the specific game outcomes required: first the team's own games whose result matters (filled tags), then other teams' games. The rest of the record can come from any of the team's other games
- **Fewer conditions = simpler path** — scenarios are sorted simplest first
- **"No path to playoffs"** means no combination of other results can save the team with that record
- **"Clinches regardless"** means the team's own record alone is enough, no matter what else happens
- **"Possible, but not guaranteed — no proven set of results found"** means the team qualifies in some of the checked cases with that record, but no set of other results could be proven to guarantee it — typically a long shot whose paths are rare in the sample or depend on tiebreakers the proof model doesn't encode (strength of victory/schedule). Hovering the tag explains this

### Limitations

- Only available after week 14 (hard gate) — earlier in the season the game space is too large for useful results
- When Monte Carlo sampling is used (> 13 relevant games), results may not be exhaustive
- Ties are included as possible outcomes, which increases the combinatorial space
- Scenarios are minimal as far as the CP model can tell. Where the spot hinges on a tiebreaker the model doesn't encode, a scenario may name more results than strictly needed, or none may be found ("Possible, but not guaranteed") — but a scenario shown is never wrong
- At most 5 universes per own-result combination are shrunk from scratch, so long shots with many distinct paths show a selection, not all of them

---

## CP Solver — Mathematical Clinching & Elimination

The CP solver uses [Google OR-Tools CP-SAT](https://developers.google.com/optimization/cp/cp_solver) to determine whether an NFL team has **mathematically clinched** or been **mathematically eliminated** from playoff contention. Unlike the Monte Carlo simulation (which estimates probabilities) or the clinching scenarios solver (which enumerates paths after week 14), the CP solver provides deterministic, provably correct answers — available from week 1 onward.

### What It Answers

| Status | Meaning |
|---|---|
| **Clinched** | No possible combination of remaining game outcomes can prevent this team from making the playoffs |
| **Eliminated** | No possible combination of remaining game outcomes can result in this team making the playoffs |
| **Alive** | Neither clinched nor eliminated — the team's fate still depends on future results |

Both statuses are only reported when proven. If neither can be proven, the team stays "alive", so the solver may show a clinch or elimination later than it is strictly true, but not too early.

### How It Works

```
 Play out seasons that          found one
 would contradict the claim ───────────────▶ claim is false
 (real standings engine)
          │ none found
          ▼
 Ask CP-SAT for a solution      INFEASIBLE
 where the claim is false   ───────────────▶ claim is proven
          │ feasible
          ▼
 not proven → alive
```

1. **Look for a counterexample.** The team wins all its remaining games (to refute an elimination) or loses them all (to refute a clinch), and the other games follow a random power ranking. The real `compute_standings()` + `determine_playoff_bracket()` pipeline then decides the bracket. Up to 24 seasons are played per question with a fixed seed, so results are reproducible. This settles most teams within milliseconds.
2. **Try to prove the claim.** CP-SAT gets a model of how the conference's playoff field is filled, plus the opposite of the claim: "eliminated" is proven if "the team makes the playoffs" is infeasible, "clinched" if "the team misses the playoffs" is infeasible. The division title and the #1 seed are proven the same way, for teams that have clinched.

### The Playoff Field Model

Every open game of the conference's 16 teams is a win, loss or tie. An open game is one after the cutoff week, or an earlier one that isn't completed; cancelled games don't count at all. On top of that the model follows the NFL procedure:

- **Records** are compared by win percentage, with a tie worth half a win.
- **Division order.** Each division is ranked 1-4; the first is the champion. Teams level on record are separated by head-to-head among exactly the tied teams, then division record, common games and conference record.
- **Wild cards** are picked one at a time. Each pick compares only the best team left in each division, so division ties are settled first. If two teams are level, head-to-head, conference record and common games (at least 4 common opponents) apply in that order. If more are level, a team can only be picked over another if it has at least as good a conference record or beat it.
- **The #1 seed** is a pick among the four champions by the same rules.

Later tiebreakers (strength of victory, strength of schedule, points) aren't modeled, nor is the rest of the procedure after a step has separated only some of three or more tied teams. Those ties may go either way. The model therefore allows every final table that is really possible, and some that aren't. That is what makes "infeasible" a proof, and why a feasible solution proves nothing.

### Example

After week 13 of 2026, the Cardinals (4-9) could still finish 8-9, level with the Rams and Seahawks (both 7-5), with one wild card left. But those two still play each other twice, so either one of them finishes above 8 wins, or all three are level and the Seahawks win on head-to-head among the three. The Cardinals are eliminated, although no team is out of reach on wins alone.

### Performance

With 79 games left in the season (2026, week 13), all 32 teams take about 11 seconds in total. Teams settled by a counterexample take a few milliseconds; the others take 0.5-3 seconds. Results are cached until new data is fetched or the solver changes (`SOLVER_VERSION` in `src/cp_solver.py`).

### API Endpoints

- `GET /api/cp-clinch/{team}?cutoff_week=N&time_limit=S` — single team clinch/elimination status
- `GET /api/cp-clinch-all?cutoff_week=N` — all 32 teams, grouped by conference

## Wild Card Round

`POST /api/wildcard` (`src/wildcard.py`) assembles the Wild Card Round view
(top-7 seeds per conference, the #1 seed's bye, and an "In the Hunt" list)
from either Actual standings or Simulated seeding. It composes existing
modules — `standings.py` for ranking, `cp_solver.py` for elimination status,
`team_strength.py` for ratings — rather than reimplementing any of them; the
two pieces below are the only logic specific to this feature.

### Ranking seeds 8-16

The playoff bracket (`determine_playoff_bracket`) only ranks the 7 teams
that make it. The Wild Card view's "In the Hunt" list needs the rest of the
conference ranked too, consistently with the bracket (not by a simplified
proxy like raw win percentage) — since e.g. a tiebreaker could rank team B
over team A despite a worse raw record.

`standings.rank_conference` reuses the exact same tiebreak engine
(`_sort_with_tiebreakers`, hoisted out of `determine_playoff_bracket` for
this purpose) to produce a full 1-16 order: division champions ranked 1-4
among themselves, everyone else ranked 5-16 among themselves — mirroring
real NFL rules, where a division champion always outranks a non-champion
regardless of record. Unlike `determine_playoff_bracket`, it never mutates
its input `TeamStanding` objects (no `seed`/`is_division_champion` side
effects), since it's a read-only view concern, not a change to the teams'
actual standings.

Like the bracket, a conference tie that includes division rivals is settled in
two stages (`standings.break_tie`): the division tiebreakers order the teams of
each division, then each place goes to the best of the divisions' top remaining
teams by the conference tiebreakers.

### Modal-seed assignment (Simulated mode)

A Monte Carlo run gives each team an independent probability distribution
over seeds 1-7 (`seed_probabilities`) — these don't sum to a single
consistent 7-team bracket on their own (two teams can each have seed 3 as
their most likely seed). `wildcard.assign_modal_seeds` collapses this into
one internally-consistent bracket in two steps that mirror the NFL's bracket
structure:

1. Each division's most likely winner takes one of seeds 1-4. Only division
   winners can hold those seeds, so a team's division-title probability is
   the sum of its seed 1-4 probabilities (no separate field is needed). In
   order of `playoff_probability`, each winner claims its own
   highest-probability seed that's still unclaimed.
2. The 3 remaining teams with the highest `playoff_probability` get seeds
   5-7 in that order, so they appear in the same order as in the Simulations
   table.

Division winners aren't simply ordered by `playoff_probability`, because the
winner of a weak division can be almost certain to get in, but as the 4th
seed. Wild cards don't claim their own most likely seed, because a team that
finishes 7th slightly more often than 6th would then leave seed 6 to a weaker
team.

This is a presentation choice, not a new probability model. The bracket is
not necessarily the conference's top 7 by `playoff_probability`: a weak
division's likely winner gets in even when it ranks lower, as under real NFL
rules. An alternative (solving
for the assignment that maximizes total likelihood across all 7 teams, e.g.
via the Hungarian algorithm) was considered and rejected: this is a cosmetic
single-bracket display, not a statistic the app reports elsewhere, so the
simpler greedy rule was preferred over adding an optimal-assignment
dependency for it.

### Last 5 / streak

Nothing else in the codebase derives a team's current form — `GET
/api/statistics` computes the longest win/lose streak *across the league*,
not a single team's trailing run. `wildcard.last5_and_streak` derives both
directly from the team's completed games (oldest-to-newest): the last-5 game
log (capped at 5) and the current streak (the trailing same-result run, not
capped — so e.g. a 7-game win streak shows `W7` even though `last5` only
shows the most recent 5 `W`s).
