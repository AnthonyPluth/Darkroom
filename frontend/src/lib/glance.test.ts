import { describe, expect, it } from "vitest";
import { seededStatus, transport } from "../test/server";
import { headline, importsRunning, needsLook, personLink, personNeeds, pixelsLine } from "./glance";

const [jo, sam] = seededStatus.people;
const importing = { kind: "import", id: 3, created_at: 0, part: 3, parts: 8, photos_done: 671, photos: 1240, finishing: null } as const;
const finishing = { kind: "import", id: 4, created_at: 0, part: null, parts: 2, photos_done: null, photos: null, finishing: { phase: "send_to_immich", done: 1, total: 4 } } as const;

describe("the headline", () => {
  it("counts the alerts, then the photos that need the reader", () => {
    expect(headline(4, 9)).toBe("4 things need you, and 9 photos.");
    expect(headline(1, 1)).toBe("One thing needs you, and 1 photo.");
    expect(headline(4, 0)).toBe("4 things need you.");
    expect(headline(0, 9)).toBe("9 photos need you.");
    expect(headline(0, 1)).toBe("1 photo needs you.");
    expect(headline(0, 0)).toBe("Nothing needs you right now.");
  });
});

describe("the Imports running tile", () => {
  it("counts the imports in progress and names each one's part, or that it is finishing", () => {
    expect(importsRunning([importing, finishing])).toEqual({ count: 2, line: "Part 3 of 8, and finishing" });
    expect(importsRunning([finishing])).toEqual({ count: 1, line: "Finishing" });
    expect(importsRunning([importing, { ...importing, id: 5, part: 1, parts: 2 }, finishing])).toEqual({ count: 3, line: "Part 3 of 8, part 1 of 2, and finishing" });
  });

  it("leaves out everything that is not an import, and an import with no part and not finishing", () => {
    const download = { kind: "download", id: 5, created_at: 0, part: 2, parts: 3, bytes_done: null, bytes: null } as const;
    expect(importsRunning([download, { kind: "held", released: 3 }])).toEqual({ count: 0, line: null });
    expect(importsRunning([{ ...importing, part: null }])).toEqual({ count: 1, line: null });
  });
});

describe("the Pixels needing a look", () => {
  const pixels = [transport(1, "A", "connected"), transport(2, "B", "sending", { completion: 40 }), transport(3, "C", "held", { copies: 1 }),
    transport(4, "D", "not_paired"), transport(5, "E", "not_seen", { days: 4 })];

  it("counts every Pixel whose Syncthing chip is not ok", () => {
    expect(needsLook(pixels, 1000)).toBe(3);
    expect(needsLook([], 1000)).toBe(0);
  });

  it("says how many are up to date and how many need a look on People", () => {
    expect(pixelsLine(5, 4)).toBe("1 Pixel is up to date; 4 need a look on People.");
    expect(pixelsLine(5, 1)).toBe("4 Pixels are up to date; 1 needs a look on People.");
    expect(pixelsLine(3, 0)).toBe("3 Pixels are up to date.");
    expect(pixelsLine(2, 2)).toBe("2 Pixels need a look on People.");
    expect(pixelsLine(1, 1)).toBe("1 Pixel needs a look on People.");
    expect(pixelsLine(0, 0)).toBeNull();
  });
});

describe("what a person card says needs the reader", () => {
  it("names the alerts, then the photos and the Pixels that need a look", () => {
    const renewal = { id: 9, kind: "schedule_renewal_failed", subject: "sam-example", message: "Not renewed.", link: null, opened: 1 };
    const pixels = [{ id: 30, name: "P", google_account_id: 11, last_sync: null, syncthing: transport(30, "P", "held", { copies: 1 }) },
      { id: 31, name: "Q", google_account_id: 11, last_sync: null, syncthing: transport(31, "Q", "not_paired") },
      { id: 32, name: "R", google_account_id: 11, last_sync: null, syncthing: transport(32, "R", "connected") },
      { id: 33, name: "S", google_account_id: 11, last_sync: null, syncthing: null }];
    expect(personNeeds(sam, 5, 1000)).toEqual(["Sign-in", "Check backup", "5 photos"]);
    expect(personNeeds({ ...sam, alerts: [renewal], accounts: [], pixels }, 1, 1000)).toEqual(["Renewal", "1 photo", "2 Pixels"]);
    expect(personNeeds({ ...sam, alerts: [], pixels: [pixels[0]] }, 0, 1000)).toEqual(["Sign-in", "1 Pixel"]);
  });

  it("is empty for a person nothing needs, whose Pixels are fine", () => {
    expect(personNeeds(jo, 0, 1000)).toEqual([]);
  });

  it("names a renewal to confirm once with a failed renewal, and a sign-in once with its alert", () => {
    const kinds = ["schedule_renewal_failed", "schedule_renewal_unconfirmed", "sign_in_needed"].map((kind, index) => ({ id: index, kind, subject: "x", message: "", link: null, opened: 1 }));
    expect(personNeeds({ ...sam, alerts: kinds }, 0, 1000)).toEqual(["Renewal", "Sign-in"]);
  });

  it("opens Exceptions filtered to the person when photos need them, and People otherwise", () => {
    expect(personLink(jo, 5)).toBe("/exceptions?person=1");
    expect(personLink(sam, 0)).toBe("/people");
  });
});
