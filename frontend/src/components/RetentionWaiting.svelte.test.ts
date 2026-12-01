// @vitest-environment jsdom
import { render, screen, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Retention } from "$lib/api-types";
import { LOAD_FAILED, NOTHING_WAITING, WORDING } from "$lib/retention";
import { reply, serve } from "../test/server";
import RetentionWaiting from "./RetentionWaiting.svelte";

afterEach(() => vi.unstubAllGlobals());

const WHEN = Date.UTC(2026, 10, 27, 12) / 1000;
const waiting: Retention = {
  totals: [
    { reason: "receipt_not_committed", count: 3 },
    { reason: "keeper_not_managed", count: 1 },
    { reason: "release_pending", count: 2 },
    { reason: "held_copy_needed", count: 4 },
  ],
  exports: [
    { id: 7, created_at: WHEN, reasons: [{ reason: "receipt_not_committed", count: 3 }, { reason: "keeper_not_managed", count: 1 }] },
    { id: 9, created_at: null, reasons: [{ reason: "release_pending", count: 2 }, { reason: "held_copy_needed", count: 4 }] },
  ],
};

function show(handler: Parameters<typeof serve>[0]["GET /api/retention"]) {
  const server = serve({ "GET /api/retention": handler });
  vi.stubGlobal("fetch", server.mock);
  render(RetentionWaiting);
  return server;
}

describe("the files waiting to be freed", () => {
  it("says it is loading, then lists each export with a plain reason and its count", async () => {
    show(waiting);
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    const section = await screen.findByRole("region", { name: "Files waiting to be freed" });
    expect(await within(section).findByText("6 files waiting in 2 exports.")).toBeInTheDocument();
    const first = within(section).getByRole("article", { name: "Export of 27 Nov 2026" });
    expect(within(first).getByText("Waiting for Immich")).toBeInTheDocument();
    expect(within(first).getByText("3 files")).toBeInTheDocument();
    expect(within(first).getByText(WORDING.receipt_not_committed.line)).toBeInTheDocument();
    expect(within(first).getByText("Not safe in Immich")).toBeInTheDocument();
    expect(within(first).getByText("1 file")).toBeInTheDocument();
    const second = within(section).getByRole("article", { name: "Export" });
    expect(within(second).getByText("Ready to free")).toBeInTheDocument();
    expect(within(second).getByText("4 photos")).toBeInTheDocument();
    expect(within(second).getByText(WORDING.held_copy_needed.line)).toBeInTheDocument();
  });

  it("is read-only: it offers no button and sends only a GET", async () => {
    const server = show(waiting);
    await screen.findByText("Waiting for Immich");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(server.calls.map((call) => call.key)).toEqual(["GET /api/retention"]);
  });

  it("says nothing is waiting when no export has files left", async () => {
    show({ totals: [], exports: [] });
    expect(await screen.findByText(NOTHING_WAITING)).toBeInTheDocument();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
  });

  it("shows a failed load with Try again, and the list once it works", async () => {
    let tries = 0;
    show(() => (++tries === 1 ? reply(500, { error: "" }) : waiting));
    const failed = await screen.findByRole("alert");
    expect(failed).toHaveTextContent(`${LOAD_FAILED} (500)`);
    await userEvent.click(within(failed).getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("6 files waiting in 2 exports.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows the server's words when no person matches the sign-in, and keeps no old list on screen", async () => {
    const words = "Darkroom does not know which person you are: your sign-in email must match a person's email on the People page.";
    show(reply(409, { error: words }));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.queryByText("Waiting for Immich")).not.toBeInTheDocument();
  });

  it("gives every reason the server can send a label and a sentence", () => {
    for (const [reason, wording] of Object.entries(WORDING)) {
      expect(wording.label, reason).not.toBe("");
      expect(wording.line, reason).toMatch(/\.$/);
      expect(wording.label + wording.line, reason).not.toMatch(/_/);
    }
  });
});
