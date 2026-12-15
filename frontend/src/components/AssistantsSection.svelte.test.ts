// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Assistants } from "$lib/api-types";
import { reply, serve } from "../test/server";
import AssistantsSection from "./AssistantsSection.svelte";

afterEach(() => vi.unstubAllGlobals());

const connected: Assistants = {
  url: "https://darkroom.example/mcp",
  reason: null,
  connections: [{ id: 7, client: "Claude", who: "jo@example.com", created: 1, last_used: null }],
};

function show(routes: Record<string, unknown>) {
  const server = serve(routes);
  vi.stubGlobal("fetch", server.mock);
  render(AssistantsSection, { acting: { on: false, busy: false, saved: false, error: "", turn: () => undefined } });
  return server;
}

describe("the Assistants section", () => {
  it("shows the connector address and each connection", async () => {
    show({ "GET /api/assistants": connected });
    const section = await screen.findByRole("region", { name: "Assistants" });
    expect(await within(section).findByText("https://darkroom.example/mcp")).toBeInTheDocument();
    expect(within(section).getByText("Claude")).toBeInTheDocument();
    expect(within(section).getByText(/Approved by jo@example.com/)).toBeInTheDocument();
  });

  it("says why assistants can't connect, and that none is connected", async () => {
    show({ "GET /api/assistants": { url: null, reason: "Set Darkroom's public address.", connections: [] } });
    expect(await screen.findByText("Set Darkroom's public address.")).toBeInTheDocument();
    expect(screen.getByText("No assistant is connected.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy address" })).toBeNull();
  });

  it("disconnects after a confirm and lists what is left", async () => {
    let listed = connected;
    const server = show({
      "GET /api/assistants": () => listed,
      "DELETE /api/assistants/7": () => {
        listed = { ...connected, connections: [] };
        return { ok: true };
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect: Claude" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Claude will no longer be able to read/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(screen.getByText("No assistant is connected.")).toBeInTheDocument());
    expect(server.sent("DELETE /api/assistants/7")).toHaveLength(1);
  });

  it("offers a retry when the connections cannot be loaded", async () => {
    show({ "GET /api/assistants": reply(500, { error: "boom" }) });
    expect(await screen.findByRole("button", { name: /try again/i })).toBeInTheDocument();
  });
});
