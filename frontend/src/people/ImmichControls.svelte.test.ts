// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { immichFor, jo, reply, sam, serve } from "../test/server";
import type { ImmichChanged, ImmichPersonView } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import ImmichControls from "./ImmichControls.svelte";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(1_000_000));
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const BACKFILL = "POST /api/people/1/managed-backfill";
const NEEDS_YOU = "GET /api/exceptions?state=needs_you&source=backfill&grouped=0&page=99999";
const ON_IT = "GET /api/exceptions?state=on_it&source=backfill&grouped=0&page=99999";
const tallied = (person: Record<string, number>) => ({ state: "needs_you", rows: [], counts: { state: {}, type: {}, person, source: {} }, total: 0, grouped: false, page: 99_999, page_size: 100 });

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
    expect(second.getByText("Not ready")).toBeInTheDocument();
    expect(second.getByText("New Takeout exports are imported the old way, into this person's folders on the photo share, until Darkroom can send them to Immich.")).toBeInTheDocument();
    expect(second.queryByRole("button", { name: /managed imports/ })).not.toBeInTheDocument();
  });

  it("says what a pausing switch waits for, the exports and the cost", async () => {
    show([immichFor(1, { state: "pausing", since: 1000 - 120, waiting: { code: "old_way_export", text: "waiting for a Takeout export of this person that started the old way to be imported", exports: [4, 7] }, side_effect: "New iPhone photos wait.", given_up: [3] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText("Switching on")).toBeInTheDocument();
    expect(first.getByText("Waiting for a Takeout export of this person that started the old way to be imported. Exports waited for: 4, 7.")).toBeInTheDocument();
    expect(first.getByText("New iPhone photos wait.")).toBeInTheDocument();
    expect(first.getByText("Waiting for 2 minutes.")).toBeInTheDocument();
    expect(first.getByText(/will not be retried after the switch: 3\./)).toBeInTheDocument();
    expect(first.queryByRole("button", { name: /managed imports/ })).not.toBeInTheDocument();
  });

  it("says why a person who is not ready is not, from what the server recorded", async () => {
    show([immichFor(1, { waiting: { code: "no_key", text: "this person's Immich user or key is missing; saving it lets their imports go to Immich", exports: [] } }), immichFor(2, { waiting: { code: "key_refused", text: "Immich did not accept this person's user and key, so their imports keep the old way until it does", exports: [] }, given_up: [8] })]);
    const first = await card("Jo Example");
    expect(first.getByText("This person's Immich user or key is missing; saving it lets their imports go to Immich.")).toBeInTheDocument();
    const second = await card("Sam Example");
    expect(second.getByText("Immich did not accept this person's user and key, so their imports keep the old way until it does.")).toBeInTheDocument();
    expect(second.getByText(/will not be retried after the switch: 8\./)).toBeInTheDocument();
  });

  it("has no control that turns managed imports on or off", async () => {
    show([immichFor(1, { state: "on", since: 5 }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.queryByRole("button", { name: /Turn (on|off) managed imports/ })).not.toBeInTheDocument();
    expect(first.queryByRole("dialog")).not.toBeInTheDocument();
    expect(first.getByRole("button", { name: "Start backfill for Jo Example" })).toBeInTheDocument();
  });
});

describe("the backfill of a person", () => {
  it("shows the progress and the number of exceptions as one link into Exceptions, not their reasons", async () => {
    const server = show([immichFor(1, {}, { on: true, mapped: 12, already_in_immich: 5, left: 30, last_run: 1000 - 600, exceptions: [{ reason: "no_gps", text: "an earlier version skipped this photo because it has no location; the next backfill run uploads it like any other", count: 3 }] }), immichFor(2)],
      { [NEEDS_YOU]: tallied({ "1": 2 }), [ON_IT]: tallied({ "1": 3 }) });
    const first = await card("Jo Example");
    expect(first.getByText("12 (5 already there, not uploaded again)")).toBeInTheDocument();
    expect(first.getByText("30")).toBeInTheDocument();
    expect(first.getByText("10 minutes ago")).toBeInTheDocument();
    const link = first.getByRole("link", { name: "5 exceptions, open in Exceptions" });
    expect(link).toHaveAttribute("href", "/exceptions?person=1&source=backfill");
    expect(first.queryByText(/no location/)).not.toBeInTheDocument();
    expect(first.getByRole("button", { name: "Stop backfill for Jo Example" })).toBeInTheDocument();
    expect((await card("Sam Example")).getByText("None.")).toBeInTheDocument();
    expect(server.calls.map((call) => call.key).filter((key) => key.startsWith("GET /api/exceptions"))).toEqual([NEEDS_YOU, ON_IT]);
    await userEvent.click(link);
    expect(router.path).toBe("/exceptions");
    expect(router.search).toBe("?person=1&source=backfill");
  });

  it("opens Darkroom is on it when none of the person's exceptions need them", async () => {
    show([immichFor(1), immichFor(2)], { [NEEDS_YOU]: tallied({}), [ON_IT]: tallied({ "2": 1 }) });
    expect((await card("Sam Example")).getByRole("link", { name: "1 exception, open in Exceptions" })).toHaveAttribute("href", "/exceptions?state=on_it&person=2&source=backfill");
    expect((await card("Jo Example")).getByText("None.")).toBeInTheDocument();
  });

  it("still links into Exceptions when the exceptions can't be counted, and never says None", async () => {
    show([immichFor(1), immichFor(2)], { [NEEDS_YOU]: reply(500, {}), [ON_IT]: tallied({}) });
    const first = await card("Jo Example");
    expect(first.getByRole("link", { name: "Couldn't count them here. Open in Exceptions" })).toHaveAttribute("href", "/exceptions?person=1&source=backfill");
    expect(first.queryByText("None.")).not.toBeInTheDocument();
    expect(first.getByRole("button", { name: "Start backfill for Jo Example" })).toBeInTheDocument();
  });

  it("starts the backfill with no option and has no skip control", async () => {
    const server = show([immichFor(1), immichFor(2)], { [BACKFILL]: changed(immichFor(1, {}, { on: true }), ["On note."]) });
    const first = await card("Jo Example");
    expect(first.queryByRole("switch")).not.toBeInTheDocument();
    expect(first.queryByText(/Skip photos with missing GPS/)).not.toBeInTheDocument();
    expect(first.queryByText(/stay in the old folder/)).not.toBeInTheDocument();
    await userEvent.click(first.getByRole("button", { name: "Start backfill for Jo Example" }));
    expect(await screen.findByText("On note.")).toBeInTheDocument();
    expect(server.sent(BACKFILL)[0].body).toEqual({ on: true });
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
