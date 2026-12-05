import type { ExceptionBackfill, ExceptionBackfillDecision, ExceptionDecision, ExceptionDetail, ExceptionEvent, ExceptionReceipt, ExceptionRun, ExceptionStep, PersonView } from "./api-types";
import type { Tone } from "../components/Chip.svelte";
import { addressOf, BASE, backfillLabels, filtersOf, rowMeta, sinceLine, stateLabels, typeLabel, youLine, type ExceptionState } from "./exceptions";
import { ago, lasted, timeOfDay, when } from "./format";
import { actionLabels, holdFacts, offset, type HoldShape } from "./holds";
import { wallClock } from "./review";
import { isOpen, outcomeOf } from "./runs.svelte";

type People = readonly Pick<PersonView, "id" | "name">[];
export type Fact = { label: string; value: string; code: string | null; muted?: boolean };
export type Moment = { at: number; when: string; text: string; code: string | null; tone: "ok" | "warn" | "bad" | "neutral" | "next" };

const OPEN_DECISION: readonly ExceptionDecision["state"][] = ["recorded", "applied"];
const DECLINED = "In Immich’s trash";
const STEP_SECONDS_WORDS = "4 minutes";
const TICK_EVENTS = ["managed_hold_resolved", "managed_hold_applied", "managed_hold_undone", "managed_hold_auto_recorded", "backfill_left_out", "backfill_left_out_undone",
  "backfill_send_as_is", "backfill_capture_time", "backfill_safe_name", "backfill_companion", "backfill_split", "backfill_half_alone", "backfill_accept_parts",
  "backfill_new_live", "backfill_send_new", "backfill_send_to_immich", "backfill_source_account", "backfill_off_pixels", "backfill_retry_pixels", "backfill_send_alone"];
const LEFT_OUT = "backfill_owner_declined";

const backfillOutcomes: Record<ExceptionBackfill["outcome"], string> = {
  mapped: "In Immich",
  exception: "Needs you",
  covered: "Inside its Live Photo’s still",
  declined: DECLINED,
  owner_declined: "Left out of Immich",
};

const receiptLabels: Record<ExceptionReceipt["state"], string> = {
  prepared: "Prepared, not sent yet",
  outcome_unknown: "Sent, outcome unknown",
  returned: "Returned by Immich",
  bytes_verified: "Bytes verified",
  metadata_verified: "Metadata verified",
  committed: "Finished",
};

const outcomeWords: Record<NonNullable<ExceptionStep["outcome"]>, string> = { done: "done", unchanged: "unchanged", failed: "failed", not_reached: "not reached" };

const resultWords: Record<string, string> = {
  cleared: "the hold cleared.",
  rechecked: "checked again.",
  still_differs: "Immich still shows different metadata.",
  still_unusable: "Immich still can’t provide a usable copy.",
};

const eventWords: Record<string, string> = {
  managed_enrichment_gap: "Kept what Immich’s copy lacks, for enrichment.",
  managed_hold_released: "Released from its hold.",
  managed_release_unreadable: "The kept copy could not be read; Darkroom waits longer before each try.",
  managed_hold_auto_google: "Google’s time was used as the capture time.",
  same_shot_released: "Released from its same-shot hold.",
};

const runHints: Record<string, string> = {
  read_back: "Reads Immich’s copy back now.",
  apply: "Applies the decision now.",
  send: "Sends the photo with the decision now.",
};

function day(then: number, now: number): string {
  return when(then, now).replace(/^(Today|Yesterday)/, (word) => word.toLowerCase());
}

function capitalized(words: string): string {
  return `${words.charAt(0).toUpperCase()}${words.slice(1)}`;
}

function nameOf(people: People, id: number | null): string {
  return people.find((person) => person.id === id)?.name ?? "a person";
}

