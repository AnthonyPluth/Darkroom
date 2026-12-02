import { describe, expect, it } from "vitest";
import { bulkResult, consequence, bulkSentence, candidateUrl, decidedLine, heading, immichLink, libraryLabel, photoUrl, settleable, sourceLine, takenLabel } from "./sameShot";

describe("takenLabel", () => {
  it("writes the wall clock and its offset as the command prints them, without converting", () => {
    expect(takenLabel("2016-03-05T02:30:00-08:00")).toBe("Taken 5 Mar 2016, 02:30 (UTC-08:00)");
    expect(takenLabel("2016-12-25T23:05:59+05:30")).toBe("Taken 25 Dec 2016, 23:05 (UTC+05:30)");
    expect(takenLabel("2016-03-05T10:30:00+00:00")).toBe("Taken 5 Mar 2016, 10:30 (UTC)");
    expect(takenLabel("2016-03-05T10:30:00Z")).toBe("Taken 5 Mar 2016, 10:30 (UTC)");
  });
  it("says when there is no usable time", () => {
    expect(takenLabel(null)).toBe("Taken at an unknown time");
    expect(takenLabel("yesterday")).toBe("Taken at an unknown time");
  });
});

describe("sentences", () => {
  it("count what is waiting and what a bulk step did", () => {
    expect(heading(2, 2)).toBe("2 photos waiting for you");
    expect(heading(1, 1)).toBe("1 photo waiting for you");
    expect(heading(100, 130)).toBe("Showing 100 of 130 photos waiting for you");
    expect(bulkSentence(1)).toMatch(/^This photo is the same photo/);
    expect(bulkSentence(1)).toMatch(/settle it in one step\.$/);
    expect(bulkSentence(3)).toMatch(/^3 of these photos are/);
    expect(bulkResult({ resolved: 2, left: 0, unavailable: 0 })).toBe("Marked 2 photos as already in Immich.");
    expect(bulkResult({ resolved: 0, left: 2, unavailable: 2 })).toBe("Marked 0 photos as already in Immich. 2 photos left for you. Immich couldn't be asked about 2 photos, so nothing changed for them; try again.");
  });
  it("say where a photo was found and what a decision did", () => {
    expect(sourceLine("import")).toBe("Found in a Takeout import.");
    expect(sourceLine("backfill")).toBe("Found while checking your older photos.");
    expect(sourceLine(null)).toBeNull();
    expect(decidedLine({ kind: "upload" })).toBe("Will be uploaded at the next run.");
    expect(decidedLine({ kind: "represented", asset: "a" })).toBe("Recorded as already in Immich.");
  });
});

describe("addresses and labels", () => {
  it("never put an asset id or a name in an address unescaped", () => {
    expect(photoUrl(4)).toBe("/api/same-shot/4/photo/thumb");
    expect(candidateUrl(4, "a/b")).toBe("/api/same-shot/4/candidates/a%2Fb/thumb");
    expect(immichLink("http://immich.test/", "a b")).toBe("http://immich.test/photos/a%20b");
    expect(immichLink(null, "a")).toBeNull();
  });
  it("say where Immich keeps a photo and whether it can stand for another", () => {
    expect(libraryLabel("external")).toBe("In an external library");
    expect(libraryLabel("offline")).toBe("Offline in Immich");
    expect(settleable({ asset_id: "a", library: "managed", kind: "IMAGE", camera: true, size: true, more_pixels: false, locked: false })).toBe(true);
    expect(settleable({ asset_id: "a", library: "external", kind: "IMAGE", camera: true, size: true, more_pixels: false, locked: false })).toBe(false);
  });
});

describe("consequence", () => {
  const open = { asset_id: "a", library: "managed" as const, kind: "IMAGE" as const, camera: true, size: true, more_pixels: false, locked: false };
  it("says the upload can be undone only until it is sent, and what it does not touch", () => {
    expect(consequence({ kind: "upload" }, [])).toMatch(/Nothing in Immich is changed, replaced or deleted.*can't be taken back out of Immich\.$/);
  });
  it("says whether an already-in-Immich decision can be undone, for the asset chosen", () => {
    expect(consequence({ kind: "represented", asset: "a" }, [open])).toMatch(/You can undo this until a Pixel copy or the backfill comes to rely on that Immich photo\.$/);
    expect(consequence({ kind: "represented", asset: "a" }, [{ ...open, locked: true }])).toMatch(/You will not be able to undo this, because Darkroom already relies on that Immich photo/);
    expect(consequence({ kind: "represented", asset: "a" }, [{ ...open, asset_id: "b", locked: true }])).toMatch(/You can undo this until/);
  });
});
