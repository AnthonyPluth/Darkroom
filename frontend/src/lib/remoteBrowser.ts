import type { AccountView, BrowserJobView } from "./api-types";
import { failureReason, workerChip } from "./view";

export type Start =
  | { accountId: number; step: "asking"; at: number }
  | { accountId: number; step: "asked"; at: number; jobId: number }
  | { accountId: number; step: "not_needed" }
  | { accountId: number; step: "refused"; message: string };

export type Seen = { accounts: readonly AccountView[]; jobs: readonly BrowserJobView[]; workerLastSeen: number | null; now: number };

export type Opening = { account: AccountView; since: number; browserOpen: boolean };
export type Failed = { account: AccountView; happened: string };

export type Panel =
  | { kind: "viewer" }
  | { kind: "opening"; opening: Opening; slow: boolean }
  | { kind: "no_worker"; opening: Opening; lastSeen: number | null }
  | { kind: "failed"; failed: Failed }
  | { kind: "closed" };

export type Shown = { panel: Panel; opening: Opening[]; failed: Failed | null; needed: AccountView[]; notice: string | null };

export const SLOW_SECONDS = 20;

export function signInPath(accountId: number, fromSetup = false): string {
  return `/browser?${fromSetup ? "from=setup&" : ""}sign_in=${accountId}`;
}

export function askedFor(search: string): number | null {
  const given = new URLSearchParams(search).get("sign_in") ?? "";
  const id = /^[1-9]\d*$/.test(given) ? Number(given) : NaN;
  return Number.isSafeInteger(id) ? id : null;
}

function startedJob(start: Start | null, jobs: readonly BrowserJobView[]): BrowserJobView | undefined {
  return start?.step === "asked" ? jobs.find((job) => job.id === start.jobId) : undefined;
}

function opensNow(job: BrowserJobView): boolean {
  return job.kind === "connect" && (job.status === "queued" || (job.status === "running" && job.message === ""));
}

function openings(start: Start | null, seen: Seen): Opening[] {
  const own = startedJob(start, seen.jobs);
  const pending = start !== null && (start.step === "asking" || (start.step === "asked" && own === undefined)) ? start : null;
  return seen.accounts.flatMap((account) => {
    const job = seen.jobs.find((each) => each.account_id === account.id && opensNow(each));
    const browserOpen = job !== undefined && job.browser_opened !== null;
    if (pending?.accountId === account.id) return [{ account, since: pending.at, browserOpen }];
    if (job === undefined) return [];
    return [{ account, browserOpen, since: start?.step === "asked" && start.jobId === job.id ? start.at : job.created }];
  });
}

function sentence(text: string): string {
  const trimmed = text.trim();
  return /[.!?]$/.test(trimmed) ? trimmed : `${trimmed}.`;
}

function failureOf(start: Start | null, seen: Seen): Failed | null {
  const account = seen.accounts.find((each) => each.id === start?.accountId);
  if (account === undefined || account.session_state !== "needs_sign_in") return null;
  if (start?.step === "refused") return { account, happened: sentence(start.message) };
  const job = startedJob(start, seen.jobs);
  return job?.status === "failed" ? { account, happened: `The browser stopped before the sign-in was done${failureReason(job)}.` } : null;
}

function noticeOf(start: Start | null, seen: Seen): string | null {
  if (start === null) return null;
  const account = seen.accounts.find((each) => each.id === start.accountId);
  if (account === undefined) return start.step === "refused" ? "This link is for a Google account that isn't in Darkroom any more. There is nothing to sign in to." : null;
  if (account.session_state === "needs_sign_in") return null;
  if (start.step === "not_needed") return `${account.email} doesn't need a sign-in. There is nothing to do here.`;
  if (startedJob(start, seen.jobs)?.status === "done") return `${account.email} is signed in. Darkroom is checking its exports now.`;
  return null;
}

function panelOf(first: Opening | undefined, browserOpen: boolean, failed: Failed | null, seen: Seen): Panel {
  if (seen.jobs.some((job) => job.status === "waiting_for_user")) return { kind: "viewer" };
  if (first !== undefined) {
    if (workerChip(seen.workerLastSeen, seen.now).tone !== "ok") return { kind: "no_worker", opening: first, lastSeen: seen.workerLastSeen };
    if (browserOpen) return { kind: "viewer" };
    return { kind: "opening", opening: first, slow: seen.now - first.since >= SLOW_SECONDS };
  }
  if (failed !== null) return { kind: "failed", failed };
  return { kind: seen.jobs.some((job) => job.status === "running") ? "viewer" : "closed" };
}

export function shownBy(start: Start | null, seen: Seen): Shown {
  const all = openings(start, seen);
  const first = all.find((each) => each.account.id === start?.accountId) ?? all[0];
  const failure = all.length > 0 && all.some((each) => each.account.id === start?.accountId) ? null : failureOf(start, seen);
  const panel = panelOf(first, all.some((each) => each.browserOpen), failure, seen);
  const busy = new Set([
    ...all.map((each) => each.account.id),
    ...seen.jobs.filter((job) => job.status === "waiting_for_user").map((job) => job.account_id),
    ...(failure === null ? [] : [failure.account.id]),
  ]);
  return {
    panel,
    opening: all.filter((each) => (panel.kind !== "opening" && panel.kind !== "no_worker") || each !== panel.opening),
    failed: panel.kind === "failed" ? null : failure,
    needed: seen.accounts.filter((account) => account.session_state === "needs_sign_in" && !busy.has(account.id)),
    notice: noticeOf(start, seen),
  };
}
