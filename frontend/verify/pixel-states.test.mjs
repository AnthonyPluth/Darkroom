import { describe, expect, it, vi } from "vitest";
import { openPairing, PIXEL_STATES, preparePairing, waitingFor } from "./pixel-states.mjs";
import { FROZEN_NOW, PAGES } from "./verify.mjs";

describe("the made-up states of an approved Pixel in the pairing step", () => {
  it("belong to pages make verify visits", () => {
    expect(Object.keys(PIXEL_STATES)).toEqual(PAGES.filter((name) => name.startsWith("pairing")));
  });

  it("say when a Pixel that isn't connected was last seen, and list no other device", () => {
    const now = new Date(FROZEN_NOW).getTime() / 1000;
    expect(waitingFor(PIXEL_STATES["pairing-not-connected"], FROZEN_NOW)).toEqual({ devices: [], paired: { connected: false, folder: "unknown", last_seen: now - 98 * 3600 } });
    expect(waitingFor(PIXEL_STATES["pairing-accepted"], FROZEN_NOW)).toEqual({ devices: [], paired: { connected: true, folder: "accepted", last_seen: now } });
  });

  it("answer only the pairing step's own question, whichever Pixel it is about", async () => {
    const ctx = { route: vi.fn() };
    await preparePairing(ctx, "http://127.0.0.1:1", FROZEN_NOW, PIXEL_STATES["pairing-not-accepted"]);
    const [asks, answer] = ctx.route.mock.calls[0];
    expect(asks(new URL("http://127.0.0.1:1/api/pairing/waiting?pixel=2"))).toBe(true);
    expect(asks(new URL("http://127.0.0.1:1/api/pairing/device"))).toBe(false);
    expect(asks(new URL("http://127.0.0.1:2/api/pairing/waiting?pixel=2"))).toBe(false);
    const fulfill = vi.fn();
    await answer({ fulfill });
    expect(fulfill.mock.calls[0][0].json.paired).toMatchObject({ connected: true, folder: "not_accepted" });
  });

  it("press Check now on an approved Pixel, only on the pages that show it", async () => {
    const pressed = [];
    const page = { locator: (selector) => ({ first: () => ({ click: async () => pressed.push(selector) }), evaluate: async () => undefined }) };
    await openPairing(page, "people");
    expect(pressed).toEqual([]);
    await openPairing(page, "pairing-accepted");
    expect(pressed).toEqual([`button[aria-label="Edit Casey's Pixel"]`, "[role=dialog] button:text-is('Pair again')", "[role=dialog] button:text-is('Check now')"]);
  });
});
