import { describe, expect, it } from "vitest";
import { backfillProgress, downloadProgress, foundLine, gb, heldLine, importProgress, thousands, transferProgress, workCard } from "./inProgress";

const transfer = { kind: "transfer", id: 1, recipient: "Blair Example", moved: 4200, failed: 12, total: 10000 } as const;
const imported = { kind: "import", id: 3, created_at: 43_200, part: 2, parts: 5, photos_done: 1840, photos: 6200, finishing: null } as const;
const backfill = { kind: "backfill", id: 4, name: "Avery Example", done: 8700, left: 1300, exceptions: 4 } as const;
const download = { kind: "download", id: 5, created_at: 43_200, part: 3, parts: 7, bytes_done: 11_200_000_000, bytes: 26_000_000_000 } as const;

describe("the In progress section's numbers", () => {
  it("writes 1,000 and more with a thousands separator and smaller numbers as they are", () => {
    expect([thousands(0), thousands(999), thousands(1000), thousands(10004), thousands(1_234_567)]).toEqual(["0", "999", "1,000", "10,004", "1,234,567"]);
  });

  it("writes gigabytes with one decimal", () => {
    expect([gb(11_200_000_000), gb(26_000_000_000), gb(0), gb(1_234_500_000_000)]).toEqual(["11.2", "26.0", "0.0", "1,234.5"]);
  });
});

describe("the In progress cards' wording", () => {
  it("counts a transfer's moved photos, with the failed ones as detail only when there are some", () => {
    expect(transferProgress(transfer)).toEqual({ title: "4,200 of 10,000 moved", detail: "12 failed", percent: 42 });
    expect(transferProgress({ ...transfer, moved: 1, failed: 0, total: 1 })).toEqual({ title: "1 of 1 moved", detail: null, percent: 100 });
    expect(transferProgress({ ...transfer, moved: 0, failed: 0, total: 0 }).percent).toBeNull();
  });

  it("says how many photos a move has found and how many held photos were released", () => {
    expect(foundLine({ kind: "finding", id: 2, recipient: "Casey Example", found: 3500, reason: null })).toBe("3,500 found so far");
    expect(heldLine({ kind: "held", released: 1 })).toBe("1 released, not yet in Immich");
    expect(heldLine({ kind: "held", released: 1200 })).toBe("1,200 released, not yet in Immich");
  });

  it("names the part being imported with its photos, in the singular for one, and leaves the detail out when the photos are not counted yet", () => {
    expect(importProgress(imported)).toEqual({ title: "Part 2 of 5", detail: "1,840 of 6,200 photos", percent: 29 });
    expect(importProgress({ ...imported, photos_done: 0, photos: 1 })?.detail).toBe("0 of 1 photo");
    expect(importProgress({ ...imported, photos_done: null, photos: null })).toEqual({ title: "Part 2 of 5", detail: null, percent: null });
    expect(importProgress({ ...imported, part: null, finishing: { phase: "count", done: null, total: null } })).toEqual({ title: "Finishing: Counting the results", detail: null, percent: null });
  });

  it("counts a backfill's done of done and left, then what is left, and leaves its exceptions to Exceptions", () => {
    expect(backfillProgress(backfill)).toEqual({ title: "8,700 of 10,000 done", detail: "1,300 left", percent: 87 });
    expect(backfillProgress({ ...backfill, exceptions: 0 })).toEqual(backfillProgress(backfill));
    expect(backfillProgress({ ...backfill, done: 1, left: 16, exceptions: 3 })).toEqual({ title: "1 of 17 done", detail: "16 left", percent: 5 });
  });

  it("names the part being downloaded with the gigabytes, and leaves them out when the server has no sizes", () => {
    expect(downloadProgress(download)).toEqual({ title: "Part 3 of 7", detail: "11.2 of 26.0 GB", percent: 43 });
    expect(downloadProgress({ ...download, bytes_done: null, bytes: null })).toEqual({ title: "Part 3 of 7", detail: null, percent: null });
  });

  it("gives each kind its heading and link, and only a waiting move a reason", () => {
    const finding = { kind: "finding", id: 2, recipient: "Casey Example", found: 0, reason: "Waiting, will try again: Immich could not be reached" } as const;
    expect(workCard(finding)).toMatchObject({ heading: "Finding photos for a move to Casey Example", line: "0 found so far", progress: null, reason: finding.reason,
      link: { path: "/transfer", label: "Open Move photos" } });
    expect(workCard({ ...finding, reason: null }).reason).toBeNull();
    expect(workCard(transfer)).toMatchObject({ heading: "Moving photos to Blair Example", line: null, reason: null, link: { path: "/transfer" } });
    expect(workCard(imported)).toMatchObject({ heading: "Import of the export of 1 Jan 1970", link: { path: "/exports", label: "Open Exports" } });
    expect(workCard(backfill)).toMatchObject({ heading: "Backfill to Immich for Avery Example", link: { path: "/people", label: "Open People" } });
    expect(workCard({ kind: "held", released: 3 })).toMatchObject({ heading: "Held photos waiting to upload", progress: null, link: { path: "/exceptions?state=on_it", label: "Open Exceptions" } });
    expect(workCard(download)).toMatchObject({ heading: "Downloading the export of 1 Jan 1970", link: { path: "/exports", label: "Open Exports" } });
  });
});
