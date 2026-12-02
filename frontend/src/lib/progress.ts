import type { ExportView, ImportView } from "./api-types";

export type Progress = { title: string; detail: string | null; percent: number | null };

const PHASES: Record<string, string> = {
  fill_pending: "Filling in pending metadata",
  measure: "Reading metadata",
  judge: "Working out duplicates",
  decide: "Deciding held items",
  canonicalise: "Choosing the canonical copies",
  leave_out: "Leaving items out",
  sidecars: "Checking sidecars",
  send_to_immich: "Sending to Immich",
  count: "Counting the results",
  rescan: "Rescanning Immich",
  report: "Writing the summary",
};

const whole = new Intl.NumberFormat("en-GB");

export function percentOf(done: number, total: number): number {
  return Math.max(0, Math.min(100, Math.floor((done / total) * 100)));
}

export function phaseProgress(phase: string, done: number | null, total: number | null): Progress {
  const title = `Finishing: ${PHASES[phase] ?? "Working"}`;
  if (done === null || total === null || total <= 0) return { title, detail: null, percent: null };
  return { title, detail: `${whole.format(Math.min(done, total))} of ${whole.format(total)}`, percent: percentOf(done, total) };
}

export function exportProgress(item: ExportView): Progress | null {
  if (item.finishing !== null) return phaseProgress(item.finishing.phase, item.finishing.done, item.finishing.total);
  const part = item.parts.find((each) => each.ingest_state === "ingesting");
  if (part === undefined) return null;
  const total = item.part_count ?? item.parts.length;
  const parts = `${item.parts_ingested} of ${total === 1 ? "1 part" : `${total} parts`}`;
  const title = `Importing part ${part.number}`;
  if (part.entries === 0) return { title, detail: parts, percent: null };
  const inside = Math.min(part.entries_done, part.entries) / part.entries;
  return {
    title,
    detail: `${whole.format(part.entries_done)} of ${whole.format(part.entries)} items, ${parts}`,
    percent: total > 0 ? percentOf(item.parts_ingested + inside, total) : null,
  };
}

export function runProgress(run: ImportView): Progress | null {
  if (run.status !== "running" || run.phase === null) return null;
  return phaseProgress(run.phase, run.phase_done, run.phase_total);
}
