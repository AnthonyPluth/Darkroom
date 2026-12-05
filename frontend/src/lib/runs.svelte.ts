import type { ExceptionRow, ExceptionRun, ImportTick } from "./api-types";
import { apiCall } from "./contract";
import { ago, lasted, timeOfDay, when } from "./format";

export const RUNNABLE: readonly string[] = ["hold", "backfill"];
export const polling = { ms: 2000, per: 20 };
export const CHECK_FAILED = "Couldn't check on the run";
export const RUN_FAILED = "Couldn't run it now";

export type RunView = {
  latest: ExceptionRun | null; busy: boolean; error: string; last: string | null; start: () => Promise<void>; resume: () => Promise<void>;
  follow: (run: ExceptionRun) => Promise<void>;
};

const RANK: Record<ExceptionRun["state"], number> = { queued: 0, running: 1, done: 2, failed: 2 };
const OUTCOMES: [NonNullable<ExceptionRun["outcome"]>, (n: number) => string][] = [
  ["done", (n) => `${n} done`],
  ["unchanged", (n) => `${n} unchanged`],
  ["nothing", (n) => `${n} with nothing to run`],
  ["failed", (n) => `${n} failed`],
];

export function runnable(row: Pick<ExceptionRow, "kind" | "type" | "id" | "ids"> & Partial<Pick<ExceptionRow, "count">> & { state: string }): boolean {
  return row.state === "on_it" && RUNNABLE.includes(row.kind) && row.type !== "skipped" && (row.id !== null || row.ids.length > 0);
}

export function runKey(kind: string, id: number): string {
  return `${kind}-${id}`;
}

export function isOpen(run: ExceptionRun): boolean {
  return run.state === "queued" || run.state === "running";
}

export function newer(kept: ExceptionRun | null | undefined, found: ExceptionRun | null | undefined): ExceptionRun | null {
  if (!kept) return found ?? null;
  if (!found) return kept;
  if (kept.id !== found.id) return found.id > kept.id ? found : kept;
  return RANK[found.state] >= RANK[kept.state] ? found : kept;
}

export function failedRun(run: ExceptionRun): boolean {
  return run.state === "failed" || run.outcome === "failed";
}

export function ranLine(run: ExceptionRun | null, now: number): string | null {
  if (run === null) return null;
  if (isOpen(run) || run.outcome === "nothing") return run.result;
  return `Ran now, ${ago(run.finished_at ?? run.asked_at, now)}: ${run.result ?? ""}`;
}

export function ranAtLine(run: ExceptionRun | null): string | null {
  if (run === null) return null;
  if (isOpen(run) || run.outcome === "nothing") return run.result;
  return `Ran now at ${timeOfDay(run.finished_at ?? run.asked_at)}: ${run.result ?? ""}`;
}

export function outcomeOf(run: ExceptionRun): NonNullable<ExceptionRun["outcome"]> {
  return run.state === "failed" ? "failed" : (run.outcome ?? "done");
}

export function tally(runs: readonly ExceptionRun[]): string {
  const parts = OUTCOMES.map(([outcome, words]) => [runs.filter((run) => outcomeOf(run) === outcome).length, words] as const)
    .filter(([n]) => n > 0).map(([n, words]) => words(n));
  return parts.length ? parts.join(", ") : "nothing to run";
}

export function finishedAt(runs: readonly ExceptionRun[], fallback: number): number {
  return runs.reduce((latest, run) => Math.max(latest, run.finished_at ?? run.asked_at), runs.length ? 0 : fallback);
}

export function nextTry(due: number | null | undefined, now: number): string | null {
  if (due === null || due === undefined || due <= now) return null;
  const left = due - now;
  return left < 60 ? "Next try in under a minute." : `Next try in about ${lasted(left)}.`;
}

function finishedOn(then: number, now: number): string {
  const day = when(then, now);
  if (day.startsWith("Today ")) return `at ${timeOfDay(then)}`;
  return day.startsWith("Yesterday ") ? `yesterday ${timeOfDay(then)}` : day;
}

export function tickLine(tick: ImportTick, now: number): string {
  const last = tick.finished_at === null ? null : `Last tick finished ${finishedOn(tick.finished_at, now)}, its hold steps first.`;
  if (tick.running) return last === null ? "A tick is running now, its hold steps first." : `${last} A tick is running now.`;
  return last === null ? "Next tick in under a minute." : `${last} Next tick in under a minute.`;
}

const sleep = (ms: number) => new Promise<void>((done) => setTimeout(done, ms));

export async function askRun(kind: string, id: number, watch: RunWatch): Promise<number> {
  const { run } = await apiCall<"POST /api/exceptions/{kind}/{id}/run">(`/api/exceptions/${kind}/${id}/run`, { method: "POST", failed: RUN_FAILED });
  watch.note(run);
  return run.id;
}

export class RunWatch {
  runs = $state.raw<Record<string, ExceptionRun>>({});
  private stopped = false;

  note(found: ExceptionRun): void {
    const key = runKey(found.kind, found.item_id);
    const kept = newer(this.runs[key], found);
    if (kept !== this.runs[key]) this.runs = { ...this.runs, [key]: kept! };
  }

  latest(kind: string, id: number, listed: ExceptionRun | null): ExceptionRun | null {
    return newer(this.runs[runKey(kind, id)], listed);
  }

  async follow(ids: readonly number[]): Promise<ExceptionRun[] | null> {
    const ended: Record<number, ExceptionRun> = {};
    const order = [...ids].sort((a, b) => a - b);
    let left = order;
    for (;;) {
      const round = left.slice(0, polling.per);
      for (const id of round) {
        if (this.stopped) return null;
        const { run } = await apiCall<"GET /api/exceptions/runs/{id}">(`/api/exceptions/runs/${id}`, { failed: CHECK_FAILED });
        if (this.stopped) return null;
        this.note(run);
        if (!isOpen(run)) ended[id] = run;
      }
      left = [...left.slice(round.length), ...round].filter((id) => !(id in ended));
      if (!left.length) return order.flatMap((id) => ended[id] ?? []);
      await sleep(polling.ms);
    }
  }

  stop(): void {
    this.stopped = true;
  }
}