export function backTo(search: string, state: ExceptionDetail["state"] | null): { href: string; label: string } {
  const fromList = new URLSearchParams(search).has("state");
  const filters = filtersOf(search);
  const tab: ExceptionState | null = fromList ? filters.state : state === "needs_you" || state === "on_it" ? state : null;
  if (tab === null) return { href: BASE, label: "← Exceptions" };
  const kept = fromList ? filters : { type: null, person: null, source: null, exportId: null };
  return { href: addressOf({ state: tab, type: kept.type, person: kept.person, source: kept.source, exportId: kept.exportId }), label: `← Exceptions · ${stateLabels[tab]}` };
}

export function openDecision(detail: ExceptionDetail): ExceptionDecision | null {
  if (detail.state !== "on_it") return null;
  return detail.hold?.decisions.filter((decision) => OPEN_DECISION.includes(decision.state)).at(-1) ?? null;
}

export function metaLine(detail: ExceptionDetail, people: People, now: number): string {
  const decision = openDecision(detail);
  const since = decision ? `${actionLabels[decision.action]} chosen ${ago(decision.decided_at, now)}` : sinceLine(detail, now);
  return `${rowMeta(detail, people)} · ${since}`;
}

export function chipOf(detail: ExceptionDetail): { tone: Tone; label: string } {
  if (detail.state === "finished") {
    if (detail.type === LEFT_OUT) return { tone: "neutral", label: typeLabel(LEFT_OUT) };
    return detail.type === "declined" || detail.type === "backfill_declined" ? { tone: "neutral", label: DECLINED } : { tone: "ok", label: "Finished" };
  }
  return { tone: detail.state === "needs_you" ? "warn" : "neutral", label: typeLabel(detail.type) };
}

export function stepLine(step: ExceptionStep, now: number): string | null {
  if (step.last_step === null || step.outcome === null) return null;
  const next = step.next_try_at !== null && step.next_try_at > now ? step.next_try_at : null;
  let line: string;
  if (step.outcome === "unchanged") {
    const tries = step.tries ?? 1;
    const tried = `Tried ${tries === 1 ? "once" : `${tries} times`} without a change`;
    line = next === null ? `${tried}; it is tried again in the next tick.`
      : `${tried}, so it now waits ${lasted(next - (step.last_try_at ?? now))} before the next try (about ${timeOfDay(next)}).`;
  } else if (step.outcome === "not_reached") {
    line = `Not reached in the last tick: its step used its own ${STEP_SECONDS_WORDS} first.`;
  } else if (step.outcome === "failed") {
    const at = step.last_try_at === null ? "" : `, ${day(step.last_try_at, now)}`;
    line = `The last try failed${at}. ${next === null ? "It is tried again in the next tick." : `Next try about ${timeOfDay(next)}.`}`;
  } else {
    line = step.last_try_at === null ? "Last handled in the import tick." : `Last handled ${day(step.last_try_at, now)}.`;
  }
  const before = step.tick_started_at !== null && step.step_started_at !== null ? step.step_started_at - step.tick_started_at : 0;
  return before >= 60 ? `${line} The tick spent ${lasted(before)} on earlier steps before this photo’s.` : line;
}

export function runHint(detail: ExceptionDetail): string {
  const step = detail.next?.step ?? "";
  return `${Object.hasOwn(runHints, step) ? runHints[step] : "Runs its step now."} The result shows here when it is done.`;
}

export function youText(detail: ExceptionDetail): string | null {
  if (detail.state === "on_it") return "Nothing is needed now.";
  return youLine(detail);
}

function chosen(decision: ExceptionDecision): string {
  const parts: string[] = [actionLabels[decision.action]];
  if (decision.taken_local !== null) parts.push(wallClock(decision.taken_local) ?? decision.taken_local);
  if (decision.offset_minutes !== null) parts.push(offset(decision.offset_minutes));
  return parts.join(" ");
}

function decidedBy(decision: ExceptionDecision, people: People): string | null {
  if (decision.made_by === "darkroom") return "Darkroom";
  if (decision.made_by === "person") return nameOf(people, decision.decided_by_person_id);
  return null;
}

