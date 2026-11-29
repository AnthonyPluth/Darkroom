// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { immichFor, jo, reply, sam, serve } from "../test/server";
import type { ImmichChanged, ImmichPersonView } from "$lib/api-types";
import ImmichControls from "./ImmichControls.svelte";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(1_000_000));
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const IMPORTS = "POST /api/people/1/managed-imports";
const BACKFILL = "POST /api/people/1/managed-backfill";

function show(views: ImmichPersonView[], extra: Record<string, unknown> = {}) {
  const server = serve({ "GET /api/immich/people": { people: views }, ...extra });
  vi.stubGlobal("fetch", server.mock);
  render(ImmichControls, { people: [jo, sam] });
  return server;
}

const changed = (person: ImmichPersonView, notes: string[] = []): ImmichChanged => ({ person, notes });
const card = async (name: string) => within(await screen.findByRole("region", { name: `Immich, ${name}` }));

describe("the Immich section of a person", () => {
  it("shows each person's state in plain words, with a card for each", async () => {
    show([immichFor(1, { state: "on", since: 1000 - 7200 }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText("On")).toBeInTheDocument();
    expect(first.getByText("New Takeout exports go to Immich.")).toBeInTheDocument();
    expect(first.getByText("On for 2 hours.")).toBeInTheDocument();
    const second = await card("Sam Example");
    expect(second.getByText("New Takeout exports are imported the old way, into this person's folders on the photo share.")).toBeInTheDocument();
    expect(second.getByRole("button", { name: "Turn on managed imports for Sam Example" })).toBeInTheDocument();
  });

  it("says what a pausing switch waits for, the exports and the cost", async () => {
    show([immichFor(1, { state: "pausing", since: 1000 - 120, waiting: { code: "old_way_export", text: "waiting for a Takeout export of this person that started the old way to be imported", exports: [4, 7] }, side_effect: "New iPhone photos wait.", given_up: [3] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText("Switching on")).toBeInTheDocument();
    expect(first.getByText("Waiting for a Takeout export of this person that started the old way to be imported. Exports waited for: 4, 7.")).toBeInTheDocument();
    expect(first.getByText("New iPhone photos wait.")).toBeInTheDocument();
    expect(first.getByText("Waiting for 2 minutes.")).toBeInTheDocument();
    expect(first.getByText(/will not be retried after the switch: 3\./)).toBeInTheDocument();
    expect(first.getByRole("button", { name: "Turn off managed imports for Jo Example" })).toBeInTheDocument();
  });

  it("says a stopped person is stopped, and a person without a key why Turn on will refuse", async () => {
    show([immichFor(1, { state: "stopped", since: 1000 - 90_000 }), immichFor(2, { key_saved: false })]);
    const first = await card("Jo Example");
    expect(first.getByText("Stopped")).toBeInTheDocument();
    expect(first.getByText("Stopped for 1 day.")).toBeInTheDocument();
    expect(first.getByRole("button", { name: "Turn on managed imports for Jo Example" })).toBeEnabled();
    expect((await card("Sam Example")).getByText("No Immich user and key are saved for Sam Example, so this cannot be turned on yet.")).toBeInTheDocument();
  });

  it("turns the switch on, shows the notes and reloads", async () => {
    let state: ImmichPersonView = immichFor(1);
    const server = show([immichFor(1), immichFor(2)], {
      "GET /api/immich/people": () => ({ people: [state, immichFor(2)] }),
      [IMPORTS]: () => {
        state = immichFor(1, { state: "on", since: 999 });
        return changed(state, ["Note from Immich."]);
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Turn on managed imports for Jo Example" }));
    expect(await screen.findByText("Note from Immich.")).toBeInTheDocument();
    expect(server.sent(IMPORTS)[0].body).toEqual({ on: true });
    expect(await screen.findByRole("button", { name: "Turn off managed imports for Jo Example" })).toBeInTheDocument();
  });

  it("shows a refusal as the fixed text and changes nothing", async () => {
    const text = "Immich did not accept this person's user and key: Immich refused the person key (401); nothing was changed";
    show([immichFor(1), immichFor(2)], { [IMPORTS]: reply(409, { error: text }) });
    await userEvent.click(await screen.findByRole("button", { name: "Turn on managed imports for Jo Example" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByRole("button", { name: "Turn on managed imports for Jo Example" })).toBeEnabled();
  });

  it("turns off at once when nothing went to Immich", async () => {
    const server = show([immichFor(1, { state: "on", since: 5 }), immichFor(2)], { [IMPORTS]: changed(immichFor(1)) });
    await userEvent.click(await screen.findByRole("button", { name: "Turn off managed imports for Jo Example" }));
    await waitFor(() => expect(server.sent(IMPORTS)).toHaveLength(1));
    expect(server.sent(IMPORTS)[0].body).toEqual({ on: false, confirmed: false });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("asks before turning off a person it would stop, and sends the confirmation", async () => {
    const server = show([immichFor(1, { state: "on", since: 5, stops_when_off: true }), immichFor(2)], { [IMPORTS]: changed(immichFor(1, { state: "stopped", since: 6 }), ["Stopped note."]) });
    await userEvent.click(await screen.findByRole("button", { name: "Turn off managed imports for Jo Example" }));
    const dialog = await screen.findByRole("dialog", { name: "Stop Jo Example's managed imports?" });
    expect(within(dialog).getByText(/makes it stopped, not off/)).toBeInTheDocument();
    expect(server.sent(IMPORTS)).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(server.sent(IMPORTS)).toHaveLength(0);
    await userEvent.click(await screen.findByRole("button", { name: "Turn off managed imports for Jo Example" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop managed imports" }));
    expect(await screen.findByText("Stopped note.")).toBeInTheDocument();
    expect(server.sent(IMPORTS)[0].body).toEqual({ on: false, confirmed: true });
  });

  it("shows the refusal inside the confirmation when the server refuses it", async () => {
    show([immichFor(1, { state: "on", since: 5, stops_when_off: true }), immichFor(2)], { [IMPORTS]: reply(409, { error: "refused for a reason" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Turn off managed imports for Jo Example" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop managed imports" }));
    expect(await within(await screen.findByRole("dialog")).findByRole("alert")).toHaveTextContent("refused for a reason");
  });
});

describe("the backfill of a person", () => {
  it("shows the progress and the exceptions with their sentences", async () => {
    show([immichFor(1, {}, { on: true, mapped: 12, already_in_immich: 5, left: 30, last_run: 1000 - 600, exceptions: [{ reason: "no_gps", text: "the photo has no location and this person asked the backfill to skip those", count: 3 }], held: [{ kind: "edited copy", count: 2 }, { kind: "not edited", count: 1 }] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText("12 (5 already there, not uploaded again)")).toBeInTheDocument();
    expect(first.getByText("30")).toBeInTheDocument();
    expect(first.getByText("10 minutes ago")).toBeInTheDocument();
    expect(first.getByText("3 (edited copy: 2, not edited: 1)")).toBeInTheDocument();
    expect(first.getByText("The photo has no location and this person asked the backfill to skip those.")).toBeInTheDocument();
    expect(first.getByRole("button", { name: "Stop backfill for Jo Example" })).toBeInTheDocument();
    expect((await card("Sam Example")).getByText("None.")).toBeInTheDocument();
  });

  it("starts with the chosen skip option and stops", async () => {
    const server = show([immichFor(1), immichFor(2)], { [BACKFILL]: changed(immichFor(1, {}, { on: true, skip_missing_gps: true }), ["On note."]) });
    const first = await card("Jo Example");
    const toggle = first.getByRole("switch", { name: "Skip photos with missing GPS, Jo Example" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(server.sent(BACKFILL)).toHaveLength(0);
    await userEvent.click(first.getByRole("button", { name: "Start backfill for Jo Example" }));
    expect(await screen.findByText("On note.")).toBeInTheDocument();
    expect(server.sent(BACKFILL)[0].body).toEqual({ on: true, skip_missing_gps: true });
  });

  it("changes the skip option at once while the backfill is on", async () => {
    const server = show([immichFor(1, {}, { on: true }), immichFor(2)], { [BACKFILL]: changed(immichFor(1, {}, { on: true, skip_missing_gps: true })) });
    await userEvent.click((await card("Jo Example")).getByRole("switch", { name: "Skip photos with missing GPS, Jo Example" }));
    await waitFor(() => expect(server.sent(BACKFILL)).toHaveLength(1));
    expect(server.sent(BACKFILL)[0].body).toEqual({ on: true, skip_missing_gps: true });
  });

  it("keeps the latest saved skip option after a start, a change while on and a stop", async () => {
    let state: ImmichPersonView = immichFor(1);
    const server = show([immichFor(1), immichFor(2)], {
      "GET /api/immich/people": () => ({ people: [state, immichFor(2)] }),
      [BACKFILL]: (body: unknown) => {
        const sent = body as { on: boolean; skip_missing_gps?: boolean };
        state = immichFor(1, {}, { on: sent.on, skip_missing_gps: sent.skip_missing_gps ?? state.backfill.skip_missing_gps });
        return changed(state);
      },
    });
    const first = await card("Jo Example");
    const toggle = first.getByRole("switch", { name: "Skip photos with missing GPS, Jo Example" });
    await userEvent.click(toggle);
    await userEvent.click(first.getByRole("button", { name: "Start backfill for Jo Example" }));
    await userEvent.click(await first.findByRole("button", { name: "Stop backfill for Jo Example" }));
    await userEvent.click(await first.findByRole("button", { name: "Start backfill for Jo Example" }));
    await userEvent.click(toggle);
    await userEvent.click(await first.findByRole("button", { name: "Stop backfill for Jo Example" }));
    await userEvent.click(await first.findByRole("button", { name: "Start backfill for Jo Example" }));
    await waitFor(() => expect(server.sent(BACKFILL)).toHaveLength(6));
    expect(server.sent(BACKFILL).map((call) => call.body)).toEqual([
      { on: true, skip_missing_gps: true }, { on: false }, { on: true, skip_missing_gps: true }, { on: true, skip_missing_gps: false }, { on: false }, { on: true, skip_missing_gps: false },
    ]);
  });

  it("stops the backfill", async () => {
    const server = show([immichFor(1, {}, { on: true }), immichFor(2)], { [BACKFILL]: changed(immichFor(1)) });
    await userEvent.click((await card("Jo Example")).getByRole("button", { name: "Stop backfill for Jo Example" }));
    await waitFor(() => expect(server.sent(BACKFILL)).toHaveLength(1));
    expect(server.sent(BACKFILL)[0].body).toEqual({ on: false });
  });

  it("shows the refusal of a start and leaves the backfill off", async () => {
    show([immichFor(1), immichFor(2)], { [BACKFILL]: reply(409, { error: "this person has no Immich user and key saved, so the backfill cannot be turned on; nothing was changed" }) });
    await userEvent.click((await card("Jo Example")).getByRole("button", { name: "Start backfill for Jo Example" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("so the backfill cannot be turned on");
    expect(screen.getByRole("button", { name: "Start backfill for Jo Example" })).toBeEnabled();
  });
});

describe("keeping the section current", () => {
  it("refreshes on its own every ten seconds", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    vi.setSystemTime(new Date(1_000_000));
    let state = immichFor(1, { state: "pausing", since: 990 });
    show([state, immichFor(2)], { "GET /api/immich/people": () => ({ people: [state, immichFor(2)] }) });
    expect(await screen.findByText("Switching on")).toBeInTheDocument();
    state = immichFor(1, { state: "on", since: 995 });
    vi.advanceTimersByTime(10_000);
    expect(await screen.findByText("New Takeout exports go to Immich.")).toBeInTheDocument();
    expect(screen.queryByText("Switching on")).not.toBeInTheDocument();
  });

  it("says so when it can't load, and tries again", async () => {
    let attempt = 0;
    show([], { "GET /api/immich/people": () => (attempt++ === 0 ? reply(500, {}) : { people: [immichFor(1), immichFor(2)] }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the Immich settings");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("region", { name: "Immich, Jo Example" })).toBeInTheDocument();
  });

  it("shows nothing when there is no one", () => {
    const server = serve({ "GET /api/immich/people": { people: [] } });
    vi.stubGlobal("fetch", server.mock);
    render(ImmichControls, { people: [] });
    expect(screen.queryByRole("region")).not.toBeInTheDocument();
  });
});
