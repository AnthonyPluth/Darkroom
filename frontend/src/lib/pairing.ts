import { ApiError } from "./api";
import type { PairedPixel } from "./api-types";
import { apiCall } from "./contract";
import { ago } from "./format";

export const POLL_MS = 5000;

export const NOT_A_DEVICE_ID = "not a Syncthing device ID";

export const PAIRING_FAILED = "Couldn't load Pixel pairing";

export type OwnDevice = { kind: "loading" } | { kind: "ready"; id: string } | { kind: "not_running" };

export type PairedLines = { status: string; settled: boolean; help: string };

export function pairedLines(name: string, paired: PairedPixel, now: number): PairedLines {
  if (!paired.connected) {
    const approved = `${name} is already approved, but it`;
    return {
      status: paired.last_seen === null ? `${approved} hasn't connected yet.` : `${approved} isn't connected right now. Last seen ${ago(paired.last_seen, now)}.`,
      settled: false,
      help: "Open the Syncthing app on the Pixel and check that it is on the home network. A new or reset phone appears here once it has scanned the code.",
    };
  }
  const connected = `${name} is approved and connected`;
  if (paired.folder === "not_accepted") return { status: `${connected}, but it hasn't accepted its folder, so no photos reach it.`, settled: false, help: "On the Pixel, open the Syncthing app and accept the folder Darkroom shares." };
  return { status: paired.folder === "accepted" ? `${connected}, and it has accepted its folder.` : `${connected}.`, settled: true, help: "" };
}

export function idLines(id: string): string[] {
  const groups = id.split("-");
  return groups.length > 4 ? [groups.slice(0, 4).join("-"), groups.slice(4).join("-")] : [id];
}

export function sentence(message: string): string {
  return /[.!?]$/.test(message) ? message : `${message}.`;
}

export async function readPairing(): Promise<void> {
  try {
    await apiCall<"GET /api/pairing/device">("/api/pairing/device", { failed: PAIRING_FAILED });
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 503)) throw err;
  }
}

export async function ownDevice(): Promise<OwnDevice> {
  try {
    const found = await apiCall<"GET /api/pairing/device">("/api/pairing/device");
    return { kind: "ready", id: found.device_id };
  } catch {
    return { kind: "not_running" };
  }
}
