import { afterEach, describe, expect, it, vi } from "vitest";
import type { ExceptionRow, ExceptionRun } from "./api-types";
import { apiCall } from "./contract";
import { RunWatch, finishedAt, newer, nextTry, outcomeOf, polling, ranAtLine, ranLine, runnable, tally, tickLine } from "./runs.svelte";
import { timeOfDay } from "./format";

vi.mock("./contract", () => ({ apiCall: vi.fn() }));

const NOW = 1_781_524_800;
const run = (extra: Partial<ExceptionRun> = {}): ExceptionRun => ({
  id: 5, kind: "hold", item_id: 7, state: "queued", asked_by: null, asked_at: NOW - 600, started_at: null, finished_at: null, step: null, outcome: null, result: null, ...extra,
});
const row: ExceptionRow = {
  kind: "hold", id: 7, type: "decision", state: "on_it", person_id: 1, source: "import", export_id: null, name: "IMG_1.JPG", since: NOW, wrong: "", next: null, retried: true,
  actions: [], last_run: null, count: 1, ids: [7],
};

describe("which rows can run now", () => {
  it("are on-it holds and backfill items, alone or grouped, but not a skipped photo or another kind", () => {
    expect(runnable(row)).toBe(true);
    expect(runnable({ ...row, kind: "backfill", type: "backfill_pending" })).toBe(true);
    expect(runnable({ ...row, id: null, count: 5, ids: [1, 2, 3, 4, 5] })).toBe(true);
    expect(runnable({ ...row, id: null, ids: [] })).toBe(false);
    expect(runnable({ ...row, type: "skipped" })).toBe(false);
    expect(runnable({ ...row, state: "needs_you" })).toBe(false);
    for (const kind of ["review", "pixel", "part_entry"] as const) expect(runnable({ ...row, kind })).toBe(false);
  });
});

describe("the newer of two answers about a run", () => {
  it("is the later run, then the further state, and never an earlier state of the same run", () => {
    expect(newer(null, run())).toEqual(run());
    expect(newer(run(), undefined)).toEqual(run());
    expect(newer(run({ id: 6 }), run({ id: 5, state: "done" }))?.id).toBe(6);
    expect(newer(run({ state: "done" }), run({ state: "running" }))?.state).toBe("done");
    expect(newer(run({ state: "running" }), run({ state: "failed" }))?.state).toBe("failed");
    expect(newer(run({ state: "running" }), run({ state: "running", result: "Waiting." }))?.result).toBe("Waiting.");
  });
});