function copyInImmich(receipt: ExceptionReceipt, now: number): Fact | null {
  if (receipt.upload_outcome === null) return null;
  const sent = receipt.upload_outcome === "created" ? "Sent by Darkroom" : "Already in Immich";
  const verified = receipt.bytes_verified_at === null ? "" : `, bytes verified ${day(receipt.bytes_verified_at, now)}`;
  return { label: "Copy in Immich", value: `${sent}${verified}`, code: `upload_outcome ${receipt.upload_outcome}` };
}

function sentWith(decision: ExceptionBackfillDecision): Fact | null {
  if (decision.action === "capture_time" && decision.taken_local !== null) {
    return { label: "Capture time sent", value: `${decision.taken_local.replace("T", " ")} ${offset(decision.offset_minutes)}`, code: "XMP" };
  }
  if (decision.action === "safe_name" && decision.upload_name !== null) return { label: "Name sent", value: decision.upload_name, code: "the file keeps its name" };
  if (decision.action === "send_as_is" && decision.sha1 !== null) return { label: "Checksum now", value: decision.sha1, code: `was ${decision.prior_sha1 ?? "unknown"}` };
  if (decision.action === "companion" && decision.companion !== null) return { label: "Paired with", value: decision.companion, code: `backfill ${decision.companion_id ?? "unknown"}` };
  if (decision.action === "source_account" && decision.account_id !== null) {
    return { label: "Google account", value: decision.account ?? "An account Darkroom no longer has", code: `account ${decision.account_id}` };
  }
  return null;
}

function backfillFacts(backfill: ExceptionBackfill, people: People, now: number): Fact[] {
  const facts: Fact[] = [{ label: "Outcome", value: backfillOutcomes[backfill.outcome], code: backfill.outcome }];
  if (backfill.reason !== null) facts.push({ label: "Reason", value: typeLabel(`backfill_${backfill.reason}`), code: backfill.reason });
  facts.push({ label: "Last checked", value: day(backfill.checked_at, now), code: null });
  const decision = backfill.decisions.at(-1);
  if (decision) {
    const undone = decision.undone_at === null ? [] : [`undone by ${nameOf(people, decision.undone_by)}`];
    facts.push({
      label: "Decision", value: [backfillLabels[decision.action], `by ${nameOf(people, decision.decided_by)}`, day(decision.decided_at, now), ...undone].join(", "),
      code: [decision.action, `was ${decision.prior_reason}`, ...(decision.undone_at === null ? [] : ["undone"])].join(" · "),
    });
    const sent = sentWith(decision);
    if (sent) facts.push(sent);
  }
  return facts;
}

