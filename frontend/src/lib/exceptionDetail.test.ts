import { describe, expect, it } from "vitest";
import type { ExceptionBackfillDecision, ExceptionDetail, ExceptionDecision, ExceptionRun } from "./api-types";
import { backTo, chipOf, detailFacts, metaLine, openDecision, runHint, stepLine, timelineOf, youText } from "./exceptionDetail";
import { detailAddress } from "./exceptions";
import { timeOfDay, when } from "./format";

const NOW = 1_781_524_800;
const people = [{ id: 1, name: "Avery Example" }, { id: 2, name: "Blair Example" }];
const NO_STEP = { last_step: null, outcome: null, tries: null, last_try_at: null, next_try_at: null, tick_started_at: null, step_started_at: null };

const decision = (extra: Partial<ExceptionDecision> = {}): ExceptionDecision => ({
  id: 3, receipt_id: 7, hold: "not_settled", action: "recheck", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1,
  decided_at: NOW - 720, applied_at: null, undone_at: null, can_undo: true, made_by: "person", ...extra,
});
const run = (extra: Partial<ExceptionRun> = {}): ExceptionRun => ({
  id: 9, kind: "hold", item_id: 7, state: "done", asked_by: 1, asked_at: NOW - 120, started_at: NOW - 119, finished_at: NOW - 118, step: "hold resolutions", outcome: "unchanged",
  result: "Saved decision: Immich still differs.", ...extra,
});

const checking: ExceptionDetail = {
  kind: "hold", id: 7, type: "readback", state: "on_it", person_id: 1, source: "import", export_id: 4, name: "IMG_2207.JPG", since: NOW - 720,
  wrong: "A decision was saved for this photo, and Darkroom is reading Immich's copy back to check it.",
  next: { step: "read_back", sentence: "Darkroom reads Immich's copy back in the import tick's hold steps.", due_at: null }, retried: true, actions: ["undo"],
  last_run: null, runs: [],
  hold: {
    hold: "not_settled",
    facts: { differs: ["capture_time"], immich_taken: "2026-03-03T17:22:00+00:00", intended_taken: "2026-03-03T18:22:00+00:00" },
    receipt: { id: 4812, state: "bytes_verified", upload_outcome: "created", send_attempts: 1, send_lease_until: null, bytes_verified_at: NOW - 93_540, metadata_verified_at: null, committed_at: null, updated_at: NOW - 7200 },
    decisions: [decision()], enrichment_gap: null, reads: { done: 3, of: 5 },
  },
  step: { last_step: "hold resolutions", outcome: "unchanged", tries: 3, last_try_at: NOW - 60, next_try_at: NOW + 420, tick_started_at: NOW - 300, step_started_at: NOW - 70 },
  events: [],
};
const held: ExceptionDetail = {
  ...checking, type: "unknown_offset", state: "needs_you", next: null, retried: false, actions: ["offset", "skip"], since: NOW - 3600,
  wrong: "The photo says what time it was on the clock, but not which time zone.",
  hold: { ...checking.hold!, hold: "unknown_offset", facts: { wall_clock: "2026-09-12T14:03:22", google_utc: null, place_known: false }, decisions: [], reads: null,
    receipt: { ...checking.hold!.receipt, state: "prepared", upload_outcome: null, send_attempts: 0, bytes_verified_at: null } },
  step: NO_STEP,
};

describe("the way back to the list", () => {
  it("keeps the list's filters when the detail was opened from it, and names the tab", () => {
    const from = detailAddress("hold", 7, { state: "on_it", type: "readback", person: "1", source: null }).split("?")[1];
    expect(backTo(`?${from}`, "needs_you")).toEqual({ href: "/exceptions?state=on_it&type=readback&person=1", label: "← Exceptions · Darkroom is on it" });
    expect(backTo("?state=needs_you", "on_it")).toEqual({ href: "/exceptions", label: "← Exceptions · Needs you" });
    const exported = detailAddress("hold", 7, { state: "needs_you", type: "possible_duplicate", person: null, source: null, exportId: 9 }).split("?")[1];
    expect(backTo(`?${exported}`, "needs_you").href).toBe("/exceptions?type=possible_duplicate&export=9");
  });

  it("goes to the photo's own tab when opened from elsewhere, and to Exceptions when it is finished or not known yet", () => {
    expect(backTo("", "on_it")).toEqual({ href: "/exceptions?state=on_it", label: "← Exceptions · Darkroom is on it" });
    expect(backTo("", "needs_you")).toEqual({ href: "/exceptions", label: "← Exceptions · Needs you" });
    expect(backTo("", "finished")).toEqual({ href: "/exceptions", label: "← Exceptions" });
    expect(backTo("", null)).toEqual({ href: "/exceptions", label: "← Exceptions" });
  });
});

