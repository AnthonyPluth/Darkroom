// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { HoldResolution, HoldView } from "$lib/api-types";
import { jo, reply, serve } from "../test/server";
import HeldPhotos from "./HeldPhotos.svelte";

const base: HoldView = {
  id: 7, person_id: jo.id, name: "IMG_1082.HEIC", source: "import", export_id: 42,
  hold: "unknown_offset", reason: "The photo has no UTC offset.", actions: ["offset", "skip"],
  facts: { wall_clock: "2026-09-12T14:03:22", google_utc: 1789214602, place_known: false },
  bytes_verified_at: null, updated_at: 1, resolution: null,
};

function resolution(extra: Partial<HoldResolution> = {}): HoldResolution {
  return {
    id: 10, receipt_id: base.id, hold: base.hold, action: "offset", offset_minutes: -30, taken_local: null,
    state: "recorded", result: null, decided_by_person_id: jo.id, decided_at: 1, applied_at: null, undone_at: null, can_undo: true,
    ...extra,
  };
}

function show(routes: Record<string, unknown> = {}) {
  const server = serve({ "GET /api/holds": { holds: [base], total: 1 }, ...routes });
  vi.stubGlobal("fetch", server.mock);
  const onCount = vi.fn();
  render(HeldPhotos, { people: [jo], onCount });
  return { ...server, onCount };
}

async function openOffset() {
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "5");
}

afterEach(() => vi.unstubAllGlobals());

it("shows the source and known facts with the count from the server", async () => {
  const { onCount } = show();
  const card = await screen.findByRole("article", { name: base.name! });
  expect(within(card).getByText("Jo Example · Takeout export #42")).toBeInTheDocument();
  expect(within(card).getByText("12 Sep 2026, 14:03:22")).toBeInTheDocument();
  expect(within(card).getByText("No", { exact: true })).toBeInTheDocument();
  expect(onCount).toHaveBeenLastCalledWith(1);
});

it("says there is no clock in the file, with a reason that agrees, and shows Google's time only as Google's", async () => {
  const reason = "The photo has no clock of its own, and Google's time for it is missing or can't be used, so nothing says when it was taken.";
  show({ "GET /api/holds": { holds: [{ ...base, reason, facts: { wall_clock: null, file_utc: null, google_utc: 1789214602, place_known: false } }], total: 1 } });
  const card = await screen.findByRole("article", { name: base.name! });
  expect(within(card).getByText(reason)).toBeInTheDocument();
  expect(within(card).getByText("No clock in the file")).toBeInTheDocument();
  expect(within(card).getByText("Photo clock")).toBeInTheDocument();
  const times = within(card).getAllByText(/ UTC$/);
  expect(times).toHaveLength(1);
  expect(times[0].previousElementSibling).toHaveTextContent("Google capture time");
});

