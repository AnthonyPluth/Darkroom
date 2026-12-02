import type { TransferCameraMoveItem, TransferItemView, TransferSummary } from "./api-types";
import { count } from "./format";
import { percentOf, type Progress } from "./progress";

export const INTRO = "Pick a camera in your Immich library, take a look at some of its photos, then choose who all of its photos go to.";
export const NEED_PERSON = "Choose who receives them to continue.";
export const NEED_PHOTOS = "There are no photos from this camera in those dates.";
export const PREVIEW_NOTE = "This is only a preview. Moving takes every photo from this camera in the dates you chose, not just the ones shown here.";
export const FINDING = "Finding this camera's photos. Copying starts once they are all found.";
export const ESTIMATE_NOTE = "This count may include photos that are shared with you, so it can be higher than what moves.";
export const HIDE_HELP = "Hiding a camera only removes it from this list. Its photos stay in your library and you can show it again.";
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

export function countLabel(n: number, estimate: boolean): string {
  return estimate ? `about ${photoCount(n)}` : photoCount(n);
}

export function previewSentence(shown: number, total: number, estimate = false): string {
  if (shown === 0) return `${countLabel(total, estimate)}, with no preview to show`;
  return shown >= total && !estimate ? `All ${photoCount(total)}` : `Showing ${shown} of ${countLabel(total, estimate)}`;
}

export function rangeText(since: string, until: string): string {
  if (since !== "" && until !== "") return since === until ? ` on ${dayLabel(since)}` : ` from ${dayLabel(since)} to ${dayLabel(until)}`;
  if (since !== "") return ` from ${dayLabel(since)}`;
  if (until !== "") return ` up to ${dayLabel(until)}`;
  return "";
}

export function hiddenLink(n: number): string {
  return n === 1 ? "1 hidden camera" : `${n} hidden cameras`;
}

export function hidNotice(label: string): string {
  return `${label} is hidden.`;
}

export function summarySentence(total: number, recipient: string | null, camera: string, range: string): string {
  if (total === 0) return NEED_PHOTOS;
  const who = recipient ?? "the person you choose";
  return `All ${photoCount(total)} from ${camera}${range} would move to ${who}, leave your library and be kept in your Immich trash.`;
}

export function moveLabel(total: number): string {
  return total === 1 ? "Move the photo" : `Move all ${photoCount(total)}`;
}

export function confirmTitle(total: number, recipient: string): string {
  return total === 1 ? `Move the photo to ${recipient}?` : `Move all ${photoCount(total)} to ${recipient}?`;
}

export function confirmSentence(total: number, recipient: string, camera: string, range: string): string {
  if (total === 1) return `1 photo from ${camera}${range} moves to ${recipient}, leaves your library and is kept in your Immich trash.`;
  return `All ${photoCount(total)} from ${camera}${range} move to ${recipient}, leave your library and are kept in your Immich trash.`;
}

export function foundSoFar(found: number): string {
  return `${photoCount(found)} found so far.`;
}

export function blockedReason(total: number, recipient: string | null): string | null {
  if (total === 0) return NEED_PHOTOS;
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

export function unfinishedLine(move: Pick<TransferCameraMoveItem, "found" | "recipient">): string {
  return `${photoCount(move.found)} to ${move.recipient}`;
}

export function moveStatus(move: Pick<TransferCameraMoveItem, "state" | "reason">): string {
  if (move.state === "failed") return move.reason === null ? "The move stopped" : `The move stopped: ${move.reason}`;
  return move.reason ?? "Finding photos";
}
