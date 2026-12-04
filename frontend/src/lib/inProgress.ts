import type { InProgressBackfill, InProgressDownload, InProgressFinding, InProgressHeld, InProgressImport, InProgressTransfer } from "./api-types";
import { onDay } from "./format";
import { percentOf, phaseProgress, type Progress } from "./progress";

export type InProgressItem = InProgressTransfer | InProgressFinding | InProgressImport | InProgressBackfill | InProgressHeld | InProgressDownload;

export type WorkCard = {
  key: string;
  heading: string;
  progress: Progress | null;
  line: string | null;
  reason: string | null;
  link: { path: string; label: string };
};

const whole = new Intl.NumberFormat("en-GB");
const gigabytes = new Intl.NumberFormat("en-GB", { minimumFractionDigits: 1, maximumFractionDigits: 1 });

const MOVE_PHOTOS = { path: "/transfer", label: "Open Move photos" };
const EXPORTS = { path: "/exports", label: "Open Exports" };
const PEOPLE = { path: "/people", label: "Open People" };
const EXCEPTIONS = { path: "/exceptions?state=on_it", label: "Open Exceptions" };

export function thousands(n: number): string {
  return whole.format(n);
}

export function gb(bytes: number): string {
  return gigabytes.format(bytes / 1_000_000_000);
}

function share(done: number, total: number | null): number | null {
  return total === null || total <= 0 ? null : percentOf(done, total);
}

export function transferProgress(item: InProgressTransfer): Progress {
  return {
    title: `${thousands(item.moved)} of ${thousands(item.total)} moved`,
    detail: item.failed > 0 ? `${thousands(item.failed)} failed` : null,
    percent: share(item.moved + item.failed, item.total),
  };
}

export function foundLine(item: InProgressFinding): string {
  return `${thousands(item.found)} found so far`;
}

export function partTitle(part: number, parts: number): string {
  return `Part ${thousands(part)} of ${thousands(parts)}`;
}

export function importProgress(item: InProgressImport): Progress | null {
  if (item.finishing !== null) return phaseProgress(item.finishing.phase, item.finishing.done, item.finishing.total);
  if (item.part === null) return null;
  const counted = item.photos !== null && item.photos_done !== null && item.photos > 0;
  return {
    title: partTitle(item.part, item.parts),
    detail: counted ? `${thousands(item.photos_done ?? 0)} of ${thousands(item.photos ?? 0)} ${item.photos === 1 ? "photo" : "photos"}` : null,
    percent: counted ? share(item.photos_done ?? 0, item.photos) : null,
  };
}

export function backfillProgress(item: InProgressBackfill): Progress {
  const total = item.done + item.left + item.exceptions;
  const halves = [`${thousands(item.left)} left`];
  if (item.exceptions > 0) halves.push(`${thousands(item.exceptions)} ${item.exceptions === 1 ? "needs" : "need"} a look`);
  return { title: `${thousands(item.done)} of ${thousands(total)} done`, detail: halves.join(", "), percent: share(item.done, total) };
}

export function heldLine(item: InProgressHeld): string {
  return `${thousands(item.released)} released, not yet in Immich`;
}

export function downloadProgress(item: InProgressDownload): Progress {
  const sized = item.bytes !== null && item.bytes_done !== null && item.bytes > 0;
  return {
    title: partTitle(item.part, item.parts),
    detail: sized ? `${gb(item.bytes_done ?? 0)} of ${gb(item.bytes ?? 0)} GB` : null,
    percent: sized ? share(item.bytes_done ?? 0, item.bytes) : null,
  };
}

export function workCard(item: InProgressItem): WorkCard {
  switch (item.kind) {
    case "transfer":
      return { key: `transfer-${item.id}`, heading: `Moving photos to ${item.recipient}`, progress: transferProgress(item), line: null, reason: null, link: MOVE_PHOTOS };
    case "finding":
      return { key: `finding-${item.id}`, heading: `Finding photos for a move to ${item.recipient}`, progress: null, line: foundLine(item), reason: item.reason, link: MOVE_PHOTOS };
    case "import":
      return { key: `import-${item.id}`, heading: `Import of the export of ${onDay(item.created_at ?? 0)}`, progress: importProgress(item), line: null, reason: null, link: EXPORTS };
    case "backfill":
      return { key: `backfill-${item.id}`, heading: `Backfill to Immich for ${item.name}`, progress: backfillProgress(item), line: null, reason: null, link: PEOPLE };
    case "held":
      return { key: "held", heading: "Held photos waiting to upload", progress: null, line: heldLine(item), reason: null, link: EXCEPTIONS };
    case "download":
      return { key: `download-${item.id}`, heading: `Downloading the export of ${onDay(item.created_at ?? 0)}`, progress: downloadProgress(item), line: null, reason: null, link: EXPORTS };
  }
}
