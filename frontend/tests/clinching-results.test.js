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
    expect(html).toContain("Possible, but not guaranteed");
  });
});
