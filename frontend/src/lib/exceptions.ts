import type { ExceptionRow, Exceptions, PersonView } from "./api-types";
import { actionLabels, holdLabels, isHoldAction } from "./holds";
import { count, when } from "./format";

export type ExceptionState = ExceptionRow["state"];
export type Described = Pick<ExceptionRow, "kind" | "type" | "actions" | "next" | "since" | "person_id" | "source" | "export_id"> & { state: ExceptionState | "finished"; count?: number };
export type ExceptionSource = ExceptionRow["source"];

export const STATES: readonly ExceptionState[] = ["needs_you", "on_it"];
export const SOURCES: readonly ExceptionSource[] = ["import", "kept", "backfill", "pixel"];
export const SHOWN_AT_FIRST = 5;
export const BASE = "/exceptions";
export const POSSIBLE_DUPLICATE = "possible_duplicate";

export const stateLabels: Record<ExceptionState, string> = { needs_you: "Needs you", on_it: "Darkroom is on it" };
export const sourceLabels: Record<ExceptionSource, string> = { import: "Import", kept: "Kept from Review", backfill: "Backfill", pixel: "Pixel" };

const typeLabels: Record<string, string> = {
  ...holdLabels,
  unknown_offset: "Missing time zone",
  decision: "Your decision, being applied",
  skipped: "Skipped",
  readback: "Checking Immich’s copy",
  possible_duplicate: "Possible duplicate",
  waiting_sidecar: "Waiting for a sidecar",
  waiting_export: "Waiting for its export",
  backfill_missing: "File missing",
  backfill_changed: "File changed on disk",
  backfill_unreadable: "Metadata unreadable",
  backfill_name_refused: "Name refused by Immich",
  backfill_live_photo: "Live Photo companion unknown",
  backfill_live_partial: "Live Photo half missing",
  backfill_live_ambiguous: "Live Photo unclear",
  backfill_embedded_motion: "Motion photo",
  backfill_compound_conflict: "Live Photo conflicts in Immich",
  backfill_no_gps: "No location",
  backfill_same_shot: "Same shot",
  backfill_export_unfinished: "Export unfinished",
  backfill_unusable: "Copy unavailable in Immich",
  backfill_unusable_recheck: "Checking Immich’s copy again",
  backfill_pending: "Waiting for Immich",
  backfill_not_in_immich: "Not in Immich",
  backfill_no_source_account: "Google account unknown",
  backfill_pixel_refused: "Pixel copies not moved",
  backfill_unknown_offset: "Missing time zone",
  backfill_no_instant: "Missing capture time",
  backfill_unwritable: "Description can’t be sent",
  backfill_mismatch: "Metadata differs in Immich",
  backfill_not_enriched: "Missing metadata in Immich",
  backfill_not_linked: "Live Photo not linked in Immich",
  backfill_not_settled: "Metadata still differs",
  backfill_owner_declined: "Left out of Immich",
  pixel_transferred: "Moved to another person",
  pixel_not_an_original: "Not matched to an original",
  pixel_other_bytes: "Other bytes in Immich",
  pixel_not_custody: "Not this person’s in Immich",
  pixel_changed: "Immich’s copy changed",
  pixel_immich_unavailable: "Immich unreachable",
  pixel_version_unusable: "Immich version not usable yet",
  pixel_removal_pending: "Duplicate being removed",
  pixel_not_managed: "No Immich version yet",
  pixel_pixel_skipped: "A Pixel skipped it",
};

export function typeLabel(type: string): string {
  if (Object.hasOwn(typeLabels, type)) return typeLabels[type];
  const words = type.replace(/^(backfill|pixel)_/, "").replaceAll("_", " ");
  return `${words.charAt(0).toUpperCase()}${words.slice(1)}`;
}

export type Filters = { state: ExceptionState; type: string | null; person: string | null; source: ExceptionSource | null; exportId?: number | null; compare: number | null };

function isState(value: string | null): value is ExceptionState {
  return value !== null && (STATES as readonly string[]).includes(value);
}

function isSource(value: string | null): value is ExceptionSource {
  return value !== null && (SOURCES as readonly string[]).includes(value);
}