export function detailFacts(detail: ExceptionDetail, people: People, now: number): Fact[] {
  if (detail.backfill) return backfillFacts(detail.backfill, people, now);
  const hold = detail.hold;
  if (!hold) return [];
  const facts: Fact[] = [{ label: "Hold", value: hold.hold === "declined" ? DECLINED : typeLabel(hold.hold), code: hold.hold }];
  if (hold.hold !== "declined") {
    const shape: HoldShape = { hold: hold.hold, facts: hold.facts, bytes_verified_at: hold.receipt.bytes_verified_at };
    for (const [label, value] of holdFacts(shape)) {
      facts.push({ label, value, code: label === "Fields that differ" ? (hold.facts?.differs ?? []).join(", ") || null : null });
    }
  }
  const copy = copyInImmich(hold.receipt, now);
  if (copy) facts.push(copy);
  facts.push({ label: "Receipt", value: receiptLabels[hold.receipt.state], code: `#${hold.receipt.id} · ${hold.receipt.state}` });
  facts.push({ label: "Sends", value: String(hold.receipt.send_attempts), code: `send_attempts ${hold.receipt.send_attempts}` });
  const decision = hold.decisions.at(-1);
  if (decision) {
    const who = decidedBy(decision, people);
    facts.push({
      label: "Decision", value: [chosen(decision), who === null ? null : `by ${who}`, day(decision.decided_at, now)].filter((part) => part !== null).join(", "),
      code: [decision.action, decision.state, decision.result].filter((part) => part !== null).join(" · "),
    });
  }
  const step = detail.step;
  if (step.last_step !== null && step.outcome !== null) {
    const at = step.last_try_at === null ? "" : `, ${day(step.last_try_at, now)}`;
    facts.push({ label: "Last step", value: `${capitalized(step.last_step)}${at}: ${outcomeWords[step.outcome]}`, code: `${step.last_step} · ${step.outcome} · tries ${step.tries ?? 0}` });
  }
  if (hold.reads) facts.push({ label: "Reads left", value: `${Math.max(0, hold.reads.of - hold.reads.done)} of ${hold.reads.of}, then back to Needs you`, code: null, muted: true });
  if (hold.enrichment_gap) {
    const fields = hold.enrichment_gap.differs;
    const words = fields.map((field) => field.replaceAll("_", " ")).join(", ");
    facts.push({ label: "Enrichment gap", value: `${capitalized(words) || "None"}${hold.enrichment_gap.filled_at === null ? "" : ", filled"}`, code: fields.join(", ") || null });
  }
  return facts;
}

function moment(at: number, now: number, text: string, code: string | null, tone: Moment["tone"]): Moment {
  return { at, when: when(at, now), text, code, tone };
}

function receiptMoments(receipt: ExceptionReceipt, now: number): Moment[] {
  const found: Moment[] = [];
  if (receipt.bytes_verified_at !== null) {
    const text = receipt.upload_outcome === "duplicate" ? "Found in Immich; the bytes match." : "Sent to Immich; the bytes match.";
    found.push(moment(receipt.bytes_verified_at, now, text, `upload ${receipt.upload_outcome ?? "unknown"} · bytes_verified`, "ok"));
  }
  if (receipt.metadata_verified_at !== null) found.push(moment(receipt.metadata_verified_at, now, "Immich’s copy shows what Darkroom sent.", "metadata_verified", "ok"));
  if (receipt.committed_at !== null) found.push(moment(receipt.committed_at, now, "Finished in Immich.", "committed", "ok"));
  return found;
}

function decisionMoments(decision: ExceptionDecision, people: People, now: number): Moment[] {
  const who = decidedBy(decision, people);
  const text = who === "Darkroom" ? `Darkroom chose ${chosen(decision)} by itself.` : who === null ? `${chosen(decision)} was chosen.` : `${capitalized(who)} chose ${chosen(decision)}.`;
  const found = [moment(decision.decided_at, now, text, `${decision.action} · ${decision.hold}`, "neutral")];
  if (decision.applied_at !== null) {
    const result = decision.result;
    const failed = result !== null && (result.startsWith("still_") || result.startsWith("rehold:"));
    const words = result === null ? null : Object.hasOwn(resultWords, result) ? resultWords[result] : result.startsWith("rehold:") ? `held again, ${typeLabel(result.slice(7)).toLowerCase()}.` : null;
    found.push(moment(decision.applied_at, now, words === null ? "Applied." : `Applied: ${words}`, ["applied", result].filter((part) => part !== null).join(" · "), failed ? "warn" : "ok"));
  }
  if (decision.undone_at !== null) found.push(moment(decision.undone_at, now, "Undone.", "undone", "neutral"));
  return found;
}

