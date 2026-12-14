// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExceptionDecision, ExceptionDetail, ExceptionRow, ExceptionRun, Exceptions as ExceptionList } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { pending, refreshPending } from "$lib/pending.svelte";
import { polling } from "$lib/runs.svelte";
import { jo, reply, sam, serve } from "../test/server";
import Exceptions from "./Exceptions.svelte";

const NOW = 1_781_524_800;

const hold: ExceptionRow = {
  kind: "hold", id: 7, type: "unknown_offset", state: "needs_you", person_id: jo.id, source: "import", export_id: 9, name: "IMG_1082.HEIC", since: NOW - 3600,
  wrong: "The photo says what time it was on the clock, but not which time zone.", next: null, retried: false, actions: ["offset", "use_google", "skip"], last_run: null, count: 1, ids: [7],
};
const pair: ExceptionRow = {
  ...hold, kind: "review", id: 3, type: "possible_duplicate", person_id: null, export_id: 1, name: "IMG_0101.JPG", wrong: "It looks like a photo already in the library.", actions: ["keep_both"], ids: [3],
};
const backfill: ExceptionRow = {
  ...hold, kind: "backfill", id: 4, type: "backfill_changed", person_id: sam.id, source: "backfill", export_id: null, name: "IMG_5120.JPG", wrong: "The file's bytes are not the ones Darkroom recorded.", actions: [], ids: [4],
};
const waiting: ExceptionRow = {
  ...hold, kind: "part_entry", id: null, type: "waiting_sidecar", state: "on_it", export_id: null, name: null, wrong: "Its Google metadata file is in a part that hasn't been imported yet.",
  next: { step: "part_ingest", sentence: "Darkroom imports it with the part that holds its metadata file.", due_at: null }, retried: true, actions: [], count: 5, ids: [1, 2, 3, 4, 5],
};
const counts = { state: { needs_you: 3, on_it: 5 }, type: { unknown_offset: 1, possible_duplicate: 1, backfill_changed: 1 }, person: { "1": 1, "2": 1, none: 1 }, source: { import: 2, backfill: 1 } };

function listing(rows: ExceptionRow[], extra: Partial<ExceptionList> = {}): ExceptionList {
  return { state: "needs_you", rows, counts, total: rows.reduce((total, row) => total + row.count, 0), grouped: true, page: 0, page_size: 100, ...extra };
}

const detail: ExceptionDetail = {
  ...hold, id: 7, state: "needs_you", step: { last_step: null, outcome: null, tries: null, last_try_at: null, next_try_at: null, tick_started_at: null, step_started_at: null }, events: [], runs: [],
  hold: {
    hold: "unknown_offset", facts: { wall_clock: "2026-09-12T14:03:22", google_utc: null, place_known: false }, decisions: [], enrichment_gap: null, reads: null,
    receipt: { id: 7, state: "prepared", upload_outcome: null, send_attempts: 0, send_lease_until: null, bytes_verified_at: null, metadata_verified_at: null, committed_at: null, updated_at: NOW },
  },
};

function show(routes: Record<string, unknown> = {}, at = "/exceptions") {
  history.replaceState(null, "", at);
  router.sync();
  const server = serve({
    "GET /api/exceptions": listing([pair, hold, backfill]),
    "GET /api/people": { people: [jo, sam] },
    "GET /api/exceptions/hold/7": detail,
    "GET /api/imports/tick": { running: false, finished_at: NOW - 300 },
    ...routes,
  });
  vi.stubGlobal("fetch", server.mock);
  return { ...server, ...render(Exceptions) };
}

