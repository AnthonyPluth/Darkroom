import type { RetentionExport, RetentionReason } from "./api-types";
import type { Tone } from "../components/Chip.svelte";
import { count } from "./format";

type Reason = RetentionReason["reason"];
type Wording = { tone: Tone; label: string; line: string; noun: string };

export const SECTION_TITLE = "Files waiting to be freed";
export const INTRO = "A Takeout ZIP is freed once its import has finished and each photo in it is either confirmed in Immich or copied to Darkroom's holding folder. A held copy or review hold is freed once Immich confirms its photo. These are yours that are still waiting, and why.";
export const NOTHING_WAITING = "Nothing is waiting to be freed.";
export const LOAD_FAILED = "Couldn't load the files waiting to be freed";

export const WORDING: Record<Reason, Wording> = {
  import_not_finished: { tone: "neutral", label: "Import not finished", noun: "file", line: "This export's import hasn't finished, so nothing in it can be freed yet." },
  receipt_not_committed: { tone: "warn", label: "Waiting for Immich", noun: "file", line: "A photo isn't confirmed in Immich yet, or Immich is holding it back, so its file stays." },
  keeper_not_managed: { tone: "warn", label: "Not safe in Immich", noun: "file", line: "A photo failed to import, isn't listed, or has no verified copy in Immich, so its file stays." },
  held_for_review: { tone: "warn", label: "Waiting for Review", noun: "file", line: "A photo is still waiting for a decision on Review, so its copy stays." },
  metadata_not_in_immich: { tone: "warn", label: "Details missing in Immich", noun: "file", line: "Immich lacks the place or date that Google had for a photo, so its file stays." },
  release_pending: { tone: "ok", label: "Ready to free", noun: "file", line: "Nothing holds these back. Darkroom checks Immich once more and frees them on its next pass." },
  held_copy_needed: { tone: "neutral", label: "Copy first", noun: "photo", line: "These photos will be copied into Darkroom's holding folder before their ZIP is freed." },
};

export function reasonCount(row: RetentionReason): string {
  return count(row.count, WORDING[row.reason].noun);
}

export function filesWaiting(totals: readonly RetentionReason[]): number {
  return totals.filter((row) => row.reason !== "held_copy_needed").reduce((sum, row) => sum + row.count, 0);
}

export function summary(totals: readonly RetentionReason[], exports: readonly RetentionExport[]): string {
  return `${count(filesWaiting(totals), "file")} waiting in ${count(exports.length, "export")}.`;
}
