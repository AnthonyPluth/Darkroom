// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PairedPixel, PixelView, WaitingDevice } from "$lib/api-types";
import { reply, serve, shared } from "../test/server";
import PixelPairing from "./PixelPairing.svelte";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const OWN = "DRKROOM-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG";
const PHONE: WaitingDevice = { device_id: "PIXELNA-MADEUP2-EXAMPLE-ONLYAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE", name: "Pixel 8" };
const OTHER: WaitingDevice = { device_id: "NOTTHIS-MADEUP3-EXAMPLE-ONLYZZZ-YYYYYYY-XXXXXXX-WWWWWWW-VVVVVVV", name: "Pixel" };
const paired: PixelView = { ...shared, syncthing_device_id: PHONE.device_id };

function mount(routes: Parameters<typeof serve>[0], pixel: PixelView = shared) {
  const server = serve({ "GET /api/pairing/device": { device_id: OWN }, ...routes });
  vi.stubGlobal("fetch", server.mock);
  const onpaired = vi.fn();
  const onlater = vi.fn();
  const view = render(PixelPairing, { pixel, onpaired, onlater });
  return { server, onpaired, onlater, view };
}

const waiting = () => screen.getByRole("status");
const WAITING = "/api/pairing/waiting?pixel=21";
const READ = `GET ${WAITING}`;

