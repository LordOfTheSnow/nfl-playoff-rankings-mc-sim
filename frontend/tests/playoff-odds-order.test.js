/**
 * Simulations tables: among teams with equal simulated odds, proven clinched
 * teams come first and eliminated ones last, once the CP statuses arrive.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";

const team = (name, pct) => ({
  team: name, conference: "AFC", division: "South", record: "3-9-0",
  playoff_probability: pct, seed_probabilities: {}, strength_rating: 1,
});

const order = (el, label) =>
  [...el.querySelectorAll(`table[aria-label="${label}"] [data-team-click]`)].map((a) => a.textContent);

describe("order of teams with equal playoff odds", () => {
  let originalFetch;
  beforeEach(() => {
    originalFetch = API.fetchCPClinchAll;
  });
  afterEach(() => {
    API.fetchCPClinchAll = originalFetch;
    window._simulationResults = null;
  });

  it("moves eliminated teams below alive ones and clinched teams above", async () => {
    let deliver;
    API.fetchCPClinchAll = () => new Promise((resolve) => { deliver = resolve; });
    window._simulationResults = {
      team_results: [
        team("Titans", 0), team("Dolphins", 0), team("Colts", 0), team("Chargers", 0),
        team("Jets", 0.1), team("Bills", 100), team("Chiefs", 100),
      ],
      top_scenarios: [], convergence_achieved: true, cutoff_week_used: 13,
    };
    const el = document.getElementById("content");
    await renderSimulations(el);
    const label = "AFC playoff probabilities";
    expect(order(el, label)).toEqual(["Bills", "Chiefs", "Jets", "Chargers", "Colts", "Dolphins", "Titans"]);

    const statuses = { Chiefs: "clinched", Chargers: "eliminated", Dolphins: "eliminated", Titans: "eliminated" };
    deliver({
      conferences: {
        AFC: window._simulationResults.team_results.map((t) => ({ team: t.team, status: statuses[t.team] || "alive" })),
      },
    });
    const expected = ["Chiefs", "Bills", "Jets", "Colts", "Chargers", "Dolphins", "Titans"];
    await vi.waitFor(() => expect(order(el, label)).toEqual(expected));
    expect(order(el, "AFC seeding probability matrix")).toEqual(expected);

    const ranks = [...el.querySelectorAll(`table[aria-label="${label}"] tbody tr`)].map((r) => r.cells[0].textContent);
    expect(ranks).toEqual(["1", "2", "3", "4", "5", "6", "7"]);
    expect(el.querySelector('[data-pct-team="Colts"]').textContent).toBe("<0.1%");
    expect(el.querySelector('[data-pct-team="Titans"]').textContent).toBe("0.0%");

    // Names in the redrawn tables still open the detail panel
    el.querySelector("#team-detail-panel").scrollIntoView = () => {}; // not in jsdom
    el.querySelector('[data-team-click="Colts"]').click();
    await vi.waitFor(() => expect(el.querySelector("#team-detail-panel").hidden).toBe(false));
  });
});
