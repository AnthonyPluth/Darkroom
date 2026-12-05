// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReviewDetail, ReviewSummary } from "$lib/api-types";
import { pending as waiting } from "$lib/pending.svelte";
import { viewport } from "$lib/viewport.svelte";
import { jo, reply, sam, serve } from "../test/server";
import ComparePair from "./ComparePair.svelte";

const NOW = 1_000_000;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(NOW * 1000));
});
afterEach(() => {
  viewport.desktop = true;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const pending: ReviewSummary = {
  id: 7, status: "pending", decision_id: 70, export_id: 1, account_id: 11, tier: 4, reason: "perceptual distance 2, 1 s apart", decided_at: NOW - 100,
  reversed: false, resolved_at: null, undo_until: null, kept_in_immich: false, name: "IMG_2431.jpg", library_name: "IMG_2431.HEIC", person_id: 1, kept_item_id: null, kept_person_id: null, decided_by_person_id: null,
};
const kept: ReviewSummary = { ...pending, id: 5, status: "kept_both", name: "IMG_2102.jpg", library_name: "IMG_2102.HEIC", resolved_at: NOW - 60, undo_until: NOW + 1000, kept_item_id: 50, kept_person_id: 1 };
const old: ReviewSummary = { ...pending, id: 4, status: "kept_both", name: "PXL_1.jpg", library_name: "IMG_1.HEIC", resolved_at: NOW - 20 * 86_400, undo_until: NOW - 6 * 86_400 };
const detail: ReviewDetail = {
  review: pending,
  library: { item_id: 3, person_id: 1, source: "phone", name: "IMG_2431.HEIC", path: "originals/IMG_2431.HEIC", bytes: 3_355_443, captured_utc: 1, captured_local: "2026-09-12T14:03:22", offset_minutes: 120, make: "Apple", model: "iPhone 15", width: 4032, height: 3024, duration_ms: null, is_video: false },
  export: { name: "IMG_2431.jpg", path: "Takeout/IMG_2431.jpg", held: true, bytes: 1_153_434, captured_utc: 1, captured_local: "2026-09-12T14:03:22", offset_minutes: 120, make: "Apple", model: "iPhone 15", width: 4032, height: 3024, duration_ms: null, is_video: false },
  phash_distance: 2, served_people: [{ id: 1, name: "Jo Example" }, { id: 2, name: "Sam Example" }], default_person_id: 1,
};
function routes(extra: Record<string, unknown> = {}) {
  return {
    "GET /api/review?status=pending": { reviews: [pending], pending: 1, before: 0 },
    "GET /api/review?status=kept_both": { reviews: [old, kept], pending: 1, before: 0 },
    "GET /api/people": { people: [jo, sam] },
    "GET /api/review/7": detail,
    ...extra,
  };
}

function show(extra: Record<string, unknown> = {}) {
  const server = serve(routes(extra));
  vi.stubGlobal("fetch", server.mock);
  render(ComparePair, { start: 1 });
  return server;
}

it("starts at the pair it was opened for and counts its place in the queue", async () => {
  const first: ReviewSummary = { ...pending, id: 3, name: "IMG_1000.jpg" };
  const server = serve(routes({
    "GET /api/review?status=pending": { reviews: [first, pending], pending: 2, before: 0 },
    "GET /api/review?status=pending&after=6": { reviews: [pending], pending: 2, before: 1 },
  }));
  vi.stubGlobal("fetch", server.mock);
  render(ComparePair, { start: 7 });
  const card = await screen.findByRole("region", { name: "Current pair" });
  expect(within(card).getByRole("heading", { name: "Pair 2 of 2" })).toBeInTheDocument();
  expect(server.sent("GET /api/review?status=pending")).toEqual([]);
  expect(screen.getByRole("heading", { level: 1, name: "Possible duplicates" })).toBeInTheDocument();
});

describe("the current pair", () => {
  it("shows both sides with their fields and thumbnails", async () => {
    show();
    const card = await screen.findByRole("region", { name: "Current pair" });
    expect(within(card).getByRole("heading", { name: "Pair 1 of 1" })).toBeInTheDocument();
    expect(within(card).getByText("Likely re-encode")).toBeInTheDocument();
    expect(within(card).getByText("IMG_2431.HEIC")).toBeInTheDocument();
    expect(within(card).getByText("3.2 MB")).toBeInTheDocument();
    expect(within(card).getByText("1.1 MB, smaller")).toBeInTheDocument();
    expect(within(card).getAllByText("12 Sep 2026, 14:03:22")).toHaveLength(2);
    expect(within(card).getAllByText("4032 × 3024")).toHaveLength(2);
    expect(within(card).getByText("Unmatched")).toBeInTheDocument();
    expect(within(card).getByRole("img", { name: "The photo already in the library" })).toHaveAttribute("src", "/api/review/7/thumb/library");
    expect(within(card).getByRole("img", { name: "The photo from the export" })).toHaveAttribute("src", "/api/review/7/thumb/export");
    expect(screen.getByText("1 pair looks like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
  });

  it("counts every pending pair the server has, not just the ones it listed", async () => {
    show({ "GET /api/review?status=pending": { reviews: [pending], pending: 640, before: 0 } });
    expect(await screen.findByRole("heading", { name: "Pair 1 of 640" })).toBeInTheDocument();
    expect(screen.getByText("640 pairs look like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
  });

  it("keeps both, says so and offers undo", async () => {
    const server = show({ "POST /api/review/7/resolve": { review: { ...pending, status: "kept_both" } }, "POST /api/review/7/undo": { review: pending } });
    await userEvent.click(await screen.findByRole("button", { name: "Keep both" }));
    expect(server.sent("POST /api/review/7/resolve")[0].body).toEqual({ action: "keep_both" });
    const saved = await screen.findByRole("status");
    expect(saved).toHaveTextContent("Decision saved: kept both for IMG_2431.jpg.");
    await userEvent.click(within(saved).getByRole("button", { name: "Undo" }));
    expect(server.sent("POST /api/review/7/undo")).toHaveLength(1);
    await waitFor(() => expect(screen.queryByText(/Decision saved/)).not.toBeInTheDocument());
  });

  it("skip leaves the pair for later: it moves on to the next pair and saves nothing", async () => {
    const second: ReviewSummary = { ...pending, id: 8, name: "IMG_3000.jpg", library_name: "IMG_3000.HEIC" };
    const server = show({
      "GET /api/review?status=pending": { reviews: [pending, second], pending: 2, before: 0 },
      "GET /api/review/8": { ...detail, review: second, library: { ...detail.library!, name: "IMG_3000.HEIC" } },
    });
    expect(await screen.findByRole("heading", { name: "Pair 1 of 2" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Pair 2 of 2" })).toBeInTheDocument();
    expect(screen.getByText("IMG_3000.HEIC")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Pair 1 of 2" })).toBeInTheDocument();
    expect(server.calls.filter((call) => !call.key.startsWith("GET "))).toEqual([]);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByText(/Skip leaves the pair for later\./)).toBeInTheDocument();
    expect(screen.queryByText(/14 days/)).not.toBeInTheDocument();
  });

  it("skipping past the last listed pair fetches the pairs after it, then wraps back to the first", async () => {
    const second: ReviewSummary = { ...pending, id: 8, name: "IMG_3000.jpg", library_name: "IMG_3000.HEIC" };
    const server = show({
      "GET /api/review?status=pending": { reviews: [pending], pending: 2, before: 0 },
      "GET /api/review?status=pending&after=7": { reviews: [second], pending: 2, before: 1 },
      "GET /api/review/8": { ...detail, review: second, library: { ...detail.library!, name: "IMG_3000.HEIC" } },
    });
    expect(await screen.findByRole("heading", { name: "Pair 1 of 2" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Pair 2 of 2" })).toBeInTheDocument();
    expect(screen.getByText("IMG_3000.HEIC")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Pair 1 of 2" })).toBeInTheDocument();
    expect(server.sent("GET /api/review?status=pending&after=8")).toEqual([]);
    expect(server.calls.filter((call) => !call.key.startsWith("GET "))).toEqual([]);
  });

  it("opened for one export, counts and moves on only within that export's pairs after a decision", async () => {
    const third: ReviewSummary = { ...pending, id: 9, export_id: 1, name: "IMG_4000.jpg", library_name: "IMG_4000.HEIC" };
    let left = [pending, third];
    const server = serve(routes({
      "GET /api/review?status=pending": { reviews: [pending, { ...pending, id: 8, export_id: 2 }, third], pending: 3, before: 0 },
      "GET /api/review?status=pending&export=1": () => ({ reviews: left, pending: left.length, before: 0 }),
      "GET /api/review?status=kept_both&export=1": { reviews: [kept], pending: 1, before: 0 },
      "POST /api/review/7/resolve": () => {
        left = [third];
        return { review: { ...pending, status: "kept_both" } };
      },
      "GET /api/review/9": { ...detail, review: third, library: { ...detail.library!, name: "IMG_4000.HEIC" } },
    }));
    vi.stubGlobal("fetch", server.mock);
    render(ComparePair, { start: 1, exportId: 1 });
    expect(await screen.findByRole("heading", { name: "Pair 1 of 2" })).toBeInTheDocument();
    expect(screen.getByText("2 pairs look like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Keep both" }));
    expect(await screen.findByText("IMG_4000.HEIC")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Pair 1 of 1" })).toBeInTheDocument();
    expect(server.sent("GET /api/review?status=pending")).toEqual([]);
    expect(server.sent("GET /api/review/8")).toEqual([]);
    expect(server.sent("GET /api/review?status=kept_both")).toEqual([]);
  });

  it("says when an export has no decisions yet", async () => {
    const server = serve(routes({ "GET /api/review?status=pending&export=2": { reviews: [], pending: 0, before: 0 }, "GET /api/review?status=kept_both&export=2": { reviews: [], pending: 0, before: 0 } }));
    vi.stubGlobal("fetch", server.mock);
    render(ComparePair, { start: 0, exportId: 2 });
    expect(await screen.findByText("No decisions for Takeout export #2 yet.")).toBeInTheDocument();
    expect(screen.getByText("No pair from Takeout export #2 is waiting. Pairs that look like the same photo saved twice show up here.")).toBeInTheDocument();
  });

  it("shows why an action was refused", async () => {
    show({ "POST /api/review/7/resolve": reply(409, { error: "this pair is already decided; undo that decision first" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Keep both" }));
    expect(await screen.findByText("this pair is already decided; undo that decision first")).toBeInTheDocument();
    expect(screen.queryByText(/Decision saved/)).not.toBeInTheDocument();
  });

  it("reassigns by keeping both and moving the kept copy", async () => {
    const server = show({
      "POST /api/review/7/resolve": { review: { ...pending, status: "kept_both", kept_item_id: 90, kept_person_id: 1 } },
      "POST /api/media/90/reassign": { media: {} },
    });
    await userEvent.selectOptions(await screen.findByLabelText("Reassign to"), "2");
    await userEvent.click(screen.getByRole("button", { name: "Reassign" }));
    await waitFor(() => expect(server.sent("POST /api/media/90/reassign")).toHaveLength(1));
    expect(server.sent("POST /api/media/90/reassign")[0].body).toEqual({ person_id: 2 });
  });

  it("does not move the copy when the default person is chosen", async () => {
    const server = show({ "POST /api/review/7/resolve": { review: { ...pending, status: "kept_both", kept_item_id: 90, kept_person_id: 1 } } });
    await userEvent.click(await screen.findByRole("button", { name: "Reassign" }));
    await screen.findByText("Decision saved: kept both for IMG_2431.jpg.");
    expect(server.sent("POST /api/media/90/reassign")).toHaveLength(0);
  });

  it("says when the kept copy could not be moved", async () => {
    show({
      "POST /api/review/7/resolve": { review: { ...pending, status: "kept_both", kept_item_id: 90, kept_person_id: 1 } },
      "POST /api/media/90/reassign": reply(409, { error: "Sam already has this photo" }),
    });
    await userEvent.selectOptions(await screen.findByLabelText("Reassign to"), "2");
    await userEvent.click(screen.getByRole("button", { name: "Reassign" }));
    expect(await screen.findByText("Sam already has this photo")).toBeInTheDocument();
    expect(screen.getByText("Decision saved: kept both for IMG_2431.jpg.")).toBeInTheDocument();
  });

  it("hides reassign for an account that serves one person", async () => {
    show({ "GET /api/review/7": { ...detail, served_people: [{ id: 1, name: "Jo Example" }] } });
    await screen.findByRole("button", { name: "Keep both" });
    expect(screen.queryByLabelText("Reassign to")).not.toBeInTheDocument();
  });

  it("can only skip once the held copy is gone", async () => {
    show({ "GET /api/review/7": { ...detail, export: { ...detail.export, held: false, bytes: null } } });
    expect(await screen.findByRole("button", { name: "Keep both" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Skip" })).toBeEnabled();
    expect(screen.getByText("Not checked yet")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "The photo from the export" })).not.toBeInTheDocument();
  });

  it("says when there is nothing to review", async () => {
    show({ "GET /api/review?status=pending": { reviews: [], pending: 0, before: 0 } });
    expect(await screen.findByText("Nothing to review. Pairs that look like the same photo saved twice show up here.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Current pair" })).not.toBeInTheDocument();
  });

  it("offers a retry when the queue can't load", async () => {
    show({ "GET /api/review?status=pending": reply(500, {}) });
    expect(await screen.findByText("Couldn't load the review queue (500)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("shows a video's length and a library photo that is gone", async () => {
    show({ "GET /api/review/7": { ...detail, library: null, export: { ...detail.export, is_video: true, duration_ms: 12_000, captured_local: null, make: null, model: null } } });
    expect(await screen.findByText("The library photo is no longer there.")).toBeInTheDocument();
    expect(screen.getByText("0:12")).toBeInTheDocument();
    expect(screen.getByText("Length")).toBeInTheDocument();
  });
});

describe("the count in the navigation", () => {
  it("asks again how many photos need the owner, not how many pairs this page loaded", async () => {
    waiting.count = 0;
    show({ "GET /api/review?status=pending": { reviews: [pending], pending: 3, before: 0 }, "GET /api/exceptions": { total: 9 } });
    await screen.findByRole("heading", { name: "Pair 1 of 3" });
    await waitFor(() => expect(waiting.count).toBe(9));
  });

  it("keeps the later reload's count and pair when an earlier reload finishes last", async () => {
    const counts = [3, 2, 4];
    const server = serve(routes({
      "GET /api/review?status=pending": () => ({ reviews: [pending], pending: counts.shift(), before: 0 }),
      "POST /api/review/7/resolve": { review: { ...pending, status: "kept_both" } },
      "POST /api/review/7/undo": { review: pending },
    }));
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let details = 0;
    let earlier: Promise<Response> | null = null;
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
      if (url === "/api/review/7" && (init.method ?? "GET") === "GET" && ++details === 2) {
        earlier = held.then(() => server.mock(url, init));
        return earlier;
      }
      return server.mock(url, init);
    });
    render(ComparePair, { start: 1 });
    await screen.findByRole("heading", { name: "Pair 1 of 3" });
    await userEvent.click(screen.getByRole("button", { name: "Keep both" }));
    await waitFor(() => expect(details).toBe(2));
    await userEvent.click(within(await screen.findByRole("status")).getByRole("button", { name: "Undo" }));
    expect(await screen.findByRole("heading", { name: "Pair 1 of 4" })).toBeInTheDocument();
    release();
    await earlier;
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByRole("heading", { name: "Pair 1 of 4" })).toBeInTheDocument();
    expect(screen.getByText("4 pairs look like the same photo saved twice. Nothing is removed until you decide.")).toBeInTheDocument();
  });
});

describe("overlapping reloads", () => {
  const pairOf = (id: number, defaultPerson: number): ReviewDetail => ({
    ...detail, review: { ...pending, id, name: `IMG_${id}.jpg` }, default_person_id: defaultPerson,
  });
  const summary = (id: number): ReviewSummary => ({ ...pending, id, name: `IMG_${id}.jpg` });

  async function olderFinishesLast(olderPages: Array<{ reviews: ReviewSummary[]; pending: number; before: number }>, olderDetail: string, olderDetailCalls: number) {
    const newer = { reviews: [summary(7), summary(9)], pending: 3, before: 0 };
    const afterTheSkip = { reviews: [summary(7), summary(9), summary(10)], pending: 3, before: 0 };
    const answers: unknown[] = [{ reviews: [summary(7)], pending: 3, before: 0 }, olderPages[0], newer, ...olderPages.slice(1), afterTheSkip];
    const server = serve(routes({
      "GET /api/review/7": pairOf(7, 1),
      "GET /api/review/8": pairOf(8, 1),
      "GET /api/review/9": pairOf(9, 2),
      "GET /api/review/10": pairOf(10, 1),
      "POST /api/review/5/undo": { review: pending },
    }));
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    const pages: string[] = [];
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
      if (!url.startsWith("/api/review?status=pending")) return server.mock(url, init);
      pages.push(url);
      const body = JSON.stringify(answers.shift());
      const answer = () => new Response(body, { status: 200 });
      return pages.length === 2 ? held.then(answer) : Promise.resolve(answer());
    });
    render(ComparePair, { start: 1 });
    await screen.findByRole("heading", { name: "Pair 1 of 3" });
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    await waitFor(() => expect(pages).toHaveLength(2));
    await userEvent.click(within(screen.getByRole("table", { name: "Past decisions" })).getByRole("button", { name: "Undo IMG_2102.HEIC / .jpg" }));
    expect(await screen.findByRole("heading", { name: "Pair 2 of 3" })).toBeInTheDocument();
    expect((screen.getByLabelText("Reassign to") as HTMLSelectElement).value).toBe("2");
    release();
    await waitFor(() => expect(server.sent(olderDetail)).toHaveLength(olderDetailCalls));
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByRole("heading", { name: "Pair 2 of 3" })).toBeInTheDocument();
    expect((screen.getByLabelText("Reassign to") as HTMLSelectElement).value).toBe("2");
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("heading", { name: "Pair 3 of 3" })).toBeInTheDocument();
    expect(pages.at(-1)).toBe("/api/review?status=pending");
    return pages;
  }

  it("keeps the newer pair's reassign target and page when an older reload that paged on finishes last", async () => {
    const pages = await olderFinishesLast([{ reviews: [summary(7)], pending: 3, before: 0 }, { reviews: [summary(8)], pending: 3, before: 1 }], "GET /api/review/8", 1);
    expect(pages).toContain("/api/review?status=pending&after=7");
  });

  it("keeps the newer reload's skipped pairs when an older reload that started over finishes last", async () => {
    await olderFinishesLast([{ reviews: [summary(7)], pending: 1, before: 0 }], "GET /api/review/7", 2);
  });
});

describe("past decisions", () => {
  it("lists them newest first with undo only inside the window", async () => {
    const server = show({ "POST /api/review/5/undo": { review: pending } });
    const table = await screen.findByRole("table", { name: "Past decisions" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("IMG_2102.HEIC / .jpg");
    expect(rows[0]).toHaveTextContent("Kept both");
    expect(rows[1]).toHaveTextContent("PXL_1.jpg");
    expect(rows[1]).toHaveTextContent("Too late to undo");
    await userEvent.click(within(rows[0]).getByRole("button", { name: "Undo IMG_2102.HEIC / .jpg" }));
    expect(server.sent("POST /api/review/5/undo")).toHaveLength(1);
  });

  it("shows who decided in a By column, a dash when nobody is recorded, and a moved copy as Reassigned", async () => {
    const moved = { ...kept, id: 6, resolved_at: NOW - 30, kept_person_id: 2, decided_by_person_id: 1 };
    show({ "GET /api/review?status=kept_both": { reviews: [{ ...kept, decided_by_person_id: 2 }, moved, old], pending: 1, before: 0 } });
    const table = await screen.findByRole("table", { name: "Past decisions" });
    expect(within(table).getByRole("columnheader", { name: "By" })).toBeInTheDocument();
    const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((cell) => cell.textContent);
    const rows = within(table).getAllByRole("row").slice(1);
    expect(cells(rows[0]).slice(2, 4)).toEqual(["Reassigned to Sam Example", "Jo Example"]);
    expect(cells(rows[1]).slice(2, 4)).toEqual(["Kept both", "Sam Example"]);
    expect(cells(rows[2]).slice(2, 4)).toEqual(["Kept both", "—"]);
  });

  it("on a phone lists each decision with its chip and the when, who and move beside it", async () => {
    viewport.desktop = false;
    const moved = { ...kept, id: 6, resolved_at: NOW - 30, kept_person_id: 2, decided_by_person_id: 1 };
    show({ "GET /api/review?status=kept_both": { reviews: [moved, { ...old, decided_by_person_id: 2 }], pending: 1, before: 0 } });
    const list = await screen.findByRole("list", { name: "Past decisions" });
    const [first, second] = within(list).getAllByRole("listitem");
    expect(first).toHaveTextContent("Reassigned");
    expect(first).not.toHaveTextContent("Reassigned to");
    expect(first).toHaveTextContent(/Yesterday \d\d:\d\d, Jo Example, moved to Sam Example|Today \d\d:\d\d, Jo Example, moved to Sam Example/);
    expect(within(first).getByRole("button", { name: "Undo IMG_2102.HEIC / .jpg" })).toBeInTheDocument();
    expect(second).toHaveTextContent("Sam Example");
    expect(second).toHaveTextContent("Too late to undo");
  });

  it("says so on a phone when there are no decisions", async () => {
    viewport.desktop = false;
    show({ "GET /api/review?status=kept_both": { reviews: [], pending: 1, before: 0 } });
    expect(await screen.findByText("No decisions yet.")).toBeInTheDocument();
  });

  it("offers no undo for a decision that was reversed and says why", async () => {
    show({ "GET /api/review?status=kept_both": { reviews: [{ ...kept, reversed: true }], pending: 1, before: 0 } });
    const past = await screen.findByRole("region", { name: "Past decisions" });
    expect(within(past).getByText("Reversed, so it can't be undone")).toBeInTheDocument();
    expect(within(past).queryByRole("button", { name: /Undo/ })).not.toBeInTheDocument();
  });

  it("shows why an undo was refused", async () => {
    show({ "POST /api/review/5/undo": reply(409, { error: "this decision is more than 14 days old" }) });
    const table = await screen.findByRole("table", { name: "Past decisions" });
    await userEvent.click(within(table).getByRole("button", { name: "Undo IMG_2102.HEIC / .jpg" }));
    expect(await screen.findByText("this decision is more than 14 days old")).toBeInTheDocument();
  });
});