describe("the heading", () => {
  it("says who, where from and what was chosen when, or since when", () => {
    expect(metaLine(checking, people, NOW)).toBe("Avery Example · Import · Takeout export #4 · Check again chosen 12 minutes ago");
    expect(metaLine(held, people, NOW)).toMatch(/^Avery Example · Import · Takeout export #4 · Held since today /);
    expect(openDecision(held)).toBeNull();
    expect(openDecision({ ...checking, hold: { ...checking.hold!, decisions: [decision({ state: "undone" }), decision({ id: 4, state: "applied" })] } })?.id).toBe(4);
  });

  it("chips the type in the tab's tone, and a finished photo as finished or declined", () => {
    expect(chipOf(checking)).toEqual({ tone: "neutral", label: "Checking Immich’s copy" });
    expect(chipOf(held)).toEqual({ tone: "warn", label: "Missing time zone" });
    expect(chipOf({ ...held, state: "finished", type: "declined" })).toEqual({ tone: "neutral", label: "In Immich’s trash" });
    expect(chipOf({ ...held, state: "finished", type: "not_enriched" })).toEqual({ tone: "ok", label: "Finished" });
  });
});

describe("what Darkroom does next and what the owner can do", () => {
  it("says how often it was tried, how long it waits and when it is tried next", () => {
    expect(stepLine(checking.step, NOW)).toBe(`Tried 3 times without a change, so it now waits 8 minutes before the next try (about ${timeOfDay(NOW + 420)}). The tick spent 3 minutes on earlier steps before this photo’s.`);
    expect(stepLine({ ...checking.step, tries: 1, tick_started_at: null, step_started_at: null }, NOW)).toBe(`Tried once without a change, so it now waits 8 minutes before the next try (about ${timeOfDay(NOW + 420)}).`);
    expect(stepLine({ ...checking.step, next_try_at: NOW - 1, tick_started_at: null }, NOW)).toBe("Tried 3 times without a change; it is tried again in the next tick.");
    expect(stepLine({ ...checking.step, outcome: "not_reached", tick_started_at: null }, NOW)).toBe("Not reached in the last tick: its step used its own 4 minutes first.");
    expect(stepLine({ ...checking.step, outcome: "failed", tick_started_at: null }, NOW)).toBe(`The last try failed, ${when(NOW - 60, NOW).toLowerCase()}. Next try about ${timeOfDay(NOW + 420)}.`);
    expect(stepLine({ ...checking.step, outcome: "done", next_try_at: null, tick_started_at: null }, NOW)).toBe(`Last handled ${when(NOW - 60, NOW).toLowerCase()}.`);
    expect(stepLine(NO_STEP, NOW)).toBeNull();
  });

  it("says what Run now does for the step it runs", () => {
    expect(runHint(checking)).toBe("Reads Immich’s copy back now. The result shows here when it is done.");
    expect(runHint({ ...checking, next: { step: "apply", sentence: "", due_at: null } })).toBe("Applies the decision now. The result shows here when it is done.");
    expect(runHint({ ...checking, next: { step: "send", sentence: "", due_at: null } })).toBe("Sends the photo with the decision now. The result shows here when it is done.");
    expect(runHint({ ...checking, next: null })).toBe("Runs its step now. The result shows here when it is done.");
  });

  it("says nothing is needed while Darkroom is on it, what the actions are when it needs the owner, and nothing once finished", () => {
    expect(youText(checking)).toBe("Nothing is needed now.");
    expect(youText(held)).toBe("Supply the offset, or skip.");
    expect(youText({ ...held, state: "finished", actions: [] })).toBeNull();
  });
});

describe("the details, with their codes", () => {
  it("lists the hold, its facts, the copy in Immich, the receipt, the sends, the decision, the last step and the reads left", () => {
    const facts = detailFacts(checking, people, NOW);
    expect(facts.map((fact) => [fact.label, fact.value, fact.code])).toEqual([
      ["Hold", "Metadata still differs", "not_settled"],
      ["Fields that differ", "Capture time", "capture_time"],
      ["Immich capture time", "3 Mar 2026, 17:22:00 UTC", null],
      ["Intended capture time", "3 Mar 2026, 18:22:00 UTC", null],
      ["File verified", expect.any(String), null],
      ["Copy in Immich", `Sent by Darkroom, bytes verified ${when(NOW - 93_540, NOW).toLowerCase()}`, "upload_outcome created"],
      ["Receipt", "Bytes verified", "#4812 · bytes_verified"],
      ["Sends", "1", "send_attempts 1"],
      ["Decision", `Check again, by Avery Example, ${when(NOW - 720, NOW).toLowerCase()}`, "recheck · recorded"],
      ["Last step", `Hold resolutions, ${when(NOW - 60, NOW).toLowerCase()}: unchanged`, "hold resolutions · unchanged · tries 3"],
      ["Reads left", "2 of 5, then back to Needs you", null],
    ]);
    expect(facts.find((fact) => fact.label === "Reads left")?.muted).toBe(true);
  });

  it("names Darkroom's own decision, a result, a declined copy and an enrichment gap, and leaves out what is not there", () => {
    const automatic = decision({ action: "accept", state: "applied", result: "cleared", decided_by_person_id: null, made_by: "darkroom" });
    const facts = detailFacts({
      ...checking, state: "finished", step: NO_STEP,
      hold: { ...checking.hold!, hold: "declined", facts: { kind: "trashed" }, decisions: [automatic], reads: null, enrichment_gap: { differs: ["place", "description"], recorded_at: NOW, filled_at: null },
        receipt: { ...checking.hold!.receipt, upload_outcome: "duplicate", bytes_verified_at: null } },
    }, people, NOW);
    expect(facts.map((fact) => [fact.label, fact.value, fact.code])).toEqual([
      ["Hold", "In Immich’s trash", "declined"],
      ["Copy in Immich", "Already in Immich", "upload_outcome duplicate"],
      ["Receipt", "Bytes verified", "#4812 · bytes_verified"],
      ["Sends", "1", "send_attempts 1"],
      ["Decision", `Accept as it is in Immich, by Darkroom, ${when(NOW - 720, NOW).toLowerCase()}`, "accept · applied · cleared"],
      ["Enrichment gap", "Place, description", "place, description"],
    ]);
    const skipped = detailFacts({ ...held, hold: { ...held.hold!, decisions: [decision({ action: "skip", decided_by_person_id: 9, offset_minutes: null })] } }, people, NOW);
    expect(skipped.find((fact) => fact.label === "Decision")?.value).toBe(`Skip, by a person, ${when(NOW - 720, NOW).toLowerCase()}`);
    const offset = detailFacts({ ...held, hold: { ...held.hold!, decisions: [decision({ action: "offset", offset_minutes: -300, made_by: "unknown", decided_by_person_id: null })] } }, people, NOW);
    expect(offset.find((fact) => fact.label === "Decision")?.value).toBe(`Supply the offset UTC−05:00, ${when(NOW - 720, NOW).toLowerCase()}`);
    expect(detailFacts({ ...held, hold: undefined }, people, NOW)).toEqual([]);
  });
});

describe("the timeline", () => {
  it("puts the receipt's steps, the decisions, the events, the runs and the tick's last step in order, newest last, with the next step dashed", () => {
    const detail: ExceptionDetail = {
      ...checking,
      hold: { ...checking.hold!, decisions: [decision({ id: 2, action: "offset", offset_minutes: 60, state: "undone", decided_at: NOW - 5000, undone_at: NOW - 4000, made_by: "person" }), decision()] },
      events: [
        { id: 1, time: NOW - 5000, type: "managed_hold_resolved", detail: "not_settled offset" },
        { id: 2, time: NOW - 3000, type: "managed_enrichment_gap", detail: "recorded for enrichment: place" },
        { id: 3, time: NOW - 2000, type: "something_new", detail: null },
      ],
      runs: [run({ id: 8, state: "failed", outcome: null, finished_at: NOW - 200, asked_at: NOW - 210, result: "Run now failed: Immich could not be reached.", asked_by: null }), run()],
    };
    const moments = timelineOf(detail, people, NOW);
    expect(moments.map((moment) => [moment.text, moment.code, moment.tone])).toEqual([
      ["Sent to Immich; the bytes match.", "upload created · bytes_verified", "ok"],
      ["Avery Example chose Supply the offset UTC+01:00.", "offset · not_settled", "neutral"],
      ["Undone.", "undone", "neutral"],
      ["Kept what Immich’s copy lacks, for enrichment.", "managed_enrichment_gap · recorded for enrichment: place", "neutral"],
      ["Something new.", "something_new", "neutral"],
      ["Avery Example chose Check again.", "recheck · not_settled", "neutral"],
      ["Darkroom ran it now. Run now failed: Immich could not be reached.", "run now · hold resolutions · failed", "bad"],
      ["Avery Example ran it now. Saved decision: Immich still differs.", "run now · hold resolutions · unchanged", "neutral"],
      ["Hold resolutions in the import tick: unchanged.", "hold resolutions · unchanged · tries 3", "neutral"],
      ["Darkroom reads Immich's copy back in the import tick's hold steps.", null, "next"],
    ]);
    expect(moments[0].when).toBe(when(NOW - 93_540, NOW));
    expect(moments.at(-1)?.when).toBe(`Next, about ${timeOfDay(NOW + 420)}`);
  });

  it("marks an applied decision by its result, says when a run is asked and still open, and ends with no next step unless Darkroom is on it", () => {
    const detail: ExceptionDetail = {
      ...held, state: "needs_you",
      hold: { ...held.hold!, decisions: [decision({ state: "superseded", applied_at: NOW - 100, result: "still_differs", made_by: "darkroom", decided_by_person_id: null })],
        receipt: { ...held.hold!.receipt, metadata_verified_at: NOW - 50, committed_at: NOW - 40, bytes_verified_at: NOW - 60, upload_outcome: "duplicate" } },
      runs: [run({ state: "queued", outcome: null, finished_at: null, started_at: null, asked_at: NOW - 10, result: null })],
      events: [{ id: 5, time: NOW - 5, type: "managed_hold_released", detail: "released" }, { id: 6, time: NOW - 4, type: "managed_hold_applied", detail: "cleared" }],
    };
    expect(timelineOf(detail, people, NOW).map((moment) => [moment.text, moment.tone])).toEqual([
      ["Darkroom chose Check again by itself.", "neutral"],
      ["Applied: Immich still shows different metadata.", "warn"],
      ["Found in Immich; the bytes match.", "ok"],
      ["Immich’s copy shows what Darkroom sent.", "ok"],
      ["Finished in Immich.", "ok"],
      ["Avery Example asked to run it now.", "neutral"],
      ["Released from its hold.", "neutral"],
    ]);
    expect(timelineOf({ ...checking, next: null, step: NO_STEP, hold: { ...checking.hold!, decisions: [], receipt: { ...checking.hold!.receipt, bytes_verified_at: null } } }, people, NOW)).toEqual([]);
    const due = timelineOf({ ...checking, next: { ...checking.next!, due_at: NOW + 60 }, step: NO_STEP, hold: { ...checking.hold!, decisions: [] } }, people, NOW);
    expect(due.at(-1)?.when).toBe(`Next, about ${timeOfDay(NOW + 60)}`);
    const now = timelineOf({ ...checking, step: { ...checking.step, next_try_at: NOW - 5 }, hold: { ...checking.hold!, decisions: [] } }, people, NOW);
    expect(now.at(-1)?.when).toBe("Next");
  });
});

const leftOut = (extra: Partial<ExceptionBackfillDecision> = {}): ExceptionBackfillDecision => ({
  id: 5, action: "leave_out", prior_reason: "missing", decided_by: 2, decided_at: NOW - 600, undone_at: null, undone_by: null, sha1: null, prior_sha1: null, offset_minutes: null, taken_local: null, upload_name: null, companion_id: null, companion: null, account_id: null, account: null, ...extra,
});
const backfillItem: ExceptionDetail = {
  kind: "backfill", id: 12, type: "backfill_missing", state: "needs_you", person_id: 2, source: "backfill", export_id: null, name: "IMG_5120.JPG", since: NOW - 432_000,
  wrong: "The file is not a plain file in the folder any more.", next: null, retried: false, actions: ["check_again", "leave_out"], last_run: null, runs: [],
  backfill: { outcome: "exception", reason: "missing", checked_at: NOW - 3600, listed: true, companions: [], accounts: [], decisions: [] }, step: NO_STEP, events: [],
};
const leftOutItem: ExceptionDetail = {
  ...backfillItem, type: "backfill_owner_declined", state: "finished", actions: ["undo"], since: NOW - 600,
  wrong: "You chose to leave this photo out of Immich, so Darkroom does not send it. Undo puts it back where it was.",
  backfill: { outcome: "owner_declined", reason: null, checked_at: NOW - 3600, listed: false, companions: [], accounts: [], decisions: [leftOut()] },
  events: [{ id: 7, time: NOW - 600, type: "backfill_left_out", detail: "missing" }],
};

describe("a backfill photo's detail", () => {
  it("chips a photo left out of Immich as left out, and one Immich holds as finished", () => {
    expect(chipOf(backfillItem)).toEqual({ tone: "warn", label: "File missing" });
    expect(chipOf(leftOutItem)).toEqual({ tone: "neutral", label: "Left out of Immich" });
    expect(chipOf({ ...leftOutItem, type: "backfill_mapped", actions: [] })).toEqual({ tone: "ok", label: "Finished" });
    expect(chipOf({ ...leftOutItem, type: "backfill_declined", actions: [], backfill: { ...leftOutItem.backfill!, outcome: "declined", decisions: [] } }))
      .toEqual({ tone: "neutral", label: "In Immich’s trash" });
  });

  it("says what the owner can do from the actions offered, and nothing more once it is left out", () => {
    expect(youText(backfillItem)).toBe("Check again after putting it back, or leave it out of Immich.");
    expect(youText(leftOutItem)).toBeNull();
  });

  it("lists the backfill outcome, the reason, when it was last checked and the decision, with their codes", () => {
    expect(detailFacts(backfillItem, people, NOW).map((fact) => [fact.label, fact.value, fact.code])).toEqual([
      ["Outcome", "Needs you", "exception"],
      ["Reason", "File missing", "missing"],
      ["Last checked", when(NOW - 3600, NOW).replace(/^Today/, "today"), null],
    ]);
    expect(detailFacts(leftOutItem, people, NOW).map((fact) => [fact.label, fact.value, fact.code])).toEqual([
      ["Outcome", "Left out of Immich", "owner_declined"],
      ["Last checked", when(NOW - 3600, NOW).replace(/^Today/, "today"), null],
      ["Decision", `Leave it out of Immich, by Blair Example, ${when(NOW - 600, NOW).replace(/^Today/, "today")}`, "leave_out · was missing"],
    ]);
    const undone = { ...leftOutItem, backfill: { ...leftOutItem.backfill!, outcome: "exception" as const, reason: "missing", decisions: [leftOut({ undone_at: NOW - 60, undone_by: 1 })] } };
    expect(detailFacts(undone, people, NOW).at(-1)).toEqual({ label: "Decision", value: `Leave it out of Immich, by Blair Example, ${when(NOW - 600, NOW).replace(/^Today/, "today")}, undone by Avery Example`, code: "leave_out · was missing · undone" });
  });

  it("puts each decision and its undo in the timeline once, beside the runs, newest last", () => {
    const detail: ExceptionDetail = {
      ...backfillItem,
      backfill: { ...backfillItem.backfill!, decisions: [leftOut({ undone_at: NOW - 300, undone_by: 1 })] },
      events: [{ id: 7, time: NOW - 600, type: "backfill_left_out", detail: "missing" }, { id: 8, time: NOW - 300, type: "backfill_left_out_undone", detail: "missing" }],
      runs: [run({ kind: "backfill", item_id: 12, step: "backfill", outcome: "unchanged", asked_at: NOW - 130, finished_at: NOW - 120, result: "Backfill: still needs you." })],
    };
    expect(timelineOf(detail, people, NOW).map((moment) => [moment.text, moment.code, moment.tone])).toEqual([
      ["Blair Example left it out of Immich.", "leave_out · missing", "neutral"],
      ["Avery Example undid it: back in Needs you.", "undone", "neutral"],
      ["Avery Example ran it now. Backfill: still needs you.", "run now · backfill · unchanged", "neutral"],
    ]);
    expect(timelineOf(leftOutItem, people, NOW).map((moment) => moment.text)).toEqual(["Blair Example left it out of Immich."]);
  });
});
