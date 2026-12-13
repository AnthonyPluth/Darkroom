// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LogLine, Logs as LogsReply } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { reply, serve } from "../test/server";
import Logs from "./Logs.svelte";

beforeEach(() => {
  history.replaceState(null, "", "/logs");
  router.sync();
});
afterEach(() => vi.unstubAllGlobals());

const tended: LogLine = { time: 1765620000, process: "app", event: "pixel folders tended", fields: { placed: 2, deferred: 0 } };
const swept: LogLine = { time: 1765610000, process: "app", event: "pixel backlog swept", fields: { person: 1, queued: 3 } };
const reconciled: LogLine = { time: 1765600000, process: "app", event: "syncthing reconciled", fields: { corrected: 0, approved: 1 } };
const traceback: LogLine = { time: 1765590000, process: "jobs", event: "traceback", fields: { text: "Traceback (most recent call last):\n  File \"x.py\"\nbuiltins.RuntimeError: [removed]" } };
const started: LogLine = { time: 1765500000, process: "app", event: "darkroom started", fields: {} };

function matching(url: string): LogLine[] {
  const q = new URL(url, "http://x").searchParams.get("q")?.toLowerCase() ?? "";
  return [tended, swept, reconciled, traceback, started].filter((line) => `${line.process} ${line.event} ${Object.entries(line.fields).map(([n, v]) => `${n}=${v}`).join(" ")}`.toLowerCase().includes(q));
}

function show(handler: unknown) {
  const server = serve({ "GET /api/logs": handler });
  vi.stubGlobal("fetch", server.mock);
  render(Logs);
  return server;
}

const rows = async () => within(await screen.findByRole("list", { name: "Log lines, newest first" })).getAllByRole("listitem");

describe("the Logs page", () => {
  it("shows the lines newest first with time, process, event and fields", async () => {
    const server = show((_: unknown, url: string): LogsReply => ({ lines: matching(url), older: null }));
    expect(screen.getByRole("heading", { level: 1, name: "Logs" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    const items = await rows();
    expect(items).toHaveLength(5);
    expect(items[0]).toHaveTextContent("pixel folders tended");
    expect(items[0]).toHaveTextContent("app");
    expect(within(items[0]).getByText("placed")).toBeInTheDocument();
    expect(within(items[0]).getByText("2")).toBeInTheDocument();
    expect(items[0].querySelector("time")).toHaveAttribute("datetime", new Date(1765620000 * 1000).toISOString());
    expect(items[3]).toHaveTextContent("jobs");
    expect(within(items[3]).getByText(/builtins\.RuntimeError: \[removed\]/)).toBeInTheDocument();
    expect(server.calls[0].key).toBe("GET /api/logs?limit=100");
    expect(screen.queryByRole("button", { name: "Load older lines" })).not.toBeInTheDocument();
  });

  it("narrows to the lines that contain what is typed in the filter", async () => {
    const server = show((_: unknown, url: string): LogsReply => ({ lines: matching(url), older: null }));
    await rows();
    await userEvent.type(screen.getByLabelText("Filter"), "pixel");
    await waitFor(() => expect(server.calls.at(-1)?.key).toBe("GET /api/logs?limit=100&q=pixel"));
    await waitFor(async () => expect(await rows()).toHaveLength(2));
    await userEvent.clear(screen.getByLabelText("Filter"));
    await userEvent.type(screen.getByLabelText("Filter"), "syncthing");
    await waitFor(async () => expect((await rows()).map((item) => item.textContent)).toEqual([expect.stringContaining("syncthing reconciled")]));
    await userEvent.clear(screen.getByLabelText("Filter"));
    await userEvent.type(screen.getByLabelText("Filter"), "nothing-like-this");
    expect(await screen.findByText("No lines contain “nothing-like-this”.")).toBeInTheDocument();
  });

  it("loads older lines below the ones shown, until there are none", async () => {
    const server = show((_: unknown, url: string): LogsReply => (url.includes("before=1765600000") ? { lines: [traceback, started], older: null } : { lines: [tended, swept, reconciled], older: 1765600000 }));
    expect(await rows()).toHaveLength(3);
    await userEvent.click(screen.getByRole("button", { name: "Load older lines" }));
    await waitFor(async () => expect(await rows()).toHaveLength(5));
    expect(server.calls.at(-1)?.key).toBe("GET /api/logs?limit=100&before=1765600000");
    expect(screen.queryByRole("button", { name: "Load older lines" })).not.toBeInTheDocument();
  });

  it("says when loading older lines fails and keeps the lines it has", async () => {
    show((_: unknown, url: string) => (url.includes("before=") ? reply(500, { error: "boom" }) : { lines: [tended], older: 1765620000 }));
    await rows();
    await userEvent.click(screen.getByRole("button", { name: "Load older lines" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    expect(await rows()).toHaveLength(1);
  });

  it("refreshes to the newest lines", async () => {
    let calls = 0;
    const server = show((): LogsReply => ({ lines: ++calls === 1 ? [swept] : [tended, swept], older: null }));
    expect(await rows()).toHaveLength(1);
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(async () => expect(await rows()).toHaveLength(2));
    expect(server.calls).toHaveLength(2);
  });

  it("says when nothing has been logged, and offers to try again when loading fails", async () => {
    let calls = 0;
    show(() => (++calls === 1 ? reply(500, { error: "Couldn't load the logs" }) : { lines: [], older: null }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the logs");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Nothing has been logged yet.")).toBeInTheDocument();
  });
  it("says the logs folder couldn't be read instead of saying nothing was logged", async () => {
    show(reply(500, { error: "Darkroom couldn't read its logs folder, so no lines can be shown. Check that the data folder's logs folder, and every file in it, is one Darkroom can read." }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Darkroom couldn't read its logs folder");
    expect(screen.queryByText("Nothing has been logged yet.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
