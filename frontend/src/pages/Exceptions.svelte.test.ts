// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExceptionDecision, ExceptionDetail, ExceptionRow, Exceptions as ExceptionList } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { pending, refreshPending } from "$lib/pending.svelte";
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
    hold: "unknown_offset", facts: { wall_clock: "2026-09-12T14:03:22", google_utc: null, place_known: false }, decisions: [], enrichment_gap: null,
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
    ...routes,
  });
  vi.stubGlobal("fetch", server.mock);
  render(Exceptions);
  return server;
}

beforeEach(() => {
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
    expect(screen.getByRole("heading", { name: "3 photos need you" })).toBeInTheDocument();
    expect(within(row).getByText("Jo Example · Import · Takeout export #9")).toBeInTheDocument();
    expect(within(row).getByText("Missing time zone")).toBeInTheDocument();
    expect(within(row).getByText("Waits for you. It never guesses a time zone.")).toBeInTheDocument();
    expect(within(row).getByText("Supply the offset, use Google’s time, or skip.")).toBeInTheDocument();
    expect(row.querySelector("img")).toHaveAttribute("src", "/api/exceptions/hold/7/thumb");
    expect(await within(row).findByText("12 Sep 2026, 14:03:22")).toBeInTheDocument();
    expect(within(row).getAllByRole("button").map((button) => button.textContent)).toEqual(["Supply the offset", "Use Google’s time", "Skip"]);
    expect(server.sent("GET /api/exceptions?state=needs_you")).toHaveLength(1);
    expect(pending.count).toBe(3);
  });

  it("offers Compare for a possible duplicate and opens today's pair view for that pair, with a way back", async () => {
    show({ "GET /api/review": { reviews: [], pending: 0, before: 0 } });
    const row = await screen.findByRole("listitem", { name: "IMG_0101.JPG" });
    expect(within(row).getByText("Unmatched · Import · Takeout export #1")).toBeInTheDocument();
    expect(within(row).getByText("Keeps both files aside. Nothing is removed until you decide.")).toBeInTheDocument();
    expect(within(row).getByText("Compare the two, then keep both or reassign.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Compare" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare=3");
    expect(await screen.findByRole("heading", { level: 1, name: "Possible duplicates" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "← Exceptions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate");
  });

  it("keeps Past decisions and their Undo reachable from possible duplicates when no pair is pending", async () => {
    show({ "GET /api/exceptions": listing([]), "GET /api/review?status=pending": { reviews: [], pending: 0, before: 0 }, "GET /api/review": { reviews: [], pending: 0, before: 0 } }, "/exceptions?type=possible_duplicate");
    expect(await screen.findByText("Nothing matches these filters.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Past decisions" }));
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?compare");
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
    expect(within(row).getByText("File changed on disk")).toBeInTheDocument();
    expect(within(row).getByText("Does not try it again by itself: backfill runs skip it until you choose.")).toBeInTheDocument();
    expect(within(row).queryByText("You")).not.toBeInTheDocument();
    expect(within(row).queryByRole("button")).not.toBeInTheDocument();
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
  });

  it("shows the first five rows and the rest on Show N more", async () => {
    const many = Array.from({ length: 7 }, (_, index) => ({ ...hold, id: 20 + index, name: `IMG_${20 + index}.HEIC`, ids: [20 + index] }));
    show({ "GET /api/exceptions": listing(many) });
    await screen.findByRole("listitem", { name: "IMG_20.HEIC" });
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
    await userEvent.click(screen.getByRole("button", { name: "Show 2 more" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(7);
    expect(screen.queryByRole("button", { name: /^Show \d+ more$/ })).not.toBeInTheDocument();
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
  it("are type buttons with counts and person and source selects with counts, all kept in the address", async () => {
    show();
    const types = await screen.findByRole("group", { name: "Type" });
    expect(within(types).getAllByRole("button").map((button) => button.textContent)).toEqual(["All 3", "File changed on disk 1", "Missing time zone 1", "Possible duplicate 1"]);
    expect(within(types).getByRole("button", { name: "All 3" })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(within(types).getByRole("button", { name: "Missing time zone 1" }));
    expect(router.search).toBe("?type=unknown_offset");
    await waitFor(() => expect(within(screen.getByRole("group", { name: "Type" })).getByRole("button", { name: "Missing time zone 1" })).toHaveAttribute("aria-pressed", "true"));
    expect([...screen.getByLabelText("Person").querySelectorAll("option")].map((option) => option.textContent)).toEqual(["Everyone (3)", "Jo Example (1)", "Sam Example (1)", "Unmatched (1)"]);
    await userEvent.selectOptions(screen.getByLabelText("Person"), "Sam Example (1)");
    expect(router.search).toBe("?type=unknown_offset&person=2");
    expect([...screen.getByLabelText("Source").querySelectorAll("option")].map((option) => option.textContent)).toEqual(["All sources (3)", "Import (2)", "Backfill (1)"]);
    await userEvent.selectOptions(screen.getByLabelText("Source"), "Backfill (1)");
    expect(router.search).toBe("?type=unknown_offset&person=2&source=backfill");
    await userEvent.selectOptions(screen.getByLabelText("Source"), "All sources (3)");
    expect(router.search).toBe("?type=unknown_offset&person=2");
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

  it("show the chosen type even when none are left", async () => {
    show({}, "/exceptions?type=not_settled");
    const types = await screen.findByRole("group", { name: "Type" });
    expect(within(types).getByRole("button", { name: "Metadata still differs 0" })).toHaveAttribute("aria-pressed", "true");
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
    expect(within(row).getByText("Skipped")).toBeInTheDocument();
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
    expect(within(row).getByText("In Immich’s trash")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(within(row).queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("says there is no clock in the file, with a reason that agrees, and shows Google's time only as Google's", async () => {
    show({ "GET /api/exceptions/hold/7": { ...detail, hold: { ...detail.hold!, facts: { wall_clock: null, file_utc: null, google_utc: 1789214602, place_known: false } } } });
    const row = await screen.findByRole("listitem", { name: "IMG_1082.HEIC" });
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
    await userEvent.click(within(screen.getByRole("group", { name: "Type" })).getByRole("button", { name: "Missing time zone 1" }));
    expect(await screen.findByRole("heading", { name: "1 photo needs you" })).toBeInTheDocument();
    answer!(new Response(JSON.stringify(listing([], { total: 9, counts: { ...counts, state: { needs_you: 9, on_it: 9 }, type: { unknown_offset: 9 } } }))));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("heading", { name: "1 photo needs you" })).toBeInTheDocument();
    expect(within(screen.getByRole("group", { name: "Type" })).getByRole("button", { name: "Missing time zone 1" })).toBeInTheDocument();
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
    await userEvent.click(await screen.findByRole("button", { name: "Show the 150" }));
    const first = await screen.findByRole("listitem", { name: "IMG_1.HEIC" });
    await userEvent.click(within(first).getByRole("button", { name: "Skip" }));
    expect(await within(first).findByRole("status")).toHaveTextContent("Skipped.");
    await userEvent.click(screen.getByRole("button", { name: "Show 95 more" }));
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
    await userEvent.click(await screen.findByRole("button", { name: "Show the 101" }));
    const first = await screen.findByRole("listitem", { name: "IMG_1.HEIC" });
    await userEvent.click(within(first).getByRole("button", { name: "Skip" }));
    expect(await within(first).findByRole("status")).toHaveTextContent("Skipped.");
    await userEvent.click(screen.getByRole("button", { name: "Show 95 more" }));
    await userEvent.click(await screen.findByRole("button", { name: "Show more of the 100" }));
    expect(await screen.findByRole("listitem", { name: "IMG_101.HEIC" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem", { name: /^IMG_\d+\.HEIC$/ })).toHaveLength(101);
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
    await userEvent.click(await screen.findByRole("button", { name: "Show the 150" }));
    await userEvent.click(within(await screen.findByRole("listitem", { name: "IMG_1.HEIC" })).getByRole("button", { name: "Skip" }));
    await userEvent.click(screen.getByRole("button", { name: "Show 95 more" }));
    expect(await screen.findByRole("button", { name: "Show more of the 149" })).toBeInTheDocument();
  });
});

describe("Darkroom is on it", () => {
  it("lists rows read only with their next step, and a group of more than 3 opens on Show the N", async () => {
    const members = waiting.ids.map((id) => ({ ...waiting, id, count: 1, ids: [id], name: `held-${id}.jpg` }));
    const server = show({
      "GET /api/exceptions?state=on_it": listing([waiting], { state: "on_it" }),
      "GET /api/exceptions?state=on_it&type=waiting_sidecar&person=1&source=import&grouped=0&page=0": listing(members, { state: "on_it", grouped: false }),
    }, "/exceptions?state=on_it");
    const group = await screen.findByRole("listitem", { name: "5 photos" });
    expect(screen.getByRole("heading", { name: "5 photos in progress" })).toBeInTheDocument();
    expect(within(group).getByText("Next")).toBeInTheDocument();
    expect(within(group).getByText("Darkroom imports it with the part that holds its metadata file.")).toBeInTheDocument();
    expect(within(group).getByText(/^Oldest since /)).toBeInTheDocument();
    expect(group.querySelector("img")).toHaveAttribute("src", "/api/exceptions/part_entry/1/thumb");
    await userEvent.click(within(group).getByRole("button", { name: "Show the 5" }));
    expect(await screen.findByRole("listitem", { name: "held-1.jpg" })).toBeInTheDocument();
    expect(within(screen.getByRole("listitem", { name: "held-1.jpg" })).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("listitem", { name: "5 photos" })).not.toBeInTheDocument();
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
    await userEvent.click(await screen.findByRole("button", { name: "Show the 150" }));
    await userEvent.click(await screen.findByRole("button", { name: "Show 95 more" }));
    await userEvent.click(screen.getByRole("button", { name: "Show more of the 150" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("down");
  });

  it("says when Darkroom has nothing in progress", async () => {
    show({ "GET /api/exceptions?state=on_it&source=pixel": listing([], { state: "on_it" }) }, "/exceptions?state=on_it&source=pixel");
    expect(await screen.findByText("Nothing matches these filters.")).toBeInTheDocument();
  });
});