async function explain(row: HTMLElement): Promise<void> {
  await userEvent.click(within(row).getByRole("button", { name: "Details" }));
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

describe("Needs you", () => {
  it("shows the tabs with their counts, each row's thumbnail, what is wrong, what Darkroom does and what the owner can do", async () => {
    const server = show();
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    const tabs = screen.getByRole("navigation", { name: "Exception state" });
    expect(within(tabs).getByRole("link", { name: "Needs you 3" })).toHaveAttribute("aria-current", "page");
    expect(within(tabs).getByRole("link", { name: "Darkroom is on it 5" })).toHaveAttribute("href", "/exceptions?state=on_it");
    expect(screen.getByRole("heading", { level: 1, name: "3 photos need you" })).toBeInTheDocument();
    const group = screen.getByRole("region", { name: "Missing time zone" });
    expect(within(group).getByText("Jo Example. The photo says what time it was on the clock, but not which time zone.")).toBeInTheDocument();
    expect(within(row).getByText("Held since today 11:00. Import · Takeout export #9")).toBeInTheDocument();
    expect(row.querySelector("img")).toHaveAttribute("src", "/api/exceptions/hold/7/thumb");
    await waitFor(() => expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Supply the offset", "Use Google’s time", "Skip", "Details"]));
    expect(within(row).queryByText("Supply the offset, use Google’s time, or skip.")).not.toBeInTheDocument();
    await explain(row);
    expect(within(row).getByRole("button", { name: "Details" })).toHaveAttribute("aria-expanded", "true");
    expect(within(row).getByText("Waits for you. It never guesses a time zone.")).toBeInTheDocument();
    expect(within(row).getByText("Supply the offset, use Google’s time, or skip.")).toBeInTheDocument();
    expect(within(row).getByText("12 Sep 2026, 14:03:22")).toBeInTheDocument();
    expect(server.sent("GET /api/exceptions?state=needs_you")).toHaveLength(1);
    expect(pending.count).toBe(3);
  });

  it("offers Compare for a possible duplicate and opens today's pair view for that pair, with a way back", async () => {
    show({ "GET /api/review": { reviews: [], pending: 0, before: 0 } });
    const row = await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    expect(within(screen.getByRole("region", { name: "Possible duplicate" })).getByText("Unmatched. It looks like a photo already in the library.")).toBeInTheDocument();
    expect(within(row).getByText("Waiting since today 11:00. Import · Takeout export #1")).toBeInTheDocument();
    await explain(row);
    expect(within(row).getByText("Keeps both files aside. Nothing is removed until you decide.")).toBeInTheDocument();
    expect(within(row).getByText("Compare the two, then keep both or reassign.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Compare" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare=3");
    expect(await screen.findByRole("heading", { level: 1, name: "Possible duplicates" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "← Exceptions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate");
  });

  it("keeps every filter through Compare, so the pairs and the way back stay within that export", async () => {
    const server = show({ "GET /api/review": { reviews: [], pending: 0, before: 0 } }, "/exceptions?type=possible_duplicate&person=none&source=import&export=1");
    const row = await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Compare" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare=3&type=possible_duplicate&person=none&source=import&export=1");
    expect(await screen.findByRole("heading", { level: 1, name: "Possible duplicates" })).toBeInTheDocument();
    await waitFor(() => expect(server.sent("GET /api/review?status=pending&export=1&after=2")).toHaveLength(1));
    await userEvent.click(screen.getByRole("link", { name: "← Exceptions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate&person=none&source=import&export=1");
    expect(await screen.findByText("Only the photos of Takeout export #1.")).toBeInTheDocument();
  });

  it("says the comparison counts only that export, and Show every export keeps the pair open for every export", async () => {
    const other = { id: 3, status: "pending", decision_id: 30, export_id: 1, account_id: 11, tier: 4, reason: "perceptual distance 2", decided_at: NOW - 100, reversed: false, resolved_at: null,
      undo_until: null, kept_in_immich: false, name: "IMG_0101.JPG", library_name: "IMG_0101.HEIC", person_id: 1, kept_item_id: null, kept_person_id: null, decided_by_person_id: null };
    const server = show({
      "GET /api/review": { reviews: [], pending: 0, before: 0 },
      "GET /api/review?status=pending&export=1&after=2": { reviews: [other], pending: 1, before: 0 },
      "GET /api/review?status=pending&after=2": { reviews: [other], pending: 4, before: 0 },
      "GET /api/review/3": {
        review: other, phash_distance: 2, served_people: [{ id: 1, name: "Jo Example" }], default_person_id: 1,
        library: { item_id: 3, person_id: 1, source: "phone", name: "IMG_0101.HEIC", path: "originals/IMG_0101.HEIC", bytes: 1, captured_utc: 1, captured_local: null, offset_minutes: null, make: null, model: null, width: null, height: null, duration_ms: null, is_video: false },
        export: { name: "IMG_0101.JPG", path: "Takeout/IMG_0101.JPG", held: true, bytes: 1, captured_utc: 1, captured_local: null, offset_minutes: null, make: null, model: null, width: null, height: null, duration_ms: null, is_video: false },
      },
    }, "/exceptions?compare=3&type=possible_duplicate&export=1");
    expect(await screen.findByText("1 pair looks like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
    expect(screen.getByText("Only the photos of Takeout export #1.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Show every export" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare=3&type=possible_duplicate");
    expect(await screen.findByText("4 pairs look like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
    expect(screen.queryByText("Only the photos of Takeout export #1.")).not.toBeInTheDocument();
    expect(server.sent("GET /api/review?status=pending&after=2")).toHaveLength(1);
  });

  it("lists only that export's past decisions with their Undo, says no pair of that export waits, and shows every export's when asked", async () => {
    const decided = (id: number, exportId: number, name: string) => ({ id, status: "kept_both", decision_id: id * 10, export_id: exportId, account_id: 11, tier: 4, reason: "perceptual distance 2",
      decided_at: NOW - 200, reversed: false, resolved_at: NOW - 60, undo_until: NOW + 1000, kept_in_immich: false, name, library_name: name, person_id: 1, kept_item_id: id * 10,
      kept_person_id: 1, decided_by_person_id: null });
    const mine = decided(5, 1, "IMG_5000.JPG");
    const theirs = decided(6, 2, "IMG_6000.JPG");
    const server = show({
      "GET /api/review?status=pending&export=1": { reviews: [], pending: 0, before: 0 },
      "GET /api/review?status=kept_both&export=1": { reviews: [mine], pending: 0, before: 0 },
      "GET /api/review?status=pending": { reviews: [], pending: 0, before: 0 },
      "GET /api/review?status=kept_both": { reviews: [theirs, mine], pending: 0, before: 0 },
      "POST /api/review/5/undo": { review: mine },
    }, "/exceptions?compare&type=possible_duplicate&export=1");
    const past = await screen.findByRole("region", { name: "Past decisions" });
    expect(await within(past).findByText("IMG_5000.JPG", { exact: false })).toBeInTheDocument();
    expect(within(past).queryByText("IMG_6000.JPG", { exact: false })).not.toBeInTheDocument();
    expect(screen.getByText("No pair from Takeout export #1 is waiting. Pairs that look like the same photo saved twice show up here.")).toBeInTheDocument();
    await userEvent.click(within(past).getByRole("button", { name: /^Undo / }));
    expect(server.sent("POST /api/review/5/undo")).toHaveLength(1);
    await waitFor(() => expect(server.sent("GET /api/review?status=kept_both&export=1")).toHaveLength(2));
    expect(server.sent("GET /api/review?status=kept_both")).toEqual([]);
    await userEvent.click(screen.getByRole("link", { name: "Show every export" }));
    const every = await screen.findByRole("region", { name: "Past decisions" });
    expect(await within(every).findByText("IMG_6000.JPG", { exact: false })).toBeInTheDocument();
    expect(within(every).getByText("IMG_5000.JPG", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("Nothing to review. Pairs that look like the same photo saved twice show up here.")).toBeInTheDocument();
  });

  it("keeps the export through Past decisions and back", async () => {
    const server = show({ "GET /api/exceptions": listing([]), "GET /api/review": { reviews: [], pending: 0, before: 0 } }, "/exceptions?type=possible_duplicate&export=1");
    await userEvent.click(await screen.findByRole("link", { name: "Past decisions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare&type=possible_duplicate&export=1");
    expect(await screen.findByRole("heading", { level: 2, name: "Past decisions" })).toBeInTheDocument();
    expect(server.sent("GET /api/review?status=pending&export=1")).toHaveLength(1);
    await userEvent.click(screen.getByRole("link", { name: "← Exceptions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate&export=1");
  });

  it("keeps Past decisions and their Undo reachable from possible duplicates when no pair is pending", async () => {
    show({ "GET /api/exceptions": listing([]), "GET /api/review?status=pending": { reviews: [], pending: 0, before: 0 }, "GET /api/review": { reviews: [], pending: 0, before: 0 } }, "/exceptions?type=possible_duplicate");
    expect(await screen.findByText("Nothing matches these filters.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Past decisions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare&type=possible_duplicate");
    expect(await screen.findByRole("heading", { level: 1, name: "Possible duplicates" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { level: 2, name: "Past decisions" })).toBeInTheDocument();
  });

  it("offers Past decisions only with the possible duplicate filter", async () => {
    show();
    await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    expect(screen.queryByRole("link", { name: "Past decisions" })).not.toBeInTheDocument();
  });

  it("says Darkroom won't try a backfill exception again and offers no action the server doesn't return", async () => {
    show();
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(screen.getByRole("region", { name: "File changed on disk" })).toContainElement(row);
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Details"]);
    await explain(row);
    expect(within(row).getByText("Does not try it again by itself: backfill runs skip it until you choose.")).toBeInTheDocument();
    expect(within(row).queryByText("You")).not.toBeInTheDocument();
  });

  it("records a hold's decision in its row with Undo, and counts again", async () => {
    let total = 3;
    const server = show({
      "GET /api/exceptions?state=needs_you": () => listing([pair, hold, backfill], { total }),
      "GET /api/exceptions?state=needs_you&grouped=0&page=99999": () => listing([], { total, counts: { ...counts, state: { needs_you: total, on_it: 6 } } }),
      "POST /api/holds/7/resolve": () => {
        total = 2;
        return { resolution: { id: 1, receipt_id: 7, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1, decided_at: NOW, applied_at: null, undone_at: null, can_undo: true } };
      },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Skip" }));
    expect(await within(row).findByRole("status")).toHaveTextContent("Skipped. Darkroom is keeping the copy.");
    expect(within(row).getByRole("button", { name: "Undo" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("heading", { name: "2 photos need you" })).toBeInTheDocument());
    expect(within(screen.getByRole("navigation", { name: "Exception state" })).getByRole("link", { name: "Darkroom is on it 6" })).toBeInTheDocument();
    await waitFor(() => expect(pending.count).toBe(2));
    expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "skip" });
    expect(within(row).getAllByRole("link").map((link) => link.textContent)).toEqual(["IMG_1082.HEIC"]);
  });

  it("links each photo held in a row and each single backfill photo to its detail by its name, keeping the list's filters, and no group or pair", async () => {
    show({}, "/exceptions?type=unknown_offset");
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    const details = within(row).getByRole("link", { name: "IMG_1082.HEIC" });
    expect(details).toHaveAttribute("href", "/exceptions/hold/7?state=needs_you&type=unknown_offset");
    expect(within(screen.getByRole("listitem", { name: "IMG_5120.JPG" })).getByRole("link", { name: "IMG_5120.JPG" })).toHaveAttribute("href", "/exceptions/backfill/4?state=needs_you&type=unknown_offset");
    expect(within(screen.getByRole("listitem", { name: "IMG_0101.JPG" })).queryByRole("link")).not.toBeInTheDocument();
    await userEvent.click(details);
    expect(`${location.pathname}${location.search}`).toBe("/exceptions/hold/7?state=needs_you&type=unknown_offset");
  });

  it("shows the first five groups and the rest on Show N more", async () => {
    const many = Array.from({ length: 7 }, (_, index) => ({ ...hold, id: 20 + index, person_id: 20 + index, name: `IMG_${20 + index}.HEIC`, ids: [20 + index] }));
    show({ "GET /api/exceptions": listing(many) });
    await screen.findByRole("listitem", { name: "IMG_20.HEIC" });
    expect(screen.getAllByRole("region", { name: "Missing time zone" })).toHaveLength(5);
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
    await userEvent.click(screen.getByRole("button", { name: "Show 2 more" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(7);
    expect(screen.queryByRole("button", { name: /^Show \d+ more$/ })).not.toBeInTheDocument();
  });

  it("keeps a group of a few photos closed until Show, and Hide closes it again", async () => {
    const few = [20, 21, 22].map((id) => ({ ...hold, id, name: `IMG_${id}.HEIC`, ids: [id] }));
    show({ "GET /api/exceptions": listing(few) });
    const group = await screen.findByRole("region", { name: "Missing time zone" });
    expect(within(group).getByText("3")).toBeInTheDocument();
    expect(within(group).queryByRole("listitem")).not.toBeInTheDocument();
    await userEvent.click(within(group).getByRole("button", { name: "Show 3" }));
    expect(within(group).getAllByRole("listitem")).toHaveLength(3);
    await userEvent.click(within(group).getByRole("button", { name: "Hide" }));
    expect(within(group).queryByRole("listitem")).not.toBeInTheDocument();
    expect(within(group).getByRole("button", { name: "Show 3" })).toHaveAttribute("aria-expanded", "false");
  });

  it("says when nothing needs the owner, and when nothing matches the filters", async () => {
    show({ "GET /api/exceptions": listing([]) });
    expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
  });

  it("offers a retry when the list can't load", async () => {
    show({ "GET /api/exceptions": reply(500, { error: "down" }) });
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});

describe("the filters", () => {
  it("say which filters the address holds, and Show all drops the type, person and source but keeps the export", async () => {
    show({}, "/exceptions?type=possible_duplicate&person=none&source=import&export=1");
    await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    expect(screen.getByText("Possible duplicate · Unmatched · Import")).toBeInTheDocument();
    expect(screen.getByText("Only the photos of Takeout export #1.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Show all" }));
    expect(router.search).toBe("?export=1");
    await waitFor(() => expect(screen.queryByRole("link", { name: "Show all" })).not.toBeInTheDocument());
    expect(screen.getByText("Only the photos of Takeout export #1.")).toBeInTheDocument();
  });

  it("send the address's filters to the server, count the tabs without the type, and keep person and source on a tab change", async () => {
    const server = show({ "GET /api/exceptions?state=needs_you&person=none&source=import&grouped=0&page=99999": listing([], { counts: { ...counts, state: { needs_you: 8, on_it: 1 } } }) },
      "/exceptions?type=possible_duplicate&person=none&source=import");
    await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    expect(server.sent("GET /api/exceptions?state=needs_you&type=possible_duplicate&person=none&source=import")).toHaveLength(1);
    const tabs = screen.getByRole("navigation", { name: "Exception state" });
    expect(within(tabs).getByRole("link", { name: "Needs you 8" })).toBeInTheDocument();
    expect(pending.count).toBe(0);
    await userEvent.click(within(tabs).getByRole("link", { name: "Darkroom is on it 1" }));
    expect(router.search).toBe("?state=on_it&person=none&source=import");
  });

  it("keep an export's filter from Imports on the server's lists, the tabs, a group and a detail, and offer every export", async () => {
    const members = waiting.ids.map((id) => ({ ...waiting, id, count: 1, ids: [id], name: `held-${id}.jpg` }));
    const server = show({
      "GET /api/exceptions?state=needs_you&type=possible_duplicate&export=9": listing([pair, hold]),
      "GET /api/exceptions?state=needs_you&export=9&grouped=0&page=99999": listing([], { counts: { ...counts, state: { needs_you: 2, on_it: 5 } } }),
      "GET /api/exceptions?state=on_it&export=9": listing([waiting], { state: "on_it" }),
      "GET /api/exceptions?state=on_it": listing([waiting], { state: "on_it" }),
      "GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&export=9&grouped=0&page=0": listing(members, { state: "on_it", grouped: false }),
    }, "/exceptions?type=possible_duplicate&export=9");
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(screen.getByText("Only the photos of Takeout export #9.")).toBeInTheDocument();
    expect(pending.count).toBe(0);
    expect(within(row).getByRole("link", { name: "IMG_1082.HEIC" })).toHaveAttribute("href", "/exceptions/hold/7?state=needs_you&type=possible_duplicate&export=9");
    const tabs = screen.getByRole("navigation", { name: "Exception state" });
    expect(within(tabs).getByRole("link", { name: "Needs you 2" })).toHaveAttribute("href", "/exceptions?export=9");
    await userEvent.click(within(tabs).getByRole("link", { name: "Darkroom is on it 5" }));
    expect(router.search).toBe("?state=on_it&export=9");
    await userEvent.click(await screen.findByRole("button", { name: "Show 5" }));
    expect(await screen.findByRole("listitem", { name: "held-1.jpg" })).toBeInTheDocument();
    expect(server.sent("GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&export=9&grouped=0&page=0")).toHaveLength(1);
    await userEvent.click(screen.getByRole("link", { name: "Show every export" }));
    expect(router.search).toBe("?state=on_it");
    const group = await screen.findByRole("region", { name: "Waiting for a sidecar" });
    expect(within(group).getByRole("button", { name: "Show 5" })).toBeInTheDocument();
    expect(screen.queryByText(/Only the photos of Takeout export/)).not.toBeInTheDocument();
  });
});

const decision = (extra: Partial<ExceptionDecision> = {}): ExceptionDecision => ({
  id: 10, receipt_id: 7, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null,
  decided_by_person_id: jo.id, decided_at: NOW - 60, applied_at: null, undone_at: null, can_undo: true, made_by: "person", ...extra,
});

describe("a held photo's saved decision", () => {
  it("shows a skip listed on Darkroom is on it with Undo after a fresh load, and Undo sends it back", async () => {
    const skipped: ExceptionRow = { ...hold, type: "skipped", state: "on_it", wrong: "You skipped this photo.", next: { step: "kept", sentence: "Nothing until you undo the skip.", due_at: null }, retried: true, actions: ["undo"] };
    let current: ExceptionDetail = { ...detail, ...skipped, id: 7, hold: { ...detail.hold!, decisions: [decision()] } };
    const server = show({
      "GET /api/exceptions?state=on_it": listing([skipped], { state: "on_it" }),
      "GET /api/exceptions/hold/7": () => current,
      "POST /api/holds/7/undo": () => {
        current = { ...detail, hold: { ...detail.hold!, decisions: [decision({ state: "undone", undone_at: NOW, can_undo: false })] } };
        return { resolution: decision({ state: "undone", can_undo: false }) };
      },
    }, "/exceptions?state=on_it");
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(await within(row).findByRole("status")).toHaveTextContent("Skipped. Darkroom is keeping the copy.");
    expect(screen.getByRole("region", { name: "Skipped" })).toContainElement(row);
    await userEvent.click(within(row).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1));
    expect(await within(row).findByRole("button", { name: "Supply the offset" })).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("keeps the actions Undo gave back when an older details answer arrives after the newer one", async () => {
    const onIt: ExceptionDetail = { ...detail, type: "skipped", state: "on_it", actions: ["undo"], hold: { ...detail.hold!, decisions: [decision()] } };
    const server = show({ "POST /api/holds/7/resolve": { resolution: decision() }, "POST /api/holds/7/undo": { resolution: decision({ state: "undone", can_undo: false }) } });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await waitFor(() => expect(server.sent("GET /api/exceptions/hold/7")).toHaveLength(1));
    let late: (answer: Response) => void = () => undefined;
    const held = new Promise<Response>((resolve) => { late = resolve; });
    let asked = 0;
    const plain = server.mock.getMockImplementation()!;
    server.mock.mockImplementation((url: string, init: RequestInit = {}) => {
      if (url !== "/api/exceptions/hold/7") return plain(url, init);
      asked += 1;
      return asked === 1 ? held : plain(url, init);
    });
    await userEvent.click(within(row).getByRole("button", { name: "Skip" }));
    await userEvent.click(await within(row).findByRole("button", { name: "Undo" }));
    await waitFor(() => expect(asked).toBe(2));
    expect(await within(row).findByRole("button", { name: "Supply the offset" })).toBeInTheDocument();
    late(new Response(JSON.stringify(onIt), { status: 200 }));
    await new Promise((done) => setTimeout(done, 20));
    expect(within(row).getByRole("button", { name: "Supply the offset" })).toBeInTheDocument();
  });

  it("offers Undo on an on-it hold even when its details can't be loaded", async () => {
    const applied: ExceptionRow = { ...hold, type: "decision", state: "on_it", actions: ["undo"], next: { step: "apply", sentence: "Darkroom applies the decision.", due_at: null } };
    const server = show({ "GET /api/exceptions?state=on_it": listing([applied], { state: "on_it" }), "GET /api/exceptions/hold/7": reply(500, { error: "down" }), "POST /api/holds/7/undo": { resolution: decision({ state: "undone" }) } },
      "/exceptions?state=on_it");
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(await within(row).findByRole("button", { name: "Undo" }));
    await waitFor(() => expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1));
  });

  it("says so when the photo's details can't be loaded again after Undo", async () => {
    const skipped: ExceptionRow = { ...hold, type: "skipped", state: "on_it", next: { step: "kept", sentence: "Nothing until you undo the skip.", due_at: null }, retried: true, actions: ["undo"] };
    let loaded = 0;
    show({
      "GET /api/exceptions?state=on_it": listing([skipped], { state: "on_it" }),
      "GET /api/exceptions/hold/7": () => (++loaded === 1 ? { ...detail, ...skipped, id: 7, hold: { ...detail.hold!, decisions: [decision()] } } : reply(500, { error: "down" })),
      "POST /api/holds/7/undo": { resolution: decision({ state: "undone", can_undo: false }) },
    }, "/exceptions?state=on_it");
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await within(row).findByRole("status");
    await userEvent.click(within(row).getByRole("button", { name: "Undo" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't load this photo's details. Reload the page to try again.");
  });

  it("shows the outcome of a failed check again and still offers the current actions", async () => {
    const unusable: ExceptionRow = { ...hold, type: "unusable", source: "backfill", export_id: null, actions: ["recheck", "skip"] };
    show({
      "GET /api/exceptions": listing([unusable]),
      "GET /api/exceptions/hold/7": { ...detail, ...unusable, id: 7, hold: { ...detail.hold!, hold: "unusable", facts: { kind: "trashed" }, decisions: [decision({ hold: "unusable", action: "recheck", state: "superseded", result: "still_unusable", can_undo: false })] } },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(await within(row).findByText("Checked again. Immich still can’t provide a usable copy.")).toBeInTheDocument();
    await explain(row);
    expect(within(row).getByText("In Immich’s trash")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(within(row).queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("says there is no clock in the file, with a reason that agrees, and shows Google's time only as Google's", async () => {
    show({ "GET /api/exceptions/hold/7": { ...detail, hold: { ...detail.hold!, facts: { wall_clock: null, file_utc: null, google_utc: 1789214602, place_known: false } } } });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await explain(row);
    expect(await within(row).findByText("No clock in the file")).toBeInTheDocument();
    expect(within(row).getByText("Photo clock")).toBeInTheDocument();
    const times = within(row).getAllByText(/ UTC$/);
    expect(times).toHaveLength(1);
    expect(times[0].previousElementSibling).toHaveTextContent("Google capture time");
  });

  it("keeps the actions that need the photo's facts off until they arrive, and says when they can't be loaded", async () => {
    const both: ExceptionRow = { ...hold, type: "not_settled", actions: ["record_offset", "use_google", "skip"] };
    show({ "GET /api/exceptions": listing([both]), "GET /api/exceptions/hold/7": reply(500, { error: "down" }) });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't load this photo's details.");
    expect(within(row).getByRole("button", { name: "Record an offset in Darkroom" })).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Use Google’s time" })).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Skip" })).toBeEnabled();
  });
});

describe("counting again after a decision", () => {
  it("drops an answer for a selection the owner has already left", async () => {
    const count = "/api/exceptions?state=needs_you&grouped=0&page=99999";
    let answer: ((response: Response) => void) | null = null;
    let resolved = false;
    history.replaceState(null, "", "/exceptions");
    router.sync();
    const server = serve({
      "GET /api/exceptions?state=needs_you": listing([pair, hold, backfill]),
      "GET /api/exceptions?state=needs_you&type=unknown_offset": listing([hold], { counts: { ...counts, type: { unknown_offset: 1 } } }),
      "GET /api/exceptions": listing([], { total: 3 }),
      "GET /api/people": { people: [jo, sam] },
      "GET /api/exceptions/hold/7": detail,
      "POST /api/holds/7/resolve": () => {
        resolved = true;
        return { resolution: { id: 1, receipt_id: 7, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1, decided_at: NOW, applied_at: null, undone_at: null, can_undo: true } };
      },
    });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (resolved && url === count && ++counted === 2) return new Promise<Response>((resolve) => (answer = resolve));
      return server.mock(url, init);
    });
    let counted = 0;
    render(Exceptions);
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Skip" }));
    await waitFor(() => expect(answer).not.toBeNull());
    router.go("/exceptions?type=unknown_offset");
    expect(await screen.findByRole("heading", { name: "1 photo needs you" })).toBeInTheDocument();
    answer!(new Response(JSON.stringify(listing([], { total: 9, counts: { ...counts, state: { needs_you: 9, on_it: 9 }, type: { unknown_offset: 9 } } }))));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("heading", { name: "1 photo needs you" })).toBeInTheDocument();
    expect(screen.getByText("Missing time zone", { selector: "span" })).toBeInTheDocument();
  });
});

describe("the badge", () => {
  it("is counted again when an unfiltered load that held it back fails", async () => {
    const count = "/api/exceptions?state=needs_you&grouped=0&page=99999";
    let answer: ((response: Response) => void) | null = null;
    history.replaceState(null, "", "/exceptions");
    router.sync();
    const server = serve({ "GET /api/exceptions?state=needs_you": reply(500, { error: "down" }), [`GET ${count}`]: listing([], { total: 4 }), "GET /api/people": { people: [jo, sam] } });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === count && answer === null) return new Promise<Response>((resolve) => (answer = resolve));
      return server.mock(url, init);
    });
    const counting = refreshPending();
    render(Exceptions);
    await screen.findByRole("button", { name: "Try again" });
    answer!(new Response(JSON.stringify(listing([], { total: 4 }))));
    await counting;
    await waitFor(() => expect(pending.count).toBe(4));
  });

  it("is left to the app's own count when a filtered list loads while that count is still on its way", async () => {
    const count = "/api/exceptions?state=needs_you&grouped=0&page=99999";
    let answer: ((response: Response) => void) | null = null;
    history.replaceState(null, "", "/exceptions?type=possible_duplicate");
    router.sync();
    const server = serve({ "GET /api/exceptions": listing([pair]), "GET /api/people": { people: [jo, sam] } });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === count && answer === null) return new Promise<Response>((resolve) => (answer = resolve));
      return server.mock(url, init);
    });
    const counting = refreshPending();
    render(Exceptions);
    await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    answer!(new Response(JSON.stringify(listing([], { total: 4 }))));
    await counting;
    expect(pending.count).toBe(4);
  });
});

describe("a large group of held photos", () => {
  it("shows every photo on Show more after one from the first page was decided", async () => {
    const all = Array.from({ length: 150 }, (_, index) => ({ ...hold, id: index + 1, name: `IMG_${index + 1}.HEIC`, ids: [index + 1] }));
    let left = all;
    const group = { ...hold, id: null, name: null, count: 150, ids: [1, 2, 3, 4, 5] };
    const address = "/api/exceptions?state=needs_you&type=unknown_offset&person=1&source=import&grouped=0";
    show({
      "GET /api/exceptions?state=needs_you": listing([group]),
      [`GET ${address}&page=0`]: () => listing(left.slice(0, 100), { grouped: false, total: left.length }),
      [`GET ${address}&page=1`]: () => listing(left.slice(100, 200), { grouped: false, page: 1, total: left.length }),
      [`GET ${address}&page=99999`]: () => listing([], { grouped: false, page: 99999, total: left.length }),
      "POST /api/holds/1/resolve": () => {
        left = all.slice(1);
        return { resolution: { id: 1, receipt_id: 1, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1, decided_at: NOW, applied_at: null, undone_at: null, can_undo: true } };
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Show 150" }));
    const first = await screen.findByRole("listitem", { name: "IMG_1.HEIC" });
    await userEvent.click(within(first).getByRole("button", { name: "Skip" }));
    expect(await within(first).findByRole("status")).toHaveTextContent("Skipped.");
    await userEvent.click(screen.getByRole("button", { name: "Show more of the 149" }));
    expect(await screen.findByRole("listitem", { name: "IMG_150.HEIC" })).toBeInTheDocument();
    expect(screen.getByRole("listitem", { name: "IMG_101.HEIC" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem", { name: /^IMG_\d+\.HEIC$/ })).toHaveLength(150);
    expect(within(screen.getByRole("listitem", { name: "IMG_1.HEIC" })).getByRole("status")).toHaveTextContent("Skipped.");
  });

  it("still reaches the 101st photo of a group of 101 through Show more after one on the first page was decided", async () => {
    const all = Array.from({ length: 101 }, (_, index) => ({ ...hold, id: index + 1, name: `IMG_${index + 1}.HEIC`, ids: [index + 1] }));
    let left = all;
    const group = { ...hold, id: null, name: null, count: 101, ids: [1, 2, 3, 4, 5] };
    const address = "/api/exceptions?state=needs_you&type=unknown_offset&person=1&source=import&grouped=0";
    show({
      "GET /api/exceptions?state=needs_you": listing([group]),
      [`GET ${address}&page=0`]: () => listing(left.slice(0, 100), { grouped: false, total: left.length }),
      [`GET ${address}&page=1`]: () => listing(left.slice(100, 200), { grouped: false, page: 1, total: left.length }),
      [`GET ${address}&page=99999`]: () => listing([], { grouped: false, page: 99999, total: left.length }),
      "POST /api/holds/1/resolve": () => {
        left = all.slice(1);
        return { resolution: { id: 1, receipt_id: 1, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1, decided_at: NOW, applied_at: null, undone_at: null, can_undo: true } };
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Show 101" }));
    const first = await screen.findByRole("listitem", { name: "IMG_1.HEIC" });
    await userEvent.click(within(first).getByRole("button", { name: "Skip" }));
    expect(await within(first).findByRole("status")).toHaveTextContent("Skipped.");
    await userEvent.click(await screen.findByRole("button", { name: "Show more of the 100" }));
    expect(await screen.findByRole("listitem", { name: "IMG_101.HEIC" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem", { name: /^IMG_\d+\.HEIC$/ })).toHaveLength(101);
  });

  it("still reaches the 101st photo of a group of 101 through Show more after Run all now took one off the list", async () => {
    const all = Array.from({ length: 101 }, (_, index) => ({ ...hold, id: index + 1, type: "readback", state: "on_it" as const, actions: [], name: `IMG_${index + 1}.HEIC`, ids: [index + 1] }));
    let left = all;
    const group = { ...all[0], id: null, name: null, count: 101, ids: [1, 2, 3, 4, 5] };
    const address = "/api/exceptions?state=on_it&type=readback&person=1&source=import&grouped=0";
    show({
      "GET /api/exceptions?state=on_it": listing([group], { state: "on_it" }),
      [`GET ${address}&page=0`]: () => listing(left.slice(0, 100), { state: "on_it", grouped: false, total: left.length }),
      [`GET ${address}&page=1`]: () => listing(left.slice(100, 200), { state: "on_it", grouped: false, page: 1, total: left.length }),
      [`GET ${address}&page=99999`]: () => listing([], { state: "on_it", grouped: false, page: 99999, total: left.length }),
      "POST /api/exceptions/run-all": reply(202, { ids: [500] }),
      "GET /api/exceptions/runs/500": () => {
        left = all.slice(1);
        return { run: { id: 500, kind: "hold", item_id: 1, state: "done", asked_by: 1, asked_at: NOW, started_at: NOW, finished_at: NOW, step: "hold resolutions", outcome: "done", result: "Saved decision: Immich's copy was read back and matches." } };
      },
    }, "/exceptions?state=on_it");
    await userEvent.click(await screen.findByRole("button", { name: "Show 101" }));
    await screen.findByRole("listitem", { name: "IMG_1.HEIC" });
    const card = screen.getByRole("region", { name: "Import tick" });
    await userEvent.click(within(card).getByRole("button", { name: "Run all now" }));
    expect(await within(card).findByText("Ran now, just now: 1 done.")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: /^Show more of the 10[01]$/ }));
    expect(await screen.findByRole("listitem", { name: "IMG_101.HEIC" })).toBeInTheDocument();
  });

  it("counts the group again after a photo in it was decided", async () => {
    const all = Array.from({ length: 150 }, (_, index) => ({ ...hold, id: index + 1, name: `IMG_${index + 1}.HEIC`, ids: [index + 1] }));
    let left = all;
    const group = { ...hold, id: null, name: null, count: 150, ids: [1, 2, 3, 4, 5] };
    const address = "/api/exceptions?state=needs_you&type=unknown_offset&person=1&source=import&grouped=0";
    show({
      "GET /api/exceptions?state=needs_you": listing([group]),
      [`GET ${address}&page=0`]: () => listing(left.slice(0, 100), { grouped: false, total: left.length }),
      [`GET ${address}&page=99999`]: () => listing([], { grouped: false, page: 99999, total: left.length }),
      "POST /api/holds/1/resolve": () => {
        left = all.slice(1);
        return { resolution: { id: 1, receipt_id: 1, hold: "unknown_offset", action: "skip", offset_minutes: null, taken_local: null, state: "recorded", result: null, decided_by_person_id: 1, decided_at: NOW, applied_at: null, undone_at: null, can_undo: true } };
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Show 150" }));
    await userEvent.click(within(await screen.findByRole("listitem", { name: "IMG_1.HEIC" })).getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("button", { name: "Show more of the 149" })).toBeInTheDocument();
  });
});

describe("Darkroom is on it", () => {
  it("lists rows read only with their next step behind Details, and a group of more than 3 opens on Show N", async () => {
    const members = waiting.ids.map((id) => ({ ...waiting, id, count: 1, ids: [id], name: `held-${id}.jpg` }));
    const server = show({
      "GET /api/exceptions?state=on_it": listing([waiting], { state: "on_it" }),
      "GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&grouped=0&page=0": listing(members, { state: "on_it", grouped: false }),
    }, "/exceptions?state=on_it");
    const group = await screen.findByRole("region", { name: "Waiting for a sidecar" });
    expect(screen.getByRole("heading", { level: 1, name: "5 photos in progress" })).toBeInTheDocument();
    expect(within(group).getByText("5")).toBeInTheDocument();
    expect(within(group).getByText("Jo Example. Its Google metadata file is in a part that hasn't been imported yet.")).toBeInTheDocument();
    expect(within(group).queryByRole("listitem")).not.toBeInTheDocument();
    await userEvent.click(within(group).getByRole("button", { name: "Show 5" }));
    const row = await within(group).findByRole("listitem", { name: "held-1.jpg" });
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Details"]);
    expect(within(row).getByText(/^Since /)).toBeInTheDocument();
    expect(row.querySelector("img")).toHaveAttribute("src", "/api/exceptions/part_entry/1/thumb");
    await explain(row);
    expect(within(row).getByText("Next")).toBeInTheDocument();
    expect(within(row).getByText("Darkroom imports it with the part that holds its metadata file.")).toBeInTheDocument();
    expect(within(group).getByRole("button", { name: "Hide" })).toHaveAttribute("aria-expanded", "true");
    expect(server.sent("GET /api/exceptions/hold/7")).toHaveLength(0);
  });

  it("pages through a large group and says when a page can't load", async () => {
    const big = { ...waiting, count: 150 };
    const page = (from: number, size: number) => Array.from({ length: size }, (_, index) => ({ ...waiting, id: from + index, count: 1, ids: [from + index], name: `held-${from + index}.jpg` }));
    show({
      "GET /api/exceptions?state=on_it": listing([big], { state: "on_it" }),
      "GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&grouped=0&page=0": listing(page(1, 100), { state: "on_it", grouped: false, total: 150 }),
      "GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&grouped=0&page=1": reply(500, { error: "down" }),
    }, "/exceptions?state=on_it");
    await userEvent.click(await screen.findByRole("button", { name: "Show 150" }));
    await userEvent.click(screen.getByRole("button", { name: "Show more of the 150" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("down");
  });

  it("says when Darkroom has nothing in progress", async () => {
    show({ "GET /api/exceptions?state=on_it&source=pixel": listing([], { state: "on_it" }) }, "/exceptions?state=on_it&source=pixel");
    expect(await screen.findByText("Nothing matches these filters.")).toBeInTheDocument();
  });
});

const readBack: ExceptionRow = {
  ...hold, id: 7, type: "readback", state: "on_it", wrong: "A decision was saved for this photo, and Darkroom is reading Immich's copy back to check it.",
  next: { step: "read_back", sentence: "Darkroom reads Immich's copy back in the import tick's hold steps.", due_at: null }, retried: true, actions: [],
};
const pendingItem: ExceptionRow = {
  ...hold, kind: "backfill", id: 4, type: "backfill_pending", state: "on_it", person_id: sam.id, source: "backfill", export_id: null, name: "IMG_5120.JPG",
  wrong: "Immich could not be reached.", next: { step: "backfill", sentence: "Darkroom tries it again on the next backfill run.", due_at: null }, retried: true, actions: [], ids: [4],
};
const refused: ExceptionRow = {
  ...pendingItem, kind: "pixel", id: 8, type: "pixel_changed", source: "pixel", name: "IMG_7001.JPG", ids: [8],
  next: { step: "pixel_sweep", sentence: "Darkroom reads it from Immich again a day after the last try.", due_at: NOW + 1800 },
};
const skippedRow: ExceptionRow = { ...readBack, id: 11, type: "skipped", name: "IMG_1111.HEIC", ids: [11], actions: ["undo"], next: { step: "kept", sentence: "Nothing until you undo the skip.", due_at: null } };
const backfillGroup: ExceptionRow = { ...pendingItem, id: null, name: null, count: 16, ids: [21, 22, 23, 24] };

const run = (extra: Partial<ExceptionRun> = {}): ExceptionRun => ({
  id: 50, kind: "hold", item_id: 7, state: "queued", asked_by: jo.id, asked_at: NOW, started_at: null, finished_at: null, step: null, outcome: null, result: null, ...extra,
});
const sentToImmich = "Saved decision: sent to Immich and checked.";
const waitingLine = "Waiting for the import tick to finish with this photo.";

function onIt(rows: ExceptionRow[], routes: Record<string, unknown> = {}) {
  return show({ "GET /api/exceptions?state=on_it": listing(rows, { state: "on_it" }), "GET /api/exceptions/hold/7": { ...detail, ...readBack, id: 7 }, ...routes }, "/exceptions?state=on_it");
}

function polled(answers: ExceptionRun[]) {
  let asked = 0;
  return () => ({ run: answers[Math.min(asked++, answers.length - 1)] });
}

describe("Darkroom is on it, Run now", () => {
  it("shows the import tick card with Run all now, and Run now only on rows the server can run", async () => {
    onIt([readBack, pendingItem, refused, skippedRow, waiting]);
    const card = await screen.findByRole("region", { name: "Import tick" });
    expect(within(card).getByText("Last tick finished at 11:55, its hold steps first. Next tick in under a minute.")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Run all now" })).toBeEnabled();
    expect(within(screen.getByRole("listitem", { name: "IMG_1082.HEIC" })).getByRole("button", { name: "Run now" })).toBeInTheDocument();
    expect(within(screen.getByRole("listitem", { name: "IMG_5120.JPG" })).getByRole("button", { name: "Run now" })).toBeInTheDocument();
    expect(within(screen.getByRole("listitem", { name: "IMG_7001.JPG" })).queryByRole("button", { name: "Run now" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("listitem", { name: "IMG_1111.HEIC" })).queryByRole("button", { name: "Run now" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Waiting for a sidecar" })).queryByRole("button", { name: "Run now" })).not.toBeInTheDocument();
  });

  it("says when the next try is due where the server says", async () => {
    onIt([refused]);
    const row = await screen.findByRole("listitem", { name: "IMG_7001.JPG" });
    await explain(row);
    expect(within(row).getByText("Darkroom reads it from Immich again a day after the last try. Next try in about 30 minutes.")).toBeInTheDocument();
  });

  it("says when the hold's step next tries it, from its tick memory", async () => {
    onIt([readBack], { "GET /api/exceptions/hold/7": { ...detail, ...readBack, id: 7, step: { ...detail.step, last_step: "hold resolutions", outcome: "unchanged", tries: 3, next_try_at: NOW + 40 } } });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await explain(row);
    expect(await within(row).findByText("Darkroom reads Immich's copy back in the import tick's hold steps. Next try in under a minute.")).toBeInTheDocument();
  });

  it("says a tick is running when the scheduler says so", async () => {
    onIt([readBack], { "GET /api/imports/tick": { running: true, finished_at: NOW - 300 } });
    const card = await screen.findByRole("region", { name: "Import tick" });
    expect(within(card).getByText("Last tick finished at 11:55, its hold steps first. A tick is running now.")).toBeInTheDocument();
  });

  it("queues the photo's step, polls the run until it ends, then shows the server's result line and counts again", async () => {
    const server = onIt([readBack], {
      "POST /api/exceptions/hold/7/run": reply(202, { run: run() }),
      "GET /api/exceptions/runs/50": polled([run({ state: "running", result: waitingLine }), run({ state: "done", outcome: "done", finished_at: NOW, result: sentToImmich })]),
      "GET /api/exceptions?state=on_it&grouped=0&page=99999": listing([], { state: "on_it", total: 0, counts: { ...counts, state: { needs_you: 3, on_it: 0 } } }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    expect(await within(row).findByText(`Ran now, just now: ${sentToImmich}`)).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Run now" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/hold/7/run")).toHaveLength(1);
    expect(server.sent("GET /api/exceptions/runs/50")).toHaveLength(2);
    await waitFor(() => expect(within(screen.getByRole("navigation", { name: "Exception state" })).getByRole("link", { name: "Darkroom is on it 0" })).toBeInTheDocument());
    await waitFor(() => expect(server.sent("GET /api/exceptions/hold/7").length).toBeGreaterThan(1));
  });

  it("shows the waiting line while the run waits, with the button off", async () => {
    let finish = false;
    onIt([readBack], {
      "POST /api/exceptions/hold/7/run": reply(202, { run: run() }),
      "GET /api/exceptions/runs/50": () => ({ run: finish ? run({ state: "done", outcome: "unchanged", finished_at: NOW, result: "Saved decision: nothing changed." }) : run({ state: "running", result: waitingLine }) }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    expect(await within(row).findByText(waitingLine)).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Run now" })).toBeDisabled();
    finish = true;
    expect(await within(row).findByText("Ran now, just now: Saved decision: nothing changed.")).toBeInTheDocument();
  });

  it("shows a queued run's waiting line for a running backfill batch, and a run that never started without saying it ran", async () => {
    const batch = "Waiting for this person's backfill batch to finish.";
    const gaveUp = "This person's backfill batch kept running for an hour, so this run did not start. Darkroom tries again on its next backfill run.";
    let finish = false;
    onIt([pendingItem], {
      "POST /api/exceptions/backfill/4/run": reply(202, { run: run({ kind: "backfill", item_id: 4 }) }),
      "GET /api/exceptions/runs/50": () => ({
        run: finish ? run({ kind: "backfill", item_id: 4, state: "done", outcome: "nothing", started_at: NOW, finished_at: NOW, result: gaveUp })
          : run({ kind: "backfill", item_id: 4, result: batch }),
      }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    expect(await within(row).findByText(batch)).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Run now" })).toBeDisabled();
    finish = true;
    const line = await within(row).findByText(gaveUp);
    expect(line).not.toHaveAttribute("data-failed");
    expect(within(row).queryByText(/Ran now/)).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("shows a failed run's line as a failure, and the server's refusal when it won't run", async () => {
    const failed = "The run stopped with an error before it finished. Darkroom tries again on its next tick.";
    onIt([readBack, pendingItem], {
      "POST /api/exceptions/hold/7/run": reply(202, { run: run() }),
      "GET /api/exceptions/runs/50": { run: run({ state: "failed", outcome: "failed", finished_at: NOW, result: failed }) },
      "POST /api/exceptions/backfill/4/run": reply(409, { error: "Darkroom has no step to run now for this kind of photo." }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    expect(await within(row).findByText(`Ran now, just now: ${failed}`)).toHaveAttribute("data-failed", "true");
    const other = screen.getByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(other).getByRole("button", { name: "Run now" }));
    expect(await within(other).findByRole("alert")).toHaveTextContent("Darkroom has no step to run now for this kind of photo.");
    expect(within(other).getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("says so when the run can't be checked on", async () => {
    onIt([readBack], { "POST /api/exceptions/hold/7/run": reply(202, { run: run() }), "GET /api/exceptions/runs/50": reply(500, {}) });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't check on the run (500)");
    expect(within(row).getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("shows the result of a row's last run from the list, and follows one still open", async () => {
    const backfillLine = "Backfill: tried again; Darkroom tries again on the next backfill run.";
    const earlier: ExceptionRow = { ...pendingItem, last_run: run({ id: 40, kind: "backfill", item_id: 4, state: "done", outcome: "unchanged", finished_at: NOW - 120, result: backfillLine }) };
    const open: ExceptionRow = { ...readBack, last_run: run({ state: "running" }) };
    const server = onIt([open, earlier], { "GET /api/exceptions/runs/50": polled([run({ state: "running" }), run({ state: "done", outcome: "done", finished_at: NOW, result: sentToImmich })]) });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(within(row).getByText(`Ran now, 2 minutes ago: ${backfillLine}`)).toBeInTheDocument();
    const following = screen.getByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(within(following).getByRole("button", { name: "Run now" })).toBeDisabled();
    expect(await within(following).findByText(`Ran now, just now: ${sentToImmich}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/hold/7/run")).toHaveLength(0);
  });

  it("stops asking about a run once the page is gone", async () => {
    let asked = 0;
    const view = onIt([readBack], {
      "POST /api/exceptions/hold/7/run": reply(202, { run: run() }),
      "GET /api/exceptions/runs/50": () => {
        asked += 1;
        return { run: run({ state: "running" }) };
      },
    });
    polling.ms = 30;
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(asked).toBeGreaterThan(0));
    view.unmount();
    const then = asked;
    await new Promise((done) => setTimeout(done, 120));
    expect(asked).toBe(then);
  });

  it("never lets an older answer about a run replace a newer one", async () => {
    let late: (answer: Response) => void = () => undefined;
    const server = onIt([readBack], { "POST /api/exceptions/hold/7/run": reply(202, { run: run() }), "POST /api/exceptions/run-all": reply(202, { ids: [50] }) });
    let asked = 0;
    const plain = server.mock.getMockImplementation()!;
    server.mock.mockImplementation((url: string, init: RequestInit = {}) => {
      if (url !== "/api/exceptions/runs/50") return plain(url, init);
      asked += 1;
      if (asked === 1) return new Promise<Response>((resolve) => { late = resolve; });
      return Promise.resolve(new Response(JSON.stringify({ run: run({ state: "done", outcome: "done", finished_at: NOW, result: sentToImmich }) }), { status: 200 }));
    });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    await userEvent.click(within(row).getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(asked).toBe(1));
    await userEvent.click(screen.getByRole("button", { name: "Run all now" }));
    expect(await within(row).findByText(`Ran now, just now: ${sentToImmich}`)).toBeInTheDocument();
    late(new Response(JSON.stringify({ run: run({ state: "running", result: waitingLine }) }), { status: 200 }));
    await new Promise((done) => setTimeout(done, 20));
    expect(within(row).getByText(`Ran now, just now: ${sentToImmich}`)).toBeInTheDocument();
    expect(within(row).queryByText(waitingLine)).not.toBeInTheDocument();
  });

  it("runs a group's photos on its Run now and says how their runs went", async () => {
    const ended = (id: number, item: number, outcome: ExceptionRun["outcome"]) =>
      run({ id, kind: "backfill", item_id: item, state: outcome === "failed" ? "failed" : "done", outcome, finished_at: NOW - 30, result: "Backfill: nothing changed." });
    const routes: Record<string, unknown> = {};
    for (const [id, item, outcome] of [[61, 21, "done"], [62, 22, "unchanged"], [63, 23, "unchanged"], [64, 24, "failed"]] as const) {
      routes[`POST /api/exceptions/backfill/${item}/run`] = reply(202, { run: run({ id, kind: "backfill", item_id: item }) });
      routes[`GET /api/exceptions/runs/${id}`] = { run: ended(id, item, outcome) };
    }
    const server = onIt([backfillGroup], routes);
    const group = await screen.findByRole("region", { name: "Waiting for Immich" });
    expect(within(group).getAllByRole("button").map((button) => button.textContent)).toEqual(["Show 16", "Run now"]);
    await userEvent.click(within(group).getByRole("button", { name: "Run now" }));
    expect(await within(group).findByText("Last run: just now: 1 done, 2 unchanged, 1 failed.")).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/24/run")).toHaveLength(1);
  });

  it("follows the group's runs it queued when a later one is refused, and shows both", async () => {
    const server = onIt([backfillGroup], {
      "POST /api/exceptions/backfill/21/run": reply(202, { run: run({ id: 61, kind: "backfill", item_id: 21 }) }),
      "GET /api/exceptions/runs/61": { run: run({ id: 61, kind: "backfill", item_id: 21, state: "done", outcome: "done", started_at: NOW - 40, finished_at: NOW - 30, result: "Backfill: Immich holds it now." }) },
      "POST /api/exceptions/backfill/22/run": reply(409, { error: "Darkroom has no step to run now for this photo." }),
    });
    const group = await screen.findByRole("region", { name: "Waiting for Immich" });
    await userEvent.click(within(group).getByRole("button", { name: "Run now" }));
    expect(await within(group).findByText("Last run: just now: 1 done.")).toBeInTheDocument();
    expect(within(group).getByRole("alert")).toHaveTextContent("Darkroom has no step to run now for this photo.");
    expect(server.sent("GET /api/exceptions/runs/61")).toHaveLength(1);
    expect(server.sent("POST /api/exceptions/backfill/23/run")).toHaveLength(0);
    expect(within(group).getByRole("button", { name: "Run now" })).toBeEnabled();
  });

  it("shows only the refusal when a group's first run is refused", async () => {
    onIt([backfillGroup], { "POST /api/exceptions/backfill/21/run": reply(409, { error: "Darkroom has no step to run now for this photo." }) });
    const group = await screen.findByRole("region", { name: "Waiting for Immich" });
    await userEvent.click(within(group).getByRole("button", { name: "Run now" }));
    expect(await within(group).findByRole("alert")).toHaveTextContent("Darkroom has no step to run now for this photo.");
    expect(within(group).queryByText(/^Last run/)).not.toBeInTheDocument();
  });

  it("queues everything on Run all now, keeps the buttons off until every run ends, then says how they went", async () => {
    let finish = false;
    const server = onIt([readBack, pendingItem], {
      "POST /api/exceptions/run-all": reply(202, { ids: [50, 51] }),
      "GET /api/exceptions/runs/50": { run: run({ state: "done", outcome: "done", finished_at: NOW, result: sentToImmich }) },
      "GET /api/exceptions/runs/51": () => ({ run: finish ? run({ id: 51, kind: "backfill", item_id: 4, state: "done", outcome: "nothing", finished_at: NOW, result: "Nothing to run now." }) : run({ id: 51, kind: "backfill", item_id: 4, state: "running" }) }),
    });
    const card = await screen.findByRole("region", { name: "Import tick" });
    await userEvent.click(within(card).getByRole("button", { name: "Run all now" }));
    expect(await within(screen.getByRole("listitem", { name: "IMG_1082.HEIC" })).findByText(`Ran now, just now: ${sentToImmich}`)).toBeInTheDocument();
    await waitFor(() => expect(within(screen.getByRole("listitem", { name: "IMG_5120.JPG" })).getByRole("button", { name: "Run now" })).toBeDisabled());
    expect(within(card).getByRole("button", { name: "Run all now" })).toBeDisabled();
    finish = true;
    expect(await within(card).findByText("Ran now, just now: 1 done, 1 with nothing to run.")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Run all now" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/run-all")).toHaveLength(1);
  });

  it("shows a later run's result on Run all now while an earlier one still waits for a busy account", async () => {
    const busy = "Waiting for an import of this photo's Google account to finish.";
    let finish = false;
    onIt([readBack, pendingItem], {
      "POST /api/exceptions/run-all": reply(202, { ids: [50, 51] }),
      "GET /api/exceptions/runs/50": () => ({ run: finish ? run({ state: "done", outcome: "done", started_at: NOW, finished_at: NOW, result: sentToImmich }) : run({ result: busy }) }),
      "GET /api/exceptions/runs/51": { run: run({ id: 51, kind: "backfill", item_id: 4, state: "done", outcome: "done", started_at: NOW, finished_at: NOW, result: "Backfill: Immich holds it now." }) },
    });
    const card = await screen.findByRole("region", { name: "Import tick" });
    await userEvent.click(within(card).getByRole("button", { name: "Run all now" }));
    expect(await within(screen.getByRole("listitem", { name: "IMG_5120.JPG" })).findByText("Ran now, just now: Backfill: Immich holds it now.")).toBeInTheDocument();
    expect(within(screen.getByRole("listitem", { name: "IMG_1082.HEIC" })).getByText(busy)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Run all now" })).toBeDisabled();
    finish = true;
    expect(await within(card).findByText("Ran now, just now: 2 done.")).toBeInTheDocument();
  });

  it("reads the import tick again every 10 seconds, and keeps the last one when a read fails", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    let answer: unknown = { running: true, finished_at: NOW - 300 };
    const server = onIt([readBack], { "GET /api/imports/tick": () => answer });
    const card = await screen.findByRole("region", { name: "Import tick" });
    expect(within(card).getByText("Last tick finished at 11:55, its hold steps first. A tick is running now.")).toBeInTheDocument();
    answer = reply(500, { error: "down" });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(within(card).getByText("Last tick finished at 11:55, its hold steps first. A tick is running now.")).toBeInTheDocument();
    expect(screen.getByRole("listitem", { name: "IMG_1082.HEIC" })).toBeInTheDocument();
    answer = { running: false, finished_at: NOW - 60 };
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await within(card).findByText("Last tick finished at 11:59, its hold steps first. Next tick in under a minute.")).toBeInTheDocument();
    const asked = server.sent("GET /api/imports/tick").length;
    cleanup();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(server.sent("GET /api/imports/tick")).toHaveLength(asked);
  });

  it("names the tick's day from when it was read, on a page left open past midnight", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    onIt([readBack], { "GET /api/imports/tick": { running: true, finished_at: NOW - 300 } });
    const card = await screen.findByRole("region", { name: "Import tick" });
    expect(within(card).getByText("Last tick finished at 11:55, its hold steps first. A tick is running now.")).toBeInTheDocument();
    vi.setSystemTime(new Date((NOW + 13 * 3600) * 1000));
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await within(card).findByText("Last tick finished yesterday 11:55, its hold steps first. A tick is running now.")).toBeInTheDocument();
  });

  it("reads the import tick again when Run all now ends", async () => {
    let answer: unknown = { running: true, finished_at: NOW - 300 };
    onIt([readBack], {
      "GET /api/imports/tick": () => answer,
      "POST /api/exceptions/run-all": reply(202, { ids: [50] }),
      "GET /api/exceptions/runs/50": () => {
        answer = { running: false, finished_at: NOW - 60 };
        return { run: run({ state: "done", outcome: "done", started_at: NOW, finished_at: NOW, result: sentToImmich }) };
      },
    });
    const card = await screen.findByRole("region", { name: "Import tick" });
    await userEvent.click(within(card).getByRole("button", { name: "Run all now" }));
    expect(await within(card).findByText("Last tick finished at 11:59, its hold steps first. Next tick in under a minute.")).toBeInTheDocument();
  });

  it("says so when Run all now is refused", async () => {
    onIt([readBack], { "POST /api/exceptions/run-all": reply(500, { error: "down" }) });
    const card = await screen.findByRole("region", { name: "Import tick" });
    await userEvent.click(within(card).getByRole("button", { name: "Run all now" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent("down");
  });

  it("offers a retry when the import tick can't be read", async () => {
    onIt([readBack], { "GET /api/imports/tick": reply(500, { error: "down" }) });
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("shows no tick card and no Run now on Needs you", async () => {
    const server = show();
    await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
    expect(screen.queryByRole("region", { name: "Import tick" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Run now" })).not.toBeInTheDocument();
    expect(server.sent("GET /api/imports/tick")).toHaveLength(0);
  });
});

const missing: ExceptionRow = {
  ...backfill, type: "backfill_missing", wrong: "The file is not a plain file in the folder any more.", actions: ["check_again", "leave_out"],
};
const missingDetail: ExceptionDetail = {
  ...missing, id: 4, state: "needs_you", runs: [], events: [], step: detail.step,
  backfill: { outcome: "exception", reason: "missing", checked_at: NOW - 600, listed: true, companions: [], accounts: [], decisions: [] },
};
const leftOut: ExceptionDetail = {
  ...missingDetail, type: "backfill_owner_declined", state: "finished", actions: ["undo"], wrong: "You chose to leave this photo out of Immich, so Darkroom does not send it.",
  backfill: { outcome: "owner_declined", reason: null, checked_at: NOW - 600, listed: false, companions: [], accounts: [],
    decisions: [{ id: 1, action: "leave_out", prior_reason: "missing", decided_by: jo.id, decided_at: NOW, undone_at: null, undone_by: null, sha1: null, prior_sha1: null, offset_minutes: null, taken_local: null, upload_name: null, companion_id: null, companion: null, account_id: null, account: null }] },
};
const backfillRun = (extra: Partial<ExceptionRun> = {}) => run({ id: 70, kind: "backfill", item_id: 4, ...extra });
const mapped = "Backfill: Immich holds it now.";
const refusals = [
  "This photo can't be left out of Immich: that is offered only for a photo that needs you for a reason Darkroom does not retry.",
  "Darkroom is checking this photo again now. Wait for that run to finish, then decide.",
  "This photo may already be in Immich, so it can't be left out.",
];

function needsYou(routes: Record<string, unknown> = {}) {
  let total = 3;
  const server = show({
    "GET /api/exceptions?state=needs_you": () => listing([pair, hold, missing], { total }),
    "GET /api/exceptions?state=needs_you&grouped=0&page=99999": () => listing([], { total, counts: { ...counts, state: { needs_you: total, on_it: 5 } } }),
    "GET /api/exceptions/backfill/4": missingDetail,
    ...routes,
  });
  return { ...server, drop: () => (total = 2), keep: () => (total = 3) };
}

describe("a backfill photo's actions", () => {
  it("offers Check again and Leave it out of Immich where the server does, says what they do, and links the detail", async () => {
    const server = needsYou();
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(screen.getByRole("region", { name: "File missing" })).toContainElement(row);
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Check again", "Leave it out of Immich", "Details"]);
    expect(within(row).getByRole("link", { name: "IMG_5120.JPG" })).toHaveAttribute("href", "/exceptions/backfill/4?state=needs_you");
    await explain(row);
    expect(within(row).getByText("Check again after putting it back, or leave it out of Immich.")).toBeInTheDocument();
    expect(server.sent("GET /api/exceptions/backfill/4")).toHaveLength(0);
    cleanup();
    show({ "GET /api/exceptions": listing([{ ...missing, type: "backfill_compound_conflict", actions: ["check_again"] }]) });
    const other = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(within(other).getAllByRole("button").map((button) => button.textContent)).toEqual(["Check again", "Details"]);
  });

  it("checks the photo again through Run now's run, shows the server's result line, and counts again", async () => {
    const { drop, ...server } = needsYou({
      "POST /api/exceptions/backfill/4/run": () => {
        drop();
        return reply(202, { run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": polled([backfillRun({ state: "running", result: "Waiting for this person's backfill batch to finish." }),
        backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped })]),
      "GET /api/exceptions/backfill/4": { ...missingDetail, type: "backfill_mapped", state: "finished", actions: [] },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Check again" }));
    expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/4/run")).toHaveLength(1);
    await waitFor(() => expect(screen.getByRole("heading", { name: "2 photos need you" })).toBeInTheDocument());
    await waitFor(() => expect(pending.count).toBe(2));
    await waitFor(() => expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Details"]));
    expect(within(row).getByRole("link", { name: "IMG_5120.JPG" })).toBeInTheDocument();
  });

  it("keeps Leave it out of Immich off while the photo is being checked again", async () => {
    needsYou({
      "POST /api/exceptions/backfill/4/run": reply(202, { run: backfillRun() }),
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "running", result: "Waiting for this person's backfill batch to finish." }) },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Check again" }));
    expect(await within(row).findByText("Waiting for this person's backfill batch to finish.")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Check again" })).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Leave it out of Immich" })).toBeDisabled();
  });

  it("leaves the photo out with a confirmation and Undo, counts again, and Undo puts its actions back and counts again", async () => {
    const { drop, keep, ...server } = needsYou({
      "POST /api/exceptions/backfill/4/leave-out": () => {
        drop();
        return { exception: leftOut };
      },
      "POST /api/exceptions/backfill/4/undo": () => {
        keep();
        return { exception: missingDetail };
      },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Leave it out of Immich" }));
    expect(await within(row).findByRole("status")).toHaveTextContent("Left out of Immich. Darkroom keeps the file as it is.");
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Undo", "Details"]);
    expect(within(row).getByRole("link", { name: "IMG_5120.JPG" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("heading", { name: "2 photos need you" })).toBeInTheDocument());
    await waitFor(() => expect(pending.count).toBe(2));
    await userEvent.click(within(row).getByRole("button", { name: "Undo" }));
    expect(await within(row).findByRole("button", { name: "Leave it out of Immich" })).toBeInTheDocument();
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Check again", "Leave it out of Immich", "Details"]);
    expect(within(row).queryByRole("status")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("heading", { name: "3 photos need you" })).toBeInTheDocument());
    await waitFor(() => expect(pending.count).toBe(3));
    expect(server.sent("POST /api/exceptions/backfill/4/leave-out")).toHaveLength(1);
    expect(server.sent("POST /api/exceptions/backfill/4/undo")).toHaveLength(1);
  });

  it("keeps a left-out photo's Undo in a group of photos through Hide and Show", async () => {
    const group = [4, 5, 6].map((id) => ({ ...missing, id, name: `IMG_${5120 + id}.JPG`, ids: [id] }));
    show({
      "GET /api/exceptions?state=needs_you": listing(group),
      "GET /api/exceptions/backfill/4": { ...missingDetail, id: 4 },
      "POST /api/exceptions/backfill/4/leave-out": { exception: { ...leftOut, id: 4 } },
    });
    const region = await screen.findByRole("region", { name: "File missing" });
    await userEvent.click(within(region).getByRole("button", { name: "Show 3" }));
    const row = within(region).getAllByRole("listitem")[0];
    await userEvent.click(within(row).getByRole("button", { name: "Leave it out of Immich" }));
    expect(await within(row).findByRole("button", { name: "Undo" })).toBeInTheDocument();
    await userEvent.click(within(region).getByRole("button", { name: "Hide" }));
    await userEvent.click(within(region).getByRole("button", { name: "Show 3" }));
    const again = within(region).getAllByRole("listitem")[0];
    expect(within(again).getByRole("button", { name: "Undo" })).toBeInTheDocument();
    expect(within(again).queryByRole("button", { name: "Leave it out of Immich" })).not.toBeInTheDocument();
  });

  it("shows each refusal from the server, changes nothing and keeps the buttons", async () => {
    for (const refusal of refusals) {
      cleanup();
      const server = needsYou({ "POST /api/exceptions/backfill/4/leave-out": reply(409, { error: refusal }) });
      const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
      await userEvent.click(within(row).getByRole("button", { name: "Leave it out of Immich" }));
      expect(await within(row).findByRole("alert")).toHaveTextContent(`${refusal} Reload the page to see where it is now.`);
      expect(within(row).getByRole("button", { name: "Leave it out of Immich" })).toBeEnabled();
      expect(within(row).queryByRole("status")).not.toBeInTheDocument();
      expect(server.sent("GET /api/exceptions?state=needs_you&grouped=0&page=99999")).toHaveLength(0);
    }
  });

  it("says so when leaving out fails, and when Check again is refused", async () => {
    needsYou({
      "POST /api/exceptions/backfill/4/leave-out": reply(500, {}),
      "POST /api/exceptions/backfill/4/run": reply(409, { error: "Darkroom has no step to run now for this kind of photo." }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Leave it out of Immich" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't leave it out of Immich (500)");
    await userEvent.click(within(row).getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(within(row).getAllByRole("alert").map((alert) => alert.textContent)).toContain("Darkroom has no step to run now for this kind of photo."));
  });

  it("never lets an older answer about the photo replace a newer one", async () => {
    let late: (answer: Response) => void = () => undefined;
    const server = needsYou({
      "POST /api/exceptions/backfill/4/run": reply(202, { run: backfillRun() }),
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "unchanged", finished_at: NOW, result: "Backfill: still needs you." }) },
      "POST /api/exceptions/backfill/4/leave-out": { exception: leftOut },
    });
    const plain = server.mock.getMockImplementation()!;
    server.mock.mockImplementation((url: string, init: RequestInit = {}) => {
      if (url === "/api/exceptions/backfill/4") return new Promise<Response>((resolve) => { late = resolve; });
      return plain(url, init);
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Check again" }));
    expect(await within(row).findByText("Ran now, just now: Backfill: still needs you.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Leave it out of Immich" }));
    expect(await within(row).findByRole("button", { name: "Undo" })).toBeInTheDocument();
    late(new Response(JSON.stringify(missingDetail), { status: 200 }));
    await new Promise((done) => setTimeout(done, 20));
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Undo", "Details"]);
  });
});

const changedRow: ExceptionRow = {
  ...missing, type: "backfill_changed", wrong: "The file in Blair's folder no longer has the bytes Darkroom recorded, so it was not sent to Immich.",
  actions: ["send_as_is", "check_again", "leave_out"],
};
const changedDetail: ExceptionDetail = { ...missingDetail, ...changedRow, id: 4, backfill: { ...missingDetail.backfill!, reason: "changed" } };
const sentDecision = {
  id: 2, action: "send_as_is" as const, prior_reason: "changed", decided_by: jo.id, decided_at: NOW, undone_at: null, undone_by: null, sha1: "b".repeat(40), prior_sha1: "a".repeat(40),
  offset_minutes: null, taken_local: null, upload_name: null, companion_id: null, companion: null, account_id: null, account: null,
};

describe("a backfill photo the owner sends", () => {
  it("offers Send it as it is now first, then Check again, Leave it out and Details, and says so", async () => {
    show({ "GET /api/exceptions": listing([changedRow]), "GET /api/exceptions/backfill/4": changedDetail });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(screen.getByRole("region", { name: "File changed on disk" })).toContainElement(row);
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Send it as it is now", "Check again", "Leave it out of Immich", "Details"]);
    expect(within(row).getByRole("button", { name: "Send it as it is now" })).toHaveClass("btn-primary");
    expect(within(row).getByRole("link", { name: "IMG_5120.JPG" })).toBeInTheDocument();
    await explain(row);
    expect(within(row).getByText("Send the file as it is now, check again after putting the old one back, or leave it out of Immich.")).toBeInTheDocument();
  });

  it("sends it as it is now, follows the run it queued and counts again", async () => {
    let total = 1;
    const server = show({
      "GET /api/exceptions?state=needs_you": () => listing([changedRow], { total }),
      "GET /api/exceptions?state=needs_you&grouped=0&page=99999": () => listing([], { total, counts: { ...counts, state: { needs_you: total, on_it: 5 } } }),
      "GET /api/exceptions/backfill/4": { ...changedDetail, type: "backfill_mapped", state: "finished", actions: [] },
      "POST /api/exceptions/backfill/4/send-as-is": () => {
        total = 0;
        return reply(202, { exception: { ...changedDetail, backfill: { ...changedDetail.backfill!, decisions: [sentDecision] } }, run: backfillRun() });
      },
      "GET /api/exceptions/runs/70": polled([backfillRun({ state: "running", result: "Waiting for this person's backfill batch to finish." }),
        backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped })]),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Send it as it is now" }));
    expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/4/send-as-is")).toHaveLength(1);
    expect(server.sent("POST /api/exceptions/backfill/4/run")).toHaveLength(0);
    await waitFor(() => expect(pending.count).toBe(0));
    await waitFor(() => expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Details"]));
  });

  it("supplies the capture time through a form and checks what it sends", async () => {
    const unreadable: ExceptionRow = { ...changedRow, type: "backfill_unreadable", actions: ["capture_time", "check_again", "leave_out"] };
    const server = show({
      "GET /api/exceptions": listing([unreadable]),
      "GET /api/exceptions/backfill/4": { ...changedDetail, ...unreadable },
      "POST /api/exceptions/backfill/4/capture-time": reply(202, { exception: { ...changedDetail, ...unreadable }, run: backfillRun() }),
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped }) },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await explain(row);
    expect(within(row).getByText("Supply the capture time, check again, or leave it out of Immich.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Supply the capture time" }));
    const form = within(row).getByRole("group", { name: "Supply the capture time" });
    await userEvent.click(within(row).getByRole("button", { name: "Send with this time" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Enter a date from 1 Jan 1900 through tomorrow");
    expect(server.sent("POST /api/exceptions/backfill/4/capture-time")).toHaveLength(0);
    await fireEvent.input(within(form).getByLabelText("Date"), { target: { value: "2019-09-04" } });
    await fireEvent.input(within(form).getByLabelText("Local time"), { target: { value: "08:30:15" } });
    await userEvent.selectOptions(within(form).getByLabelText("Sign"), "+");
    await userEvent.clear(within(form).getByLabelText("Hours"));
    await userEvent.type(within(form).getByLabelText("Hours"), "2");
    await userEvent.click(within(row).getByRole("button", { name: "Send with this time" }));
    expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/4/capture-time").map((request) => request.body)).toEqual([{ offset_minutes: 120, taken_local: "2019-09-04T08:30:15" }]);
    expect(within(row).queryByRole("group", { name: "Supply the capture time" })).not.toBeInTheDocument();
  });

  it("sends under a safe name, and shows a refusal and keeps the button", async () => {
    const refused: ExceptionRow = { ...changedRow, type: "backfill_name_refused", actions: ["safe_name", "leave_out"] };
    const refusal = "Darkroom is checking this photo again now. Wait for that run to finish, then decide.";
    const server = show({
      "GET /api/exceptions": listing([refused]),
      "GET /api/exceptions/backfill/4": { ...changedDetail, ...refused },
      "POST /api/exceptions/backfill/4/safe-name": reply(409, { error: refusal }),
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await explain(row);
    expect(within(row).getByText("Send it under a safe name, or leave it out of Immich.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Send under a safe name" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent(`${refusal} Reload the page to see where it is now.`);
    expect(within(row).getByRole("button", { name: "Send under a safe name" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/backfill/4/safe-name")).toHaveLength(1);
  });
});

describe("a backfill Live Photo the owner chooses for", () => {
  const unclear: ExceptionRow = { ...changedRow, type: "backfill_live_ambiguous", wrong: "Darkroom found more than one file that could be this photo's Live Photo companion.",
    actions: ["companion", "split", "check_again"] };
  const unclearDetail: ExceptionDetail = { ...changedDetail, ...unclear, id: 4, backfill: { ...changedDetail.backfill!, reason: "live_ambiguous", companions: [{ id: 5, name: "IMG_5120.MOV" }, { id: 6, name: "IMG_5120.MP4" }] } };
  const paired = { ...sentDecision, action: "companion" as const, prior_reason: "live_ambiguous", sha1: null, prior_sha1: null, companion_id: 6, companion: "IMG_5120.MP4" };

  it("offers Choose the companion first, then Send separately and Check again, and says so", async () => {
    show({ "GET /api/exceptions": listing([unclear]), "GET /api/exceptions/backfill/4": unclearDetail });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Choose the companion", "Send the still and the video as separate items", "Check again", "Details"]);
    await explain(row);
    expect(within(row).getByText("Choose its companion, send the still and the video as separate items, or check again.")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the companion" })).toHaveClass("btn-primary");
    expect(within(row).getByRole("button", { name: "Send the still and the video as separate items" })).not.toHaveClass("btn-primary");
  });

  it("loads the candidates, asks for one, sends the chosen companion and follows the run", async () => {
    const server = show({
      "GET /api/exceptions": listing([unclear]),
      "GET /api/exceptions/backfill/4": unclearDetail,
      "POST /api/exceptions/backfill/4/companion": reply(202, { exception: { ...unclearDetail, actions: ["check_again"], backfill: { ...unclearDetail.backfill!, decisions: [paired] } }, run: backfillRun() }),
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped }) },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the companion" }));
    const form = await within(row).findByRole("group", { name: "Choose the companion" });
    expect(within(form).getAllByRole("radio").map((radio) => radio.closest("label")?.textContent?.trim())).toEqual(["IMG_5120.MOV", "IMG_5120.MP4"]);
    await userEvent.click(within(row).getByRole("button", { name: "Send as one Live Photo" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Choose the photo that belongs with this one.");
    expect(server.sent("POST /api/exceptions/backfill/4/companion")).toHaveLength(0);
    await userEvent.click(within(form).getByRole("radio", { name: "IMG_5120.MP4" }));
    await userEvent.click(within(row).getByRole("button", { name: "Send as one Live Photo" }));
    expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/4/companion").map((request) => request.body)).toEqual([{ companion_id: 6 }]);
    expect(within(row).queryByRole("group", { name: "Choose the companion" })).not.toBeInTheDocument();
  });

  it("says there is no photo left to pair with instead of opening an empty form", async () => {
    const server = show({ "GET /api/exceptions": listing([unclear]), "GET /api/exceptions/backfill/4": { ...unclearDetail, backfill: { ...unclearDetail.backfill!, companions: [] } } });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the companion" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("No photo is left to pair with this one. Reload the page to see where it is now.");
    expect(within(row).queryByRole("group", { name: "Choose the companion" })).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the companion" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/backfill/4/companion")).toHaveLength(0);
  });

  it("says it couldn't load the companions and opens no form when the detail fails", async () => {
    const server = show({ "GET /api/exceptions": listing([unclear]), "GET /api/exceptions/backfill/4": reply(500, {}) });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the companion" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't load the companions");
    expect(within(row).queryByRole("group", { name: "Choose the companion" })).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the companion" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/backfill/4/companion")).toHaveLength(0);
  });

  it("cancels the companion form without sending anything", async () => {
    const server = show({ "GET /api/exceptions": listing([unclear]), "GET /api/exceptions/backfill/4": unclearDetail });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the companion" }));
    await within(row).findByRole("group", { name: "Choose the companion" });
    await userEvent.click(within(row).getByRole("button", { name: "Cancel" }));
    expect(within(row).queryByRole("group", { name: "Choose the companion" })).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the companion" })).toHaveFocus();
    expect(server.sent("POST /api/exceptions/backfill/4/companion")).toHaveLength(0);
  });

  for (const [type, action, label, path] of [
    ["backfill_live_ambiguous", "split", "Send the still and the video as separate items", "split"],
    ["backfill_live_partial", "half_alone", "Send the half that is here alone", "half-alone"],
    ["backfill_compound_conflict", "accept_parts", "Accept Immich’s parts as they are", "accept-parts"],
    ["backfill_compound_conflict", "new_live", "Send this pair as a new Live Photo", "new-live-photo"],
  ] as const) {
    it(`${label} queues its run and follows it`, async () => {
      const live: ExceptionRow = { ...changedRow, type, actions: [action, "check_again"] };
      const server = show({
        "GET /api/exceptions": listing([live]),
        "GET /api/exceptions/backfill/4": { ...changedDetail, ...live },
        [`POST /api/exceptions/backfill/4/${path}`]: reply(202, { exception: { ...changedDetail, ...live, actions: ["check_again"] }, run: backfillRun() }),
        "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped }) },
      });
      const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
      expect(within(row).getByRole("button", { name: label })).toHaveClass("btn-primary");
      await userEvent.click(within(row).getByRole("button", { name: label }));
      expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
      expect(server.sent(`POST /api/exceptions/backfill/4/${path}`)).toHaveLength(1);
    });
  }

  it("shows a refusal and keeps the choice", async () => {
    const refusal = "You already chose how to send this Live Photo. Check again sends it that way.";
    const partial: ExceptionRow = { ...changedRow, type: "backfill_live_partial", actions: ["half_alone", "check_again", "leave_out"] };
    show({ "GET /api/exceptions": listing([partial]), "GET /api/exceptions/backfill/4": { ...changedDetail, ...partial },
      "POST /api/exceptions/backfill/4/half-alone": reply(409, { error: refusal }) });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await explain(row);
    expect(within(row).getByText("Send the half that is here alone, check again, or leave it out of Immich.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Send the half that is here alone" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent(`${refusal} Reload the page to see where it is now.`);
    expect(within(row).getByRole("button", { name: "Send the half that is here alone" })).toBeEnabled();
  });
});

describe("a backfill photo's last choices", () => {
  const unknown: ExceptionRow = { ...changedRow, type: "backfill_no_source_account", wrong: "Immich holds it, but Darkroom doesn't know which Google account it came from.",
    actions: ["source_account", "off_pixels"] };
  const accounts = [{ id: 1, email: "family@x.test" }, { id: 2, email: "work@x.test" }];
  const unknownDetail: ExceptionDetail = { ...changedDetail, ...unknown, id: 4, backfill: { ...changedDetail.backfill!, outcome: "mapped", reason: "no_source_account", accounts } };
  const chosen = { ...sentDecision, action: "source_account" as const, prior_reason: "no_source_account", sha1: null, prior_sha1: null, account_id: 2, account: "work@x.test" };

  for (const [type, action, label, path, you] of [
    ["backfill_unusable", "send_new", "Send a new copy to this person’s library", "new-copy", "Send a new copy to this person’s library, check again, or leave it out of Immich."],
    ["backfill_not_in_immich", "send_to_immich", "Send it to Immich", "send-to-immich", "Send it to Immich, or check again."],
    ["backfill_pixel_refused", "retry_pixels", "Retry moving the Pixel copies", "retry-pixels", "Retry moving the Pixel copies, or check again."],
    ["backfill_export_unfinished", "send_alone", "Send without its companions", "send-alone", "Send it without its companions."],
  ] as const) {
    it(`${label} comes first, queues its run and follows it`, async () => {
      const extra = type === "backfill_unusable" ? ["check_again", "leave_out"] : type === "backfill_export_unfinished" ? [] : ["check_again"];
      const row: ExceptionRow = { ...changedRow, type, actions: [action, ...extra] };
      const server = show({
        "GET /api/exceptions": listing([row]),
        "GET /api/exceptions/backfill/4": { ...changedDetail, ...row },
        [`POST /api/exceptions/backfill/4/${path}`]: reply(202, { exception: { ...changedDetail, ...row, actions: ["check_again"] }, run: backfillRun() }),
        "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped }) },
      });
      const item = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
      await explain(item);
      expect(within(item).getByText(you)).toBeInTheDocument();
      expect(within(item).getByRole("button", { name: label })).toHaveClass("btn-primary");
      await userEvent.click(within(item).getByRole("button", { name: label }));
      expect(await within(item).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
      expect(server.sent(`POST /api/exceptions/backfill/4/${path}`)).toHaveLength(1);
    });
  }

  it("asks which Google account, sends the chosen one and follows the run", async () => {
    const server = show({
      "GET /api/exceptions": listing([unknown]),
      "GET /api/exceptions/backfill/4": unknownDetail,
      "POST /api/exceptions/backfill/4/source-account": reply(202, { exception: { ...unknownDetail, actions: [], backfill: { ...unknownDetail.backfill!, decisions: [chosen] } }, run: backfillRun() }),
      "GET /api/exceptions/runs/70": { run: backfillRun({ state: "done", step: "backfill", outcome: "done", finished_at: NOW, result: mapped }) },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await explain(row);
    expect(within(row).getByText("Choose the Google account it came from, or leave it off the Pixels.")).toBeInTheDocument();
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Choose the Google account", "Leave it off the Pixels", "Details"]);
    await userEvent.click(within(row).getByRole("button", { name: "Choose the Google account" }));
    const form = await within(row).findByRole("group", { name: "Choose the Google account" });
    expect(within(form).getAllByRole("radio").map((radio) => radio.closest("label")?.textContent?.trim())).toEqual(["family@x.test", "work@x.test"]);
    await userEvent.click(within(row).getByRole("button", { name: "Use this account" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Choose the Google account this photo came from.");
    expect(server.sent("POST /api/exceptions/backfill/4/source-account")).toHaveLength(0);
    await userEvent.click(within(form).getByRole("radio", { name: "work@x.test" }));
    await userEvent.click(within(row).getByRole("button", { name: "Use this account" }));
    expect(await within(row).findByText(`Ran now, just now: ${mapped}`)).toBeInTheDocument();
    expect(server.sent("POST /api/exceptions/backfill/4/source-account").map((request) => request.body)).toEqual([{ account_id: 2 }]);
  });

  it("says no Google account is left instead of opening an empty form", async () => {
    const server = show({ "GET /api/exceptions": listing([unknown]), "GET /api/exceptions/backfill/4": { ...unknownDetail, backfill: { ...unknownDetail.backfill!, accounts: [] } } });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the Google account" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("No Google account serves this person now. Reload the page to see where it is now.");
    expect(within(row).queryByRole("group", { name: "Choose the Google account" })).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the Google account" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/backfill/4/source-account")).toHaveLength(0);
  });

  it("says it couldn't load the Google accounts and opens no form when the detail fails", async () => {
    const server = show({ "GET /api/exceptions": listing([unknown]), "GET /api/exceptions/backfill/4": reply(500, {}) });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the Google account" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("Couldn't load the Google accounts");
    expect(within(row).queryByRole("group", { name: "Choose the Google account" })).not.toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Choose the Google account" })).toBeEnabled();
    expect(server.sent("POST /api/exceptions/backfill/4/source-account")).toHaveLength(0);
  });

  it("cancels the account form without sending anything", async () => {
    const server = show({ "GET /api/exceptions": listing([unknown]), "GET /api/exceptions/backfill/4": unknownDetail });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the Google account" }));
    await within(row).findByRole("group", { name: "Choose the Google account" });
    await userEvent.click(within(row).getByRole("button", { name: "Cancel" }));
    expect(within(row).getByRole("button", { name: "Choose the Google account" })).toHaveFocus();
    expect(server.sent("POST /api/exceptions/backfill/4/source-account")).toHaveLength(0);
  });

  it("leaves it off the Pixels at once and counts again", async () => {
    const finished = { ...unknownDetail, type: "backfill_mapped", state: "finished" as const, wrong: "Immich holds this photo, and you chose to leave it off the Pixels.", actions: [] };
    const server = show({
      "GET /api/exceptions": listing([unknown]),
      "GET /api/exceptions/backfill/4": unknownDetail,
      "POST /api/exceptions/backfill/4/off-pixels": { exception: finished },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Leave it off the Pixels" }));
    await waitFor(() => expect(within(row).queryByRole("button", { name: "Leave it off the Pixels" })).not.toBeInTheDocument());
    expect(server.sent("POST /api/exceptions/backfill/4/off-pixels")).toHaveLength(1);
  });

  it("retries a failed export's import and says what happens next", async () => {
    const failed: ExceptionRow = { ...changedRow, type: "backfill_export_unfinished", export_id: 9, actions: ["retry_import"] };
    const server = show({
      "GET /api/exceptions": listing([failed]),
      "GET /api/exceptions/backfill/4": { ...changedDetail, ...failed },
      "POST /api/exports/9/import": { export_id: 9, status: "importing", stage: null, per_part: false },
    });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await explain(row);
    expect(within(row).getByText("Retry the export’s import.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Retry the export’s import" }));
    expect(await within(row).findByText("Darkroom is importing the export again and backfills this photo once that import finishes.")).toBeInTheDocument();
    expect(server.sent("POST /api/exports/9/import")).toHaveLength(1);
  });

  it("shows a refusal and keeps the choice", async () => {
    const refusal = "That Google account doesn't serve this person: choose one of the accounts listed for the photo.";
    show({ "GET /api/exceptions": listing([unknown]), "GET /api/exceptions/backfill/4": unknownDetail,
      "POST /api/exceptions/backfill/4/source-account": reply(409, { error: refusal }) });
    const row = await screen.findByRole("listitem", { name: "IMG_5120.JPG" });
    await userEvent.click(within(row).getByRole("button", { name: "Choose the Google account" }));
    const form = await within(row).findByRole("group", { name: "Choose the Google account" });
    await userEvent.click(within(form).getByRole("radio", { name: "family@x.test" }));
    await userEvent.click(within(row).getByRole("button", { name: "Use this account" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent(`${refusal} Reload the page to see where it is now.`);
    expect(within(row).getByRole("group", { name: "Choose the Google account" })).toBeInTheDocument();
  });
});
