import type { TransferItemView, TransferSummary } from "./api-types";
import { count } from "./format";
import { percentOf, type Progress } from "./progress";

export const INTRO = "Pick a camera in your Immich library, look through its photos, then choose who they go to.";
export const MOST_AT_ONCE = 1000;
export const NEED_PERSON = "Choose who receives them to continue.";
export const NEED_PHOTOS = "Tick at least one photo to continue.";
export const TOO_MANY = `A move takes at most ${count(MOST_AT_ONCE, "photo")} at once. Untick some photos or narrow the dates.`;
export const HOW_IT_GOES = "Darkroom copies each photo into their library and checks the copy first. Only then does your photo go to your Immich trash, and if anything goes wrong it stays where it is.";
export const TRASH_NOTE = "Immich empties its trash on its own schedule, which you can see in Immich's settings. Darkroom never empties it.";
export const NOTHING_NEW = "Nothing new to move: those photos are already being moved or were moved.";
export const KEY_TITLE = "Your Immich key can't move photos yet";
export const KEY_NOTHING_MOVED = "Nothing was moved. Your photos are all still in your library.";
export const FAILED_STAYS = "A photo that failed stays in your library. Pick it again to try again.";
export const RECENT = "Recent moves";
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

export function confirmTitle(selected: number, recipient: string): string {
  return `Move ${photoCount(selected)} to ${recipient}?`;
}

export function confirmSentence(selected: number, recipient: string): string {
  if (selected === 1) return `1 photo moves to ${recipient}, leaves your library and is kept in your Immich trash.`;
  return `${photoCount(selected)} move to ${recipient}, leave your library and are kept in your Immich trash.`;
}

export function limitBlocks(selected: number): boolean {
  return selected > MOST_AT_ONCE;
}

export function blockedReason(selected: number, recipient: string | null): string | null {
  if (selected === 0) return NEED_PHOTOS;
  if (limitBlocks(selected)) return TOO_MANY;
  if (recipient === null) return NEED_PERSON;
  return null;
}

export type ItemLabel = { label: string; tone: "ok" | "warn" | "bad" | "neutral" };

export function itemLabel(item: Pick<TransferItemView, "state" | "held">): ItemLabel {
  if (item.state === "trashed") return { label: "Moved", tone: "ok" };
  if (item.state === "refused") return { label: "Failed", tone: "bad" };
  if (item.held) return { label: "Waiting", tone: "warn" };
  if (item.state === "trash_requested") return { label: "Moving out of your library", tone: "neutral" };
  if (item.state === "verified") return { label: "Copied and checked", tone: "neutral" };
  return { label: "Waiting to copy", tone: "neutral" };
}

export function moveProgress(summary: TransferSummary): Progress {
  const { counts } = summary;
  const done = counts.trashed + counts.refused;
  const title = summary.state === "finished" ? `Finished: ${counts.trashed} of ${counts.total} moved` : `${counts.trashed} of ${counts.total} moved`;
  const detail = counts.refused === 0 ? null : `${counts.refused} failed`;
  return { title, detail, percent: counts.total === 0 ? null : percentOf(done, counts.total) };
}

export function recentLine(summary: TransferSummary): string {
  return `${photoCount(summary.counts.total)} to ${summary.recipient}`;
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
