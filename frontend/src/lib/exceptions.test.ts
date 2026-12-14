import { describe, expect, it } from "vitest";
import type { ExceptionRow } from "./api-types";
import { addressOf, backfillButtons, backfillLive, backfillMore, backfillSend, checkable, darkroomLine, emptyLine, filterLine, filtersOf, heading, personLabel, placeLine, sinceLine, sourceOptions, typeLabel, youLine } from "./exceptions";

const row: ExceptionRow = {
  kind: "hold", id: 1, type: "no_instant", state: "needs_you", person_id: 1, source: "import", export_id: null, name: "a.jpg", since: 0,
  wrong: "", next: null, retried: false, actions: ["capture_time", "skip"], last_run: null, count: 1, ids: [1],
};

describe("the exceptions page's words", () => {
  it("labels every type, falling back to the code in words", () => {
    expect(typeLabel("unknown_offset")).toBe("Missing time zone");
    expect(typeLabel("backfill_pending")).toBe("Waiting for Immich");
    expect(typeLabel("pixel_transferred")).toBe("Moved to another person");
    expect(typeLabel("backfill_something_new")).toBe("Something new");
  });

  it("reads the filters from the address and ignores what it doesn't know", () => {
    expect(filtersOf("?state=on_it&type=x&person=2&source=pixel&compare=4")).toEqual({ state: "on_it", type: "x", person: "2", source: "pixel", exportId: null, compare: 4 });
    expect(filtersOf("?state=bad&person=jo&source=bad&compare=-1")).toEqual({ state: "needs_you", type: null, person: null, source: null, exportId: null, compare: null });
    expect(filtersOf("?person=none").person).toBe("none");
    expect([filtersOf("?compare").compare, filtersOf("?compare=0").compare, filtersOf("").compare]).toEqual([0, null, null]);
    expect(addressOf({ state: "needs_you", type: null, person: null, source: null })).toBe("/exceptions");
  });

  it("names where a photo came from and which filters the list holds", () => {
    expect(placeLine(row)).toBe("Import");
    expect(placeLine({ ...row, source: "backfill", export_id: 9 })).toBe("Backfill · Takeout export #9");
    const people = [{ id: 1, name: "Jo Example" }];
    expect(filterLine({ type: "unknown_offset", person: "1", source: "pixel" }, people)).toBe("Missing time zone · Jo Example · Pixel");
    expect(filterLine({ type: null, person: "none", source: null }, people)).toBe("Unmatched");
    expect(filterLine({ type: null, person: null, source: null }, people)).toBe("");
  });

  it("says since when, what Darkroom does and what the owner can do", () => {
    expect(sinceLine({ ...row, kind: "backfill" }, 0)).toMatch(/^Since today /);
    expect(sinceLine(row, 86_400)).toMatch(/^Held since yesterday /);
    expect(darkroomLine(row)).toBe("Waits for you.");
    expect(darkroomLine({ ...row, state: "on_it" })).toBe("Darkroom finishes it by itself.");
    expect(youLine(row)).toBe("Supply the capture time, or skip.");
    expect(youLine({ ...row, actions: ["skip"] })).toBe("Skip.");
    expect(youLine({ ...row, actions: [] })).toBeNull();
    expect(youLine({ ...row, state: "on_it" })).toBeNull();
  });

  it("says what the owner can do with a backfill photo from the actions the server offers, and nothing else", () => {
    const missing: ExceptionRow = { ...row, kind: "backfill", type: "backfill_missing", source: "backfill", actions: ["check_again", "leave_out"] };
    expect(youLine(missing)).toBe("Check again after putting it back, or leave it out of Immich.");
    expect(youLine({ ...missing, type: "backfill_changed" })).toBe("Check again after putting the old one back, or leave it out of Immich.");
    expect(youLine({ ...missing, type: "backfill_compound_conflict", actions: ["check_again"] })).toBe("Check again.");
    expect(youLine({ ...missing, type: "backfill_name_refused", actions: ["leave_out"] })).toBe("Leave it out of Immich.");
    expect(youLine({ ...missing, actions: [] })).toBeNull();
    expect(youLine({ ...missing, actions: ["undo"] })).toBeNull();
    expect(youLine({ ...missing, state: "on_it" })).toBeNull();
    expect(backfillButtons(missing)).toEqual(["check_again", "leave_out"]);
    expect(backfillButtons({ ...missing, actions: ["leave_out", "something_new", "check_again"] })).toEqual(["check_again", "leave_out"]);
    expect(backfillButtons({ ...missing, kind: "hold", actions: ["skip"] })).toEqual([]);
    expect(backfillButtons({ ...missing, state: "on_it" })).toEqual([]);
  });

  it("puts the owner's send first, says what it does, and follows its run even where Check again is not offered", () => {
    const changed: ExceptionRow = { ...row, kind: "backfill", type: "backfill_changed", source: "backfill", actions: ["leave_out", "check_again", "send_as_is"] };
    expect(backfillButtons(changed)).toEqual(["send_as_is", "check_again", "leave_out"]);
    expect(youLine(changed)).toBe("Send the file as it is now, check again after putting the old one back, or leave it out of Immich.");
    expect(youLine({ ...changed, type: "backfill_unreadable", actions: ["capture_time", "check_again", "leave_out"] })).toBe("Supply the capture time, check again, or leave it out of Immich.");
    const named = { ...changed, type: "backfill_name_refused", actions: ["safe_name", "leave_out"] };
    expect(youLine(named)).toBe("Send it under a safe name, or leave it out of Immich.");
    expect([backfillSend(changed.actions), backfillSend(named.actions), backfillSend(["check_again", "leave_out"])]).toEqual(["send_as_is", "safe_name", null]);
    expect([checkable(named), checkable({ ...named, actions: ["leave_out"] }), checkable({ ...named, id: null }), checkable({ ...named, state: "on_it" })]).toEqual([true, false, false, false]);
  });

  it("puts the owner's Live Photo choices first, in the README's order, and follows their runs", () => {
    const conflict: ExceptionRow = { ...row, kind: "backfill", type: "backfill_compound_conflict", source: "backfill", actions: ["check_again", "new_live", "accept_parts"] };
    expect(backfillButtons(conflict)).toEqual(["accept_parts", "new_live", "check_again"]);
    expect(youLine(conflict)).toBe("Accept Immich’s parts as they are, send this pair as a new Live Photo, or check again.");
    const partial = { ...conflict, type: "backfill_live_partial", actions: ["leave_out", "half_alone"] };
    expect(youLine(partial)).toBe("Send the half that is here alone, or leave it out of Immich.");
    expect([backfillLive(conflict.actions), backfillLive(["split", "companion"]), backfillLive(["leave_out"])]).toEqual([["accept_parts", "new_live"], ["companion", "split"], []]);
    expect([checkable(partial), checkable({ ...partial, actions: ["leave_out"] }), checkable({ ...partial, state: "on_it" })]).toEqual([true, false, false]);
  });

  it("puts the owner's last backfill choices first and follows the runs that send or move copies", () => {
    const unknown: ExceptionRow = { ...row, kind: "backfill", type: "backfill_no_source_account", source: "backfill", actions: ["off_pixels", "source_account"] };
    expect(backfillButtons(unknown)).toEqual(["source_account", "off_pixels"]);
    expect(youLine(unknown)).toBe("Choose the Google account it came from, or leave it off the Pixels.");
    expect(youLine({ ...unknown, type: "backfill_pixel_refused", actions: ["check_again", "retry_pixels"] })).toBe("Retry moving the Pixel copies, or check again.");
    expect([backfillMore(unknown.actions), backfillMore(["leave_out", "send_new", "check_again"]), backfillMore(["check_again"])]).toEqual([["source_account", "off_pixels"], ["send_new"], []]);
    expect([checkable(unknown), checkable({ ...unknown, actions: ["off_pixels"] }), checkable({ ...unknown, actions: ["retry_import"] }), checkable({ ...unknown, actions: ["send_alone"] })])
      .toEqual([true, false, false, true]);
  });

  it("counts photos in the heading and says why the list is empty", () => {
    expect(heading("needs_you", 1)).toBe("1 photo needs you");
    expect(heading("on_it", 2)).toBe("2 photos in progress");
    expect(emptyLine("on_it", false)).toBe("Darkroom has nothing in progress.");
    expect(personLabel([], "9")).toBe("Unknown person");
    expect(sourceOptions({}, "kept")).toEqual([{ value: "kept", label: "Kept from Review", count: 0 }]);
  });
});
