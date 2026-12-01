// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { immichFor, jo, reply, sam, serve } from "../test/server";
import type { ImmichChanged, ImmichPersonView } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { session } from "$lib/session.svelte";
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

describe("the same-shot exception of a person", () => {
  const sameShot = { reason: "same_shot", text: "looks like a photo Immich already holds with other bytes, so nothing was uploaded until you decide it", count: 49 };

  afterEach(() => {
    session.current = { kind: "loading" };
    history.replaceState(null, "", "/");
    router.sync();
  });

  it("links the signed-in person's own line to the page that decides it, with no command to run", async () => {
    session.current = { kind: "signed-in", me: { sub: "u-1", email: "JO@example.com", name: "Jo", groups: [] } };
    show([immichFor(1, {}, { exceptions: [sameShot] }), immichFor(2, {}, { exceptions: [sameShot] })]);
    const first = await card("Jo Example");
    expect(first.getByText(/Looks like a photo Immich already holds with other bytes, so nothing was uploaded until you decide it\./)).toBeInTheDocument();
    expect(first.queryByText(/run\.py/)).toBeNull();
    const link = first.getByRole("link", { name: "Decide these photos" });
    expect(link).toHaveAttribute("href", "/same-shot");
    await userEvent.click(link);
    expect(router.path).toBe("/same-shot");
    const second = await card("Sam Example");
    expect(second.queryByRole("link", { name: "Decide these photos" })).toBeNull();
  });

  it("gives no link to someone who isn't signed in as that person or when the line is another reason", async () => {
    show([immichFor(1, {}, { exceptions: [sameShot, { reason: "missing", text: "gone", count: 1 }] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.queryByRole("link", { name: "Decide these photos" })).toBeNull();
  });

  const held = [{ kind: "not edited", count: 2 }];

  it("links a person whose held photos come only from imports, where there is no exception line, from the held count", async () => {
    session.current = { kind: "signed-in", me: { sub: "u-1", email: "jo@example.com", name: "Jo", groups: [] } };
    show([immichFor(1, {}, { held }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText(/Same-shot photos held/).nextElementSibling).toHaveTextContent("2 (not edited: 2)");
    expect(first.getAllByRole("link", { name: "Decide these photos" })).toHaveLength(1);
  });

  it("keeps one link, on the exception line, when the photos come from the backfill too", async () => {
    session.current = { kind: "signed-in", me: { sub: "u-1", email: "jo@example.com", name: "Jo", groups: [] } };
    show([immichFor(1, {}, { held, exceptions: [sameShot] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getAllByRole("link", { name: "Decide these photos" })).toHaveLength(1);
    expect(first.getByText(/Looks like a photo Immich already holds/).closest("li")).toContainElement(first.getByRole("link", { name: "Decide these photos" }));
  });

  it("shows no link when nothing is held, and none on another person's card", async () => {
    session.current = { kind: "signed-in", me: { sub: "u-1", email: "jo@example.com", name: "Jo", groups: [] } };
    show([immichFor(1), immichFor(2, {}, { held, exceptions: [sameShot] })]);
    expect((await card("Jo Example")).queryByRole("link", { name: "Decide these photos" })).toBeNull();
    expect((await card("Sam Example")).queryByRole("link", { name: "Decide these photos" })).toBeNull();
    expect((await card("Sam Example")).getByText(/Same-shot photos held/)).toBeInTheDocument();
  });

  it("gives no link on a line for another reason, even to the person", async () => {
    session.current = { kind: "signed-in", me: { sub: "u-1", email: "jo@example.com", name: "Jo", groups: [] } };
    show([immichFor(1, {}, { exceptions: [{ reason: "missing", text: "gone", count: 1 }] }), immichFor(2)]);
    expect((await card("Jo Example")).queryByRole("link", { name: "Decide these photos" })).toBeNull();
  });
});

describe("the backfill of a person", () => {
  it("shows the progress and the exceptions with their sentences", async () => {
    show([immichFor(1, {}, { on: true, mapped: 12, already_in_immich: 5, left: 30, last_run: 1000 - 600, exceptions: [{ reason: "no_gps", text: "an earlier version skipped this photo because it has no location; the next backfill run uploads it like any other", count: 3 }], held: [{ kind: "edited copy", count: 2 }, { kind: "not edited", count: 1 }] }), immichFor(2)]);
    const first = await card("Jo Example");
    expect(first.getByText("12 (5 already there, not uploaded again)")).toBeInTheDocument();
    expect(first.getByText("30")).toBeInTheDocument();
    expect(first.getByText("10 minutes ago")).toBeInTheDocument();
    expect(first.getByText("3 (edited copy: 2, not edited: 1)")).toBeInTheDocument();
    expect(first.getByText("An earlier version skipped this photo because it has no location; the next backfill run uploads it like any other.")).toBeInTheDocument();
    expect(first.getByRole("button", { name: "Stop backfill for Jo Example" })).toBeInTheDocument();
    expect((await card("Sam Example")).getByText("None.")).toBeInTheDocument();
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