describe("waiting for the Pixel", () => {
  it("shows Darkroom's code and ID, then says it is waiting while nobody has connected", async () => {
    const { server, onlater } = mount({ "GET /api/pairing/waiting": { devices: [] } });
    expect(await screen.findByRole("img", { name: "QR code of Darkroom's device ID" })).toHaveAttribute("data-modules", "37");
    expect(screen.getByText("DRKROOM-AAAAAAA-BBBBBBB-CCCCCCC")).toBeInTheDocument();
    expect(screen.getByText("DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "1. Scan Darkroom's code" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "2. Approve the Pixel" })).toBeInTheDocument();
    await waitFor(() => expect(waiting()).toHaveTextContent("Waiting for Pixel 8 to connect. Darkroom checks again every few seconds."));
    expect(screen.queryByRole("button", { name: /^This is/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Check now" }));
    await waitFor(() => expect(server.sent(READ)).toHaveLength(2));
    await userEvent.click(screen.getByRole("button", { name: "Pair later" }));
    expect(onlater).toHaveBeenCalledOnce();
  });

  it("lists one waiting device with its name, its ID on two lines and a button for this Pixel", async () => {
    mount({ "GET /api/pairing/waiting": { devices: [PHONE] } });
    const list = await screen.findByRole("status");
    await waitFor(() => expect(within(list).getByRole("button", { name: "This is Pixel 8" })).toBeInTheDocument());
    expect(within(list).getByText("PIXELNA-MADEUP2-EXAMPLE-ONLYAAA")).toBeInTheDocument();
    expect(within(list).getByText("BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE")).toBeInTheDocument();
    expect(within(list).getByText("Check that this matches the device ID the Syncthing app shows for Pixel 8 itself.")).toBeInTheDocument();
    expect(within(list).queryByText(/More than one device/)).not.toBeInTheDocument();
  });

  it("warns when more than one device is waiting, in Syncthing's order", async () => {
    mount({ "GET /api/pairing/waiting": { devices: [PHONE, OTHER] } });
    expect(await screen.findByText("More than one device is waiting. Approve only the one whose ID matches the Pixel.")).toBeInTheDocument();
    expect(within(waiting()).getAllByRole("button", { name: "This is Pixel 8" })).toHaveLength(2);
  });

  it("says why the list can't be read, keeps asking, and drops the line at the next good read", async () => {
    let attempt = 0;
    mount({ "GET /api/pairing/waiting": () => (attempt++ === 0 ? reply(503, { error: "Darkroom's Syncthing could not be reached; try again in a moment" }) : { devices: [] }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't check for waiting devices: Darkroom's Syncthing could not be reached; try again in a moment.");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Check now" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(waiting()).toHaveTextContent("Waiting for Pixel 8 to connect.");
  });
});

describe("polling", () => {
  it("reads the list every 5 seconds while the tab is visible, pauses while approving and stops once closed", async () => {
    vi.useFakeTimers();
    const { server, view } = mount({ "GET /api/pairing/waiting": { devices: [PHONE] } });
    const reads = () => server.sent(READ).length;
    await vi.waitFor(() => expect(reads()).toBe(1));
    await vi.advanceTimersByTimeAsync(5000);
    expect(reads()).toBe(2);
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    await vi.advanceTimersByTimeAsync(10_000);
    expect(reads()).toBe(2);
    visibility.mockReturnValue("visible");
    await vi.advanceTimersByTimeAsync(5000);
    expect(reads()).toBe(3);
    await fireEvent.click(await vi.waitFor(() => screen.getByRole("button", { name: "This is Pixel 8" })));
    await vi.advanceTimersByTimeAsync(15_000);
    expect(reads()).toBe(3);
    await fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await vi.waitFor(() => expect(reads()).toBe(4));
    await vi.advanceTimersByTimeAsync(5000);
    expect(reads()).toBe(5);
    view.unmount();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(reads()).toBe(5);
  });

  it("asks once at a time when the list is slow, and shows a late answer and a late failure", async () => {
    vi.useFakeTimers();
    const answers = [
      new Response(JSON.stringify({ devices: [PHONE] }), { status: 200 }),
      new Response(JSON.stringify({ error: "Darkroom's Syncthing could not be reached; try again in a moment" }), { status: 503 }),
      new Response(JSON.stringify({ devices: [] }), { status: 200 }),
      new Response(JSON.stringify({ devices: [] }), { status: 200 }),
    ];
    const { server } = mount({});
    const original = server.mock.getMockImplementation();
    server.mock.mockImplementation((url: string, init: RequestInit = {}) => {
      if (url !== WAITING) return original!(url, init);
      server.calls.push({ key: `GET ${url}`, body: undefined });
      const answer = answers.shift()!;
      return new Promise<Response>((resolve) => setTimeout(() => resolve(answer), 12_000));
    });
    const reads = () => server.sent(READ).length;
    await vi.waitFor(() => expect(reads()).toBe(1));
    await vi.advanceTimersByTimeAsync(11_000);
    expect(reads()).toBe(1);
    expect(waiting()).toHaveTextContent("Waiting for Pixel 8 to connect.");
    await vi.advanceTimersByTimeAsync(1000);
    expect(within(waiting()).getByRole("button", { name: "This is Pixel 8" })).toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(3000);
    expect(reads()).toBe(2);
    await vi.advanceTimersByTimeAsync(11_000);
    expect(reads()).toBe(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(1000);
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn't check for waiting devices: Darkroom's Syncthing could not be reached; try again in a moment.");
    await fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    expect(reads()).toBe(3);
    expect(screen.getByRole("button", { name: "Checking…" })).toBeDisabled();
    await vi.advanceTimersByTimeAsync(12_000);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(reads()).toBe(3);
  });
});

describe("pressing Check now", () => {
  const FAILED = reply(503, { error: "Darkroom's Syncthing could not be reached; try again in a moment" });
  const line = () => screen.queryByText(/^(Checked|Tried) at/);
  const button = () => screen.getByRole("button", { name: /^Check/ });

  function slow(...answers: unknown[]) {
    vi.useFakeTimers({ now: new Date(2026, 5, 15, 18, 28, 0) });
    const mounted = mount({ "GET /api/pairing/waiting": () => (answers.length > 1 ? answers.shift() : answers[0]) });
    const original = mounted.server.mock.getMockImplementation()!;
    mounted.server.mock.mockImplementation(async (url: string, init?: RequestInit) => {
      const answer = await original(url, init);
      if (url === WAITING) await new Promise((resolve) => setTimeout(resolve, 1000));
      return answer;
    });
    return { ...mounted, reads: () => mounted.server.sent(READ).length, pass: (ms: number) => vi.advanceTimersByTimeAsync(ms) };
  }

  it("holds the button while the check runs, then says when it checked, to the second, even when nothing else changed", async () => {
    const { pass, reads } = slow({ devices: [], paired: null });
    await pass(1500);
    expect(button()).toHaveTextContent("Check now");
    expect(line()).not.toBeInTheDocument();
    await fireEvent.click(button());
    expect(reads()).toBe(2);
    expect(button()).toHaveTextContent("Checking…");
    expect(button()).toBeDisabled();
    expect(line()).not.toBeInTheDocument();
    await pass(1000);
    expect(button()).toHaveTextContent("Check now");
    expect(button()).toBeEnabled();
    expect(line()).toHaveTextContent(/^Checked at 18:28:02\.$/);
    expect(line()!.closest("[aria-live=polite]")).toBeInTheDocument();
    expect(waiting()).toHaveTextContent("Waiting for Pixel 8 to connect. Darkroom checks again every few seconds.");
    await fireEvent.click(button());
    expect(line()).toHaveTextContent("Checked at 18:28:02.");
    await pass(1000);
    expect(line()).toHaveTextContent("Checked at 18:28:03.");
  });

  it("leaves the button and the line alone when Darkroom checks by itself", async () => {
    const { pass, reads } = slow({ devices: [], paired: null }, { devices: [], paired: null }, { devices: [PHONE], paired: null });
    await pass(1500);
    await fireEvent.click(button());
    await pass(1000);
    const said = line();
    await pass(2600);
    expect(reads()).toBe(3);
    expect(button()).toHaveTextContent("Check now");
    expect(button()).toBeEnabled();
    await pass(1000);
    expect(within(waiting()).getByRole("button", { name: "This is Pixel 8" })).toBeInTheDocument();
    expect(line()).toBe(said);
    expect(line()).toHaveTextContent("Checked at 18:28:02.");
  });

  it("stays held after a press during Darkroom's own check until the check that follows it has answered", async () => {
    const { pass, reads } = slow({ devices: [], paired: null }, { devices: [], paired: null }, { devices: [PHONE], paired: null });
    await pass(5500);
    expect(reads()).toBe(2);
    await fireEvent.click(button());
    expect(reads()).toBe(2);
    expect(button()).toHaveTextContent("Checking…");
    await pass(600);
    expect(reads()).toBe(3);
    expect(button()).toHaveTextContent("Checking…");
    expect(button()).toBeDisabled();
    expect(line()).not.toBeInTheDocument();
    await pass(1000);
    expect(button()).toBeEnabled();
    expect(line()).toHaveTextContent("Checked at 18:28:07.");
    expect(screen.getByRole("button", { name: "This is Pixel 8" })).toBeInTheDocument();
  });

  it("says when it tried, beside the reason, and keeps that line when Darkroom's next check works", async () => {
    const { pass } = slow({ devices: [], paired: null }, FAILED, { devices: [], paired: null });
    await pass(1500);
    await fireEvent.click(button());
    await pass(1000);
    expect(line()).toHaveTextContent(/^Tried at 18:28:02\.$/);
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn't check for waiting devices: Darkroom's Syncthing could not be reached; try again in a moment.");
    expect(button()).toBeEnabled();
    await pass(3600);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(line()).toHaveTextContent("Tried at 18:28:02.");
  });

  it("shows why a press failed beside the approval box too", async () => {
    const { pass } = slow({ devices: [PHONE], paired: null }, FAILED);
    await pass(1500);
    await fireEvent.click(screen.getByRole("button", { name: "This is Pixel 8" }));
    await fireEvent.click(button());
    await pass(1000);
    expect(line()).toHaveTextContent("Tried at 18:28:02.");
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn't check for waiting devices:");
    expect(screen.getByRole("heading", { name: "Approve this device for Pixel 8?" })).toBeInTheDocument();
  });

  it("keeps the focus on the button it was pressed with", async () => {
    mount({ "GET /api/pairing/waiting": { devices: [], paired: null } });
    const pressed = await screen.findByRole("button", { name: "Check now" });
    pressed.focus();
    await userEvent.keyboard("{Enter}");
    await screen.findByText(/^Checked at/);
    expect(screen.getByRole("button", { name: "Check now" })).toHaveFocus();
  });
});

describe("a Pixel that is already approved", () => {
  const APPROVED: PixelView = { ...shared, syncthing_device_id: PHONE.device_id };
  const AGAIN = "Darkroom checks again every few seconds.";
  const OPEN = "Open the Syncthing app on the Pixel and check that it is on the home network. A new or reset phone appears here once it has scanned the code.";
  const found = (state: Partial<PairedPixel>, devices: WaitingDevice[] = []) => ({ devices, paired: { connected: true, folder: "unknown", last_seen: null, ...state } });
  const lines = () => [...waiting().querySelectorAll("p")].map((p) => p.textContent);

  it.each([
    ["not connected, seen before", { connected: false, last_seen: Date.now() / 1000 - 3 * 3600 - 5 }, ["Pixel 8 is already approved, but it isn't connected right now. Last seen 3 hours ago.", OPEN, AGAIN]],
    ["never connected", { connected: false }, ["Pixel 8 is already approved, but it hasn't connected yet.", OPEN, AGAIN]],
    ["connected, its folder not accepted", { folder: "not_accepted" as const, last_seen: 1 }, ["Pixel 8 is approved and connected, but it hasn't accepted its folder, so no photos reach it.", "On the Pixel, open the Syncthing app and accept the folder Darkroom shares.", AGAIN]],
    ["connected, its folder accepted", { folder: "accepted" as const }, ["Pixel 8 is approved and connected, and it has accepted its folder. There is nothing to approve.", AGAIN]],
    ["connected, its folder not known", {}, ["Pixel 8 is approved and connected. There is nothing to approve.", AGAIN]],
  ])("says so when it is %s, and closes with Close", async (_, state, expected) => {
    const { onlater } = mount({ "GET /api/pairing/waiting": found(state) }, APPROVED);
    expect(await screen.findByText(expected[0])).toBeInTheDocument();
    expect(lines()).toEqual(expected);
    expect(waiting()).not.toHaveTextContent("Waiting for");
    expect(screen.queryByRole("button", { name: "Pair later" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onlater).toHaveBeenCalledOnce();
  });

  it("still lists another device that is waiting, below what it knows of the approved one, and approves it as before", async () => {
    const { server, onpaired } = mount({ "GET /api/pairing/waiting": found({ connected: false }, [OTHER]), "POST /api/pixels/21/pair": { pixel: paired } }, APPROVED);
    const choose = await screen.findByRole("button", { name: "This is Pixel 8" });
    expect(lines()[0]).toBe("Pixel 8 is already approved, but it hasn't connected yet.");
    expect(waiting()).toHaveTextContent("NOTTHIS-MADEUP3-EXAMPLE-ONLYZZZ");
    expect(waiting()).not.toHaveTextContent(OPEN);
    expect(waiting()).not.toHaveTextContent(AGAIN);
    await userEvent.click(choose);
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(server.sent("POST /api/pixels/21/pair")[0].body).toEqual({ device_id: OTHER.device_id, confirmed: true });
    await waitFor(() => expect(onpaired).toHaveBeenCalledWith(paired));
  });

  it("never says there is nothing to approve while another device waits", async () => {
    mount({ "GET /api/pairing/waiting": found({ folder: "accepted" }, [OTHER]) }, APPROVED);
    await screen.findByRole("button", { name: "This is Pixel 8" });
    expect(lines()[0]).toBe("Pixel 8 is approved and connected, and it has accepted its folder.");
    expect(waiting()).not.toHaveTextContent("nothing to approve");
  });

  it("drops what it knew when the next check fails, so nothing old looks current", async () => {
    let attempt = 0;
    mount({ "GET /api/pairing/waiting": () => (attempt++ === 0 ? found({ folder: "accepted" }, [OTHER]) : reply(503, { error: "Darkroom's Syncthing could not be reached" })) }, APPROVED);
    await screen.findByRole("button", { name: "This is Pixel 8" });
    await userEvent.click(screen.getByRole("button", { name: "Check now" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't check for waiting devices: Darkroom's Syncthing could not be reached.");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText(/approved and connected/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "This is Pixel 8" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pair later" })).toBeInTheDocument();
  });
});

describe("approving", () => {
  it("asks again in its own box before anything is paired, and Back returns to the list", async () => {
    const { server } = mount({ "GET /api/pairing/waiting": { devices: [PHONE] } });
    await userEvent.click(await screen.findByRole("button", { name: "This is Pixel 8" }));
    expect(screen.getByRole("heading", { name: "Approve this device for Pixel 8?" })).toBeInTheDocument();
    expect(screen.getByText("Darkroom will share Pixel 8's folder with this device and with nothing else. Approve it only if the ID matches the one on the Pixel.")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(server.sent("POST /api/pixels/21/pair")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("button", { name: "This is Pixel 8" })).toBeInTheDocument();
    expect(server.sent("POST /api/pixels/21/pair")).toHaveLength(0);
  });

  it("sends the device with the confirmation, holds both buttons while it is in flight, and reports the Pixel paired", async () => {
    let answer: (value: Response) => void = () => {};
    const { server, onpaired } = mount({ "GET /api/pairing/waiting": { devices: [PHONE] } });
    const original = server.mock.getMockImplementation();
    server.mock.mockImplementation((url: string, init: RequestInit = {}) => {
      if (url === "/api/pixels/21/pair") {
        server.calls.push({ key: `POST ${url}`, body: JSON.parse(String(init.body)) });
        return new Promise<Response>((resolve) => (answer = resolve));
      }
      return original!(url, init);
    });
    await userEvent.click(await screen.findByRole("button", { name: "This is Pixel 8" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(server.sent("POST /api/pixels/21/pair")[0].body).toEqual({ device_id: PHONE.device_id, confirmed: true });
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled();
    answer(new Response(JSON.stringify({ pixel: paired }), { status: 200 }));
    await waitFor(() => expect(onpaired).toHaveBeenCalledWith(paired));
  });

  it("shows Darkroom's refusal as a sentence, goes back to the list read again at once, and drops the line at the next press", async () => {
    const { server, onpaired } = mount({
      "GET /api/pairing/waiting": { devices: [PHONE] },
      "POST /api/pixels/21/pair": reply(409, { error: "that device is no longer waiting; ask the Pixel to connect again" }),
    });
    await userEvent.click(await screen.findByRole("button", { name: "This is Pixel 8" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't pair Pixel 8: that device is no longer waiting; ask the Pixel to connect again.");
    expect(screen.queryByRole("heading", { name: "Approve this device for Pixel 8?" })).not.toBeInTheDocument();
    await waitFor(() => expect(server.sent(READ)).toHaveLength(2));
    expect(onpaired).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Check now" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("typing the ID", () => {
  it("opens the field under the list, saves through the Pixel's own validation and reports the Pixel paired", async () => {
    const { server, onpaired } = mount({ "GET /api/pairing/waiting": { devices: [] }, "PATCH /api/pixels/21": { pixel: paired } });
    await userEvent.click(await screen.findByRole("button", { name: "Type the device ID instead" }));
    expect(screen.getByRole("img", { name: "QR code of Darkroom's device ID" })).toBeInTheDocument();
    const field = screen.getByLabelText("Syncthing device ID");
    expect(field).toHaveAccessibleDescription("Eight groups of seven letters and digits, as the Syncthing app on the Pixel shows it.");
    await userEvent.type(field, ` ${PHONE.device_id} `);
    await userEvent.click(screen.getByRole("button", { name: "Save device ID" }));
    expect(server.sent("PATCH /api/pixels/21")[0].body).toEqual({ syncthing_device_id: PHONE.device_id });
    await waitFor(() => expect(onpaired).toHaveBeenCalledWith(paired));
  });

  it("shows the validator's text under the field when Darkroom refuses it", async () => {
    const { onpaired } = mount({ "GET /api/pairing/waiting": { devices: [] }, "PATCH /api/pixels/21": reply(400, { error: "not a Syncthing device ID" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Type the device ID instead" }));
    await userEvent.type(screen.getByLabelText("Syncthing device ID"), "PIXELNA-MADEUP2");
    await userEvent.click(screen.getByRole("button", { name: "Save device ID" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't pair Pixel 8: not a Syncthing device ID.");
    expect(onpaired).not.toHaveBeenCalled();
  });

  it("refuses an ID of only spaces without saving, so it can't clear a paired Pixel's ID or say it is paired", async () => {
    const pairedPixel: PixelView = { ...shared, syncthing_device_id: OTHER.device_id };
    const { server, onpaired } = mount({ "GET /api/pairing/waiting": { devices: [] }, "PATCH /api/pixels/21": { pixel: shared } }, pairedPixel);
    await userEvent.click(await screen.findByRole("button", { name: "Type the device ID instead" }));
    await userEvent.type(screen.getByLabelText("Syncthing device ID"), "   ");
    await userEvent.click(screen.getByRole("button", { name: "Save device ID" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't pair Pixel 8: not a Syncthing device ID.");
    expect(server.sent("PATCH /api/pixels/21")).toHaveLength(0);
    expect(onpaired).not.toHaveBeenCalled();
    await fireEvent.submit(screen.getByLabelText("Syncthing device ID").closest("form")!);
    expect(server.sent("PATCH /api/pixels/21")).toHaveLength(0);
    expect(onpaired).not.toHaveBeenCalled();
  });

  it("is the only way when Darkroom's Syncthing is not running, with no code and no list", async () => {
    const { server } = mount({ "GET /api/pairing/device": reply(503, { error: "Darkroom's Syncthing could not be reached" }) });
    expect(await screen.findByText("Darkroom's Syncthing is not running, so the Pixel can't be paired by scanning now. Type the Pixel's device ID instead; it connects once Syncthing is running again.")).toBeInTheDocument();
    expect(screen.getByLabelText("Syncthing device ID")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Type the device ID instead" })).not.toBeInTheDocument();
    expect(server.sent(READ)).toHaveLength(0);
  });
});
