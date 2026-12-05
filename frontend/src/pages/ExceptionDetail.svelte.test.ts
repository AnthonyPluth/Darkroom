// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExceptionDecision, ExceptionDetail as Detail, ExceptionRun } from "$lib/api-types";
import { timeOfDay } from "$lib/format";
import { router } from "$lib/nav.svelte";
import { pending } from "$lib/pending.svelte";
import { polling } from "$lib/runs.svelte";
import { jo, reply, sam, serve } from "../test/server";
import ExceptionDetail from "./ExceptionDetail.svelte";

const NOW = 1_781_524_800;

const decision = (extra: Partial<ExceptionDecision> = {}): ExceptionDecision => ({
  id: 3, receipt_id: 7, hold: "not_settled", action: "recheck", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: jo.id,
  decided_at: NOW - 720, applied_at: null, undone_at: null, can_undo: true, made_by: "person", ...extra,
});
const run = (extra: Partial<ExceptionRun> = {}): ExceptionRun => ({
  id: 50, kind: "hold", item_id: 7, state: "queued", asked_by: jo.id, asked_at: NOW, started_at: null, finished_at: null, step: null, outcome: null, result: null, ...extra,
});

const checking: Detail = {
  kind: "hold", id: 7, type: "readback", state: "on_it", person_id: jo.id, source: "import", export_id: 4, name: "IMG_2207.JPG", since: NOW - 720,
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
const held: Detail = {
  ...checking, type: "unknown_offset", state: "needs_you", next: null, retried: false, actions: ["offset", "skip"], since: NOW - 3600,
  wrong: "The photo says what time it was on the clock, but not which time zone.",
  hold: { ...checking.hold!, hold: "unknown_offset", facts: { wall_clock: "2026-09-12T14:03:22", google_utc: null, place_known: false }, decisions: [], reads: null,
    receipt: { ...checking.hold!.receipt, state: "prepared", upload_outcome: null, send_attempts: 0, bytes_verified_at: null } },
  step: { last_step: null, outcome: null, tries: null, last_try_at: null, next_try_at: null, tick_started_at: null, step_started_at: null },
};
const skipped: Detail = {
  ...held, type: "skipped", state: "on_it", actions: ["undo"], wrong: "You skipped this photo, so Darkroom keeps its copy and doesn't send it to Immich.",
  next: { step: "kept", sentence: "Nothing until you undo the skip: Darkroom keeps the copy as it is.", due_at: null },
  hold: { ...held.hold!, decisions: [decision({ hold: "unknown_offset", action: "skip", decided_at: NOW - 60 })] },
};

function show(routes: Record<string, unknown> = {}, at = "/exceptions/hold/7?state=on_it") {
  history.replaceState(null, "", at);
  router.sync();
  const server = serve({ "GET /api/exceptions/hold/7": checking, "GET /api/people": { people: [jo, sam] }, "GET /api/review?status=pending": { reviews: [], pending: 0, before: 0 }, ...routes });
  vi.stubGlobal("fetch", server.mock);
  return { ...server, ...render(ExceptionDetail) };
}

beforeEach(() => {
  polling.ms = 1;
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(NOW * 1000));
  pending.count = 0;
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  history.replaceState(null, "", "/");
  router.sync();
});

