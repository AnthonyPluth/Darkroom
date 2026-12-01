import { describe, expect, it } from "vitest";
import { blockedReason, confirmSentence, confirmTitle, itemLabel, limitBlocks, moveProgress, recentLine, dayLabel, photoCount, selectedIds, selectedSentence, spanLabel, summarySentence, thumbUrl, toggled } from "./transfer";

describe("transfer words", () => {
  it("names a day and a span of days", () => {
    expect(dayLabel("2016-03-05")).toBe("5 Mar 2016");
    expect(dayLabel("2016-03-05T23:59:59Z")).toBe("5 Mar 2016");
    expect(spanLabel("2016-03-05", "2016-03-05")).toBe("5 Mar 2016");
    expect(spanLabel("2015-10-02", "2017-06-11")).toBe("2 Oct 2015 to 11 Jun 2017");
  });

  it("counts photos", () => {
    expect([1, 2, 0].map(photoCount)).toEqual(["1 photo", "2 photos", "0 photos"]);
  });

  it("says how many are ticked", () => {
    expect(selectedSentence(24, 24)).toBe("All 24 photos selected");
    expect(selectedSentence(3, 24)).toBe("3 of 24 photos selected");
    expect(selectedSentence(1, 1)).toBe("All 1 photo selected");
  });

  it("states what a transfer would do, with or without a chosen person", () => {
    expect(summarySentence(3, "Sam Example")).toBe("3 photos would move to Sam Example, leave your library and be kept in your Immich trash.");
    expect(summarySentence(1, null)).toBe("1 photo would move to the person you choose, leave your library and be kept in your Immich trash.");
    expect(summarySentence(0, "Sam Example")).toBe("Tick at least one photo to see what a transfer would do.");
  });

  it("points a thumbnail at the session proxy, never at Immich", () => {
    expect(thumbUrl("aaaaaaaa-aaaa-4aaa-8aaa-000000000001")).toBe("/api/transfer/photos/aaaaaaaa-aaaa-4aaa-8aaa-000000000001/thumb");
    expect(thumbUrl("a/b")).toBe("/api/transfer/photos/a%2Fb/thumb");
  });
});

describe("ticks", () => {
  it("toggles without changing the set it was given", () => {
    const none = new Set<string>();
    const one = toggled(none, "a");
    expect([...none]).toEqual([]);
    expect([...one]).toEqual(["a"]);
    expect([...toggled(one, "a")]).toEqual([]);
  });

  it("keeps the ids that are not unticked, in order", () => {
    expect(selectedIds(["a", "b", "c"], new Set(["b"]))).toEqual(["a", "c"]);
  });

  it("words the confirmation", () => {
    expect(confirmTitle(2, "Sam Example")).toBe("Move 2 photos to Sam Example?");
    expect(confirmSentence(1, "Sam Example")).toBe("1 photo moves to Sam Example, leaves your library and is kept in your Immich trash.");
    expect(confirmSentence(2, "Sam Example")).toBe("2 photos move to Sam Example, leave your library and are kept in your Immich trash.");
    expect(recentLine({ id: 1, recipient: "Sam Example", state: "active", started: 0, counts: { planned: 0, verified: 0, trash_requested: 0, trashed: 0, refused: 0, held: 0, total: 4 } })).toBe("4 photos to Sam Example");
  });

  it("names why the move button is off, in order", () => {
    expect(blockedReason(0, "Sam")).toBe("Tick at least one photo to continue.");
    expect(blockedReason(1001, "Sam")).toMatch(/at most 1000 photos/);
    expect(blockedReason(5, null)).toBe("Choose who receives them to continue.");
    expect(blockedReason(5, "Sam")).toBeNull();
    expect([limitBlocks(1000), limitBlocks(1001)]).toEqual([false, true]);
  });

  it("labels each photo's state, a held one as waiting", () => {
    expect(itemLabel({ state: "trashed", held: false })).toEqual({ label: "Moved", tone: "ok" });
    expect(itemLabel({ state: "refused", held: false })).toEqual({ label: "Failed", tone: "bad" });
    expect(itemLabel({ state: "verified", held: true })).toEqual({ label: "Waiting", tone: "warn" });
    expect(itemLabel({ state: "verified", held: false }).label).toBe("Copied and checked");
    expect(itemLabel({ state: "trash_requested", held: false }).label).toBe("Moving out of your library");
    expect(itemLabel({ state: "planned", held: false }).label).toBe("Waiting to copy");
  });

  it("counts failed photos as done in the bar but not as moved", () => {
    const counts = { planned: 1, verified: 0, trash_requested: 0, trashed: 1, refused: 2, held: 0, total: 4 };
    expect(moveProgress({ id: 1, recipient: "Sam", state: "active", started: 0, counts })).toEqual({ title: "1 of 4 moved", detail: "2 failed", percent: 75 });
    expect(moveProgress({ id: 1, recipient: "Sam", state: "finished", started: 0, counts: { ...counts, planned: 0, refused: 0, trashed: 4 } })).toEqual({ title: "Finished: 4 of 4 moved", detail: null, percent: 100 });
    expect(moveProgress({ id: 1, recipient: "Sam", state: "active", started: 0, counts: { ...counts, total: 0 } }).percent).toBeNull();
  });
});