export function filtersOf(search: string): Filters {
  const params = new URLSearchParams(search);
  const state = params.get("state");
  const source = params.get("source");
  const person = params.get("person");
  const asked = params.get("compare");
  const exported = params.get("export");
  const compare = asked === "" ? 0 : Number(asked);
  return {
    state: isState(state) ? state : "needs_you",
    type: params.get("type") || null,
    person: person === "none" || /^\d+$/.test(person ?? "") ? person : null,
    source: isSource(source) ? source : null,
    exportId: /^\d+$/.test(exported ?? "") ? Number(exported) : null,
    compare: asked !== null && Number.isInteger(compare) && (compare > 0 || asked === "") ? compare : null,
  };
}

function query(filters: Omit<Filters, "compare">, always: boolean, extra: Record<string, string> = {}): string {
  const params = new URLSearchParams();
  if (always || filters.state !== "needs_you") params.set("state", filters.state);
  if (filters.type) params.set("type", filters.type);
  if (filters.person) params.set("person", filters.person);
  if (filters.source) params.set("source", filters.source);
  if (filters.exportId != null) params.set("export", String(filters.exportId));
  for (const [key, value] of Object.entries(extra)) params.set(key, value);
  return params.toString();
}

export function addressOf(filters: Omit<Filters, "compare">): string {
  const found = query(filters, false);
  return found ? `${BASE}?${found}` : BASE;
}

export const INTRO = "Nothing is removed until you decide.";

export function filterLine(filters: Pick<Filters, "type" | "person" | "source">, people: readonly Pick<PersonView, "id" | "name">[]): string {
  const parts: string[] = [];
  if (filters.type) parts.push(typeLabel(filters.type));
  if (filters.person) parts.push(personLabel(people, filters.person));
  if (filters.source) parts.push(sourceLabels[filters.source]);
  return parts.join(" · ");
}

export function exportLine(exportId: number): string {
  return `Only the photos of Takeout export #${exportId}.`;
}

export function duplicatesOf(exportId: number): string {
  return addressOf({ state: "needs_you", type: POSSIBLE_DUPLICATE, person: null, source: null, exportId });
}

export type Tally = { needsYou: number; onIt: number };
export const UNCOUNTED = "Couldn't count them here. Open in Exceptions";

export function tallyOf(needsYou: Pick<Exceptions, "counts"> | null, onIt: Pick<Exceptions, "counts"> | null, personId: number): Tally | null {
  if (needsYou === null || onIt === null) return null;
  return { needsYou: needsYou.counts.person[String(personId)] ?? 0, onIt: onIt.counts.person[String(personId)] ?? 0 };
}

export function backfillLink(personId: number, tally: Tally | null): { text: string; path: string } | null {
  const total = tally === null ? null : tally.needsYou + tally.onIt;
  if (total === 0) return null;
  const state: ExceptionState = tally !== null && tally.needsYou === 0 ? "on_it" : "needs_you";
  const path = addressOf({ state, type: null, person: String(personId), source: "backfill" });
  return { text: total === null ? UNCOUNTED : `${count(total, "exception")}, open in Exceptions`, path };
}

export function detailAddress(kind: string, id: number, filters: Omit<Filters, "compare">): string {
  return `${BASE}/${kind}/${id}?${query(filters, true)}`;
}

export function compareAddress(id: number | null, filters: Omit<Filters, "compare">): string {
  const found = query(filters, false);
  return `${BASE}?compare${id === null ? "" : `=${id}`}${found ? `&${found}` : ""}`;
}

export function backFromCompare(filters: Omit<Filters, "compare">): string {
  return addressOf({ ...filters, type: filters.type ?? POSSIBLE_DUPLICATE });
}

export function listAddress(filters: Omit<Filters, "compare">): `/api/exceptions?${string}` {
  return `/api/exceptions?${query(filters, true)}`;
}

export const PAST_THE_LAST_PAGE = 99_999;

export function countAddress(filters: Omit<Filters, "compare">): `/api/exceptions?${string}` {
  return `/api/exceptions?${query(filters, true, { grouped: "0", page: String(PAST_THE_LAST_PAGE) })}`;
}

export function groupAddress(row: ExceptionRow, page: number, exportId: number | null = null): `/api/exceptions?${string}` {
  const person = row.person_id === null ? "none" : String(row.person_id);
  return `/api/exceptions?${query({ state: row.state, type: row.type, person, source: row.source, exportId }, true, { grouped: "0", page: String(page) })}`;
}

export function groupKey(row: ExceptionRow): string {
  return `${row.type}|${row.person_id ?? "none"}|${row.source}`;
}