describe("a photo's detail", () => {
  it("shows the photo, what is wrong, what Darkroom does next and what the owner can do, its details with their codes and its timeline", async () => {
    show();
    expect(screen.getByRole("status")).toHaveTextContent("Loading...");
    expect(await screen.findByRole("heading", { level: 1, name: "IMG_2207.JPG" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions · Darkroom is on it" })).toHaveAttribute("href", "/exceptions?state=on_it");
    expect(screen.getByText("Checking Immich’s copy")).toBeInTheDocument();
    expect(screen.getByText("Jo Example · Import · Takeout export #4 · Check again chosen 12 minutes ago")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "IMG_2207.JPG" })).toHaveAttribute("src", "/api/exceptions/hold/7/thumb");

    const wrong = screen.getByRole("region", { name: "What is wrong" });
    expect(within(wrong).getByText(checking.wrong)).toBeInTheDocument();
    expect(within(wrong).getByText("What Darkroom does next, by itself")).toBeInTheDocument();
    expect(within(wrong).getByText(checking.next!.sentence)).toBeInTheDocument();
    expect(within(wrong).getByText(/^Tried 3 times without a change, so it now waits 8 minutes/)).toBeInTheDocument();
    expect(within(wrong).getByRole("button", { name: "Run now" })).toBeEnabled();
    expect(within(wrong).getByText("Reads Immich’s copy back now. The result shows here when it is done.")).toBeInTheDocument();
    expect(within(wrong).getByText("What you can do")).toBeInTheDocument();
    expect(within(wrong).getByText("Nothing is needed now.")).toBeInTheDocument();
    expect(within(wrong).getByRole("button", { name: "Undo Check again" })).toBeInTheDocument();

    const details = screen.getByRole("region", { name: "Details" });
    expect(within(details).getByText("Metadata still differs")).toBeInTheDocument();
    expect(within(details).getByText("not_settled")).toBeInTheDocument();
    expect(within(details).getByText("#4812 · bytes_verified")).toBeInTheDocument();
    expect(within(details).getByText("2 of 5, then back to Needs you")).toBeInTheDocument();

    const timeline = screen.getByRole("region", { name: "Timeline" });
    expect(within(timeline).getByText("Newest last")).toBeInTheDocument();
    const entries = within(timeline).getAllByRole("listitem");
    expect(entries.map((entry) => entry.querySelector("span:nth-child(2)")?.textContent)).toEqual([
      "Sent to Immich; the bytes match.", "Jo Example chose Check again.", "Hold resolutions in the import tick: unchanged.", checking.next!.sentence,
    ]);
    expect(within(entries.at(-1)!).getByText(`Next, about ${timeOfDay(NOW + 420)}`)).toBeInTheDocument();
    expect(entries.at(-1)!.querySelector("[data-tone]")).toHaveAttribute("data-tone", "next");
  });

  it("runs the photo's step now, polls the run until it ends, shows the result there and reads the photo again", async () => {
    const server = show({
      "POST /api/exceptions/hold/7/run": reply(202, { run: run() }),
      "GET /api/exceptions/runs/50": (() => {
        let asked = 0;
        return () => ({ run: asked++ === 0 ? run({ state: "running", result: "Waiting for the import tick to finish with this photo." })
          : run({ state: "done", outcome: "unchanged", finished_at: NOW, step: "hold resolutions", result: "Saved decision: Immich still differs." }) });
      })(),
    });
    const button = await screen.findByRole("button", { name: "Run now" });
    await userEvent.click(button);
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Saved decision: Immich still differs.`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/hold/7/run")).toHaveLength(1);
    expect(server.sent("GET /api/exceptions/runs/50")).toHaveLength(2);
    await waitFor(() => expect(server.sent("GET /api/exceptions/hold/7")).toHaveLength(2));
    expect(screen.getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("keeps the button off and shows the waiting line while the run waits, follows a run already open when the page opens, and shows a failure", async () => {
    let finish = false;
    show({
      "GET /api/exceptions/hold/7": { ...checking, last_run: run({ state: "running", result: "Waiting for the import tick to finish with this photo." }) },
      "GET /api/exceptions/runs/50": () => ({ run: finish ? run({ state: "failed", outcome: "failed", finished_at: NOW, result: "The run stopped with an error." }) : run({ state: "running", result: "Waiting for the import tick to finish with this photo." }) }),
    });
    expect(await screen.findByText("Waiting for the import tick to finish with this photo.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run now" })).toBeDisabled();
    finish = true;
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: The run stopped with an error.`)).toHaveAttribute("data-failed", "true");
    await waitFor(() => expect(screen.getByRole("button", { name: "Run now" })).toBeEnabled());
  });

  it("says why a run could not be asked for and gives the button back", async () => {
    show({ "POST /api/exceptions/hold/7/run": reply(409, { error: "Darkroom has no step to run now for this kind of photo." }) });
    await userEvent.click(await screen.findByRole("button", { name: "Run now" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Darkroom has no step to run now for this kind of photo.");
    expect(screen.getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("offers the hold's actions under What you can do when it needs the owner, and no Run now", async () => {
    show({ "GET /api/exceptions/hold/7": held }, "/exceptions/hold/7?state=needs_you&type=unknown_offset");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(screen.getByRole("link", { name: "← Exceptions · Needs you" })).toHaveAttribute("href", "/exceptions?type=unknown_offset");
    expect(screen.getByText("Missing time zone", { selector: "span" })).toBeInTheDocument();
    expect(within(wrong).getByText("Waits for you. It never guesses a time zone.")).toBeInTheDocument();
    expect(within(wrong).getByText("Supply the offset, or skip.")).toBeInTheDocument();
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Supply the offset", "Skip"]);
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Nothing recorded yet.")).toBeInTheDocument();
  });

  it("skips a held photo, then shows it skipped with its Undo, and Undo puts it back under Needs you", async () => {
    let current: Detail = held;
    const server = show({
      "GET /api/exceptions/hold/7": () => current,
      "POST /api/holds/7/resolve": () => {
        current = skipped;
        return { resolution: decision({ hold: "unknown_offset", action: "skip", decided_at: NOW - 60 }) };
      },
      "POST /api/holds/7/undo": () => {
        current = held;
        return {};
      },
    }, "/exceptions/hold/7");
    await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("button", { name: "Undo Skip" })).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
    expect(screen.getByText(skipped.wrong)).toBeInTheDocument();
    expect(screen.getByText(skipped.next!.sentence, { selector: "p" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Run now" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions · Darkroom is on it" })).toHaveAttribute("href", "/exceptions?state=on_it");
    expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "skip" });
    await userEvent.click(screen.getByRole("button", { name: "Undo Skip" }));
    expect(await screen.findByRole("button", { name: "Supply the offset" })).toBeInTheDocument();
    expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "← Exceptions · Needs you" })).toHaveAttribute("href", "/exceptions");
  });

  it("shows a finished photo's outcome with no next step and nothing to do", async () => {
    show({ "GET /api/exceptions/hold/7": { ...held, state: "finished", type: "declined", actions: [], hold: { ...held.hold!, hold: "declined", facts: { kind: "trashed" } } } }, "/exceptions/hold/7");
    expect(await screen.findByText("In Immich’s trash", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions" })).toHaveAttribute("href", "/exceptions");
    expect(screen.queryByText("What Darkroom does next, by itself")).not.toBeInTheDocument();
    expect(screen.queryByText("What you can do")).not.toBeInTheDocument();
  });

  it("says when there is no such photo, and offers to try again when it can't be read", async () => {
    show({ "GET /api/exceptions/hold/7": reply(404, { error: "no such exception" }) });
    expect(await screen.findByRole("heading", { level: 1, name: "Photo not found" })).toBeInTheDocument();
    expect(screen.getByText("There is no photo at this address.")).toBeInTheDocument();
    cleanup();
    vi.unstubAllGlobals();
    let fail = true;
    const server = show({ "GET /api/exceptions/hold/7": () => (fail ? reply(500, { error: "boom" }) : checking) });
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    fail = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { level: 1, name: "IMG_2207.JPG" })).toBeInTheDocument();
    expect(server.sent("GET /api/exceptions/hold/7")).toHaveLength(2);
  });

  it("never lets an older answer replace a newer one when another photo is opened", async () => {
    const other: Detail = { ...checking, id: 8, name: "IMG_3000.JPG" };
    let release: () => void = () => {};
    const late = new Promise<void>((done) => (release = done));
    const server = serve({ "GET /api/exceptions/hold/7": checking, "GET /api/exceptions/hold/8": other, "GET /api/people": { people: [jo, sam] } });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url === "/api/exceptions/hold/7" ? late.then(() => server.mock(url, init)) : server.mock(url, init)));
    history.replaceState(null, "", "/exceptions/hold/7");
    router.sync();
    render(ExceptionDetail);
    router.go("/exceptions/hold/8");
    expect(await screen.findByRole("heading", { level: 1, name: "IMG_3000.JPG" })).toBeInTheDocument();
    release();
    await new Promise((done) => setTimeout(done, 20));
    expect(screen.getByRole("heading", { level: 1, name: "IMG_3000.JPG" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "IMG_3000.JPG" })).toHaveAttribute("src", "/api/exceptions/hold/8/thumb");
  });
});

