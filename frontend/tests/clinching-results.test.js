/**
 * Clinching results: only a scenario without conditions means "clinches
 * regardless"; a record with no scenarios at all must not claim that.
 */
import { describe, it, expect } from "vitest";

const render = (scenarios) => globalThis._renderClinchingResults({
  method: "sampling", exhaustive: false, relevant_games_count: 5,
  record_groups: [{ wins: 3, losses: 1, ties: 0, no_path: false, scenarios }],
});

describe("clinching record without conditions", () => {
  it("claims a clinch only for a zero-condition scenario", () => {
    expect(render([{ num_conditions: 0, conditions: [] }])).toContain("Clinches regardless of other outcomes");
  });

  it("does not claim a clinch when no scenario was found", () => {
    const html = render([]);
    expect(html).not.toContain("Clinches regardless");
    expect(html).toContain("Possible, but not guaranteed — no proven set of results found");
    expect(html).toMatch(/mdn-tt-wrap"><span class="mdn-tag mdn-tag-outline">Possible/);
    expect(html).toContain("no set of other results could be proven to guarantee it");
  });
});

describe("clinching scenario with own-game conditions", () => {
  const cond = (home, away, winner) => ({
    game_id: `${home}-${away}`, week: 16, home_team: home, away_team: away,
    required_winner: winner, is_tie: false,
  });
  const html = () => globalThis._renderClinchingResults({
    team: "Colts", method: "sampling", exhaustive: false, relevant_games_count: 5,
    record_groups: [{
      wins: 3, losses: 1, ties: 0, no_path: false,
      scenarios: [{
        num_conditions: 2,
        team_conditions: [cond("Colts", "Jaguars", "Colts")],
        conditions: [cond("Raiders", "Chiefs", "Chiefs")],
      }],
    }],
  });

  it("lists the team's own game first, as a filled tag", () => {
    expect(html().indexOf("Colts vs Jaguars")).toBeLessThan(html().indexOf("Raiders vs Chiefs"));
    expect(html()).toMatch(/mdn-tag-accent mdn-tag-own">Colts win/);
    expect(html()).toMatch(/mdn-tag-win-o">Chiefs win/);
  });

  it("explains that the rest of the record is open", () => {
    expect(html()).toContain("Filled tags are Colts' own games");
    expect(html()).toContain('rowspan="2"');
  });

  it("works for scenarios without the field (older responses)", () => {
    const old = globalThis._renderClinchingResults({
      team: "Colts", method: "sampling", exhaustive: false, relevant_games_count: 5,
      record_groups: [{ wins: 3, losses: 1, ties: 0, no_path: false,
        scenarios: [{ num_conditions: 1, conditions: [cond("Raiders", "Chiefs", "Chiefs")] }] }],
    });
    expect(old).toContain("Raiders vs Chiefs");
    expect(old).not.toContain("Filled tags");
  });
});
