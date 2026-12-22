import { describe, expect, it } from "vitest";
import type { ExceptionRow, PersonStatus } from "./api-types";
import { bandSub, heldHeadline, heldTag, holdCount, onTheirWay, personRoute, placeOf, reasonLine, routesOf } from "./route";

const NOW = 100_000;

function person(changes: Partial<PersonStatus> = {}): PersonStatus {
  return {
    id: 1, slug: "jo-example", name: "Jo Example", indexed: 0, with_gps: 0, unknown_time: 0, index_skipped: 0,
    accounts: [{ id: 10, email: "jo.photos@example.com", session_state: "ok", session_checked: NOW - 60, schedule_end: null }],
    pixels: [{ id: 20, name: "Pixel 9a", google_account_id: 10, last_sync: NOW, syncthing: null }],
    last_import: null, unmatched: null, alerts: [], ...changes,
  };
}

function row(source: ExceptionRow["source"], type: string, count: number, since: number, personId: number | null = 1): ExceptionRow {
  return { kind: "backfill", id: null, type, state: "needs_you", person_id: personId, source, export_id: null, name: null, since, wrong: "", next: null, retried: false, actions: [], last_run: null, count, ids: [] };
}

describe("a person's route", () => {
  it("has the iPhone route with a Pixel and the Google route with an account, and none with neither", () => {
    expect(routesOf(person())).toEqual(["iphone", "google"]);
    expect(routesOf(person({ pixels: [] }))).toEqual(["google"]);
    expect(routesOf(person({ accounts: [], pixels: [] }))).toEqual([]);
    const lonely = personRoute(person({ accounts: [], pixels: [] }), [], NOW);
    expect(lonely).toEqual({ routes: [], holds: [], since: null });
  });

  it("holds at Takeout for an account that needs a sign-in when no alert says so, and once only when one does", () => {
    const needs = person({ accounts: [{ id: 10, email: "jo.photos@example.com", session_state: "needs_sign_in", session_checked: NOW - 7200, schedule_end: null }] });
    const found = personRoute(needs, [], NOW);
    expect(found.holds.map((hold) => [hold.stop, hold.reason, hold.action?.path])).toEqual([["Takeout", "jo.photos@example.com: Sign-in needed", "/browser?sign_in=10"]]);
    expect(heldTag(found.since, NOW)).toBe("Held 2 hours");
    expect(found.routes.map((route) => route.name)).toEqual(["google"]);
    const alerted = personRoute({ ...needs, alerts: [{ id: 1, kind: "wrong_account", subject: "jo", message: "Wrong.", link: null, opened: NOW - 60 }] }, [], NOW);
    expect(alerted.holds.map((hold) => [hold.reason, hold.action?.path])).toEqual([["Wrong account", "/browser"]]);
    const named = personRoute({ ...needs, alerts: [{ id: 1, kind: "wrong_account", subject: "jo.photos@example.com", message: "Wrong.", link: null, opened: NOW - 60 }] }, [], NOW);
    expect(named.holds.map((hold) => hold.action)).toEqual([{ path: "/browser?sign_in=10", label: "Open remote browser" }]);
  });

  it("puts what has no stop on the person's routes on a plate with no stop, last, and with no action when the app has none", () => {
    const found = personRoute(person({ pixels: [], alerts: [
      { id: 1, kind: "failure", subject: "jo", message: "It failed.", link: null, opened: NOW - 10 },
      { id: 2, kind: "pixel_held", subject: "jo", message: "Held.", link: null, opened: NOW - 20 },
    ] }), [row("pixel", "pixel_changed", 3, NOW - 30)], NOW);
    expect(found.holds).toHaveLength(1);
    expect(found.holds[0]).toMatchObject({ route: null, stop: null, count: 3, reason: "Immich’s copy changed, Failed, and 1 more", since: NOW - 30 });
    expect(found.holds[0].action?.label).toBe("Open Exceptions");
    const quiet = personRoute(person({ alerts: [{ id: 1, kind: "failure", subject: "jo", message: "It failed.", link: null, opened: NOW }] }), [], NOW);
    expect(quiet.holds.flatMap((hold) => hold.messages)).toEqual(["It failed."]);
    expect(quiet.holds[0].action).toBeNull();
    expect(quiet.routes.map((route) => route.reached)).toEqual([3, 3]);
  });

  it("orders the plates along the routes and ignores other people's and Darkroom's rows", () => {
    const found = personRoute(person({ alerts: [{ id: 1, kind: "export_expiring", subject: "jo", message: "Soon.", link: null, opened: NOW - 5 }] }),
      [row("import", "possible_duplicate", 2, NOW - 50), row("pixel", "pixel_changed", 1, NOW - 40), row("import", "possible_duplicate", 9, NOW, 2), { ...row("kept", "skipped", 4, NOW), state: "on_it" }], NOW);
    expect(found.holds.map((hold) => hold.stop)).toEqual(["Pixel", "Takeout", "Darkroom"]);
    expect(found.holds.map((hold) => hold.count)).toEqual([1, null, 2]);
    expect(found.routes.map((route) => [route.name, route.reached, route.stops.map((stop) => stop.state)])).toEqual([
      ["iphone", 2, ["reached", "reached", "stop", "off"]], ["google", 1, ["reached", "stop", "stop", "off"]],
    ]);
  });

  it("keeps the full message of every alert held at a stop on the plate", () => {
    const found = personRoute(person({ alerts: [
      { id: 1, kind: "export_expiring", subject: "jo", message: "The export expires soon.", link: null, opened: NOW - 5 },
      { id: 2, kind: "schedule_ending", subject: "jo", message: "The schedule ends in a week.", link: null, opened: NOW - 9 },
    ] }), [], NOW);
    expect(found.holds).toHaveLength(1);
    expect(found.holds[0].messages).toEqual(["The export expires soon.", "The schedule ends in a week."]);
  });

  it("names the alert kinds the routes know", () => {
    expect(placeOf("sign_in_needed")).toMatchObject({ route: "google", stop: "Takeout" });
    expect(placeOf("syncthing_down")).toMatchObject({ route: "iphone", stop: "Pixel" });
    expect(placeOf("failure")).toBeNull();
  });
});

describe("the Status page's words", () => {
  it("gives no all-clear under a count of held photos", () => {
    expect(bandSub(0, 0, 0)).toBe("Nothing needs you right now.");
    expect(bandSub(2, 0, 0)).toBe("2 more are on their way. Nothing needs you right now.");
    expect(bandSub(0, 0, 3)).toBe("");
    expect(bandSub(2, 0, 3)).toBe("2 more are on their way.");
    expect(bandSub(2, 1, 3)).toBe("2 more are on their way. One thing needs you.");
  });

  it("counts held photos and those on their way", () => {
    expect(heldHeadline(0)).toBe("0 photos are held");
    expect(heldHeadline(1)).toBe("1 photo is held");
    expect(heldHeadline(4321)).toBe("4,321 photos are held");
    expect(onTheirWay(0)).toBeNull();
    expect(onTheirWay(1)).toBe("1 more is on its way.");
    expect(onTheirWay(1200)).toBe("1,200 more are on their way.");
    expect(heldTag(null, NOW)).toBe("Clear");
    expect(holdCount({ count: null })).toBeNull();
    expect(holdCount({ count: 12_000 })).toBe("12,000");
  });

  it("names at most two reasons and counts the rest", () => {
    expect(reasonLine(["A"])).toBe("A");
    expect(reasonLine(["A", "B", "A"])).toBe("A, B");
    expect(reasonLine(["A", "B", "C", "D"])).toBe("A, B, and 2 more");
  });
});