const decidedWords: Record<ExceptionBackfillDecision["action"], string> = {
  leave_out: "left it out of Immich.", send_as_is: "chose to send the file as it is now.", capture_time: "supplied the capture time.", safe_name: "chose to send it under a safe name.",
  companion: "chose its companion.", split: "chose to send the still and the video as separate items.", half_alone: "chose to send the half that is here alone.",
  accept_parts: "accepted Immich’s parts as they are.", new_live: "chose to send this pair as a new Live Photo.",
  send_new: "chose to send a new copy to this person’s library.", send_to_immich: "chose to send it to Immich.", source_account: "chose the Google account it came from.",
  off_pixels: "chose to leave it off the Pixels.", retry_pixels: "asked Darkroom to retry moving the Pixel copies.", send_alone: "chose to send it without its companions.",
};

function leftOutMoments(decision: ExceptionBackfillDecision, people: People, now: number): Moment[] {
  const text = `${capitalized(nameOf(people, decision.decided_by))} ${decidedWords[decision.action]}`;
  const found = [moment(decision.decided_at, now, text, `${decision.action} · ${decision.prior_reason}`, "neutral")];
  if (decision.undone_at !== null) found.push(moment(decision.undone_at, now, `${capitalized(nameOf(people, decision.undone_by))} undid it: back in Needs you.`, "undone", "neutral"));
  return found;
}

function eventMoment(event: ExceptionEvent, now: number): Moment {
  const text = Object.hasOwn(eventWords, event.type) ? eventWords[event.type] : `${capitalized(event.type.replaceAll("_", " "))}.`;
  return moment(event.time, now, text, [event.type, event.detail].filter((part) => part !== null).join(" · "), "neutral");
}

function runMoment(run: ExceptionRun, people: People, now: number): Moment {
  const who = run.asked_by === null ? "Darkroom" : capitalized(nameOf(people, run.asked_by));
  if (isOpen(run)) {
    return moment(run.asked_at, now, [`${who} asked to run it now.`, run.result].filter((part) => part !== null).join(" "), `run now · ${run.state}`, "neutral");
  }
  const outcome = outcomeOf(run);
  const text = [`${who} ran it now.`, run.result].filter((part) => part !== null).join(" ");
  return moment(run.finished_at ?? run.asked_at, now, text, `run now · ${run.step ?? run.kind} · ${outcome}`, outcome === "failed" ? "bad" : outcome === "done" ? "ok" : "neutral");
}

function stepMoment(step: ExceptionStep, now: number): Moment | null {
  if (step.last_step === null || step.outcome === null || step.last_try_at === null || step.tick_started_at === null) return null;
  const tone = step.outcome === "failed" ? "bad" : step.outcome === "done" ? "ok" : "neutral";
  return moment(step.last_try_at, now, `${capitalized(step.last_step)} in the import tick: ${outcomeWords[step.outcome]}.`, `${step.last_step} · ${step.outcome} · tries ${step.tries ?? 0}`, tone);
}

export function timelineOf(detail: ExceptionDetail, people: People, now: number): Moment[] {
  const hold = detail.hold;
  const found: Moment[] = [
    ...(hold ? receiptMoments(hold.receipt, now) : []),
    ...(hold?.decisions ?? []).flatMap((decision) => decisionMoments(decision, people, now)),
    ...(detail.backfill?.decisions ?? []).flatMap((decision) => leftOutMoments(decision, people, now)),
    ...detail.events.filter((event) => !TICK_EVENTS.includes(event.type)).map((event) => eventMoment(event, now)),
    ...detail.runs.map((run) => runMoment(run, people, now)),
  ];
  const step = stepMoment(detail.step, now);
  if (step) found.push(step);
  const ordered = found.map((entry, index) => ({ entry, index })).sort((a, b) => a.entry.at - b.entry.at || a.index - b.index).map(({ entry }) => entry);
  if (detail.state === "on_it" && detail.next) {
    const due = detail.step.next_try_at ?? detail.next.due_at;
    const ahead = due !== null && due > now ? due : null;
    ordered.push({ at: ahead ?? now, when: ahead === null ? "Next" : `Next, about ${timeOfDay(ahead)}`, text: detail.next.sentence, code: null, tone: "next" });
  }
  return ordered;
}
