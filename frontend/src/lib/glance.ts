import type { PersonStatus, PixelSyncthing } from "./api-types";
import { addressOf, heading, photos } from "./exceptions";
import { count } from "./format";
import { type InProgressItem, partTitle } from "./inProgress";
import { alertChip, needsSentence, pixelSyncthing } from "./view";

const SHORT: Record<string, string> = {
  sign_in_needed: "Sign-in",
  schedule_renewal_failed: "Renewal",
  schedule_renewal_unconfirmed: "Renewal",
};

export function headline(alerts: number, waiting: number): string {
  if (waiting === 0) return needsSentence(alerts);
  if (alerts === 0) return `${heading("needs_you", waiting)}.`;
  return `${needsSentence(alerts).slice(0, -1)}, and ${photos(waiting)}.`;
}

function listed(parts: string[]): string | null {
  if (parts.length === 0) return null;
  const words = parts.map((part) => `${part.charAt(0).toLowerCase()}${part.slice(1)}`);
  const joined = words.length === 1 ? words[0] : `${words.slice(0, -1).join(", ")}, and ${words[words.length - 1]}`;
  return `${joined.charAt(0).toUpperCase()}${joined.slice(1)}`;
}

export function importsRunning(items: readonly InProgressItem[]): { count: number; line: string | null } {
  const imports = items.flatMap((item) => (item.kind === "import" ? [item] : []));
  const parts = imports.flatMap((item) => (item.finishing !== null ? ["finishing"] : item.part !== null ? [partTitle(item.part, item.parts)] : []));
  return { count: imports.length, line: listed(parts) };
}

function lookedAt(pixel: PixelSyncthing, now: number): boolean {
  return pixelSyncthing(pixel, now).tone !== "ok";
}

export function needsLook(pixels: readonly PixelSyncthing[], now: number): number {
  return pixels.filter((pixel) => lookedAt(pixel, now)).length;
}

export function pixelsLine(total: number, need: number): string | null {
  const fine = total - need;
  const parts: string[] = [];
  if (fine > 0) parts.push(`${count(fine, "Pixel")} ${fine === 1 ? "is" : "are"} up to date`);
  if (need > 0) parts.push(`${fine > 0 ? need : count(need, "Pixel")} ${need === 1 ? "needs" : "need"} a look on People`);
  return parts.length === 0 ? null : `${parts.join("; ")}.`;
}

export function personNeeds(person: PersonStatus, waiting: number, now: number): string[] {
  const labels = person.alerts.map((alert) => SHORT[alert.kind] ?? alertChip(alert.kind).label);
  if (person.accounts.some((account) => account.session_state === "needs_sign_in")) labels.push(SHORT.sign_in_needed);
  const parts = [...new Set(labels)];
  if (waiting > 0) parts.push(photos(waiting));
  const pixels = person.pixels.filter((pixel) => pixel.syncthing !== null && lookedAt(pixel.syncthing, now)).length;
  if (pixels > 0) parts.push(count(pixels, "Pixel"));
  return parts;
}

export function personLink(person: Pick<PersonStatus, "id">, waiting: number): string {
  return waiting > 0 ? addressOf({ state: "needs_you", type: null, person: String(person.id), source: null }) : "/people";
}