export function personLabel(people: readonly Pick<PersonView, "id" | "name">[], key: string | number | null): string {
  if (key === null || key === "none") return "Unmatched";
  return people.find((person) => String(person.id) === String(key))?.name ?? "Unknown person";
}

export function rowMeta(row: Described, people: readonly Pick<PersonView, "id" | "name">[]): string {
  const parts = [personLabel(people, row.person_id), sourceLabels[row.source]];
  if (row.export_id !== null) parts.push(`Takeout export #${row.export_id}`);
  return parts.join(" · ");
}

export function placeLine(row: Pick<Described, "source" | "export_id">): string {
  const parts: string[] = [sourceLabels[row.source]];
  if (row.export_id !== null) parts.push(`Takeout export #${row.export_id}`);
  return parts.join(" · ");
}

export function sinceLine(row: Described, now: number): string {
  const at = when(row.since, now).replace(/^(Today|Yesterday)/, (word) => word.toLowerCase());
  if ((row.count ?? 1) > 1) return `Oldest since ${at}`;
  if (row.state === "needs_you" && row.kind === "hold") return `Held since ${at}`;
  if (row.kind === "review") return `Waiting since ${at}`;
  return `Since ${at}`;
}

export function darkroomLine(row: Described): string {
  if (row.state === "on_it") return row.next?.sentence ?? "Darkroom finishes it by itself.";
  if (row.kind === "review") return "Keeps both files aside. Nothing is removed until you decide.";
  if (row.kind === "hold") return row.type === "unknown_offset" ? "Waits for you. It never guesses a time zone." : "Waits for you.";
  return "Does not try it again by itself: backfill runs skip it until you choose.";
}

const youWords: Record<string, string> = {
  offset: "supply the offset",
  use_google: "use Google’s time",
  capture_time: "supply the capture time",
  drop_description: "send it without the description",
  accept: "accept it as it is in Immich",
  record_offset: "record an offset in Darkroom",
  recheck: "check again",
  skip: "skip",
};

function sentence(words: string[]): string {
  const joined = words.length < 2 ? words.join("") : `${words.slice(0, -1).join(", ")}, or ${words[words.length - 1]}`;
  return `${joined.charAt(0).toUpperCase()}${joined.slice(1)}.`;
}

export const BACKFILL_LIVE = ["companion", "split", "half_alone", "accept_parts", "new_live"] as const;
export const BACKFILL_SENDS = ["send_as_is", "capture_time", "safe_name"] as const;
export const BACKFILL_MORE = ["send_new", "send_to_immich", "source_account", "off_pixels", "retry_pixels", "send_alone", "retry_import"] as const;
export const BACKFILL_ACTIONS = [...BACKFILL_LIVE, ...BACKFILL_MORE, ...BACKFILL_SENDS, "check_again", "leave_out"] as const;
export type BackfillAction = (typeof BACKFILL_ACTIONS)[number];
export type BackfillSend = (typeof BACKFILL_SENDS)[number];
export type BackfillLive = (typeof BACKFILL_LIVE)[number];
export type BackfillMore = (typeof BACKFILL_MORE)[number];
export const backfillLabels: Record<BackfillAction, string> = {
  companion: "Choose the companion", split: "Send the still and the video as separate items", half_alone: "Send the half that is here alone",
  accept_parts: "Accept Immich’s parts as they are", new_live: "Send this pair as a new Live Photo",
  send_new: "Send a new copy to this person’s library", send_to_immich: "Send it to Immich", source_account: "Choose the Google account",
  off_pixels: "Leave it off the Pixels", retry_pixels: "Retry moving the Pixel copies", send_alone: "Send without its companions", retry_import: "Retry the export’s import",
  send_as_is: "Send it as it is now", capture_time: "Supply the capture time", safe_name: "Send under a safe name", check_again: "Check again", leave_out: "Leave it out of Immich",
};
const checkAgainWords: Record<string, string> = { backfill_missing: "check again after putting it back", backfill_changed: "check again after putting the old one back" };
const backfillWords: Record<Exclude<BackfillAction, "check_again">, string> = {
  companion: "choose its companion", split: "send the still and the video as separate items", half_alone: "send the half that is here alone",
  accept_parts: "accept Immich’s parts as they are", new_live: "send this pair as a new Live Photo",
  send_new: "send a new copy to this person’s library", send_to_immich: "send it to Immich", source_account: "choose the Google account it came from",
  off_pixels: "leave it off the Pixels", retry_pixels: "retry moving the Pixel copies", send_alone: "send it without its companions", retry_import: "retry the export’s import",
  send_as_is: "send the file as it is now", capture_time: "supply the capture time", safe_name: "send it under a safe name", leave_out: "leave it out of Immich",
};

