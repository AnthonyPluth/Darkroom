import { apiCall } from "./contract";
import { ignoreFailure } from "./act";
import { countAddress } from "./exceptions";

export const FRESH_MS = 10_000;

class Pending {
  count = $state(0);
  generation = 0;
  askedAt = Number.NEGATIVE_INFINITY;
}

export const pending = new Pending();

export function reservePending(): number {
  pending.askedAt = Date.now();
  return ++pending.generation;
}

export function showPending(generation: number, count: number): void {
  if (generation === pending.generation) {
    pending.count = count;
  }
}

export function releasePending(generation: number): void {
  if (generation === pending.generation) void refreshPending();
}

export async function refreshPending(): Promise<void> {
  const generation = reservePending();
  let count = 0;
  try {
    count = (await apiCall<"GET /api/exceptions">(countAddress({ state: "needs_you", type: null, person: null, source: null }))).total;
  } catch {
    ignoreFailure();
  }
  showPending(generation, count);
}

export function notePending(): Promise<void> {
  return Date.now() - pending.askedAt < FRESH_MS ? Promise.resolve() : refreshPending();
}