it("pre-fills the offset form with a minus sign and 0 hours, has no minutes field, and sends nothing until Save offset is pressed", async () => {
  let rows = [base];
  const server = show({
    "GET /api/holds": () => ({ holds: rows, total: rows.length }),
    "POST /api/holds/7/resolve": () => {
      rows = [];
      return { resolution: resolution({ offset_minutes: 0 }) };
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(screen.queryByLabelText("Minutes")).not.toBeInTheDocument();
  expect(screen.getByText("Whole hours, UTC−12 to UTC+14.")).toBeInTheDocument();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
  expect(screen.getByRole("button", { name: "Save offset" })).toBeEnabled();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByText("No held photos.")).toBeInTheDocument();
  const sent = server.sent("POST /api/holds/7/resolve");
  expect(sent).toHaveLength(1);
  expect(sent[0].body).toEqual({ action: "offset", offset_minutes: 0 });
  expect(Object.is((sent[0].body as { offset_minutes: number }).offset_minutes, 0)).toBe(true);
});

function listing(rows: () => HoldView[]) {
  return { "GET /api/holds": () => ({ holds: rows(), total: rows().length }) };
}

it("removes the card once the offset is saved, moves focus to the next card, and keeps it gone on the next load", async () => {
  const second: HoldView = { ...base, id: 3, name: "IMG_2000.HEIC" };
  let rows = [base, second];
  const server = show({
    ...listing(() => rows),
    "POST /api/holds/7/resolve": () => {
      rows = [second];
      return { resolution: resolution() };
    },
  });
  const first = await screen.findByRole("article", { name: base.name! });
  await userEvent.click(within(first).getByRole("button", { name: "Supply the offset" }));
  await userEvent.click(within(first).getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(screen.queryByRole("article", { name: base.name! })).not.toBeInTheDocument());
  const next = screen.getByRole("article", { name: second.name! });
  expect(within(next).getByRole("button", { name: "Supply the offset" })).toHaveFocus();
  expect(screen.getByRole("status")).toHaveTextContent("Saved for IMG_1082.HEIC.");
  await waitFor(() => expect(server.sent("GET /api/holds").length).toBeGreaterThan(1));
  expect(screen.queryByText(base.name!, { selector: "h3" })).not.toBeInTheDocument();
  expect(server.onCount).toHaveBeenLastCalledWith(1);
});

it("shows the empty state and moves focus to the section heading after the last card is saved", async () => {
  let rows = [base];
  show({
    ...listing(() => rows),
    "POST /api/holds/7/resolve": () => {
      rows = [];
      return { resolution: resolution() };
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByText("No held photos.")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Held photos" })).toHaveFocus();
});

it("brings the card back when Undo is pressed after the offset was saved", async () => {
  let rows = [base];
  const server = show({
    ...listing(() => rows),
    "POST /api/holds/7/resolve": () => {
      rows = [];
      return { resolution: resolution() };
    },
    "POST /api/holds/7/undo": () => {
      rows = [base];
      return { resolution: resolution({ state: "undone", can_undo: false }) };
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
});

async function saveOffset(name: string) {
  const card = screen.getByRole("article", { name });
  await userEvent.click(within(card).getByRole("button", { name: "Supply the offset" }));
  await userEvent.click(within(card).getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(screen.queryByRole("article", { name })).not.toBeInTheDocument());
}

function twoPhotos(undo: (id: number) => unknown) {
  const second: HoldView = { ...base, id: 3, name: "IMG_2000.HEIC" };
  const rows = [base, second];
  const gone = new Set<number>();
  const server = show({
    "GET /api/holds": () => ({ holds: rows.filter((row) => !gone.has(row.id)), total: rows.filter((row) => !gone.has(row.id)).length }),
    "POST /api/holds/7/resolve": () => { gone.add(7); return { resolution: resolution() }; },
    "POST /api/holds/3/resolve": () => { gone.add(3); return { resolution: resolution({ id: 12, receipt_id: 3 }) }; },
    "POST /api/holds/7/undo": () => { const out = undo(7); if (out === undefined) gone.delete(7); return out ?? { resolution: resolution({ state: "undone", can_undo: false }) }; },
    "POST /api/holds/3/undo": () => { const out = undo(3); if (out === undefined) gone.delete(3); return out ?? { resolution: resolution({ id: 12, receipt_id: 3, state: "undone", can_undo: false }) }; },
  });
  return { server, second };
}

it("keeps an Undo line for each saved photo and undoes only the one pressed, bringing its card back", async () => {
  const { server, second } = twoPhotos(() => undefined);
  await screen.findByRole("article", { name: base.name! });
  await saveOffset(base.name!);
  await saveOffset(second.name!);
  const lines = await screen.findAllByRole("status");
  expect(lines.map((line) => line.textContent?.replace(/\s+/g, " ").trim())).toEqual(["Saved for IMG_1082.HEIC. Undo", "Saved for IMG_2000.HEIC. Undo"]);
  await userEvent.click(within(lines[0]).getByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1);
  expect(server.sent("POST /api/holds/3/undo")).toHaveLength(0);
  const left = screen.getAllByRole("status");
  expect(left).toHaveLength(1);
  expect(left[0]).toHaveTextContent("Saved for IMG_2000.HEIC. Undo");
  expect(screen.queryByRole("article", { name: second.name! })).not.toBeInTheDocument();
});

it("keeps the Undo line and shows the error when the undo fails, so it can be tried again", async () => {
  let fail = true;
  const { server } = twoPhotos(() => fail ? reply(500, { error: "Couldn’t undo." }) : undefined);
  await screen.findByRole("article", { name: base.name! });
  await saveOffset(base.name!);
  await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t undo.");
  expect(screen.getByRole("status")).toHaveTextContent("Saved for IMG_1082.HEIC. Undo");
  expect(screen.queryByRole("article", { name: base.name! })).not.toBeInTheDocument();
  fail = false;
  await userEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(server.sent("POST /api/holds/7/undo")).toHaveLength(2);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("drops the Undo line when the server says the decision is already settled", async () => {
  twoPhotos(() => reply(409, { error: "This decision can no longer be undone." }));
  await screen.findByRole("article", { name: base.name! });
  await saveOffset(base.name!);
  await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This decision can no longer be undone.");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("keeps the card and its error when saving the offset fails, and removes nothing", async () => {
  const server = show({ "POST /api/holds/7/resolve": reply(500, { error: "Couldn’t save." }) });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t save.");
  expect(screen.getByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(server.sent("GET /api/holds")).toHaveLength(1);
});

it("keeps a skipped card on the page and a card the server no longer lists stays off a fresh load", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ action: "skip", offset_minutes: null }) } });
  await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(screen.getByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(screen.queryByText(/^Saved for /)).not.toBeInTheDocument();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
  const fresh = serve({ "GET /api/holds": { holds: [], total: 0 } });
  vi.stubGlobal("fetch", fresh.mock);
  render(HeldPhotos, { people: [jo], onCount: vi.fn() });
  expect(await screen.findByText("No held photos.")).toBeInTheDocument();
});

it("sends the explicit signed whole-hour value the person chose, not the defaults", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ offset_minutes: 300 }) } });
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "offset", offset_minutes: 300 });
});

