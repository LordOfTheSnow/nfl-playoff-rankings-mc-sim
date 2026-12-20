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
  let originalEstimate;
  beforeEach(() => {
    originalFetch = API.fetchCPClinchAll;
    originalEstimate = API.clinchEstimate;
    API.clinchEstimate = async () => ({ available: true, relevant_games: 5, team_record_combos: 27 });
  });
  afterEach(() => {
    API.fetchCPClinchAll = originalFetch;
    API.clinchEstimate = originalEstimate;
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

  it("offers the clinching solver at a simulated 0%/100% unless the outcome is proven", async () => {
    const statuses = { Colts: "alive", Titans: "eliminated", Bills: "alive", Chiefs: "clinched" };
    API.fetchCPClinchAll = async () => ({
      conferences: { AFC: Object.entries(statuses).map(([name, status]) => ({ team: name, status })) },
    });
    const originalGlobalFetch = globalThis.fetch;
    try {
      window._simulationResults = {
        team_results: [team("Colts", 0), team("Titans", 0), team("Bills", 100), team("Chiefs", 100)],
        top_scenarios: [], convergence_achieved: true, cutoff_week_used: 15,
      };
      const el = document.getElementById("content");
      await renderSimulations(el);
      await vi.waitFor(() => expect(el.querySelector('[data-pct-team="Titans"]').textContent).toBe("0.0%"));
      el.querySelector("#team-detail-panel").scrollIntoView = () => {}; // not in jsdom
      const open = (name) => el.querySelector(`[data-team-click="${name}"]`).click();

      for (const [name, offered] of [["Titans", false], ["Chiefs", false], ["Bills", true], ["Colts", true]]) {
        open(name);
        expect(el.querySelector("#btn-clinching") !== null, name).toBe(offered);
      }

      // The solver must not be told "0%", which it would take as settled
      globalThis.fetch = vi.fn(async () => ({
        ok: true,
        json: async () => ({
          exhaustive: false, method: "sampling", relevant_games_count: 5,
          record_groups: [{ wins: 0, losses: 3, ties: 0, no_path: true, scenarios: [] }],
        }),
      }));
      el.querySelector("#btn-clinching").click();
      await vi.waitFor(() => expect(el.querySelector("#clinch-results").textContent).toContain("No path found in sampling"));
      const body = JSON.parse(globalThis.fetch.mock.calls[0][1].body);
      expect(body.playoff_probability).toBeGreaterThan(0);
    } finally {
      globalThis.fetch = originalGlobalFetch;
    }
  });
});
