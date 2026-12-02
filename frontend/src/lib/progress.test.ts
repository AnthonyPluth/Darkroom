import { describe, expect, it } from "vitest";
import { downloadingExport, perPartExport } from "../test/server";
import { exportProgress, percentOf, phaseProgress, runProgress } from "./progress";
import type { ImportView } from "./api-types";

const run = { status: "running", phase: "decide", phase_done: 25, phase_total: 200 } as ImportView;

describe("finishing progress", () => {
  it("names the phase and counts done of total", () => {
    expect(phaseProgress("send_to_immich", 1200, 4000)).toEqual({ title: "Finishing: Sending to Immich", detail: "1,200 of 4,000", percent: 30 });
  });

  it("never reports more than the total, a negative share or a bar without a count", () => {
    expect(phaseProgress("decide", 9, 4)).toEqual({ title: "Finishing: Deciding held items", detail: "4 of 4", percent: 100 });
    expect(percentOf(-3, 10)).toBe(0);
    expect(phaseProgress("count", null, null)).toEqual({ title: "Finishing: Counting the results", detail: null, percent: null });
    expect(phaseProgress("rescan", 0, 0).percent).toBeNull();
    expect(phaseProgress("something_new", null, null).title).toBe("Finishing: Working");
  });

  it("shows a run's phase only while it is running", () => {
    expect(runProgress(run)).toEqual({ title: "Finishing: Deciding held items", detail: "25 of 200", percent: 12 });
    expect(runProgress({ ...run, status: "failed" })).toBeNull();
    expect(runProgress({ ...run, status: "done", phase: null })).toBeNull();
  });
});

describe("an export's progress", () => {
  it("covers the part being imported, then the parts done", () => {
    expect(exportProgress(perPartExport)).toEqual({ title: "Importing part 3", detail: "812 of 1,488 items, 2 of 6 parts", percent: 42 });
  });

  it("covers the finishing phase once every part is in", () => {
    const finishing = { ...perPartExport, finishing: { phase: "canonicalise", done: 10, total: 40 } };
    expect(exportProgress(finishing)).toEqual({ title: "Finishing: Choosing the canonical copies", detail: "10 of 40", percent: 25 });
  });

  it("says nothing for an export that is only downloading, and has no bar for a part still being read", () => {
    expect(exportProgress(downloadingExport)).toBeNull();
    const reading = { ...perPartExport, parts: perPartExport.parts.map((each) => (each.ingest_state === "ingesting" ? { ...each, entries: 0, entries_done: 0 } : each)) };
    expect(exportProgress(reading)).toEqual({ title: "Importing part 3", detail: "2 of 6 parts", percent: null });
  });
});
