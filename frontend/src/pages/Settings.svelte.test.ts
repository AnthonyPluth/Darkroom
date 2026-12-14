// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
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
  third_copy_removal: { on: false, default: false },
  third_copy_min_age_days: { value: 30, default: 30, least: 7, most: 3650 },
  third_copy_per_run: { value: 20, default: 20, least: 1, most: 200 },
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
  if (body.third_copy_removal !== undefined) after.third_copy_removal.on = body.third_copy_removal;
  if (body.assistants_act !== undefined) after.assistants_act.on = body.assistants_act;
  for (const name of ["third_copy_min_age_days", "third_copy_per_run", "import_stall_minutes", "pixel_folder_cap_gb"] as const) {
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
  it("shows each value with its bounds and default, and removal off", async () => {
    show();
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    const removal = await screen.findByRole("region", { name: "Third copies" });
    expect(within(removal).getByText("Removal off")).toBeInTheDocument();
    expect(within(removal).getByText("Off: Darkroom keeps its own copy of every photo.")).toBeInTheDocument();
    expect(within(removal).getByText("python run.py third-copies dry-run")).toBeInTheDocument();
    expect(within(removal).getByLabelText("Minimum age, in days")).toHaveValue(30);
    expect(within(removal).getByText("from 7 to 3650; the default is 30")).toBeInTheDocument();
    expect(within(removal).getByLabelText("Most files removed a day")).toHaveValue(20);
    expect(screen.getByLabelText("Minutes before an import counts as stalled")).toHaveValue(30);
    expect(screen.getByLabelText("Pixel folder limit, in GB")).toHaveValue(50);
    expect(screen.getByText("at least 1; the default is 50")).toBeInTheDocument();
    const alerts = screen.getByRole("region", { name: "Alerts" });
    const items = within(alerts).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("Syncthing not answering");
    expect(items[0]).toHaveTextContent("On");
    expect(items[1]).toHaveTextContent("Pixel folder held");
    expect(items[1]).toHaveTextContent("Off");
  });

  it("turns removal on only after a confirm that says what goes and points at the dry run", async () => {
    const server = show();
    await userEvent.click(await screen.findByRole("button", { name: "Turn removal on…" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Turn on third-copy removal?");
    expect(dialog).toHaveTextContent("delete its own copy of a photo from a person's google-only/ and originals/immich/ folders when Immich and Google Photos both hold it, proved at least 30 days ago, and at most 20 files a day");
    expect(dialog).toHaveTextContent("Nothing in Immich, Google Photos, originals/legacy/ or on a phone is touched");
    expect(dialog).toHaveTextContent("python run.py third-copies dry-run");
    expect(server.sent("POST /api/settings")).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn removal on" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ third_copy_removal: true }]);
    expect(screen.getByText("Removal on")).toBeInTheDocument();
  });

  it("sends nothing when the confirm is cancelled", async () => {
    const server = show();
    await userEvent.click(await screen.findByRole("button", { name: "Turn removal on…" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(server.sent("POST /api/settings")).toHaveLength(0);
    expect(screen.getByText("Removal off")).toBeInTheDocument();
  });

  it("turns removal off in one tap", async () => {
    const server = show({ "GET /api/settings": { ...view, third_copy_removal: { on: true, default: false } } });
    await userEvent.click(await screen.findByRole("button", { name: "Turn removal off" }));
    await screen.findByText("Removal off");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ third_copy_removal: false }]);
  });

  it("saves the removal limits together and says so", async () => {
    const server = show();
    const age = await screen.findByLabelText("Minimum age, in days");
    await userEvent.clear(age);
    await userEvent.type(age, "45");
    await userEvent.click(screen.getByRole("button", { name: "Save limits" }));
    const removal = screen.getByRole("region", { name: "Third copies" });
    expect(await within(removal).findByRole("status")).toHaveTextContent("Saved.");
    expect(server.sent("POST /api/settings").map((c) => c.body)).toEqual([{ third_copy_min_age_days: 45, third_copy_per_run: 20 }]);
  });

  it("refuses a value out of range before sending it", async () => {
    const server = show();
    const cap = await screen.findByLabelText("Most files removed a day");
    await userEvent.clear(cap);
    await userEvent.type(cap, "500");
    const form = cap.closest("form");
    if (form === null) throw new Error("no form");
    form.noValidate = true;
    await userEvent.click(screen.getByRole("button", { name: "Save limits" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Most files removed a day must be a whole number from 1 to 200.");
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