it("sends nothing when the form is opened, left alone, cancelled or reopened, and a reopened form shows the defaults again", async () => {
  const server = show();
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await userEvent.click(screen.getByRole("button", { name: "Supply the offset" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(server.calls.filter((call) => call.key.startsWith("POST"))).toHaveLength(0);
});

it.each([
  ["a blank hours field", "+", ""],
  ["13 hours west", "-", "13"],
  ["15 hours east", "+", "15"],
  ["a fractional hour", "+", "2.5"],
  ["a negative number of hours", "+", "-3"],
])("refuses %s and sends nothing", async (_label, sign, hours) => {
  const server = show();
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.selectOptions(screen.getByLabelText("Sign"), sign);
  await userEvent.clear(screen.getByLabelText("Hours"));
  if (hours) await userEvent.type(screen.getByLabelText("Hours"), hours);
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a UTC offset in whole hours, from −12 to +14.");
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
});

it("sends 12 hours west", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution() } });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "12");
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "offset", offset_minutes: -720 });
});

it("sends 14 hours east", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution() } });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "14");
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "offset", offset_minutes: 840 });
});

it("submits capture time as a local date and clock with a separate offset", async () => {
  const row: HoldView = { ...base, hold: "no_instant", actions: ["capture_time", "skip"] };
  const server = show({
    "GET /api/holds": { holds: [row], total: 1 },
    "POST /api/holds/7/resolve": { resolution: resolution({ action: "capture_time" }) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the capture time" }));
  await fireEvent.input(screen.getByLabelText("Date"), { target: { value: "2001-07-01" } });
  await fireEvent.input(screen.getByLabelText("Local time"), { target: { value: "08:23:45" } });
  await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "5");
  expect(screen.queryByLabelText("Minutes")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Save capture time" }));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({
    action: "capture_time", taken_local: "2001-07-01T08:23:45", offset_minutes: 300,
  });
});

it("does not save a capture time from the pre-filled offset alone: the date and the time are still the person's to enter", async () => {
  const row: HoldView = { ...base, hold: "no_instant", actions: ["capture_time", "skip"] };
  const server = show({ "GET /api/holds": { holds: [row], total: 1 } });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the capture time" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(screen.getByLabelText("Date")).toHaveValue("");
  expect(screen.getByLabelText("Local time")).toHaveValue("");
  await userEvent.click(screen.getByRole("button", { name: "Save capture time" }));
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a date from 1 Jan 1900 through tomorrow");
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
});

it("pre-fills the same sign and hours for Record an offset in Darkroom and still sends only on Save offset", async () => {
  const row: HoldView = { ...base, hold: "not_enriched", actions: ["record_offset", "skip"] };
  const server = show({
    "GET /api/holds": { holds: [row], total: 1 },
    "POST /api/holds/7/resolve": { resolution: resolution({ action: "record_offset", offset_minutes: 0 }) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(screen.queryByLabelText("Minutes")).not.toBeInTheDocument();
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "record_offset", offset_minutes: 0 });
});

it("records the intended offset at once for Record an offset in Darkroom when Darkroom knows it, with no form", async () => {
  const facts = { differs: ["offset", "place"], immich_offset: null, intended_offset: -360 };
  const row: HoldView = { ...base, hold: "not_enriched", facts, actions: ["accept", "record_offset", "recheck"] };
  const server = show({
    "GET /api/holds": { holds: [row], total: 1 },
    "POST /api/holds/7/resolve": { resolution: resolution({ action: "record_offset", offset_minutes: -360 }) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "record_offset", offset_minutes: -360 });
  expect(screen.queryByLabelText("Sign")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save offset" })).not.toBeInTheDocument();
});

it("still asks for the offset when the intended one is missing, not a zone or not among the fields that differ", async () => {
  for (const facts of [{ differs: ["offset"], intended_offset: null }, { differs: ["offset"], intended_offset: -361 }, { differs: ["offset"], intended_offset: 900 },
    { differs: ["place"], intended_offset: -360 }, { differs: ["offset"] }]) {
    const row: HoldView = { ...base, hold: "not_enriched", facts, actions: ["record_offset", "skip"] };
    const server = show({ "GET /api/holds": { holds: [row], total: 1 } });
    await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
    expect(screen.getByLabelText("Hours")).toHaveValue(0);
    expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
    cleanup();
  }
});

it("keeps form values after the server refuses the time zone", async () => {
  const server = show({ "POST /api/holds/7/resolve": reply(422, { error: "This place was in a different time zone." }) });
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This place was in a different time zone.");
  expect(screen.getByLabelText("Sign")).toHaveValue("+");
  expect(screen.getByLabelText("Hours")).toHaveValue(5);
  expect(server.sent("GET /api/holds")).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("button", { name: "Supply the offset" })).toHaveFocus();
});

it("replaces stale rows on a failed conflict refresh and retries without a cursor", async () => {
  let reads = 0;
  const server = show({
    "GET /api/holds": () => ++reads === 2 ? reply(503, {}) : { holds: reads === 1 ? [base] : [], total: reads === 1 ? 1 : 0 },
    "POST /api/holds/7/resolve": reply(409, { error: "This photo is already decided." }),
  });
  await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
  expect(await screen.findByText("Couldn’t load held photos.")).toBeInTheDocument();
  expect(screen.queryByText(base.name!)).not.toBeInTheDocument();
  expect(server.onCount).toHaveBeenLastCalledWith(null);
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByText("No held photos.")).toBeInTheDocument();
  expect(server.onCount).toHaveBeenLastCalledWith(0);
});

it("loads the next page by receipt ID without duplicating a row", async () => {
  const second = { ...base, id: 3, name: "More.jpg" };
  const server = show({
    "GET /api/holds": { holds: [base], total: 2 },
    "GET /api/holds?after=7": { holds: [base, second], total: 2 },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Load more held photos" }));
  expect(await screen.findByText("More.jpg")).toBeInTheDocument();
  expect(screen.getAllByText(base.name!)).toHaveLength(1);
  expect(server.sent("GET /api/holds?after=7")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Load more held photos" })).not.toBeInTheDocument();
});

it("can undo a skip and displays a completed send without an Undo action", async () => {
  let current: HoldView = { ...base, resolution: resolution({ action: "skip", offset_minutes: null }) };
  const server = show({
    "GET /api/holds": () => ({ holds: [current], total: 1 }),
    "POST /api/holds/7/undo": () => {
      const undone = resolution({ state: "undone", can_undo: false });
      current = { ...base, resolution: resolution({ state: "applied", can_undo: false }) };
      return { resolution: undone };
    },
  });
  expect(await screen.findByText("Skipped. Darkroom is keeping the copy.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Undo" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1));
  expect(await screen.findByText("Already sent to Immich, so it can’t be undone.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
});

it("shows the outcome of a failed recheck and offers the current actions", async () => {
  const row: HoldView = {
    ...base, hold: "unusable", source: "backfill", export_id: null,
    facts: { kind: "trashed" }, actions: ["recheck", "skip"],
    resolution: resolution({ state: "superseded", action: "recheck", result: "still_unusable", can_undo: false }),
  };
  show({ "GET /api/holds": { holds: [row], total: 1 } });
  expect(await screen.findByText("Checked again. Immich still can’t provide a usable copy.")).toBeInTheDocument();
  expect(screen.getByText("In Immich’s trash")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
});

const scan: HoldView = {
  ...base, id: 8, name: "IMG_4101.JPG", actions: ["offset", "use_google", "skip"],
  facts: { wall_clock: "2016-07-09T03:04:05", google_utc: 1241593689, place_known: false },
};

it("offers Use Google’s time beside the other two actions only where the server lists it", async () => {
  show({ "GET /api/holds": { holds: [base, scan], total: 2 } });
  const plain = await screen.findByRole("article", { name: base.name! });
  const card = screen.getByRole("article", { name: scan.name! });
  expect(within(plain).queryByRole("button", { name: "Use Google’s time" })).not.toBeInTheDocument();
  expect(within(card).getAllByRole("button").map((button) => button.textContent)).toEqual(["Supply the offset", "Use Google’s time", "Skip"]);
  expect(within(card).getByText("6 May 2009, 07:08:09 UTC")).toBeInTheDocument();
  expect(within(card).getByRole("button", { name: "Use Google’s time" })).not.toHaveClass("btn-primary");
});

it("sends Use Google’s time with no offset or time of the owner’s, then can undo it", async () => {
  let current: HoldView = scan;
  const saved = resolution({ id: 11, receipt_id: scan.id, action: "use_google", offset_minutes: null });
  const server = show({
    "GET /api/holds": () => ({ holds: [current], total: 1 }),
    "POST /api/holds/8/resolve": () => {
      current = { ...scan, resolution: saved };
      return { resolution: saved };
    },
    "POST /api/holds/8/undo": () => {
      current = scan;
      return { resolution: { ...saved, state: "undone", can_undo: false } };
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Use Google’s time" }));
  expect(await screen.findByText("Saved; it goes to Immich on the next import tick.")).toBeInTheDocument();
  expect(server.sent("POST /api/holds/8/resolve")[0].body).toEqual({ action: "use_google" });
  expect(screen.queryByRole("button", { name: "Use Google’s time" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("button", { name: "Use Google’s time" })).toBeEnabled();
  expect(server.sent("POST /api/holds/8/undo")).toHaveLength(1);
});

it("shows the server’s refusal of Use Google’s time and keeps the card", async () => {
  show({ "GET /api/holds": { holds: [scan], total: 1 }, "POST /api/holds/8/resolve": reply(422, { error: "this hold can’t be resolved that way" }) });
  await userEvent.click(await screen.findByRole("button", { name: "Use Google’s time" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("this hold can’t be resolved that way");
  expect(screen.getByRole("button", { name: "Use Google’s time" })).toBeEnabled();
});

function holdResolve(server: { mock: (url: string, init?: RequestInit) => Promise<Response> }): () => void {
  let release = (): void => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => (init.method === "POST" && url.endsWith("/resolve") ? gate.then(() => server.mock(url, init)) : server.mock(url, init)));
  return release;
}

it("hides the card as soon as Save offset is pressed, before the server has answered, and moves focus to the next card", async () => {
  const second: HoldView = { ...base, id: 3, name: "IMG_2000.HEIC" };
  let rows = [base, second];
  const server = show({
    ...listing(() => rows),
    "POST /api/holds/7/resolve": () => {
      rows = [second];
      return { resolution: resolution() };
    },
  });
  const release = holdResolve(server);
  const first = await screen.findByRole("article", { name: base.name! });
  await userEvent.click(within(first).getByRole("button", { name: "Supply the offset" }));
  await userEvent.click(within(first).getByRole("button", { name: "Save offset" }));
  expect(screen.queryByRole("article", { name: base.name! })).not.toBeInTheDocument();
  expect(within(screen.getByRole("article", { name: second.name! })).getByRole("button", { name: "Supply the offset" })).toHaveFocus();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(server.sent("GET /api/holds")).toHaveLength(1);
  release();
  expect(await screen.findByRole("status")).toHaveTextContent("Saved for IMG_1082.HEIC.");
  expect(screen.queryByRole("article", { name: base.name! })).not.toBeInTheDocument();
});

it("brings a hidden card back with its error and the values typed when the save fails", async () => {
  const server = show({ "POST /api/holds/7/resolve": reply(500, { error: "Couldn’t save." }) });
  const release = holdResolve(server);
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(screen.queryByRole("article", { name: base.name! })).not.toBeInTheDocument();
  release();
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t save.");
  expect(screen.getByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(screen.getByLabelText("Hours")).toHaveValue(5);
  expect(screen.getByLabelText("Sign")).toHaveValue("+");
  expect(screen.getByLabelText("Sign")).toBeEnabled();
  expect(screen.getByLabelText("Sign")).toHaveFocus();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("keeps the photos brought in by Load more on the page after an offset is saved", async () => {
  const second: HoldView = { ...base, id: 5, name: "IMG_2000.HEIC" };
  const third: HoldView = { ...base, id: 4, name: "IMG_3000.HEIC" };
  let later = [second, third];
  const server = show({
    "GET /api/holds": () => ({ holds: [base], total: 1 + later.length }),
    "GET /api/holds?after=7": () => ({ holds: later, total: 1 + later.length }),
    "GET /api/holds?after=4": () => ({ holds: [], total: 1 + later.length }),
    "POST /api/holds/5/resolve": () => {
      later = [third];
      return { resolution: resolution({ receipt_id: 5 }) };
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Load more held photos" }));
  const card = await screen.findByRole("article", { name: second.name! });
  await userEvent.click(within(card).getByRole("button", { name: "Supply the offset" }));
  await userEvent.click(within(card).getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Saved for IMG_2000.HEIC.");
  await waitFor(() => expect(server.sent("GET /api/holds?after=7").length).toBeGreaterThan(1));
  expect(screen.getByRole("article", { name: base.name! })).toBeInTheDocument();
  expect(screen.getByRole("article", { name: third.name! })).toBeInTheDocument();
  expect(screen.queryByRole("article", { name: second.name! })).not.toBeInTheDocument();
  expect(server.onCount).toHaveBeenLastCalledWith(2);
});
