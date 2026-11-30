import { count } from "./format";

export const CONFIRM_BLOCKED = "Transfers arrive in the next change, so this button does nothing yet.";
export const NOT_CARRIED = "Albums, stacks, faces and favourites are not carried over.";
export const PHOTOS_ONLY = "Photos only for now: videos are not listed.";
export const UTC_DAYS = "Some of these dates are in UTC because Immich has no time zone for those photos.";
export const PARTIAL = "Your library is large, so only the first photos Darkroom could read are counted here.";

const day = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });

export function dayLabel(iso: string): string {
  return day.format(new Date(`${iso.slice(0, 10)}T00:00:00Z`));
}

export function spanLabel(first: string, last: string): string {
  return first === last ? dayLabel(first) : `${dayLabel(first)} to ${dayLabel(last)}`;
}

export function photoCount(n: number): string {
  return count(n, "photo");
}

export function thumbUrl(id: string): string {
  return `/api/transfer/photos/${encodeURIComponent(id)}/thumb`;
}

export function selectedSentence(selected: number, total: number): string {
  return selected === total ? `All ${photoCount(total)} selected` : `${selected} of ${photoCount(total)} selected`;
}

export function summarySentence(selected: number, recipient: string | null): string {
  if (selected === 0) return "Tick at least one photo to see what a transfer would do.";
  const who = recipient ?? "the person you choose";
  return `${photoCount(selected)} would move to ${who}, leave your library and be kept in your Immich trash.`;
}

export function toggled(unticked: ReadonlySet<string>, id: string): Set<string> {
  const next = new Set(unticked);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

export function selectedIds(ids: readonly string[], unticked: ReadonlySet<string>): string[] {
  return ids.filter((id) => !unticked.has(id));
}
