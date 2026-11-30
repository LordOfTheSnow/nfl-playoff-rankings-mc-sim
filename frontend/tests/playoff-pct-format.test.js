/**
 * App.formatPlayoffPct: a simulated 0.0%/100.0% is only shown as such when
 * the CP solver has proven elimination/clinch; otherwise "<0.1%"/">99.9%".
 */
import { describe, it, expect } from "vitest";
import fc from "fast-check";

describe("App.formatPlayoffPct", () => {
  it("shows unproven extremes as <0.1% / >99.9%", () => {
    for (const status of [null, undefined, "alive", "inconclusive"]) {
      expect(App.formatPlayoffPct(100, status)).toBe(">99.9%");
      expect(App.formatPlayoffPct(99.96, status)).toBe(">99.9%");
      expect(App.formatPlayoffPct(0, status)).toBe("<0.1%");
      expect(App.formatPlayoffPct(0.04, status)).toBe("<0.1%");
    }
  });

  it("shows proven extremes as 100.0% / 0.0%", () => {
    expect(App.formatPlayoffPct(100, "clinched")).toBe("100.0%");
    expect(App.formatPlayoffPct(0, "eliminated")).toBe("0.0%");
  });

  it("formats everything between the extremes with one decimal, regardless of status", () => {
    fc.assert(
      fc.property(
        fc.double({ min: 0.05, max: 99.94, noNaN: true }),
        fc.constantFrom(null, "alive", "clinched", "eliminated"),
        (pct, status) => App.formatPlayoffPct(pct, status) === pct.toFixed(1) + "%",
      ),
      { numRuns: 200 },
    );
  });
});