describe("the lines a run gives", () => {
  it("is the server's waiting line while open and its result once ended", () => {
    expect(ranLine(null, NOW)).toBeNull();
    expect(ranLine(run(), NOW)).toBeNull();
    expect(ranLine(run({ state: "running", result: "Waiting." }), NOW)).toBe("Waiting.");
    expect(ranLine(run({ state: "done", finished_at: NOW - 60, result: "Backfill: Immich holds it now." }), NOW)).toBe("Ran now, 1 minute ago: Backfill: Immich holds it now.");
    expect(ranLine(run({ state: "failed", result: "Stopped." }), NOW)).toBe("Ran now, 10 minutes ago: Stopped.");
    expect(ranLine(run({ result: "Waiting for this person's backfill batch to finish." }), NOW)).toBe("Waiting for this person's backfill batch to finish.");
    expect(ranLine(run({ state: "done", outcome: "nothing", finished_at: NOW, result: "Nothing to run now." }), NOW)).toBe("Nothing to run now.");
  });

  it("says at what time it ran, for the detail view, and nothing while it is open", () => {
    expect(ranAtLine(null)).toBeNull();
    expect(ranAtLine(run({ state: "running", result: "Waiting for the import tick to finish with this photo." }))).toBe("Waiting for the import tick to finish with this photo.");
    const ended = run({ state: "done", outcome: "unchanged", finished_at: NOW - 60, result: "Saved decision: Immich still differs." });
    expect(ranAtLine(ended)).toBe(`Ran now at ${timeOfDay(NOW - 60)}: Saved decision: Immich still differs.`);
    expect(ranAtLine(run({ result: "Waiting for this person's Immich account to finish another photo." }))).toBe("Waiting for this person's Immich account to finish another photo.");
    const gaveUp = "This person's backfill batch kept running for an hour, so this run did not start. Darkroom tries again on its next backfill run.";
    expect(ranAtLine(run({ state: "done", outcome: "nothing", finished_at: NOW, result: gaveUp }))).toBe(gaveUp);
  });

  it("counts a batch by outcome, a failed state as failed", () => {
    expect(tally([])).toBe("nothing to run");
    expect(tally([run({ state: "done", outcome: "unchanged" }), run({ state: "failed" }), run({ state: "done", outcome: "nothing" }), run({ state: "done" })]))
      .toBe("1 done, 1 unchanged, 1 with nothing to run, 1 failed");
    expect(outcomeOf(run({ state: "failed", outcome: "done" }))).toBe("failed");
    expect(finishedAt([run({ finished_at: NOW - 5 }), run({ finished_at: null })], NOW)).toBe(NOW - 5);
    expect(finishedAt([], NOW)).toBe(NOW);
  });

  it("says when the next try is due only when it is still ahead", () => {
    expect(nextTry(null, NOW)).toBeNull();
    expect(nextTry(undefined, NOW)).toBeNull();
    expect(nextTry(NOW, NOW)).toBeNull();
    expect(nextTry(NOW + 59, NOW)).toBe("Next try in under a minute.");
    expect(nextTry(NOW + 7200, NOW)).toBe("Next try in about 2 hours.");
  });

  it("says when the last tick finished and whether one runs now", () => {
    expect(tickLine({ running: false, finished_at: NOW - 300 }, NOW)).toBe("Last tick finished at 11:55, its hold steps first. Next tick in under a minute.");
    expect(tickLine({ running: true, finished_at: NOW - 300 }, NOW)).toBe("Last tick finished at 11:55, its hold steps first. A tick is running now.");
    expect(tickLine({ running: true, finished_at: null }, NOW)).toBe("A tick is running now, its hold steps first.");
    expect(tickLine({ running: false, finished_at: null }, NOW)).toBe("Next tick in under a minute.");
  });

  it("names the day of the last tick once it is not today, so a tick failing since then doesn't read as recent", () => {
    expect(tickLine({ running: false, finished_at: NOW - 86_400 }, NOW)).toBe("Last tick finished yesterday 12:00, its hold steps first. Next tick in under a minute.");
    expect(tickLine({ running: false, finished_at: NOW - 3 * 86_400 }, NOW)).toBe("Last tick finished Fri 12:00, its hold steps first. Next tick in under a minute.");
    expect(tickLine({ running: true, finished_at: NOW - 30 * 86_400 }, NOW)).toBe("Last tick finished 16 May 12:00, its hold steps first. A tick is running now.");
  });
});

describe("following many runs at once", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(apiCall).mockReset();
  });

  it("reads at most a fixed number of open runs each round, oldest first, then the rest in turn, until all have ended", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    const reads: Record<number, number> = {};
    const asked: number[] = [];
    vi.mocked(apiCall).mockImplementation((async (path: string) => {
      const id = Number(path.split("/").pop());
      asked.push(id);
      reads[id] = (reads[id] ?? 0) + 1;
      const ended = reads[id] >= 2;
      return { run: run({ id, item_id: 1000 + id, state: ended ? "done" : "running", outcome: ended ? "done" : null, finished_at: ended ? NOW : null }) };
    }) as typeof apiCall);
    const ids = Array.from({ length: polling.per * 2 + 5 }, (_, i) => 100 - i);
    const watch = new RunWatch();
    const following = watch.follow(ids);
    await vi.advanceTimersByTimeAsync(0);
    const sorted = [...ids].sort((a, b) => a - b);
    expect(asked).toEqual(sorted.slice(0, polling.per));
    await vi.advanceTimersByTimeAsync(polling.ms);
    expect(asked.slice(polling.per)).toEqual(sorted.slice(polling.per, polling.per * 2));
    await vi.advanceTimersByTimeAsync(polling.ms);
    expect(asked.slice(polling.per * 2)).toEqual([...sorted.slice(polling.per * 2), ...sorted.slice(0, polling.per - 5)]);
    await vi.advanceTimersByTimeAsync(polling.ms * 10);
    const ended = await following;
    expect(ended?.map((each) => each.id)).toEqual(sorted);
    expect(Object.values(reads).every((n) => n === 2)).toBe(true);
    expect(watch.latest("hold", 1000 + sorted[0], null)?.state).toBe("done");
  });
});
