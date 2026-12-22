// @vitest-environment jsdom
import { fireEvent, render, screen, within } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { familyAccount, joAccount, queuedConnect, reply, serve, waitingConnect } from "../test/server";
import Browser from "./Browser.svelte";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  vi.setSystemTime(new Date(1_000_000));
});
afterEach(() => {
  for (const name of ["fullscreenEnabled", "fullscreenElement", "exitFullscreen"]) Reflect.deleteProperty(document, name);
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const VNC = "https://browser.example:6080/vnc.html?autoconnect=1";

function show(routes: Parameters<typeof serve>[0]) {
  const server = serve(routes);
  vi.stubGlobal("fetch", server.mock);
  render(Browser);
  return server;
}

const runningStatus = { ...queuedConnect, id: 3, kind: "status", status: "running", started: 991, heartbeat: 995 };
const signIn = "POST /api/accounts/11/sign-in";
const queued = { ...queuedConnect, id: 9, account_id: 11, created: 1_000 };

function world(state: { accounts?: unknown[]; jobs?: unknown[]; lastSeen?: number | null; vnc?: string | null; signIn?: unknown }) {
  return {
    "GET /api/browser/view": () => ({ vnc_url: state.vnc === undefined ? VNC : state.vnc, worker_last_seen: state.lastSeen === undefined ? 995 : state.lastSeen, on_screen_job: null }),
    "GET /api/accounts": () => ({ accounts: state.accounts ?? [joAccount, familyAccount] }),
    "GET /api/browser/jobs": () => ({ jobs: state.jobs ?? [] }),
    [signIn]: () => state.signIn,
  };
}

const press = async (name: string) => fireEvent.click(await screen.findByRole("button", { name }));
const panel = () => screen.findByRole("region", { name: "Remote browser view" });
const pass = async (seconds: number) => {
  await new Promise((resolve) => setTimeout(resolve, 10));
  vi.advanceTimersByTime(seconds * 1000);
};

describe("the Remote browser page", () => {
  it("embeds the viewer and shows the worker as connected when nothing needs a sign-in", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [joAccount] }, "GET /api/browser/jobs": { jobs: [runningStatus] } });
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    expect(await screen.findByText("Connected")).toBeInTheDocument();
    const frame = screen.getByTitle("Remote browser");
    expect(frame).toHaveAttribute("src", VNC);
    expect(frame).toHaveAttribute("allowfullscreen");
    const separate = screen.getByRole("link", { name: "Open in new tab" });
    expect(separate).toHaveAttribute("href", VNC);
    expect(separate).toHaveAttribute("target", "_blank");
    expect(separate).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.queryByRole("button", { name: "Full screen" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Remote browser view" })).getByText("browser.example:6080")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Sign-in task" })).not.toBeInTheDocument();
    expect(screen.getByText(/Tailscale/)).toBeInTheDocument();
  });

  it("expands the existing viewer and returns without reloading the browser session", async () => {
    Object.defineProperty(document, "fullscreenEnabled", { configurable: true, value: true });
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [runningStatus] } });
    const button = await screen.findByRole("button", { name: "Full screen" });
    const viewer = screen.getByRole("region", { name: "Remote browser view" });
    const frame = screen.getByTitle("Remote browser");
    const change = (element: HTMLElement | null) => {
      Object.defineProperty(document, "fullscreenElement", { configurable: true, value: element });
      document.dispatchEvent(new Event("fullscreenchange"));
    };
    const request = vi.fn(async () => change(viewer));
    const exit = vi.fn(async () => change(null));
    Object.defineProperty(viewer, "requestFullscreen", { configurable: true, value: request });
    Object.defineProperty(document, "exitFullscreen", { configurable: true, value: exit });
    await fireEvent.click(button);
    expect(request).toHaveBeenCalledOnce();
    const leave = await screen.findByRole("button", { name: "Exit full screen" });
    expect(leave).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTitle("Remote browser")).toBe(frame);
    await fireEvent.click(leave);
    expect(exit).toHaveBeenCalledOnce();
    expect(await screen.findByRole("button", { name: "Full screen" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByTitle("Remote browser")).toBe(frame);
  });

  it("handles browser fullscreen rejection with a usable new-tab fallback", async () => {
    Object.defineProperty(document, "fullscreenEnabled", { configurable: true, value: true });
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [runningStatus] } });
    const button = await screen.findByRole("button", { name: "Full screen" });
    const viewer = screen.getByRole("region", { name: "Remote browser view" });
    Object.defineProperty(viewer, "requestFullscreen", { configurable: true, value: vi.fn().mockRejectedValue(new Error("denied")) });
    await fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("Use Open in new tab");
    expect(screen.getByRole("link", { name: "Open in new tab" })).toHaveAttribute("href", VNC);
    expect(screen.getByTitle("Remote browser")).toHaveAttribute("src", VNC);
  });

  it("says where to save the right password when Google didn't accept the saved one, and not for a wrong account", async () => {
    const refused = { ...familyAccount, google_password: "refused" };
    const joSaved = { ...joAccount, google_password: "refused" };
    show(world({ accounts: [refused, joSaved], jobs: [{ ...waitingConnect, message: "verify" }, { ...waitingConnect, id: 7, account_id: 10, message: "wrong_account" }] }));
    const [first, second] = await screen.findAllByRole("region", { name: "Sign-in task" });
    const told = [first, second].filter((task) => within(task).queryByText(/Google didn't accept the saved password/));
    expect(told).toHaveLength(1);
    expect(told[0]).toHaveTextContent("Sign in to family.photos@example.com");
    expect(within(told[0]).getByRole("link", { name: "People page" })).toHaveAttribute("href", "/people");
  });

  it("shows no sign-in task for a signed-out account while no job is waiting for it", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [joAccount, familyAccount] }, "GET /api/browser/jobs": { jobs: [] } });
    await screen.findByText("Connected");
    expect(screen.queryByRole("region", { name: "Sign-in task" })).not.toBeInTheDocument();
  });

  it("with two accounts waiting, names the account whose window is on screen and tells the other it is next", async () => {
    const joWaiting = { ...waitingConnect, id: 7, account_id: 10, message: "verify" };
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995, on_screen_job: 6 }, "GET /api/accounts": { accounts: [joAccount, familyAccount] }, "GET /api/browser/jobs": { jobs: [waitingConnect, joWaiting] } });
    const tasks = await screen.findAllByRole("region", { name: "Sign-in task" });
    expect(tasks).toHaveLength(2);
    const [jo, family] = tasks;
    expect(within(family).getByText(/The window below is family\.photos@example\.com's\./)).toBeInTheDocument();
    expect(within(family).getByText(/Sign in in the window below as you normally would/)).toBeInTheDocument();
    expect(within(jo).getByText("Waiting for the window below, which shows family.photos@example.com now. Its window comes up once that sign-in is done.")).toBeInTheDocument();
    expect(within(jo).queryByText(/Sign in in the window below/)).not.toBeInTheDocument();
  });

  it("with three accounts waiting, every account not on screen waits for the window and none is called next", async () => {
    const third = { ...joAccount, id: 12, email: "sam.photos@example.com" };
    const joWaiting = { ...waitingConnect, id: 7, account_id: 10 };
    const samWaiting = { ...waitingConnect, id: 8, account_id: 12, kind: "download" };
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995, on_screen_job: 6 }, "GET /api/accounts": { accounts: [joAccount, familyAccount, third] }, "GET /api/browser/jobs": { jobs: [waitingConnect, joWaiting, samWaiting] } });
    const tasks = await screen.findAllByRole("region", { name: "Sign-in task" });
    expect(tasks).toHaveLength(3);
    const [jo, family, sam] = tasks;
    expect(within(family).getByText(/The window below is family\.photos@example\.com's\./)).toBeInTheDocument();
    for (const waiting of [jo, sam]) {
      expect(within(waiting).getByText("Waiting for the window below, which shows family.photos@example.com now. Its window comes up once that sign-in is done.")).toBeInTheDocument();
      expect(within(waiting).queryByText(/Sign in in the window below/)).not.toBeInTheDocument();
    }
    expect(screen.queryByText(/next after/)).not.toBeInTheDocument();
  });

  it("with two accounts waiting and no window known to be on screen, keeps the plain sign-in task for each", async () => {
    const joWaiting = { ...waitingConnect, id: 7, account_id: 10 };
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995, on_screen_job: null }, "GET /api/accounts": { accounts: [joAccount, familyAccount] }, "GET /api/browser/jobs": { jobs: [waitingConnect, joWaiting] } });
    const tasks = await screen.findAllByRole("region", { name: "Sign-in task" });
    for (const task of tasks) expect(within(task).getByText(/Sign in in the window below as you normally would/)).toBeInTheDocument();
    expect(screen.queryByText(/is next after/)).not.toBeInTheDocument();
  });

  it("with one account waiting, the task reads as before even when its window is known to be on screen", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995, on_screen_job: 6 }, "GET /api/accounts": { accounts: [joAccount, familyAccount] }, "GET /api/browser/jobs": { jobs: [waitingConnect] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).queryByText(/The window below is/)).not.toBeInTheDocument();
    expect(within(task).getByText(/Sign in in the window below as you normally would/)).toBeInTheDocument();
  });

  it("shows the sign-in task for an account with a job waiting for a sign-in", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [joAccount, familyAccount] }, "GET /api/browser/jobs": { jobs: [waitingConnect] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).getByText("Sign-in needed")).toBeInTheDocument();
    expect(within(task).getByText("Sign in to family.photos@example.com")).toBeInTheDocument();
    expect(within(task).getByText(/This account needs a Google sign-in\./)).toBeInTheDocument();
    expect(within(task).getByText(/Darkroom confirms the account within a few seconds and keeps the session\. It then checks this account's exports and carries on with any download that was waiting\./)).toBeInTheDocument();
    expect(within(task).queryByText(/use Create schedule/)).not.toBeInTheDocument();
    expect(within(task).queryByRole("button")).not.toBeInTheDocument();
  });

  it("sends an account with no schedule yet to Exports to set one up", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [{ ...familyAccount, schedule_created: null, schedule_end: null }] }, "GET /api/browser/jobs": { jobs: [waitingConnect] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).getByText(/After Connect finishes, use Create schedule on the Exports page/)).toBeInTheDocument();
  });

  it("says an interrupted export job will resume after sign-in", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [familyAccount] }, "GET /api/browser/jobs": { jobs: [{ ...waitingConnect, kind: "download" }] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).getByText(/The waiting browser job then carries on/)).toBeInTheDocument();
    expect(within(task).queryByText(/After Connect finishes/)).not.toBeInTheDocument();
  });

  it("marks keyboard focus inside the embedded browser and clears it on leaving", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [runningStatus] } });
    await screen.findByText("Connected");
    const frame = screen.getByTitle("Remote browser");
    frame.focus();
    await fireEvent(window, new Event("blur"));
    await vi.waitFor(() => expect(frame).toHaveClass("viewer-focused"));
    screen.getByRole("link", { name: "Open in new tab" }).focus();
    await fireEvent(window, new Event("focus"));
    await vi.waitFor(() => expect(frame).not.toHaveClass("viewer-focused"));
  });

  it("says Google asked to verify when the waiting job is a verification", async () => {
    const verify = { ...waitingConnect, account_id: 10, message: "verify" };
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [joAccount] }, "GET /api/browser/jobs": { jobs: [verify] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).getByText(/Google asked to verify this account\./)).toBeInTheDocument();
  });

  it("asks for a switch of account when the browser is signed in to the wrong one", async () => {
    const wrong = { ...waitingConnect, account_id: 10, message: "wrong_account" };
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [joAccount] }, "GET /api/browser/jobs": { jobs: [wrong] } });
    const task = await screen.findByRole("region", { name: "Sign-in task" });
    expect(within(task).getByText("Wrong account")).toBeInTheDocument();
    expect(within(task).getByText("Switch to jo.photos@example.com")).toBeInTheDocument();
    expect(within(task).getByText(/signed in to a different Google account/)).toBeInTheDocument();
  });

  it("says so when no viewer address is configured", async () => {
    show({ "GET /api/browser/view": { vnc_url: null, worker_last_seen: null }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [] } });
    expect(await screen.findByText("The remote browser is not set up")).toBeInTheDocument();
    expect(screen.getByText(/Set DARKROOM_PUBLIC_URL to the address Darkroom is opened at/)).toBeInTheDocument();
    expect(screen.queryByText(/VNC_URL/)).not.toBeInTheDocument();
    expect(screen.getByText("Worker not seen yet")).toBeInTheDocument();
    expect(screen.queryByTitle("Remote browser")).not.toBeInTheDocument();
  });

  it("flags a worker that stopped responding", async () => {
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 800 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [] } });
    expect(await screen.findByText("Worker not responding")).toBeInTheDocument();
  });

  it("offers a retry when loading fails", async () => {
    show({ "GET /api/browser/view": reply(500, { error: "database is locked" }), "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [] } });
    expect(await screen.findByRole("alert")).toHaveTextContent("database is locked");
    expect(screen.getByRole("heading", { name: "Remote browser" })).toBeInTheDocument();
  });

  it("reloads every ten seconds", async () => {
    const server = show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [] } });
    await screen.findByText("Connected");
    vi.advanceTimersByTime(10_000);
    await vi.waitFor(() => expect(server.sent("GET /api/browser/view")).toHaveLength(2));
  });
});

