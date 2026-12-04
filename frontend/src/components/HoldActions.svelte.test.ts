// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { HoldFacts, HoldResolution } from "$lib/api-types";
import type { HoldAction, HoldShape } from "$lib/holds";
import { jo, reply, serve } from "../test/server";
import HoldActions from "./HoldActions.svelte";

function resolution(extra: Partial<HoldResolution> = {}): HoldResolution {
  return {
    id: 10, receipt_id: 7, hold: "unknown_offset", action: "offset", offset_minutes: -30, taken_local: null,
    state: "recorded", result: null, decided_by_person_id: jo.id, decided_at: 1, applied_at: null, undone_at: null, can_undo: true,
    ...extra,
  };
}

type Shown = { hold?: HoldShape["hold"]; facts?: HoldFacts | null; actions?: HoldAction[]; id?: number };

function show(routes: Record<string, unknown> = {}, { hold = "unknown_offset", facts = null, actions = ["offset", "skip"], id = 7 }: Shown = {}) {
  const server = serve(routes);
  vi.stubGlobal("fetch", server.mock);
  const changed = vi.fn();
  render(HoldActions, { id, hold, facts, actions, name: "IMG_1082.HEIC", changed });
  return { ...server, changed };
}

async function openOffset() {
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "5");
}

afterEach(() => vi.unstubAllGlobals());

it("pre-fills the offset form with a minus sign and 0 hours, has no minutes field, and sends nothing until Save offset is pressed", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ offset_minutes: 0 }) } });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(screen.queryByLabelText("Minutes")).not.toBeInTheDocument();
  expect(screen.getByText("Whole hours, UTC−12 to UTC+14.")).toBeInTheDocument();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Saved; it goes to Immich on the next import tick.");
  const sent = server.sent("POST /api/holds/7/resolve");
  expect(sent).toHaveLength(1);
  expect(sent[0].body).toEqual({ action: "offset", offset_minutes: 0 });
  expect(Object.is((sent[0].body as { offset_minutes: number }).offset_minutes, 0)).toBe(true);
  expect(server.changed).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("button", { name: "Supply the offset" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Undo" })).toHaveFocus();
});

it("keeps the form and its error when saving the offset fails", async () => {
  const server = show({ "POST /api/holds/7/resolve": reply(500, { error: "Couldn’t save." }) });
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t save.");
  expect(screen.getByLabelText("Hours")).toHaveValue(5);
  expect(screen.getByLabelText("Sign")).toHaveValue("+");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(server.changed).not.toHaveBeenCalled();
});

it("says to reload when the server says the photo has moved on", async () => {
  show({ "POST /api/holds/7/resolve": reply(409, { error: "This photo is already decided." }) });
  await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This photo is already decided. Reload the page to see where it is now.");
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
  expect(screen.getByRole("button", { name: "Supply the offset" })).toHaveFocus();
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

it.each([["12 hours west", "-", "12", -720], ["14 hours east", "+", "14", 840]])("sends %s", async (_label, sign, hours, minutes) => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution() } });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the offset" }));
  await userEvent.selectOptions(screen.getByLabelText("Sign"), sign);
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), hours);
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "offset", offset_minutes: minutes });
});

it("submits capture time as a local date and clock with a separate offset", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ action: "capture_time" }) } }, { hold: "no_instant", actions: ["capture_time", "skip"] });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the capture time" }));
  await fireEvent.input(screen.getByLabelText("Date"), { target: { value: "2001-07-01" } });
  await fireEvent.input(screen.getByLabelText("Local time"), { target: { value: "08:23" } });
  await userEvent.selectOptions(screen.getByLabelText("Sign"), "+");
  await userEvent.clear(screen.getByLabelText("Hours"));
  await userEvent.type(screen.getByLabelText("Hours"), "5");
  await userEvent.click(screen.getByRole("button", { name: "Save capture time" }));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "capture_time", taken_local: "2001-07-01T08:23:00", offset_minutes: 300 });
});

it("does not save a capture time from the pre-filled offset alone: the date and the time are still the person's to enter", async () => {
  const server = show({}, { hold: "no_instant", actions: ["capture_time", "skip"] });
  await userEvent.click(await screen.findByRole("button", { name: "Supply the capture time" }));
  expect(screen.getByLabelText("Date")).toHaveValue("");
  expect(screen.getByLabelText("Local time")).toHaveValue("");
  await userEvent.click(screen.getByRole("button", { name: "Save capture time" }));
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a date from 1 Jan 1900 through tomorrow");
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
});

it("pre-fills the same sign and hours for Record an offset in Darkroom and still sends only on Save offset", async () => {
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ action: "record_offset", offset_minutes: 0 }) } }, { hold: "not_enriched", actions: ["record_offset", "skip"] });
  await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
  expect(screen.getByLabelText("Sign")).toHaveValue("-");
  expect(screen.getByLabelText("Hours")).toHaveValue(0);
  expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "record_offset", offset_minutes: 0 });
  expect(await screen.findByText("Saved. Darkroom will check Immich on the next import tick.")).toBeInTheDocument();
});

