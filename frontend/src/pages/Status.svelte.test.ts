// @vitest-environment jsdom
import { render, screen, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { router } from "$lib/nav.svelte";
import { notePending, pending } from "$lib/pending.svelte";
import type { ExceptionRow, Exceptions } from "$lib/api-types";
import { devVersion, emptyStatus, reply, runningCard, seededStatus, serve, someEvents, syncthingStatus, transport } from "../test/server";
import Status from "./Status.svelte";

function counted(needs: number, onIt: number, person: Record<string, number> = {}, rows: ExceptionRow[] = []): Exceptions {
  return { state: "needs_you", rows, counts: { state: { needs_you: needs, on_it: onIt }, type: {}, person, source: {} }, total: needs, grouped: true, page: 0, page_size: 100 };
}

function held(person: number, source: ExceptionRow["source"], type: string, count: number, since = 700): ExceptionRow {
  return { kind: "review", id: count === 1 ? 90 + person : null, type, state: "needs_you", person_id: person, source, export_id: null, name: null, since, wrong: "Why.", next: null, retried: false, actions: [], last_run: null, count, ids: [] };
}

function sectionOrder(): (string | null)[] {
  return [...document.querySelectorAll("section")].map((each) => each.getAttribute("aria-label"));
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(1_000_000));
  history.replaceState(null, "", "/");
  router.sync();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function show(routes: Parameters<typeof serve>[0]) {
  const server = serve({ "GET /api/version": devVersion, "GET /api/retention": { totals: [], exports: [] }, "GET /api/exceptions": counted(0, 0), ...routes });
  vi.stubGlobal("fetch", server.mock);
  render(Status);
  return server;
}

describe("the Status page's way to the Immich check", () => {
  it("links to the page and goes there without a reload", async () => {
    show({ "GET /api/status": emptyStatus, "GET /api/events": { events: [] } });
    const card = await screen.findByRole("region", { name: "Immich check" });
    expect(card).toHaveTextContent("See how the photos in your Immich library compare with Darkroom's records.");
    await userEvent.click(within(card).getByRole("link", { name: "Open Immich check" }));
    expect(router.path).toBe("/immich-check");
  });
});

describe("the Status page with no data", () => {
  it("says so and offers to add the first person", async () => {
    show({ "GET /api/status": emptyStatus, "GET /api/events": { events: [] } });
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    expect(screen.getByRole("heading", { level: 1, name: "Status" })).toBeInTheDocument();
    expect(await screen.findByText("No one has been added yet.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "0 photos are held" })).toBeInTheDocument();
    expect(screen.getByText("Nothing needs you right now.")).toBeInTheDocument();
    expect(screen.getByText("The browser worker has not reported yet.")).toBeInTheDocument();
    expect(screen.getByText("Nothing has happened yet.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Open alerts")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "In progress" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("link", { name: "Add the first person" }));
    expect(router.path).toBe("/people");
  });
});

describe("the Status page with the seeded data", () => {
  const routes = { "GET /api/status": seededStatus, "GET /api/events": { events: someEvents } };

  it("says in the band how many photos are held, how many more are on their way and how many things need the reader", async () => {
    show({ ...routes, "GET /api/exceptions": counted(9, 29, { "2": 9 }) });
    expect(await screen.findByRole("heading", { level: 1, name: "9 photos are held" })).toBeInTheDocument();
    expect(screen.getByText("29 more are on their way. 2 things need you.")).toBeInTheDocument();
    expect(screen.getByText("Last seen 1 minute ago.")).toBeInTheDocument();
  });

  it("says one photo and one more in the singular", async () => {
    show({ ...routes, "GET /api/exceptions": counted(1, 1) });
    expect(await screen.findByRole("heading", { level: 1, name: "1 photo is held" })).toBeInTheDocument();
    expect(screen.getByText("1 more is on its way. 2 things need you.")).toBeInTheDocument();
  });

  it("writes thousands with separators", async () => {
    show({ ...routes, "GET /api/exceptions": counted(12_345, 2_000) });
    expect(await screen.findByRole("heading", { level: 1, name: "12,345 photos are held" })).toBeInTheDocument();
    expect(screen.getByText("2,000 more are on their way. 2 things need you.")).toBeInTheDocument();
  });

  it("shows a clear person with both routes reached and no plate", async () => {
    show(routes);
    const jo = await screen.findByRole("article", { name: "Jo Example" });
    expect(within(jo).getByText("Clear")).toHaveClass("ok");
    expect(jo).not.toHaveClass("held");
    const lines = within(jo).getAllByRole("list");
    expect(lines.map((line) => line.getAttribute("aria-label"))).toEqual(["From the iPhone to Google Photos", "From Google Photos to Immich"]);
    expect(lines.map((line) => within(line).getAllByRole("listitem").map((stop) => stop.textContent))).toEqual([["iPhone", "Immich", "Pixel", "Google"], ["Google", "Takeout", "Darkroom", "Immich"]]);
    expect(jo.querySelectorAll(".dr-hold")).toHaveLength(0);
    expect(within(jo).queryByRole("link")).not.toBeInTheDocument();
    for (const gone of ["jo.photos@example.com", "Unmatched", "Healthy"]) expect(within(jo).queryByText(gone)).not.toBeInTheDocument();
  });

  it("holds a person's photos at the stop where they wait, with the count, the reason and one action each", async () => {
    show({ ...routes, "GET /api/exceptions": counted(5, 0, { "2": 5 }, [held(2, "import", "possible_duplicate", 4), held(2, "kept", "unknown_offset", 1)]) });
    const sam = await screen.findByRole("article", { name: "Sam Example" });
    expect(sam).toHaveClass("held");
    expect(within(sam).getByText("Held 5 minutes")).not.toHaveClass("ok");
    const [line] = within(sam).getAllByRole("list");
    expect(line).toHaveAttribute("aria-label", "From Google Photos to Immich");
    expect(line).toHaveAttribute("data-reached", "1");
    expect(within(line).getAllByRole("listitem").map((stop) => [stop.textContent, stop.className.trim()])).toEqual([
      ["Google", "dr-st"], ["Takeout, held here", "dr-st stop"], ["Darkroom, held here", "dr-st stop"], ["Immich", "dr-st off"],
    ]);
    const plates = [...sam.querySelectorAll(".dr-hold")];
    expect(plates.map((plate) => plate.textContent?.replace(/\s+/g, " ").trim())).toEqual([
      "Sign-in needed Open remote browser Details family.photos@example.com needs someone to sign in to Google again.",
      "5 Possible duplicate, Missing time zone Open Exceptions",
      "Check backup Open People Details 14 of Sam's originals have no match in Google yet.",
    ]);
    await userEvent.click(within(sam).getByRole("link", { name: "Open Exceptions" }));
    expect(router.path).toBe("/exceptions");
    expect(location.search).toBe("?person=2");
  });

  it("takes the reader to the remote browser for a sign-in", async () => {
    show(routes);
    const sam = await screen.findByRole("article", { name: "Sam Example" });
    await userEvent.click(within(sam).getByRole("link", { name: "Open remote browser" }));
    expect(router.path).toBe("/browser");
    expect(router.search).toBe("?sign_in=11");
  });

  it("holds a person's photos at the Pixel when one needs a look, and links to People", async () => {
    const pixel = { id: 24, name: "Pixel 5", google_account_id: 10, last_sync: null, syncthing: transport(24, "Pixel 5", "held", { copies: 1 }) };
    show({ ...routes, "GET /api/status": { ...seededStatus, people: [{ ...seededStatus.people[0], accounts: [], pixels: [pixel] }] } });
    const jo = await screen.findByRole("article", { name: "Jo Example" });
    const [line] = within(jo).getAllByRole("list");
    expect(line).toHaveAttribute("data-reached", "2");
    expect(within(jo).getByText("Pixel 5: Folder held")).toBeInTheDocument();
    await userEvent.click(within(jo).getByRole("link", { name: "Open People" }));
    expect(router.path).toBe("/people");
  });

  it("lists the recent events in words", async () => {
    show(routes);
    const events = await screen.findByRole("region", { name: "Recent events" });
    const items = within(events).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent("Indexed the originals of jo-example (new=4 failed=0).");
    expect(items[1]).toHaveTextContent("Mystery event: sam-example.");
    expect(items[2]).toHaveTextContent("Added jo-example.");
  });

  it("links a recent event about one held photo to its detail", async () => {
    const skip = { id: 9, time: 999, type: "managed_hold_resolved", subject: "receipt 12", detail: "unknown_offset skip" };
    show({ ...routes, "GET /api/events": { events: [skip, ...someEvents] } });
    const events = await screen.findByRole("region", { name: "Recent events" });
    const link = within(events).getByRole("link", { name: "Managed hold resolved: receipt 12 (unknown_offset skip)." });
    expect(link).toHaveAttribute("href", "/exceptions/hold/12");
    expect(within(events).getAllByRole("link")).toHaveLength(1);
    await userEvent.click(link);
    expect(router.path).toBe("/exceptions/hold/12");
  });
});

describe("the Status page's requests", () => {
  const routes = { "GET /api/status": syncthingStatus, "GET /api/events": { events: [] }, "GET /api/exceptions": counted(9, 29, { "2": 9 }) };

  it("asks Exceptions once, for the grouped list of what needs the reader", async () => {
    const server = show(routes);
    await screen.findByRole("heading", { level: 1, name: "9 photos are held" });
    expect(server.calls.filter((call) => call.key.startsWith("GET /api/exceptions")).map((call) => call.key)).toEqual(["GET /api/exceptions?state=needs_you"]);
  });

  it("drops its requests in flight when the page is left", () => {
    const signals: AbortSignal[] = [];
    vi.stubGlobal("fetch", vi.fn((_path: string, init: RequestInit) => {
      if (init.signal) signals.push(init.signal);
      return new Promise(() => {});
    }));
    const page = render(Status);
    expect(signals.length).toBeGreaterThanOrEqual(4);
    expect(signals.some((signal) => signal.aborted)).toBe(false);
    page.unmount();
    expect(signals.every((signal) => signal.aborted)).toBe(true);
  });

  it("puts its own count on the Exceptions badge, so the navigation does not ask again", async () => {
    pending.count = 0;
    pending.askedAt = Number.NEGATIVE_INFINITY;
    const server = show(routes);
    await screen.findByRole("heading", { level: 1, name: "9 photos are held" });
    expect(pending.count).toBe(9);
    await notePending();
    expect(server.calls.filter((call) => call.key.startsWith("GET /api/exceptions"))).toHaveLength(1);
  });

  it("says why when the counts could not be loaded, and shows no stale numbers", async () => {
    show({ ...routes, "GET /api/exceptions": reply(500, { error: "the database is busy" }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("the database is busy");
    expect(screen.getByRole("heading", { level: 1, name: "Status" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "People" })).not.toBeInTheDocument();
  });
});

describe("when loading fails", () => {
  it("says why, shows no stale numbers, and tries again on request", async () => {
    let attempt = 0;
    show({
      "GET /api/status": () => (attempt++ === 0 ? reply(500, { error: "the database is busy" }) : seededStatus),
      "GET /api/events": { events: [] },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("the database is busy");
    expect(screen.queryByText(/things need you/)).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Status" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("article", { name: "Jo Example" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("the version row", () => {
  const quiet = { "GET /api/status": emptyStatus, "GET /api/events": { events: [] } };

  it.each([
    [{ version: "v4.7.1", commit: "abc1234" }, "v4.7.1 (abc1234)"],
    [{ version: "dev", commit: "abc1234" }, "dev (abc1234)"],
    [{ version: "dev", commit: null }, "dev"],
  ])("shows %o as %s under About, after Recent events", async (version, shown) => {
    show({ ...quiet, "GET /api/version": version });
    const about = await screen.findByRole("region", { name: "About" });
    expect(within(about).getByRole("heading", { name: "About" })).toBeInTheDocument();
    const term = within(about).getByText("Version");
    expect(term.tagName).toBe("DT");
    expect(term).toHaveClass("text-muted");
    expect(term.nextElementSibling?.textContent?.trim()).toBe(shown);
    const order = sectionOrder();
    expect(order.at(-1)).toBe("About");
    expect(order.indexOf("Recent events")).toBe(order.length - 2);
  });

  it("asks for the version once with the status", async () => {
    const server = show(quiet);
    await screen.findByRole("region", { name: "About" });
    expect(server.sent("GET /api/version")).toHaveLength(1);
  });

  it("keeps the page and its alerts when the version could not be loaded, and says so in the About card", async () => {
    show({ "GET /api/status": seededStatus, "GET /api/events": { events: someEvents }, "GET /api/version": reply(500, { error: "the server is restarting" }) });
    const about = await screen.findByRole("region", { name: "About" });
    const term = within(about).getByText("Version");
    expect(term.nextElementSibling?.textContent?.trim()).toBe("Couldn't load the version");
    expect(term.nextElementSibling).toHaveClass("text-muted");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("article", { name: "Sam Example" })).toHaveTextContent("Sign-in needed");
    expect(screen.getByRole("article", { name: "Jo Example" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Recent events" })).toBeInTheDocument();
  });

  it("shows the version once it arrives after the status", async () => {
    let answer: (value: unknown) => void = () => {};
    const late = new Promise((resolve) => (answer = resolve));
    const server = serve({ ...quiet, "GET /api/exceptions": counted(0, 0), "GET /api/version": { version: "v4.7.1", commit: null } });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url === "/api/version" ? late.then(() => server.mock(url, init)) : server.mock(url, init)));
    render(Status);
    const about = await screen.findByRole("region", { name: "About" });
    expect(within(about).getByText("Version").nextElementSibling?.textContent?.trim()).toBe("Loading...");
    answer(null);
    expect(await within(about).findByText("v4.7.1")).toBeInTheDocument();
  });

  it("still shows the page's own failure when the status could not be loaded", async () => {
    show({ ...quiet, "GET /api/status": reply(500, { error: "the database is busy" }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("the database is busy");
    expect(screen.queryByRole("region", { name: "About" })).not.toBeInTheDocument();
  });
});

describe("the Status page with Darkroom's Syncthing", () => {
  const routes = (status: typeof syncthingStatus) => ({ "GET /api/status": status, "GET /api/events": { events: [] } });

  it("puts the card after People and In progress and before the files waiting to be freed, with the service's state and one line for the Pixels", async () => {
    show(routes({ ...syncthingStatus, in_progress: [{ kind: "held", released: 1 }] }));
    const card = await screen.findByRole("region", { name: "Syncthing" });
    const order = sectionOrder();
    expect(order.indexOf("In progress")).toBe(order.indexOf("Syncthing") - 1);
    expect(order.indexOf("Syncthing")).toBe(order.indexOf("Files waiting to be freed") - 1);
    expect(order.indexOf("People")).toBeLessThan(order.indexOf("In progress"));
    expect(within(card).getByRole("heading", { name: "Syncthing" })).toBeInTheDocument();
    expect(within(card).getByText("Running")).toBeInTheDocument();
    expect(within(card).getByText("Syncthing is running with the settings Darkroom set. 2 Pixels are up to date; 3 need a look on People.")).toBeInTheDocument();
    for (const gone of ["Connected", "Up to date", "Sending", "Folder held", "Pixel 9a", "Pixel 5"]) expect(within(card).queryByText(gone)).not.toBeInTheDocument();
    expect(within(card).queryByRole("link")).not.toBeInTheDocument();
  });

  it("says no Pixel is paired yet, with the way to People", async () => {
    show(routes({ ...syncthingStatus, syncthing: { ...runningCard, pixels: [] } }));
    const card = await screen.findByRole("region", { name: "Syncthing" });
    expect(within(card).getByText("No Pixel is paired yet.")).toBeInTheDocument();
    await userEvent.click(within(card).getByRole("link", { name: "Open People" }));
    expect(router.path).toBe("/people");
  });

  it.each([
    ["starting", null, null, "Starting", "Darkroom is checking Syncthing's settings before anything syncs."],
    ["down", null, 1000 - 2 * 3600, "Down", "Syncthing has not answered for 2 hours. Darkroom keeps restarting it. Placing and pruning carry on, and the Pixels catch up once it is back."],
    ["settings_failed", "Syncthing did not keep the configuration as written", 900, "Paused", "Darkroom could not apply its settings to Syncthing (Syncthing did not keep the configuration as written), so nothing is syncing. It tries again before the next hourly run."],
    ["version", "Syncthing reported v2.2.0, outside the tested range v2.1.7", 900, "Not started", "Syncthing reported v2.2.0, outside the tested range v2.1.7, so Darkroom has not started Syncthing."],
    ["key", "Syncthing refused the API key the init handed over", 900, "Not started", "Syncthing refused the API key the init handed over, so Darkroom has not started Syncthing. Restart the container."],
    ["share_check_failed", "the sentinel is missing from the share", 900, "Paused", "The photo share failed Darkroom's check (the sentinel is missing from the share), so placing, pruning and syncing are paused, and nothing on the share is changed."],
  ] as const)("shows the %s card with its chip and sentence, and every Pixel as needing a look", async (state, reason, since, chip, sentence) => {
    const pixels = runningCard.pixels.map((pixel) => ({ ...pixel, state: "not_syncing" as const }));
    show(routes({ ...syncthingStatus, syncthing: { state, reason, since, pixels } }));
    const card = await screen.findByRole("region", { name: "Syncthing" });
    expect(within(card).getByText(chip)).toBeInTheDocument();
    expect(within(card).getByText(`${sentence} 5 Pixels need a look on People.`)).toBeInTheDocument();
    expect(within(card).queryByText("Not syncing")).not.toBeInTheDocument();
  });

  it("lists alerts that are no one's in their own card, each with its message and the way to People", async () => {
    const opened = 900;
    const kinds = [["syncthing_down", "Syncthing down"], ["syncthing_settings_failed", "Settings not applied"], ["syncthing_version", "Untested Syncthing"],
      ["share_check_failed", "Share check failed"], ["pixel_held", "Folder held"]] as const;
    const listed = kinds.map(([kind], index) => ({ id: 50 + index, kind, subject: "syncthing", message: `Message ${index}.`, link: null, opened }));
    show(routes({ ...syncthingStatus, alerts: listed }));
    const alerts = await screen.findByRole("region", { name: "Open alerts" });
    expect(alerts).toHaveClass("held");
    expect(within(alerts).getByRole("heading", { name: "Needs you" })).toBeInTheDocument();
    for (const [, label] of kinds) expect(within(alerts).getByText(`${label}:`, { exact: false })).toBeInTheDocument();
    for (const index of kinds.keys()) expect(within(alerts).getByText(`Message ${index}.`, { exact: false })).toHaveTextContent("Opened 1 minute ago.");
    expect(within(alerts).getAllByRole("link", { name: "Open People" })).toHaveLength(kinds.length);
    expect(within(alerts).queryAllByRole("button")).toHaveLength(0);
    await userEvent.click(within(alerts).getAllByRole("link")[0]);
    expect(router.path).toBe("/people");
  });
});

describe("the Status page's In progress section", () => {
  const working = [
    { kind: "transfer", id: 1, recipient: "Blair Example", moved: 4200, failed: 12, total: 10000 },
    { kind: "finding", id: 2, recipient: "Casey Example", found: 3500, reason: "Waiting, will try again: Immich could not be reached" },
    { kind: "import", id: 3, created_at: 86_400 * 3 + 43_200, part: 2, parts: 5, photos_done: 1840, photos: 6200, finishing: null },
    { kind: "backfill", id: 4, name: "Avery Example", done: 8700, left: 1300, exceptions: 4 },
    { kind: "held", released: 37 },
    { kind: "download", id: 5, created_at: 86_400 * 7 + 43_200, part: 3, parts: 7, bytes_done: 11_200_000_000, bytes: 26_000_000_000 },
  ] as const;

  it("is absent when nothing is in progress", async () => {
    show({ "GET /api/status": seededStatus, "GET /api/events": { events: [] } });
    expect(await screen.findByRole("region", { name: "People" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "In progress" })).toBeNull();
    expect(screen.queryByText("In progress")).toBeNull();
  });

  it("lists one row per piece of work in order, each heading a link to its page, with its count, bar and lines, after People", async () => {
    show({ "GET /api/status": { ...seededStatus, in_progress: [...working] }, "GET /api/events": { events: [] } });
    const section = await screen.findByRole("region", { name: "In progress" });
    expect(within(section).getByRole("heading", { name: "In progress" })).toBeInTheDocument();
    expect(within(section).getByText("6 jobs")).toBeInTheDocument();
    const cards = within(section).getAllByRole("article");
    expect(cards.map((card) => card.getAttribute("aria-label"))).toEqual([
      "Moving photos to Blair Example", "Finding photos for a move to Casey Example", "Import of the export of 4 Jan 1970", "Backfill to Immich for Avery Example",
      "Held photos waiting to upload", "Downloading the export of 8 Jan 1970",
    ]);
    expect(cards.map((card) => within(card).getByRole("link").textContent)).toEqual(cards.map((card) => card.getAttribute("aria-label")));
    expect(cards.map((card) => within(card).getByRole("link").getAttribute("href"))).toEqual(["/transfer", "/transfer", "/exports", "/people", "/exceptions?state=on_it", "/exports"]);
    expect(within(cards[0]).getByText("4,200 of 10,000 moved")).toBeInTheDocument();
    expect(within(cards[0]).getByText("12 failed")).toBeInTheDocument();
    expect(within(cards[0]).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "42");
    expect(within(cards[1]).getByText("3,500 found so far")).toBeInTheDocument();
    expect(within(cards[1]).getByText("Waiting, will try again: Immich could not be reached")).toHaveClass("warn");
    expect(within(cards[1]).queryByRole("progressbar")).toBeNull();
    expect(within(cards[2]).getByText("Part 2 of 5")).toBeInTheDocument();
    expect(within(cards[2]).getByText("1,840 of 6,200 photos")).toBeInTheDocument();
    expect(within(cards[3]).getByText("8,700 of 10,000 done")).toBeInTheDocument();
    expect(within(cards[3]).getByText("1,300 left")).toBeInTheDocument();
    expect(within(cards[3]).queryByText(/need a look/)).not.toBeInTheDocument();
    expect(within(cards[4]).getByText("37 released, not yet in Immich")).toBeInTheDocument();
    expect(within(cards[5]).getByText("Part 3 of 7")).toBeInTheDocument();
    expect(within(cards[5]).getByText("11.2 of 26.0 GB")).toBeInTheDocument();
    const order = sectionOrder();
    expect(order.indexOf("People")).toBeLessThan(order.indexOf("In progress"));
    await userEvent.click(within(cards[3]).getByRole("link", { name: "Backfill to Immich for Avery Example" }));
    expect(router.path).toBe("/people");
  });

  it("keeps the finishing phase of an import whose parts are all in", async () => {
    const finishing = { kind: "import", id: 3, created_at: 0, part: null, parts: 2, photos_done: null, photos: null, finishing: { phase: "send_to_immich", done: 1200, total: 4000 } } as const;
    show({ "GET /api/status": { ...seededStatus, in_progress: [finishing] }, "GET /api/events": { events: [] } });
    const section = await screen.findByRole("region", { name: "In progress" });
    expect(within(section).getByText("Finishing: Sending to Immich")).toBeInTheDocument();
    expect(within(section).getByText("1,200 of 4,000")).toBeInTheDocument();
    expect(within(section).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "30");
  });
});

describe("the Status page's files waiting to be freed", () => {
  const routes = { "GET /api/status": seededStatus, "GET /api/events": { events: someEvents } };

  it("sits after People and Syncthing and before the Immich check, and loads on its own", async () => {
    show({ ...routes, "GET /api/retention": { totals: [{ reason: "release_pending", count: 1 }], exports: [{ id: 1, created_at: null, reasons: [{ reason: "release_pending", count: 1 }] }] } });
    expect(await screen.findByText("Ready to free")).toBeInTheDocument();
    const order = sectionOrder();
    expect(order.indexOf("People")).toBeLessThan(order.indexOf("Files waiting to be freed"));
    expect(order.indexOf("Syncthing")).toBeLessThan(order.indexOf("Files waiting to be freed"));
    expect(order.indexOf("Files waiting to be freed")).toBe(order.indexOf("Immich check") - 1);
  });

  it("fails alone: the rest of the page still shows", async () => {
    show({ ...routes, "GET /api/retention": reply(500, { error: "" }) });
    expect(await screen.findByText("Couldn't load the files waiting to be freed (500)")).toBeInTheDocument();
    expect(await screen.findByRole("article", { name: "Jo Example" })).toBeInTheDocument();
  });
});
