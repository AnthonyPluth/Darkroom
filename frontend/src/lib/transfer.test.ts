import { describe, expect, it } from "vitest";
import { blockedReason, confirmSentence, confirmTitle, dayLabel, foundSoFar, moveStatus, unfinishedLine, hiddenLink, itemLabel, moveLabel, moveProgress, photoCount, previewSentence, rangeText, recentLine, spanLabel, summarySentence, thumbUrl } from "./transfer";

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

  it("says how many photos the preview shows", () => {
    expect(previewSentence(24, 24)).toBe("All 24 photos");
    expect(previewSentence(50, 1234)).toBe("Showing 50 of 1234 photos");
    expect(previewSentence(1, 1)).toBe("All 1 photo");
    expect(previewSentence(0, 12)).toBe("12 photos, with no preview to show");
  });

  it("names the dates a move is limited to", () => {
    expect(rangeText("", "")).toBe("");
    expect(rangeText("2016-03-05", "")).toBe(" from 5 Mar 2016");
    expect(rangeText("", "2016-03-05")).toBe(" up to 5 Mar 2016");
    expect(rangeText("2016-03-05", "2016-03-05")).toBe(" on 5 Mar 2016");
    expect(rangeText("2016-03-05", "2016-04-05")).toBe(" from 5 Mar 2016 to 5 Apr 2016");
  });

  it("states what a transfer would do, with or without a chosen person", () => {
    expect(summarySentence(3, "Sam Example", "Example Cam", "")).toBe("All 3 photos from Example Cam would move to Sam Example, leave your library and be kept in your Immich trash.");
    expect(summarySentence(1, null, "Example Cam", " from 5 Mar 2016")).toBe("All 1 photo from Example Cam from 5 Mar 2016 would move to the person you choose, leave your library and be kept in your Immich trash.");
    expect(summarySentence(0, "Sam Example", "Example Cam", "")).toBe("There are no photos from this camera in those dates.");
  });

  it("words a move that was not finished, from its state and reason", () => {
    expect(unfinishedLine({ found: 500, recipient: "Sam Example" })).toBe("500 photos to Sam Example");
    expect(moveStatus({ state: "resolving", reason: null })).toBe("Finding photos");
    expect(moveStatus({ state: "resolving", reason: "Waiting, will try again: down" })).toBe("Waiting, will try again: down");
    expect(moveStatus({ state: "failed", reason: "Immich answered 502" })).toBe("The move stopped: Immich answered 502");
    expect(moveStatus({ state: "failed", reason: null })).toBe("The move stopped");
  });

  it("counts hidden cameras and photos found so far", () => {
    expect([1, 2].map(hiddenLink)).toEqual(["1 hidden camera", "2 hidden cameras"]);
    expect(foundSoFar(500)).toBe("500 photos found so far.");
    expect([1, 7].map(moveLabel)).toEqual(["Move the photo", "Move all 7 photos"]);
  });

  it("points a thumbnail at the session proxy, never at Immich", () => {
    expect(thumbUrl("aaaaaaaa-aaaa-4aaa-8aaa-000000000001")).toBe("/api/transfer/photos/aaaaaaaa-aaaa-4aaa-8aaa-000000000001/thumb");
    expect(thumbUrl("a/b")).toBe("/api/transfer/photos/a%2Fb/thumb");
  });
});

describe("the move", () => {
  it("words the confirmation", () => {
    expect(confirmTitle(2, "Sam Example")).toBe("Move all 2 photos to Sam Example?");
    expect(confirmTitle(1, "Sam Example")).toBe("Move the photo to Sam Example?");
    expect(confirmSentence(1, "Sam Example", "Example Cam", "")).toBe("1 photo from Example Cam moves to Sam Example, leaves your library and is kept in your Immich trash.");
    expect(confirmSentence(2, "Sam Example", "Example Cam", " on 5 Mar 2016")).toBe("All 2 photos from Example Cam on 5 Mar 2016 move to Sam Example, leave your library and are kept in your Immich trash.");
    expect(recentLine({ id: 1, recipient: "Sam Example", state: "active", started: 0, counts: { planned: 0, verified: 0, trash_requested: 0, trashed: 0, refused: 0, held: 0, total: 4 } })).toBe("4 photos to Sam Example");
  });

  it("names why the move button is off, in order", () => {
    expect(blockedReason(0, "Sam")).toBe("There are no photos from this camera in those dates.");
    expect(blockedReason(5000, null)).toBe("Choose who receives them to continue.");
    expect(blockedReason(5000, "Sam")).toBeNull();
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
