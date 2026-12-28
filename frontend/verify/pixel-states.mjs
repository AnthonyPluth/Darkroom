const HOUR = 3600;
const LAST_SEEN_AGO = 98 * HOUR;
const PIXEL = "Casey's Pixel";

export const PIXEL_STATES = {
  "pairing-not-connected": { connected: false, folder: "unknown" },
  "pairing-not-accepted": { connected: true, folder: "not_accepted" },
  "pairing-accepted": { connected: true, folder: "accepted" },
};
export const opensPairing = (name) => name in PIXEL_STATES;

export const waitingFor = (state, now) => ({ devices: [], paired: { ...state, last_seen: new Date(now).getTime() / 1000 - (state.connected ? 0 : LAST_SEEN_AGO) } });

export async function preparePairing(ctx, base, now, state) {
  await ctx.route((url) => url.origin === new URL(base).origin && url.pathname === "/api/pairing/waiting", (route) => route.fulfill({ json: waitingFor(state, now) }));
}

export async function openPairing(page, name, timeout = 10_000) {
  if (!opensPairing(name)) return;
  for (const button of [`button[aria-label="Edit ${PIXEL}"]`, "[role=dialog] button:text-is('Pair again')", "[role=dialog] button:text-is('Check now')"]) await page.locator(button).first().click({ timeout });
  await page.locator("[role=dialog] h3:text-is('2. Approve the Pixel')").evaluate((heading) => heading.scrollIntoView({ block: "start" }), undefined, { timeout });
}
