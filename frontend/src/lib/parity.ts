import type { ParityReport } from "./api-types";
import { count } from "./format";

export const TITLE = "Immich check";
export const SUMMARY = "Compares the photos Darkroom recorded as sent to Immich with what Immich holds right now.";
export const INTRO = `${SUMMARY} This page only reads: nothing on it changes anything.`;
export const LOADING_NOTE = "Asking Immich about your photos. This can take a few seconds.";
export const FAILED = "Couldn't run the Immich check";
export const NOTHING_TO_COMPARE = "Nothing to compare yet";
export const CHECK_AGAIN = "Check again";
export const CHECKING = "Checking...";
export const MATCHED = "Match Immich";
export const DISAGREE = "Disagree";
export const WAITING = "Waiting or held";
export const MATCHED_NOTE = "Same photo, same file, still in Immich.";
export const DISAGREE_NOTE = "Immich differs from what Darkroom recorded.";
export const WAITING_NOTE = "Not in Immich yet, or waiting for a decision.";
export const DISAGREE_TITLE = "Where Immich disagrees";
export const DISAGREE_NONE = "Immich agrees with everything that was compared.";
export const WAITING_TITLE = "What is waiting or held";
export const WAITING_NONE = "Nothing is waiting or held.";
export const RECORDED = "Recorded by Darkroom";
export const QUICK = "This is a quick check. It asks Immich about each photo's record but does not download the originals again, so it does not prove the files are identical.";
export const FULL = "The full check, which also downloads every original again, runs from the command line on the server: python run.py managed-parity.";
export const STOPPED = "Immich stopped answering partway through, so this check is incomplete. Try again in a moment.";
export const OPEN = "Open";

export function cappedNote(limit: number): string {
  return `Showing the first ${count(limit, "record")}. Larger libraries are checked in part here, so the rest was not compared.`;
}

export function verdict(report: ParityReport): string {
  if (report.stopped) return STOPPED;
  if (report.mismatch_total > 0) return `Immich disagrees with Darkroom about ${count(report.mismatch_total, "photo")}.`;
  const rest = report.exception_total > 0 ? ` ${count(report.exception_total, "photo is", "photos are")} still waiting or held.` : " Nothing is waiting.";
  return `Everything that was compared matches Immich.${rest}`;
}

export function matchedOf(report: ParityReport): string {
  return `of ${count(report.checked, "record")} checked`;
}

export function recordedLine(report: ParityReport): string {
  return `${count(report.receipts, "sent record")}, ${count(report.versions, "mapped photo")}, ${count(report.compounds, "Live Photo")}`;
}