describe("the Remote browser page while no window is open", () => {
  afterEach(() => history.replaceState(null, "", "/"));

  it("says it is closed, with a way to sign in for each account that needs it, instead of an empty display", async () => {
    const third = { ...familyAccount, id: 12, email: "sam.photos@example.com" };
    show(world({ accounts: [joAccount, familyAccount, third] }));
    expect(within(await panel()).getByRole("status")).toHaveTextContent("The remote browser is closed Press Sign in above and Google's sign-in opens here.");
    expect(screen.queryByTitle("Remote browser")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open in new tab" })).not.toBeInTheDocument();
    const needed = screen.getAllByRole("region", { name: "Sign-in needed" });
    expect(needed.map((card) => within(card).getByRole("button").getAttribute("aria-label"))).toEqual(["Sign in to family.photos@example.com", "Sign in to sam.photos@example.com"]);
  });

  it("says when it opens once nothing needs a sign-in", async () => {
    show(world({ accounts: [joAccount], jobs: [{ ...queuedConnect, kind: "status" }] }));
    expect(within(await panel()).getByRole("status")).toHaveTextContent("The remote browser is closed It opens here when Google needs a sign-in. Nothing needs one now.");
    expect(screen.queryByTitle("Remote browser")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Sign-in needed" })).not.toBeInTheDocument();
  });

  it("opens the sign-in from its card: it says so at once, looks every second and a half, then shows the window and slows down again", async () => {
    const state: Parameters<typeof world>[0] = { signIn: reply(201, { job: queued }) };
    const server = show(world(state));
    const views = () => server.sent("GET /api/browser/view").length;
    await press("Sign in to family.photos@example.com");
    expect(within(await panel()).getByRole("status")).toHaveTextContent("Opening Google's sign-in for family.photos@example.com… It shows here in a few seconds.");
    expect(await panel()).toHaveFocus();
    expect(server.sent(signIn)).toHaveLength(1);
    expect(screen.queryByRole("region", { name: "Sign-in needed" })).not.toBeInTheDocument();
    state.jobs = [queued];
    await vi.waitFor(() => expect(views()).toBe(2));
    await pass(1.5);
    await vi.waitFor(() => expect(views()).toBe(3));
    state.jobs = [{ ...queued, status: "running" }];
    await pass(1.5);
    await vi.waitFor(() => expect(views()).toBe(4));
    expect(within(await panel()).getByRole("status")).toHaveTextContent("Opening Google's sign-in");
    expect(screen.queryByTitle("Remote browser")).not.toBeInTheDocument();
    state.jobs = [{ ...queued, status: "waiting_for_user", message: "sign_in" }];
    await pass(1.5);
    const frame = await screen.findByTitle("Remote browser");
    expect(screen.getByRole("region", { name: "Sign-in task" })).toHaveTextContent("Sign in to family.photos@example.com");
    const before = views();
    await pass(3);
    expect(views()).toBe(before);
    await pass(7);
    await vi.waitFor(() => expect(views()).toBeGreaterThan(before));
    expect(screen.getByTitle("Remote browser")).toBe(frame);
  });

  it("shows the window as soon as the browser is open, keeps looking quickly until it waits, and offers no second sign-in", async () => {
    const open = { ...queued, status: "running", started: 1_000, heartbeat: 1_000, browser_opened: 1_001 };
    const joNeeds = { ...joAccount, session_state: "needs_sign_in" };
    const state: Parameters<typeof world>[0] = { accounts: [joNeeds, familyAccount], jobs: [open, { ...queuedConnect, id: 12, created: 1_000 }] };
    const server = show(world(state));
    const views = () => server.sent("GET /api/browser/view").length;
    const frame = await screen.findByTitle("Remote browser");
    expect(screen.getByText("Opening Google's sign-in for family.photos@example.com…")).toBeInTheDocument();
    expect(screen.getByText("Opening Google's sign-in for jo.photos@example.com…")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Sign-in needed" })).not.toBeInTheDocument();
    expect(screen.queryByText(/The window below is/)).not.toBeInTheDocument();
    await pass(1.5);
    await vi.waitFor(() => expect(views()).toBe(2));
    state.jobs = [{ ...open, status: "waiting_for_user", message: "verify" }];
    await pass(1.5);
    expect(await screen.findByRole("region", { name: "Sign-in task" })).toHaveTextContent("Sign in to family.photos@example.com");
    expect(screen.getByTitle("Remote browser")).toBe(frame);
  });

  it("starts the sign-in it was sent for as soon as it opens, and once", async () => {
    history.replaceState(null, "", "/browser?sign_in=11");
    const server = show(world({ jobs: [queued], signIn: reply(201, { job: queued }) }));
    expect(server.sent(signIn)).toHaveLength(1);
    expect(within(await panel()).getByRole("status")).toHaveTextContent("Opening Google's sign-in for family.photos@example.com…");
    await pass(10);
    await vi.waitFor(() => expect(server.sent("GET /api/browser/view").length).toBeGreaterThan(2));
    expect(server.sent(signIn)).toHaveLength(1);
  });

  it("starts nothing for an address that names no account", async () => {
    history.replaceState(null, "", "/browser?sign_in=me");
    const server = show(world({}));
    await panel();
    expect(server.calls.filter((call) => call.key.startsWith("POST"))).toEqual([]);
  });

  it("says plainly that an old link has nothing to do", async () => {
    history.replaceState(null, "", "/browser?sign_in=11");
    show(world({ accounts: [{ ...familyAccount, session_state: "ok" }], signIn: { job: null } }));
    expect(await screen.findByText("family.photos@example.com doesn't need a sign-in. There is nothing to do here.")).toBeInTheDocument();
    expect(await panel()).toHaveTextContent("The remote browser is closed");
  });

  it("says so when the link's account is gone", async () => {
    history.replaceState(null, "", "/browser?sign_in=11");
    show(world({ accounts: [joAccount], signIn: reply(404, { error: "no such Google account" }) }));
    expect(await screen.findByText(/This link is for a Google account that isn't in Darkroom any more/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it("says what went wrong when the sign-in can't be started, and tries again", async () => {
    const state: Parameters<typeof world>[0] = { signIn: reply(503, { error: "Darkroom is busy with another change; try again in a moment" }) };
    const server = show(world(state));
    await press("Sign in to family.photos@example.com");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Google's sign-in for family.photos@example.com didn't open");
    expect(alert).toHaveTextContent("Darkroom is busy with another change; try again in a moment.");
    expect(screen.queryByRole("region", { name: "Sign-in needed" })).not.toBeInTheDocument();
    state.signIn = reply(201, { job: queued });
    state.jobs = [queued];
    await press("Try again");
    expect(await screen.findByText(/Opening Google's sign-in for family/)).toBeInTheDocument();
    expect(server.sent(signIn)).toHaveLength(2);
  });

  it("says what went wrong when the browser stops while opening it, and tries again with a new job", async () => {
    const state: Parameters<typeof world>[0] = { jobs: [queued], signIn: { job: queued } };
    const server = show(world(state));
    history.replaceState(null, "", "/");
    expect(await screen.findByText(/Opening Google's sign-in for family/)).toBeInTheDocument();
    expect(server.sent(signIn)).toHaveLength(0);
    state.jobs = [{ ...queued, status: "failed", message: "the worker stopped reporting" }];
    await pass(1.5);
    await press("Sign in to family.photos@example.com");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The browser stopped before the sign-in was done (the worker stopped reporting).");
    const again = { ...queued, id: 10 };
    state.signIn = reply(201, { job: again });
    state.jobs = [again, ...state.jobs];
    await press("Try again");
    expect(await screen.findByText(/Opening Google's sign-in for family/)).toBeInTheDocument();
    expect(server.sent(signIn)).toHaveLength(2);
  });

  it("says the sign-in takes longer than usual rather than leaving Opening up as it was", async () => {
    show(world({ jobs: [{ ...queued, created: 975 }], signIn: { job: queued } }));
    expect(await panel()).toHaveTextContent("This is taking longer than usual.");
  });

  it("says the browser isn't responding instead of opening for ever", async () => {
    const state: Parameters<typeof world>[0] = { jobs: [queued], lastSeen: 800 };
    show(world(state));
    expect(await panel()).toHaveTextContent("The remote browser isn't responding Darkroom last heard from it 3 minutes ago. Google's sign-in for family.photos@example.com opens here once it's back.");
    expect(screen.queryByText(/^Opening/)).not.toBeInTheDocument();
    state.lastSeen = null;
    await pass(10);
    expect(await screen.findByText(/Darkroom hasn't heard from it yet\./)).toBeInTheDocument();
  });

  it("keeps another account's window up while a second sign-in opens, and names the second", async () => {
    const joNeeds = { ...joAccount, session_state: "needs_sign_in" };
    const state: Parameters<typeof world>[0] & Record<string, unknown> = { accounts: [joNeeds, familyAccount], jobs: [waitingConnect] };
    const joQueued = { ...queuedConnect, id: 12, created: 1000 };
    show({ ...world(state), "POST /api/accounts/10/sign-in": reply(201, { job: joQueued }) });
    const frame = await screen.findByTitle("Remote browser");
    state.jobs = [joQueued, waitingConnect];
    await press("Sign in to jo.photos@example.com");
    expect(await screen.findByText("Opening Google's sign-in for jo.photos@example.com…")).toBeInTheDocument();
    expect(screen.getByTitle("Remote browser")).toBe(frame);
    state.jobs = [{ ...joQueued, status: "failed", message: "TimeoutError: the page took too long" }, waitingConnect];
    await pass(1.5);
    expect(await screen.findByRole("alert")).toHaveTextContent("The browser stopped before the sign-in was done, the page took too long.");
    expect(screen.getByTitle("Remote browser")).toBe(frame);
  });

  it("says the account is signed in once it is, with the window of the check that follows", async () => {
    history.replaceState(null, "", "/browser?sign_in=11");
    show(world({ accounts: [{ ...familyAccount, session_state: "ok" }], jobs: [{ ...runningStatus, account_id: 11 }, { ...queued, status: "done" }], signIn: { job: queued } }));
    expect(await screen.findByText("family.photos@example.com is signed in. Darkroom is checking its exports now.")).toBeInTheDocument();
    expect(screen.getByTitle("Remote browser")).toBeInTheDocument();
  });

  it("offers no sign-in where the viewer is not set up", async () => {
    show(world({ vnc: null }));
    expect(await panel()).toHaveTextContent("The remote browser is not set up");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("the Remote browser page opened from setup", () => {
  afterEach(() => history.replaceState(null, "", "/"));

  it("shows a way back to setup only when opened from it", async () => {
    const routes = { "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [familyAccount] }, "GET /api/browser/jobs": { jobs: [] } };
    history.replaceState(null, "", "/browser?from=setup");
    show(routes);
    expect(screen.getByRole("link", { name: "Back to setup" })).toHaveAttribute("href", "/setup");
    expect(await screen.findByText("Connected")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to setup" })).toBeInTheDocument();
  });

  it("has no way back to setup otherwise", async () => {
    history.replaceState(null, "", "/browser");
    show({ "GET /api/browser/view": { vnc_url: VNC, worker_last_seen: 995 }, "GET /api/accounts": { accounts: [] }, "GET /api/browser/jobs": { jobs: [] } });
    expect(await screen.findByText("Connected")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Back to setup" })).not.toBeInTheDocument();
  });
});