export function backfillButtons(row: Pick<Described, "kind" | "state" | "actions">): BackfillAction[] {
  return row.state === "needs_you" && row.kind === "backfill" ? BACKFILL_ACTIONS.filter((action) => row.actions.includes(action)) : [];
}

export function backfillSend(actions: readonly string[]): BackfillSend | null {
  return BACKFILL_SENDS.find((action) => actions.includes(action)) ?? null;
}

export function backfillLive(actions: readonly string[]): BackfillLive[] {
  return BACKFILL_LIVE.filter((action) => actions.includes(action));
}

export function backfillMore(actions: readonly string[]): BackfillMore[] {
  return BACKFILL_MORE.filter((action) => actions.includes(action));
}

export function checkable(row: Pick<Described, "kind" | "state" | "actions"> & { id: number | null }): boolean {
  return row.id !== null && backfillButtons(row).some((action) => action === "check_again" || backfillSend([action]) !== null || backfillLive([action]).length > 0
    || (backfillMore([action]).length > 0 && action !== "off_pixels" && action !== "retry_import"));
}

function backfillYou(row: Described): string | null {
  const words = backfillButtons(row).map((action) => action === "check_again" ? (checkAgainWords[row.type] ?? "check again") : backfillWords[action]);
  return words.length ? sentence(words) : null;
}

export function youLine(row: Described): string | null {
  if (row.state !== "needs_you") return null;
  if (row.kind === "review") return "Compare the two, then keep both or reassign.";
  if (row.kind === "backfill") return backfillYou(row);
  if (row.kind !== "hold") return null;
  const words = row.actions.filter((action) => isHoldAction(action) && Object.hasOwn(youWords, action)).map((action) => youWords[action]);
  return words.length ? sentence(words) : null;
}

export function holdButtons(row: ExceptionRow): (keyof typeof actionLabels)[] {
  return row.state === "needs_you" && row.kind === "hold" ? row.actions.filter(isHoldAction) : [];
}

export function photos(count: number): string {
  return `${count} ${count === 1 ? "photo" : "photos"}`;
}

export function heading(state: ExceptionState, total: number): string {
  if (state === "on_it") return `${photos(total)} in progress`;
  return `${photos(total)} ${total === 1 ? "needs" : "need"} you`;
}

export function emptyLine(state: ExceptionState, filtered: boolean): string {
  if (filtered) return "Nothing matches these filters.";
  return state === "on_it" ? "Darkroom has nothing in progress." : "Nothing needs you.";
}

export type Option = { value: string; label: string; count: number };

export function sorted(tally: Record<string, number>, label: (value: string) => string = (value) => value): [string, number][] {
  return Object.entries(tally).sort(([a, x], [b, y]) => y - x || label(a).localeCompare(label(b)));
}

export function sum(tally: Record<string, number>): number {
  return Object.values(tally).reduce((total, count) => total + count, 0);
}

export function typeOptions(tally: Record<string, number>, chosen: string | null): Option[] {
  const options = sorted(tally, typeLabel).map(([value, count]) => ({ value, label: typeLabel(value), count }));
  if (chosen !== null && !Object.hasOwn(tally, chosen)) options.push({ value: chosen, label: typeLabel(chosen), count: 0 });
  return options;
}

export function personOptions(tally: Record<string, number>, people: readonly Pick<PersonView, "id" | "name">[], chosen: string | null): Option[] {
  const options = sorted(tally, (value) => personLabel(people, value)).map(([value, count]) => ({ value, label: personLabel(people, value), count }));
  if (chosen !== null && !Object.hasOwn(tally, chosen)) options.push({ value: chosen, label: personLabel(people, chosen), count: 0 });
  return options;
}

export function sourceOptions(tally: Record<string, number>, chosen: ExceptionSource | null): Option[] {
  return SOURCES.filter((source) => Object.hasOwn(tally, source) || source === chosen).map((source) => ({ value: source, label: sourceLabels[source], count: tally[source] ?? 0 }));
}
