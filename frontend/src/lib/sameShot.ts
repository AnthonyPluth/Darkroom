import type { SameShotCandidate, SameShotView } from "./api-types";
import { count } from "./format";

export const TITLE = "Same-shot photos";
export const INTRO = "These photos look like ones Immich already holds, but with other bytes, so Darkroom has not uploaded them. Decide each one here. Nothing on this page deletes or replaces anything in Immich or on your photo share.";
export const NOT_READY = "Not ready yet";
export const EMPTY = "Nothing is waiting for you. A photo that looks like one Immich already holds appears here until you decide it.";
export const LEAVE = "Or leave it for now: nothing changes until you decide.";
export const CROWDED = "Too many photos in Immich were taken at that moment to list them, so only uploading this one can settle it.";
export const NO_PREVIEW = "No preview";
export const IN_DARKROOM = "In Darkroom";
export const IN_IMMICH = "In Immich";
export const PEOPLE_LINK = "Decide these photos";
export const LOAD_FAILED = "Couldn't load the same-shot photos.";

export type Choice = { kind: "upload" } | { kind: "represented"; asset: string };

export const UPLOAD = {
  button: "Upload it too",
  title: "Upload this photo too?",
  text: "Darkroom sends this photo to Immich at its next run, so Immich then holds both this photo and the one already there. Nothing in Immich is changed, replaced or deleted, and your files stay where they are. You can undo this until the photo has been sent; after that it can't be taken back out of Immich.",
  confirm: "Yes, upload it",
  done: "Will be uploaded at the next run.",
};

export const REPRESENTED = {
  button: "Already in Immich",
  title: "Is this Immich photo the same photo?",
  text: "Darkroom reads that photo back from Immich to check it is still there and unchanged, then records it as this photo's copy in Immich. Nothing is uploaded, and nothing in Immich or on your photo share is changed or deleted. This does not count as a Google backup, so it never lets a Pixel copy be cleared.",
  undoOpen: "You can undo this until a Pixel copy or the backfill comes to rely on that Immich photo.",
  undoLocked: "You will not be able to undo this, because Darkroom already relies on that Immich photo for the original from your phone.",
  confirm: "Yes, it's already in Immich",
  done: "Recorded as already in Immich.",
};

export const BULK = {
  button: "Mark them as already in Immich",
  title: "Mark these photos as already in Immich?",
  text: "For each of them, Darkroom reads the Immich photo back to check it is still there and unchanged, then records it as that photo's copy in Immich. Nothing is uploaded, and nothing in Immich or on your photo share is changed or deleted. A photo that no longer qualifies is left for you to decide. You will not be able to undo these, because Darkroom already relies on each of those Immich photos for the original from your phone.",
  confirm: "Yes, mark them",
};

export const BULK_RELOADED = "The list has been reloaded, because some photos may already have been decided.";

export const UNDO = { button: "Undo", failed: "Couldn't undo" };

export function bulkSentence(n: number): string {
  return `${n === 1 ? "This photo is" : `${n} of these photos are`} the same photo you already sent to Immich from your phone, just with other bytes. You can settle ${n === 1 ? "it" : "them"} in one step.`;
}

export function bulkResult(done: { resolved: number; left: number; unavailable: number }): string {
  const parts = [`Marked ${count(done.resolved, "photo")} as already in Immich.`];
  if (done.left > 0) parts.push(`${count(done.left, "photo")} left for you.`);
  if (done.unavailable > 0) parts.push(`Immich couldn't be asked about ${count(done.unavailable, "photo")}, so nothing changed for ${done.unavailable === 1 ? "it" : "them"}; try again.`);
  return parts.join(" ");
}

export function heading(shown: number, total: number): string {
  return shown < total ? `Showing ${shown} of ${count(total, "photo")} waiting for you` : `${count(total, "photo")} waiting for you`;
}

export function sourceLine(source: SameShotView["source"]): string | null {
  if (source === "import") return "Found in a Takeout import.";
  return source === "backfill" ? "Found while checking your older photos." : null;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function takenLabel(taken: string | null): string {
  const found = taken === null ? null : /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):\d{2}(Z|[+-]\d{2}:\d{2})$/.exec(taken);
  if (found === null) return "Taken at an unknown time";
  const [, year, month, day, hour, minute, zone] = found;
  const offset = zone === "Z" || zone === "+00:00" ? "UTC" : `UTC${zone}`;
  return `Taken ${Number(day)} ${MONTHS[Number(month) - 1]} ${year}, ${hour}:${minute} (${offset})`;
}

const LIBRARIES: Record<SameShotCandidate["library"], string> = {
  managed: "In Immich's own storage",
  external: "In an external library",
  offline: "Offline in Immich",
  trashed: "In Immich's trash",
};

export function libraryLabel(library: SameShotCandidate["library"]): string {
  return LIBRARIES[library];
}

export function settleable(candidate: SameShotCandidate): boolean {
  return candidate.library === "managed";
}

export const NOT_SETTLEABLE = "Only uploading can settle this one, because the Immich photo isn't in Immich's own storage.";

const yesNo = (value: boolean) => (value ? "Yes" : "No");

export function candidateFacts(candidate: SameShotCandidate): [string, string][] {
  return [
    ["Same camera", yesNo(candidate.camera)],
    ["Same size", yesNo(candidate.size)],
    ["Darkroom's copy has more pixels", yesNo(candidate.more_pixels)],
    ["Where it is", libraryLabel(candidate.library)],
  ];
}

export function photoUrl(id: number): string {
  return `/api/same-shot/${id}/photo/thumb`;
}

export function candidateUrl(id: number, asset: string): string {
  return `/api/same-shot/${id}/candidates/${encodeURIComponent(asset)}/thumb`;
}

export function immichLink(url: string | null, asset: string): string | null {
  return url === null ? null : `${url.replace(/\/+$/, "")}/photos/${encodeURIComponent(asset)}`;
}

export function consequence(choice: Choice, candidates: readonly SameShotCandidate[]): string {
  if (choice.kind === "upload") return UPLOAD.text;
  const locked = candidates.find((each) => each.asset_id === choice.asset)?.locked === true;
  return `${REPRESENTED.text} ${locked ? REPRESENTED.undoLocked : REPRESENTED.undoOpen}`;
}

export function decidedLine(choice: Choice): string {
  return choice.kind === "upload" ? UPLOAD.done : REPRESENTED.done;
}
