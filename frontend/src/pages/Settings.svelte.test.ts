// @vitest-environment jsdom
import { render, screen, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SettingsBody, SettingsView } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { reply, serve } from "../test/server";
import Settings from "./Settings.svelte";

beforeEach(() => {
  history.replaceState(null, "", "/settings");
  router.sync();
});
afterEach(() => vi.unstubAllGlobals());

const view: SettingsView = {
  import_stall_minutes: { value: 30, default: 30, least: 5, most: 1440 },
  pixel_folder_cap_gb: { value: 50, default: 50, least: 1, most: null },
  alerts: [
    { kind: "syncthing_down", title: "Syncthing not answering", on: true },
    { kind: "pixel_held", title: "Pixel folder held", on: false },
  ],
  assistants_act: { on: false, default: false },
};

function applied(body: SettingsBody): SettingsView {
  const after = structuredClone(view);
  if (body.assistants_act !== undefined) after.assistants_act.on = body.assistants_act;
  for (const name of ["import_stall_minutes", "pixel_folder_cap_gb"] as const) {
    const value = body[name];
    if (value !== undefined) after[name].value = value;
  }
  if (body.alerts_off !== undefined) after.alerts = after.alerts.map((alert) => ({ ...alert, on: !body.alerts_off?.includes(alert.kind) }));
  return after;
}

function show(routes: Record<string, unknown> = {}) {
  const server = serve({ "GET /api/settings": view, "GET /api/assistants": { url: null, reason: "Set Darkroom's public address.", connections: [] }, "POST /api/settings": (body: unknown) => applied(body as SettingsBody), ...routes });
  vi.stubGlobal("fetch", server.mock);
  render(Settings);
  return server;
}

describe("the Settings page", () => {
  it("shows each value with its bounds and default, and no third-copy switch", async () => {
    show();
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    expect(await screen.findByLabelText("Minutes before an import counts as stalled")).toHaveValue(30);
    expect(screen.getByText("from 5 to 1440; the default is 30")).toBeInTheDocument();
    expect(screen.getByLabelText("Pixel folder limit, in GB")).toHaveValue(50);
    expect(screen.getByText("at least 1; the default is 50")).toBeInTheDocument();
    expect(screen.getByText("Choose which alerts Darkroom sends, and set its limits.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Third copies" })).not.toBeInTheDocument();
    expect(screen.queryByText(/third-cop/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /removal/i })).not.toBeInTheDocument();
    const alerts = screen.getByRole("region", { name: "Alerts" });
    const items = within(alerts).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("Syncthing not answering");
    expect(items[0]).toHaveTextContent("On");
    expect(items[1]).toHaveTextContent("Pixel folder held");
    expect(items[1]).toHaveTextContent("Off");
  });

  it("saves the Pixel folder limit and says so", async () => {
    const server = show();
    const cap = await screen.findByLabelText("Pixel folder limit, in GB");
    await userEvent.clear(cap);
    await userEvent.type(cap, "70");
    const pixels = screen.getByRole("region", { name: "Pixels" });
    await userEvent.click(within(pixels).getByRole("button", { name: "Save" }));
    expect(await within(pixels).findByRole("status")).toHaveTextContent("Saved.");
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ pixel_folder_cap_gb: 70 }]);
  });

  it("refuses a value out of range before sending it", async () => {
    const server = show();
    const stall = await screen.findByLabelText("Minutes before an import counts as stalled");
    await userEvent.clear(stall);
    await userEvent.type(stall, "2000");
    const form = stall.closest("form");
    if (form === null) throw new Error("no form");
    form.noValidate = true;
    await userEvent.click(within(screen.getByRole("region", { name: "Imports" })).getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Minutes before an import counts as stalled must be a whole number from 5 to 1440.");
    expect(server.sent("POST /api/settings")).toHaveLength(0);
  });

  it("shows the server's refusal", async () => {
    show({ "POST /api/settings": reply(400, { error: "import_stall_minutes must be a whole number from 5 to 1440" }) });
    await userEvent.click(within(await screen.findByRole("region", { name: "Imports" })).getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("import_stall_minutes must be a whole number from 5 to 1440");
  });

  it("switches one alert off or on and sends the whole list of alerts that are off", async () => {
    const server = show();
    await userEvent.click(await screen.findByRole("button", { name: "Turn off: Syncthing not answering" }));
    await screen.findByRole("button", { name: "Turn on: Syncthing not answering" });
    await userEvent.click(screen.getByRole("button", { name: "Turn on: Pixel folder held" }));
    await screen.findByRole("button", { name: "Turn off: Pixel folder held" });
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ alerts_off: ["syncthing_down", "pixel_held"] }, { alerts_off: ["syncthing_down"] }]);
  });

  it("lets assistants run jobs, says what they can then do and never do, and turns it off again", async () => {
    const server = show();
    const section = await screen.findByRole("region", { name: "Assistants" });
    expect(within(section).getByText("Let assistants run jobs")).toBeInTheDocument();
    expect(within(section).getByText("Off")).toBeInTheDocument();
    expect(within(section).getByText(/Assistants can only read\. They can never leave a photo out of Immich, delete anything or change a setting\./)).toBeInTheDocument();
    await userEvent.click(within(section).getByRole("button", { name: "Turn on: Let assistants run jobs" }));
    await within(section).findByRole("button", { name: "Turn off: Let assistants run jobs" });
    expect(within(section).getByText("On")).toBeInTheDocument();
    expect(within(section).getByText(/can then start Run all now, Check exports now, the Immich check, the Immich reconcile and the Pixel tend/)).toBeInTheDocument();
    expect(within(section).getByRole("status")).toHaveTextContent("Saved.");
    await userEvent.click(within(section).getByRole("button", { name: "Turn off: Let assistants run jobs" }));
    await within(section).findByRole("button", { name: "Turn on: Let assistants run jobs" });
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ assistants_act: true }, { assistants_act: false }]);
  });

  it("shows why the assistants switch was not saved", async () => {
    show({ "POST /api/settings": reply(400, { error: "assistants_act must be true or false" }) });
    const section = await screen.findByRole("region", { name: "Assistants" });
    await userEvent.click(within(section).getByRole("button", { name: "Turn on: Let assistants run jobs" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent("assistants_act must be true or false");
  });

  it("offers a retry when the settings cannot be loaded", async () => {
    show({ "GET /api/settings": reply(500, { error: "boom" }) });
    expect(await screen.findByRole("button", { name: /try again/i })).toBeInTheDocument();
  });
});
