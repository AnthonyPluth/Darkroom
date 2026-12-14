// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { router } from "$lib/nav.svelte";
import { FRESH_MS, pending } from "$lib/pending.svelte";
import { session } from "$lib/session.svelte";
import { devVersion, emptyStatus, joAccount, me, reply, seededStatus, serve, signInAlert } from "./test/server";
import App from "./App.svelte";

const LABELS = ["Status", "Exceptions", "Exports", "Setup"];
const SETUP_LABELS = ["People and devices", "Imports", "Move photos", "Browser", "Immich check", "Settings", "Logs"];
const HEADINGS: Record<string, string> = { "/people": "People and devices", "/imports": "Imports", "/transfer": "Move photos", "/browser": "Remote browser", "/immich-check": "Immich check", "/settings": "Settings", "/logs": "Logs" };
const COUNT = "GET /api/exceptions?state=needs_you&grouped=0&page=99999";
const LIST = "GET /api/exceptions?state=needs_you";
const HEADLINES: Record<string, string> = { Status: "0 photos are held", Exceptions: "0 photos need you", Exports: "Exports", Setup: "Setup" };
const noExceptions = { state: "needs_you", rows: [], counts: { state: {}, type: {}, person: {}, source: {} }, total: 0, grouped: true, page: 0, page_size: 100 };
const quiet = { "GET /api/me": me, "GET /api/status": emptyStatus, "GET /api/version": devVersion, "GET /api/events": { events: [] }, "GET /api/people": { people: [] }, "GET /api/accounts": { accounts: [joAccount] }, "GET /api/pixels": { pixels: [], syncthing: [] }, "GET /api/pairing/device": { device_id: "DRKROOM-AAAAAAA" }, "GET /api/exceptions": noExceptions };

function start(routes: Parameters<typeof serve>[0]) {
  const server = serve(routes);
  vi.stubGlobal("fetch", server.mock);
  render(App);
  return server;
}

beforeEach(() => {
  session.current = { kind: "loading" };
  pending.count = 0;
  pending.askedAt = Number.NEGATIVE_INFINITY;
  history.replaceState(null, "", "/");
  router.sync();
});
afterEach(() => vi.unstubAllGlobals());

