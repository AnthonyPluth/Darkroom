import { describe, expect, it } from "vitest";
import { dayLabel, photoCount, selectedIds, selectedSentence, spanLabel, summarySentence, thumbUrl, toggled } from "./transfer";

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
});