const missingItem: Detail = {
  kind: "backfill", id: 12, type: "backfill_missing", state: "needs_you", person_id: sam.id, source: "backfill", export_id: null, name: "IMG_5120.JPG", since: NOW - 3600,
  wrong: "The file is not a plain file in the folder any more.", next: null, retried: false, actions: ["check_again", "leave_out"], last_run: null, runs: [],
  backfill: { outcome: "exception", reason: "missing", checked_at: NOW - 600, listed: true, companions: [], accounts: [], decisions: [] },
  step: { last_step: null, outcome: null, tries: null, last_try_at: null, next_try_at: null, tick_started_at: null, step_started_at: null }, events: [],
};
const leftOutItem: Detail = {
  ...missingItem, type: "backfill_owner_declined", state: "finished", actions: ["undo"], since: NOW - 60,
  wrong: "You chose to leave this photo out of Immich, so Darkroom does not send it. Undo puts it back where it was.",
  backfill: { outcome: "owner_declined", reason: null, checked_at: NOW - 600, listed: false, companions: [], accounts: [],
    decisions: [{ id: 1, action: "leave_out", prior_reason: "missing", decided_by: jo.id, decided_at: NOW - 60, undone_at: null, undone_by: null, sha1: null, prior_sha1: null, offset_minutes: null, taken_local: null, upload_name: null, companion_id: null, companion: null, account_id: null, account: null }] },
  events: [{ id: 9, time: NOW - 60, type: "backfill_left_out", detail: "missing" }],
};
const backfillRun = (extra: Partial<ExceptionRun> = {}): ExceptionRun => run({ id: 70, kind: "backfill", item_id: 12, ...extra });