describe("signed out", () => {
  it("shows the sign-in view with a link back to this page, and no nav", async () => {
    history.replaceState(null, "", "/people");
    router.sync();
    const server = start({ "GET /api/me": reply(401, { error: "sign in required" }) });
    const link = await screen.findByRole("link", { name: "Continue with Pocket ID" });
    expect(link).toHaveAttribute("href", "/auth/login?next=%2Fpeople");
    expect(screen.getByRole("heading", { level: 1, name: "Sign in" })).toBeInTheDocument();
    expect(screen.getByText("You are signed out. Darkroom is for the family's parents only.")).toBeInTheDocument();
    expect(screen.getByText("Photos leave a phone only once a safe copy is stored.")).toBeInTheDocument();
    expect(screen.getByText(/Reaching Darkroom away from home needs Tailscale/)).toBeInTheDocument();
    expect(screen.queryByText(/placeholder/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
    expect(server.mock).toHaveBeenCalledWith("/api/me", expect.objectContaining({ method: "GET" }));
  });

  it("says so while it asks who is signed in", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(App);
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
  });
});

describe("signed in", () => {
  it("shows the rail and the tab bar with Status, Exceptions, Exports and Setup, who is signed in and a sign-out form that POSTs to /auth/logout", async () => {
    start(quiet);
    const rail = await screen.findByRole("navigation", { name: "Main" });
    const tabs = screen.getByRole("navigation", { name: "Main tabs" });
    for (const nav of [rail, tabs]) {
      expect(within(nav).getAllByRole("link").map((a) => a.textContent)).toEqual(LABELS);
      expect(within(nav).getByRole("link", { name: "Status" })).toHaveAttribute("aria-current", "page");
    }
    expect(await screen.findByRole("heading", { level: 1, name: "0 photos are held" })).toBeInTheDocument();
    expect(screen.getByTestId("signed-in-as")).toHaveTextContent("Sam Example");
    await userEvent.click(screen.getByTestId("signed-in-as"));
    const menu = await screen.findByText("Signed in as", { selector: "[data-popover-content] p" });
    const form = menu.closest("[data-popover-content]")?.querySelector("form");
    expect(form).toHaveAttribute("method", "post");
    expect(form).toHaveAttribute("action", "/auth/logout");
    expect(form?.querySelector("button")).toHaveAttribute("type", "submit");
  });

  it("opens the account menu on the phone bar, with the same sign-out form", async () => {
    start(quiet);
    const triggers = await screen.findAllByRole("button", { name: "Account: Sam Example" });
    expect(triggers).toHaveLength(2);
    expect(triggers[1].closest("header")).not.toBeNull();
    await userEvent.click(triggers[1]);
    const menu = await screen.findByText("Signed in as", { selector: "[data-popover-content] p" });
    const form = menu.closest("[data-popover-content]")?.querySelector("form");
    expect(form).toHaveAttribute("action", "/auth/logout");
    expect(form).toHaveAttribute("method", "post");
    expect(form?.querySelector("button")).toHaveTextContent("Sign out");
  });

  it("shows the number of photos that need the owner on the Exceptions item of both navigations, and nothing when none wait", async () => {
    let waiting = 4;
    start({ ...quiet, [COUNT]: () => ({ ...noExceptions, total: waiting }), [LIST]: () => ({ ...noExceptions, total: waiting }) });
    const rail = await screen.findByRole("navigation", { name: "Main" });
    const tabs = screen.getByRole("navigation", { name: "Main tabs" });
    for (const nav of [rail, tabs]) {
      expect(await within(nav).findByLabelText("4 waiting")).toHaveTextContent("4");
      expect(within(nav).getByRole("link", { name: /^Exceptions/ })).toHaveTextContent("Exceptions4");
      expect(within(nav).getByRole("link", { name: "Status" })).toHaveTextContent(/^Status$/);
    }
    waiting = 0;
    pending.askedAt -= FRESH_MS;
    await userEvent.click(within(rail).getByRole("link", { name: "Exports" }));
    await waitFor(() => expect(screen.queryByLabelText(/waiting/)).not.toBeInTheDocument());
    expect(within(rail).getByRole("link", { name: "Exceptions" })).toHaveTextContent(/^Exceptions$/);
  });

  it("hides the count again when a later refresh fails", async () => {
    let answer: unknown = { ...noExceptions, total: 4 };
    start({ ...quiet, [COUNT]: () => answer, [LIST]: () => answer });
    const rail = await screen.findByRole("navigation", { name: "Main" });
    expect(await within(rail).findByLabelText("4 waiting")).toBeInTheDocument();
    answer = reply(500, { error: "down" });
    pending.askedAt -= FRESH_MS;
    await userEvent.click(within(rail).getByRole("link", { name: "Exports" }));
    await waitFor(() => expect(screen.queryByLabelText(/waiting/)).not.toBeInTheDocument());
  });

  it("counts again on a page change only once the last count is ten seconds old", async () => {
    history.replaceState(null, "", "/people");
    router.sync();
    const server = start(quiet);
    const rail = await screen.findByRole("navigation", { name: "Main" });
    await screen.findByText("No one has been added yet.");
    const counts = () => server.mock.mock.calls.filter(([path]) => `GET ${String(path)}` === COUNT).length;
    await waitFor(() => expect(counts()).toBe(1));
    await userEvent.click(within(rail).getByRole("link", { name: "Exports" }));
    await screen.findByRole("heading", { level: 1, name: "Exports" });
    await userEvent.click(within(rail).getByRole("link", { name: "Setup" }));
    await screen.findByRole("heading", { level: 1, name: "Setup" });
    expect(counts()).toBe(1);
    pending.askedAt -= FRESH_MS;
    await userEvent.click(within(rail).getByRole("link", { name: "Exports" }));
    await waitFor(() => expect(counts()).toBe(2));
  });

  it("shows no count and no error when the count cannot be fetched", async () => {
    history.replaceState(null, "", "/people");
    router.sync();
    start({ ...quiet, [COUNT]: reply(500, { error: "down" }) });
    const rail = await screen.findByRole("navigation", { name: "Main" });
    await screen.findByRole("heading", { level: 1, name: "People and devices" });
    await screen.findByText("No one has been added yet.");
    expect(within(rail).getByRole("link", { name: "Exceptions" })).toHaveTextContent(/^Exceptions$/);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("moves between the pages without reloading", async () => {
    const server = start(quiet);
    const nav = await screen.findByRole("navigation", { name: "Main" });
    await screen.findByText("No one has been added yet.");
    for (const label of ["Exceptions", "Exports", "Setup", "Status"]) {
      await userEvent.click(within(nav).getByRole("link", { name: label }));
      expect(await screen.findByRole("heading", { level: 1, name: HEADLINES[label] })).toBeInTheDocument();
      expect(within(nav).getByRole("link", { name: label })).toHaveAttribute("aria-current", "page");
    }
    await userEvent.click(within(nav).getByRole("link", { name: "Setup" }));
    await userEvent.click(screen.getAllByRole("link", { name: "Darkroom" })[0]);
    expect(location.pathname).toBe("/");
    expect(server.sent("GET /api/me")).toHaveLength(1);
  });

  it("opens Exceptions on possible duplicates at Review's old address, marked current in the navigation", async () => {
    history.replaceState(null, "", "/review");
    router.sync();
    start(quiet);
    expect(await screen.findByRole("heading", { level: 1, name: "Exceptions" })).toBeInTheDocument();
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate");
    const rail = screen.getByRole("navigation", { name: "Main" });
    expect(within(rail).getByRole("link", { name: "Exceptions" })).toHaveAttribute("aria-current", "page");
  });

  it("opens a photo's detail at /exceptions/<kind>/<id> under Exceptions, and says when there is none", async () => {
    history.replaceState(null, "", "/exceptions/hold/7");
    router.sync();
    start({ ...quiet, "GET /api/exceptions/hold/7": reply(404, { error: "no such exception" }) });
    expect(await screen.findByRole("heading", { level: 1, name: "Photo not found" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "← Exceptions" })).toHaveAttribute("href", "/exceptions");
    const rail = screen.getByRole("navigation", { name: "Main" });
    expect(within(rail).getByRole("link", { name: "Exceptions" })).toHaveAttribute("aria-current", "page");
  });

  it("goes home from the brand on the phone bar too", async () => {
    start(quiet);
    const nav = await screen.findByRole("navigation", { name: "Main" });
    await userEvent.click(within(nav).getByRole("link", { name: "Exports" }));
    await userEvent.click(screen.getAllByRole("link", { name: "Darkroom" })[1]);
    expect(location.pathname).toBe("/");
  });

  it("shows the People and devices page at /people", async () => {
    history.replaceState(null, "", "/people");
    router.sync();
    start(quiet);
    expect(await screen.findByRole("heading", { level: 1, name: "People and devices" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Add person" })).toBeInTheDocument();
  });

  it("says when there is no page at an address", async () => {
    history.replaceState(null, "", "/nowhere");
    router.sync();
    start(quiet);
    expect(await screen.findByRole("heading", { name: "Page not found" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });
});

describe("Setup", () => {
  const navs = () => [screen.getByRole("navigation", { name: "Main" }), screen.getByRole("navigation", { name: "Main tabs" })];

  it("lists the six setup pages at /manage, each with its intro, and marks Setup current with no badge", async () => {
    history.replaceState(null, "", "/manage");
    router.sync();
    start({ ...quiet, [COUNT]: { ...noExceptions, total: 4 } });
    expect(await screen.findByRole("heading", { level: 1, name: "Setup" })).toBeInTheDocument();
    expect(screen.getByText("Pages for setting Darkroom up and changing how it runs. Status links straight to any of them when one needs you.")).toBeInTheDocument();
    const list = screen.getByRole("navigation", { name: "Setup pages" });
    const links = within(list).getAllByRole("link");
    expect(links.map((a) => a.querySelector("b")?.textContent)).toEqual(SETUP_LABELS);
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/people", "/imports", "/transfer", "/browser", "/immich-check", "/settings", "/logs"]);
    expect(links[0]).toHaveTextContent("Who the family is, and which Google accounts and Pixels serve them.");
    expect(links[4]).toHaveTextContent("Compares the photos Darkroom recorded as sent to Immich with what Immich holds right now.");
    for (const nav of navs()) {
      expect(within(nav).getByRole("link", { name: "Setup" })).toHaveAttribute("aria-current", "page");
      expect(await within(nav).findByLabelText("4 waiting")).toBeInTheDocument();
      expect(within(nav).getAllByLabelText(/waiting/)).toHaveLength(1);
      expect(within(nav).getByRole("link", { name: "Setup" })).toHaveTextContent(/^Setup$/);
    }
    expect(screen.queryByRole("link", { name: "← Setup" })).not.toBeInTheDocument();
  });

  it("opens each setup page from the list, with Setup current and a link back", async () => {
    history.replaceState(null, "", "/manage");
    router.sync();
    const server = start(quiet);
    for (const label of SETUP_LABELS) {
      const list = await screen.findByRole("navigation", { name: "Setup pages" });
      await userEvent.click(within(list).getByRole("link", { name: new RegExp(`^${label}`) }));
      const path = location.pathname;
      expect(await screen.findByRole("heading", { level: 1, name: HEADINGS[path] })).toBeInTheDocument();
      for (const nav of navs()) expect(within(nav).getByRole("link", { name: "Setup" })).toHaveAttribute("aria-current", "page");
      await userEvent.click(screen.getByRole("link", { name: "← Setup" }));
      expect(location.pathname).toBe("/manage");
    }
    expect(server.sent("GET /api/me")).toHaveLength(1);
  });

  it("keeps every old address opening its own page, not the Setup list", async () => {
    for (const path of ["/people", "/imports", "/transfer", "/browser", "/immich-check"]) {
      history.replaceState(null, "", path);
      router.sync();
      session.current = { kind: "loading" };
      vi.stubGlobal("fetch", serve(quiet).mock);
      const { unmount } = render(App);
      expect(await screen.findByRole("heading", { level: 1, name: HEADINGS[path] }), path).toBeInTheDocument();
      expect(location.pathname).toBe(path);
      expect(screen.getByRole("link", { name: "← Setup" })).toHaveAttribute("href", "/manage");
      expect(within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: "Setup" })).toHaveAttribute("aria-current", "page");
      unmount();
    }
  });

  it("leaves the wizard's own way back on the Browser page opened from /setup", async () => {
    history.replaceState(null, "", "/browser?from=setup");
    router.sync();
    start(quiet);
    expect(await screen.findByRole("heading", { level: 1, name: "Remote browser" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to setup" })).toHaveAttribute("href", "/setup");
    expect(screen.queryByRole("link", { name: "← Setup" })).not.toBeInTheDocument();
  });

  it("follows Status's links straight into the setup pages, not the Setup list", async () => {
    const status = { ...emptyStatus, alerts: [signInAlert], in_progress: [{ kind: "transfer", id: 1, recipient: "Blair Example", moved: 1, failed: 0, total: 2 }] };
    start({ ...quiet, "GET /api/status": status });
    const links: [string, string][] = [["Open remote browser", "/browser"], ["Moving photos to Blair Example", "/transfer"], ["Add the first person", "/people"], ["Open Immich check", "/immich-check"], ["Open People", "/people"]];
    for (const [name, path] of links) {
      await userEvent.click(await screen.findByRole("link", { name }));
      expect(location.pathname).toBe(path);
      expect(await screen.findByRole("heading", { level: 1, name: HEADINGS[path] })).toBeInTheDocument();
      expect(within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: "Setup" })).toHaveAttribute("aria-current", "page");
      await userEvent.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: "Status" }));
      expect(await screen.findByRole("heading", { level: 1, name: "0 photos are held" })).toBeInTheDocument();
    }
  });

  it("follows the backfill job and a person's hold on Status straight to People and devices", async () => {
    const backfill = { kind: "backfill", id: 4, name: "Avery Example", done: 8700, left: 1300, exceptions: 4 };
    start({ ...quiet, "GET /api/status": { ...seededStatus, in_progress: [backfill] } });
    const links = [
      () => within(screen.getByRole("region", { name: "In progress" })).getByRole("link", { name: "Backfill to Immich for Avery Example" }),
      () => within(screen.getByRole("article", { name: "Sam Example" })).getByRole("link", { name: "Open People" }),
    ];
    for (const link of links) {
      await screen.findByRole("region", { name: "In progress" });
      await userEvent.click(link());
      expect(location.pathname).toBe("/people");
      expect(await screen.findByRole("heading", { level: 1, name: "People and devices" })).toBeInTheDocument();
      for (const nav of navs()) expect(within(nav).getByRole("link", { name: "Setup" })).toHaveAttribute("aria-current", "page");
      expect(screen.getByRole("link", { name: "← Setup" })).toHaveAttribute("href", "/manage");
      await userEvent.click(within(navs()[0]).getByRole("link", { name: "Status" }));
      expect(await screen.findByRole("heading", { level: 1, name: "0 photos are held" })).toBeInTheDocument();
    }
  });
});

describe("when Darkroom can't be reached", () => {
  it("says why and tries again on request", async () => {
    const server = serve(quiet);
    let first = true;
    vi.stubGlobal("fetch", (url: string, init: RequestInit) => {
      if (!first) return server.mock(url, init);
      first = false;
      return Promise.reject(new TypeError("Failed to fetch"));
    });
    render(App);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Can't reach Darkroom");
    expect(alert).toHaveTextContent("Check your connection and try again.");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });
});

describe("the setup page", () => {
  afterEach(() => history.replaceState(null, "", "/"));

  it("opens the wizard outside the app shell without asking who is signed in", async () => {
    history.replaceState(null, "", "/setup/");
    router.sync();
    const server = start({ "GET /api/setup": reply(401, { error: "sign in required" }) });
    expect(await screen.findByRole("heading", { level: 1, name: "Set up Darkroom" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
    expect(server.calls.map((c) => c.key)).toEqual(["GET /api/setup"]);
  });
});
