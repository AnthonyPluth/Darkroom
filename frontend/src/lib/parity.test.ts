import { describe, expect, it } from "vitest";
import type { ParityReport } from "./api-types";
import { cappedNote, matchedOf, recordedLine, verdict } from "./parity";

const base: ParityReport = {
  ready: true, code: null, reason: null, receipts: 1, versions: 2, compounds: 0, backfill_on: false, imports_state: "on", checked: 1, at_parity: 1, limit: 200,
  capped: false, stopped: false, mismatch_total: 0, mismatches: [], exception_total: 0, sections: [], checked_at: 1,
};

describe("the verdict", () => {
  it("puts an outage before everything", () => {
    expect(verdict({ ...base, stopped: true, mismatch_total: 2 })).toMatch(/stopped answering/);
  });
  it("counts the photos that disagree", () => {
    expect(verdict({ ...base, mismatch_total: 1 })).toBe("Immich disagrees with Darkroom about 1 photo.");
    expect(verdict({ ...base, mismatch_total: 3 })).toBe("Immich disagrees with Darkroom about 3 photos.");
  });
  it("says what waits when all that was compared matches", () => {
    expect(verdict({ ...base, exception_total: 1 })).toBe("Everything that was compared matches Immich. 1 photo is still waiting or held.");
    expect(verdict({ ...base, exception_total: 2 })).toBe("Everything that was compared matches Immich. 2 photos are still waiting or held.");
    expect(verdict(base)).toBe("Everything that was compared matches Immich. Nothing is waiting.");
  });
});

describe("the small sentences", () => {
  it("count with the right plural", () => {
    expect(matchedOf({ ...base, checked: 1 })).toBe("of 1 record checked");
    expect(cappedNote(1)).toMatch(/first 1 record\./);
    expect(recordedLine(base)).toBe("1 sent record, 2 mapped photos, 0 Live Photos");
  });
});