it("records the intended offset at once for Record an offset in Darkroom when Darkroom knows it, with no form", async () => {
  const facts = { differs: ["offset", "place"], immich_offset: null, intended_offset: -360 };
  const server = show({ "POST /api/holds/7/resolve": { resolution: resolution({ action: "record_offset", offset_minutes: -360 }) } },
    { hold: "not_enriched", facts, actions: ["accept", "record_offset", "recheck"] });
  await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
  await waitFor(() => expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(1));
  expect(server.sent("POST /api/holds/7/resolve")[0].body).toEqual({ action: "record_offset", offset_minutes: -360 });
  expect(screen.queryByLabelText("Sign")).not.toBeInTheDocument();
});

it("still asks for the offset when the intended one is missing, not a zone or not among the fields that differ", async () => {
  for (const facts of [{ differs: ["offset"], intended_offset: null }, { differs: ["offset"], intended_offset: -361 }, { differs: ["offset"], intended_offset: 900 },
    { differs: ["place"], intended_offset: -360 }, { differs: ["offset"] }]) {
    const server = show({}, { hold: "not_enriched", facts, actions: ["record_offset", "skip"] });
    await userEvent.click(await screen.findByRole("button", { name: "Record an offset in Darkroom" }));
    expect(screen.getByLabelText("Hours")).toHaveValue(0);
    expect(server.sent("POST /api/holds/7/resolve")).toHaveLength(0);
    cleanup();
  }
});

it("keeps form values after the server refuses the time zone", async () => {
  show({ "POST /api/holds/7/resolve": reply(422, { error: "This place was in a different time zone." }) });
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This place was in a different time zone.");
  expect(screen.getByLabelText("Sign")).toHaveValue("+");
  expect(screen.getByLabelText("Hours")).toHaveValue(5);
});

it("shows a skip with Undo, and Undo brings the actions back", async () => {
  const server = show({
    "POST /api/holds/7/resolve": { resolution: resolution({ action: "skip", offset_minutes: null }) },
    "POST /api/holds/7/undo": { resolution: resolution({ action: "skip", state: "undone", can_undo: false }) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Skipped. Darkroom is keeping the copy.");
  await userEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("button", { name: "Skip" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Supply the offset" })).toHaveFocus();
  expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1);
  expect(server.changed).toHaveBeenCalledTimes(2);
});

it("keeps the confirmation and shows the error when the undo fails", async () => {
  show({
    "POST /api/holds/7/resolve": { resolution: resolution({ action: "skip", offset_minutes: null }) },
    "POST /api/holds/7/undo": reply(500, { error: "Couldn’t undo." }),
  });
  await userEvent.click(await screen.findByRole("button", { name: "Skip" }));
  await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t undo.");
  expect(screen.getByRole("status")).toHaveTextContent("Skipped. Darkroom is keeping the copy.");
});

it("says a decision already sent can't be undone", async () => {
  show({ "POST /api/holds/7/resolve": { resolution: resolution({ state: "applied", can_undo: false }) } });
  await openOffset();
  await userEvent.click(screen.getByRole("button", { name: "Save offset" }));
  expect(await screen.findByText("Already sent to Immich, so it can’t be undone.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
});

it("sends Use Google’s time with no offset or time of the owner’s, and it is not the primary action", async () => {
  const server = show({ "POST /api/holds/8/resolve": { resolution: resolution({ id: 11, receipt_id: 8, action: "use_google", offset_minutes: null }) } },
    { id: 8, actions: ["offset", "use_google", "skip"] });
  expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual(["Supply the offset", "Use Google’s time", "Skip"]);
  expect(screen.getByRole("button", { name: "Use Google’s time" })).not.toHaveClass("btn-primary");
  expect(screen.getByRole("button", { name: "Supply the offset" })).toHaveClass("btn-primary");
  await userEvent.click(screen.getByRole("button", { name: "Use Google’s time" }));
  expect(await screen.findByText("Saved; it goes to Immich on the next import tick.")).toBeInTheDocument();
  expect(server.sent("POST /api/holds/8/resolve")[0].body).toEqual({ action: "use_google" });
});

it("shows the server’s refusal of Use Google’s time and keeps the button", async () => {
  show({ "POST /api/holds/7/resolve": reply(422, { error: "this hold can’t be resolved that way" }) }, { actions: ["offset", "use_google", "skip"] });
  await userEvent.click(await screen.findByRole("button", { name: "Use Google’s time" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("this hold can’t be resolved that way");
  expect(screen.getByRole("button", { name: "Use Google’s time" })).toBeEnabled();
});

it("names what Undo takes back when told, and offers the actions again once undone", async () => {
  const server = serve({ "POST /api/holds/7/undo": {} });
  vi.stubGlobal("fetch", server.mock);
  const changed = vi.fn();
  render(HoldActions, { id: 7, hold: "not_settled", facts: null, actions: ["recheck", "skip"], name: "IMG_2207.JPG", changed, undoable: true, undoLabel: "Undo Check again" });
  await userEvent.click(screen.getByRole("button", { name: "Undo Check again" }));
  expect(server.sent("POST /api/holds/7/undo")).toHaveLength(1);
  expect(changed).toHaveBeenCalledOnce();
  expect(await screen.findByRole("button", { name: "Check again" })).toBeInTheDocument();
});