describe("a backfill photo's detail", () => {
  it("shows its backfill facts with their codes, says what the owner can do and offers Check again and Leave it out of Immich", async () => {
    show({ "GET /api/exceptions/backfill/12": missingItem }, "/exceptions/backfill/12?state=needs_you");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(screen.getByRole("heading", { level: 1, name: "IMG_5120.JPG" })).toBeInTheDocument();
    expect(screen.getByText("File missing", { selector: "span" })).toBeInTheDocument();
    expect(within(wrong).getByText("Does not try it again by itself: backfill runs skip it until you choose.")).toBeInTheDocument();
    expect(within(wrong).getByText("Check again after putting it back, or leave it out of Immich.")).toBeInTheDocument();
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Check again", "Leave it out of Immich"]);
    const details = screen.getByRole("region", { name: "Details" });
    expect(within(details).getByText("Needs you")).toBeInTheDocument();
    expect(within(details).getByText("exception")).toBeInTheDocument();
    expect(within(details).getByText("missing")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "IMG_5120.JPG" })).toHaveAttribute("src", "/api/exceptions/backfill/12/thumb");
  });

  it("checks it again now, shows the result there, and reads the photo again", async () => {
    let current = missingItem;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/run": () => {
        current = { ...missingItem, type: "backfill_mapped", state: "finished", actions: [], wrong: "Immich holds this photo now, so it needs nothing more.",
          backfill: { ...missingItem.backfill!, outcome: "mapped", reason: null } };
        return reply(202, { run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Check again" }));
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Backfill: Immich holds it now.`)).toBeInTheDocument();
    expect(await screen.findByText("Finished")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Leave it out of Immich" })).not.toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/run")).toHaveLength(1);
  });

  it("leaves it out of Immich, then shows it left out with its Undo and timeline, and Undo puts it back under Needs you", async () => {
    let current: Detail = missingItem;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/leave-out": () => {
        current = leftOutItem;
        return { exception: leftOutItem };
      },
      "POST /api/exceptions/backfill/12/undo": () => {
        current = missingItem;
        return { exception: missingItem };
      },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Leave it out of Immich" }));
    expect(await screen.findByRole("button", { name: "Undo Leave it out of Immich" })).toBeInTheDocument();
    expect(screen.getByText("Left out of Immich", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText(leftOutItem.wrong)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Check again" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example left it out of Immich.")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Details" })).getByText("leave_out · was missing")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions" })).toHaveAttribute("href", "/exceptions");
    await userEvent.click(screen.getByRole("button", { name: "Undo Leave it out of Immich" }));
    expect(await screen.findByRole("button", { name: "Leave it out of Immich" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions · Needs you" })).toHaveAttribute("href", "/exceptions");
    expect(server.sent("POST /api/exceptions/backfill/12/leave-out")).toHaveLength(1);
    expect(server.sent("POST /api/exceptions/backfill/12/undo")).toHaveLength(1);
  });

  it("reaches a photo left out of Immich at its address, with Undo, though no tab lists it", async () => {
    const earlier = backfillRun({ state: "done", step: "backfill", outcome: "unchanged", finished_at: NOW - 120, result: "Backfill: still needs you." });
    show({ "GET /api/exceptions/backfill/12": { ...leftOutItem, last_run: earlier, runs: [earlier] } }, "/exceptions/backfill/12");
    expect(await screen.findByRole("button", { name: "Undo Leave it out of Immich" })).toBeInTheDocument();
    expect(screen.queryByText("What Darkroom does next, by itself")).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "What is wrong" })).queryByRole("status")).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example ran it now. Backfill: still needs you.")).toBeInTheDocument();
  });

  it("shows the server's refusal and keeps the button", async () => {
    const refusal = "This photo may already be in Immich, so it can't be left out.";
    show({ "GET /api/exceptions/backfill/12": missingItem, "POST /api/exceptions/backfill/12/leave-out": reply(409, { error: refusal }) }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Leave it out of Immich" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(`${refusal} Reload the page to see where it is now.`);
    expect(screen.getByRole("button", { name: "Leave it out of Immich" })).toBeEnabled();
  });
});

const changedItem: Detail = {
  ...missingItem, type: "backfill_changed", wrong: "The file in Blair's folder no longer has the bytes Darkroom recorded, so it was not sent to Immich.",
  actions: ["send_as_is", "check_again", "leave_out"], backfill: { ...missingItem.backfill!, reason: "changed" },
};
const ownerDecision = (extra: Partial<NonNullable<Detail["backfill"]>["decisions"][number]>) => ({
  id: 2, action: "send_as_is" as const, prior_reason: "changed", decided_by: jo.id, decided_at: NOW - 30, undone_at: null, undone_by: null, sha1: null, prior_sha1: null,
  offset_minutes: null, taken_local: null, upload_name: null, companion_id: null, companion: null, account_id: null, account: null, ...extra,
});

describe("a backfill photo the owner sends, from its detail", () => {
  it("offers Send it as it is now first and says what it does", async () => {
    show({ "GET /api/exceptions/backfill/12": changedItem }, "/exceptions/backfill/12?state=needs_you");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(screen.getByText("File changed on disk", { selector: "span" })).toBeInTheDocument();
    expect(within(wrong).getByText("Does not try it again by itself: backfill runs skip it until you choose.")).toBeInTheDocument();
    expect(within(wrong).getByText("Send the file as it is now, check again after putting the old one back, or leave it out of Immich.")).toBeInTheDocument();
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Send it as it is now", "Check again", "Leave it out of Immich"]);
  });

  it("sends it as it is now, follows its run, and shows the new checksum and the decision in the timeline", async () => {
    let current = changedItem;
    const sent: Detail = { ...changedItem, backfill: { ...changedItem.backfill!, decisions: [ownerDecision({ sha1: "b".repeat(40), prior_sha1: "a".repeat(40) })] },
      events: [{ id: 9, time: NOW - 30, type: "backfill_send_as_is", detail: "fixed" }] };
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/send-as-is": () => {
        current = { ...sent, type: "backfill_mapped", state: "finished", actions: [], backfill: { ...sent.backfill!, outcome: "mapped", reason: null } };
        return reply(202, { exception: sent, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Send it as it is now" }));
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Backfill: Immich holds it now.`)).toBeInTheDocument();
    expect(await screen.findByText("Finished")).toBeInTheDocument();
    const timeline = within(screen.getByRole("region", { name: "Timeline" }));
    expect(timeline.getByText("Jo Example chose to send the file as it is now.")).toBeInTheDocument();
    expect(timeline.queryByText(/Backfill send as is/)).not.toBeInTheDocument();
    const details = within(screen.getByRole("region", { name: "Details" }));
    expect(details.getByText("b".repeat(40))).toBeInTheDocument();
    expect(details.getByText(`was ${"a".repeat(40)}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/send-as-is")).toHaveLength(1);
    expect(server.sent("POST /api/exceptions/backfill/12/run")).toHaveLength(0);
  });

  it("supplies the capture time and shows what it sent", async () => {
    const unreadable: Detail = { ...changedItem, type: "backfill_unreadable", actions: ["capture_time", "check_again", "leave_out"], backfill: { ...changedItem.backfill!, reason: "unreadable" } };
    const decided: Detail = { ...unreadable, backfill: { ...unreadable.backfill!, decisions: [ownerDecision({ action: "capture_time", prior_reason: "unreadable", offset_minutes: 120,
      taken_local: "2019-09-04T08:30:15" })] } };
    let current = unreadable;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/capture-time": () => {
        current = decided;
        return reply(202, { exception: decided, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "unchanged", started_at: NOW, finished_at: NOW, result: "Backfill: still needs you." }) },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Supply the capture time" }));
    await fireEvent.input(screen.getByLabelText("Date"), { target: { value: "2019-09-04" } });
    await fireEvent.input(screen.getByLabelText("Local time"), { target: { value: "08:30:15" } });
    await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
    await userEvent.clear(screen.getByLabelText("Hours"));
    await userEvent.type(screen.getByLabelText("Hours"), "2");
    await userEvent.click(screen.getByRole("button", { name: "Send with this time" }));
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Backfill: still needs you.`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/capture-time").map((request) => request.body)).toEqual([{ offset_minutes: 120, taken_local: "2019-09-04T08:30:15" }]);
    expect(within(screen.getByRole("region", { name: "Details" })).getByText("2019-09-04 08:30:15 UTC+02:00")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example supplied the capture time.")).toBeInTheDocument();
  });

  it("sends under a safe name and shows the name it sent, or the server's refusal", async () => {
    const refused: Detail = { ...changedItem, type: "backfill_name_refused", actions: ["safe_name", "leave_out"], backfill: { ...changedItem.backfill!, reason: "name_refused" } };
    const decided: Detail = { ...refused, backfill: { ...refused.backfill!, decisions: [ownerDecision({ action: "safe_name", prior_reason: "name_refused", upload_name: "IMG_5120.JPG" })] } };
    show({ "GET /api/exceptions/backfill/12": refused, "POST /api/exceptions/backfill/12/safe-name": reply(422, { error: "Not now." }) }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Send under a safe name" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not now.");
    cleanup();
    let current = refused;
    show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/safe-name": () => {
        current = decided;
        return reply(202, { exception: decided, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "running", result: "Waiting for this person's backfill batch to finish." }) },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Send under a safe name" }));
    expect(await screen.findByText("the file keeps its name")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example chose to send it under a safe name.")).toBeInTheDocument();
    expect(await screen.findAllByText("Waiting for this person's backfill batch to finish.")).not.toHaveLength(0);
    expect(screen.getByRole("button", { name: "Send under a safe name" })).toBeDisabled();
  });
});

describe("a backfill Live Photo the owner chooses for, from its detail", () => {
  const unclear: Detail = {
    ...changedItem, type: "backfill_live_ambiguous", actions: ["companion", "split", "check_again"],
    backfill: { ...changedItem.backfill!, reason: "live_ambiguous", companions: [{ id: 13, name: "IMG_5120.MOV" }, { id: 14, name: "IMG_5120.MP4" }] },
  };

  it("offers Choose the companion first and lists the candidates from the same folder", async () => {
    show({ "GET /api/exceptions/backfill/12": unclear }, "/exceptions/backfill/12?state=needs_you");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(within(wrong).getByText("Choose its companion, send the still and the video as separate items, or check again.")).toBeInTheDocument();
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Choose the companion", "Send the still and the video as separate items", "Check again"]);
    await userEvent.click(within(wrong).getByRole("button", { name: "Choose the companion" }));
    const form = within(wrong).getByRole("group", { name: "Choose the companion" });
    expect(within(form).getAllByRole("radio")).toHaveLength(2);
    expect(within(form).getByRole("radio", { name: "IMG_5120.MOV" })).toHaveFocus();
  });

  it("sends the chosen companion, follows its run, and shows the pairing in the details and the timeline", async () => {
    const decided: Detail = { ...unclear, actions: ["check_again"], backfill: { ...unclear.backfill!, decisions: [ownerDecision({ action: "companion", prior_reason: "live_ambiguous",
      companion_id: 14, companion: "IMG_5120.MP4" })] }, events: [{ id: 9, time: NOW - 30, type: "backfill_companion", detail: "fixed" }] };
    let current = unclear;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/companion": () => {
        current = decided;
        return reply(202, { exception: decided, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Choose the companion" }));
    await userEvent.click(screen.getByRole("radio", { name: "IMG_5120.MP4" }));
    await userEvent.click(screen.getByRole("button", { name: "Send as one Live Photo" }));
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Backfill: Immich holds it now.`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/companion").map((request) => request.body)).toEqual([{ companion_id: 14 }]);
    const details = within(screen.getByRole("region", { name: "Details" }));
    expect(details.getByText("Paired with")).toBeInTheDocument();
    expect(details.getByText("IMG_5120.MP4")).toBeInTheDocument();
    const timeline = within(screen.getByRole("region", { name: "Timeline" }));
    expect(timeline.getByText("Jo Example chose its companion.")).toBeInTheDocument();
    expect(timeline.queryByText(/Backfill companion/)).not.toBeInTheDocument();
  });

  it("accepts Immich's parts and says so in the timeline", async () => {
    const conflict: Detail = { ...changedItem, type: "backfill_compound_conflict", actions: ["accept_parts", "new_live", "check_again"], backfill: { ...changedItem.backfill!, reason: "compound_conflict" } };
    const decided: Detail = { ...conflict, actions: ["check_again"], backfill: { ...conflict.backfill!, decisions: [ownerDecision({ action: "accept_parts", prior_reason: "compound_conflict" })] },
      events: [{ id: 9, time: NOW - 30, type: "backfill_accept_parts", detail: "fixed" }] };
    let current = conflict;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/accept-parts": () => {
        current = decided;
        return reply(202, { exception: decided, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    }, "/exceptions/backfill/12");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Accept Immich’s parts as they are", "Send this pair as a new Live Photo", "Check again"]);
    await userEvent.click(within(wrong).getByRole("button", { name: "Accept Immich’s parts as they are" }));
    expect(await screen.findByText(`Ran now at ${timeOfDay(NOW)}: Backfill: Immich holds it now.`)).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example accepted Immich’s parts as they are.")).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/accept-parts")).toHaveLength(1);
  });
});

describe("a backfill photo's last choices, from its detail", () => {
  const unknown: Detail = { ...changedItem, type: "backfill_no_source_account", actions: ["source_account", "off_pixels"],
    backfill: { ...changedItem.backfill!, outcome: "mapped", reason: "no_source_account", accounts: [{ id: 2, email: "work@x.test" }] } };

  it("chooses the Google account, follows its run, and shows the account in the details and the timeline", async () => {
    const decided: Detail = { ...unknown, type: "backfill_mapped", state: "finished", actions: [], backfill: { ...unknown.backfill!, reason: null, accounts: [],
      decisions: [ownerDecision({ action: "source_account", prior_reason: "no_source_account", account_id: 2, account: "work@x.test" })] },
      events: [{ id: 9, time: NOW - 30, type: "backfill_source_account", detail: "fixed" }] };
    let current = unknown;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/source-account": () => {
        current = decided;
        return reply(202, { exception: decided, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    }, "/exceptions/backfill/12");
    const wrong = await screen.findByRole("region", { name: "What is wrong" });
    expect(within(wrong).getAllByRole("button").map((button) => button.textContent)).toEqual(["Choose the Google account", "Leave it off the Pixels"]);
    await userEvent.click(within(wrong).getByRole("button", { name: "Choose the Google account" }));
    await userEvent.click(screen.getByRole("radio", { name: "work@x.test" }));
    await userEvent.click(screen.getByRole("button", { name: "Use this account" }));
    await waitFor(() => expect(server.sent("POST /api/exceptions/backfill/12/source-account").map((request) => request.body)).toEqual([{ account_id: 2 }]));
    const details = within(await screen.findByRole("region", { name: "Details" }));
    expect(await details.findByText("Google account")).toBeInTheDocument();
    expect(details.getByText("work@x.test")).toBeInTheDocument();
    const timeline = within(screen.getByRole("region", { name: "Timeline" }));
    expect(timeline.getByText("Jo Example chose the Google account it came from.")).toBeInTheDocument();
    expect(timeline.queryByText(/Backfill source account/)).not.toBeInTheDocument();
  });

  it("leaves it off the Pixels and shows it finished", async () => {
    const finished: Detail = { ...unknown, type: "backfill_mapped", state: "finished", wrong: "Immich holds this photo, and you chose to leave it off the Pixels.", actions: [],
      backfill: { ...unknown.backfill!, reason: null, accounts: [], decisions: [ownerDecision({ action: "off_pixels", prior_reason: "no_source_account" })] },
      events: [{ id: 9, time: NOW - 30, type: "backfill_off_pixels", detail: "fixed" }] };
    let current = unknown;
    const server = show({
      "GET /api/exceptions/backfill/12": () => current,
      "POST /api/exceptions/backfill/12/off-pixels": () => {
        current = finished;
        return { exception: finished };
      },
    }, "/exceptions/backfill/12");
    await userEvent.click(await screen.findByRole("button", { name: "Leave it off the Pixels" }));
    expect(await screen.findByText("Immich holds this photo, and you chose to leave it off the Pixels.")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Timeline" })).getByText("Jo Example chose to leave it off the Pixels.")).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/12/off-pixels")).toHaveLength(1);
  });
});
