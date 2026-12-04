import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiCall } from "./contract";
import { pending, refreshPending, releasePending, reservePending, showPending } from "./pending.svelte";

vi.mock("./contract", () => ({ apiCall: vi.fn() }));

type Settle = { resolve: (count: number) => void; reject: (error: Error) => void };

function deferredCalls(): Settle[] {
  const calls: Settle[] = [];
  vi.mocked(apiCall).mockImplementation(
    () =>
      new Promise((resolve, reject) => {
        calls.push({ resolve: (count) => resolve({ total: count } as never), reject });
      }) as never,
  );
  return calls;
}

describe("refreshPending", () => {
  beforeEach(() => {
    vi.mocked(apiCall).mockReset();
    showPending(reservePending(), 0);
  });

  it("counts again when the latest load gives back its turn, and leaves a newer one alone", async () => {
    const calls = deferredCalls();
    const held = reservePending();
    releasePending(held);
    expect(calls).toHaveLength(1);
    calls[0].resolve(6);
    await vi.waitFor(() => expect(pending.count).toBe(6));
    const older = reservePending();
    reservePending();
    releasePending(older);
    expect(calls).toHaveLength(1);
  });

  it("shows the count the server answers", async () => {
    const calls = deferredCalls();
    const done = refreshPending();
    calls[0].resolve(4);
    await done;
    expect(pending.count).toBe(4);
  });

  it("keeps the newer count when an earlier refresh answers last", async () => {
    const calls = deferredCalls();
    const earlier = refreshPending();
    const later = refreshPending();
    calls[1].resolve(2);
    await later;
    calls[0].resolve(9);
    await earlier;
    expect(pending.count).toBe(2);
  });

  it("does not let an earlier refresh's failure reset a newer count", async () => {
    const calls = deferredCalls();
    const earlier = refreshPending();
    const later = refreshPending();
    calls[1].resolve(3);
    await later;
    calls[0].reject(new Error("offline"));
    await earlier;
    expect(pending.count).toBe(3);
  });

  it("keeps the count the Exceptions page shows over a refresh started before it", async () => {
    const calls = deferredCalls();
    const earlier = refreshPending();
    showPending(reservePending(), 5);
    calls[0].resolve(8);
    await earlier;
    expect(pending.count).toBe(5);
  });

  it("drops an Exceptions count whose load started before a newer refresh", async () => {
    const review = reservePending();
    const calls = deferredCalls();
    const later = refreshPending();
    calls[0].resolve(2);
    await later;
    showPending(review, 7);
    expect(pending.count).toBe(2);
  });

  it("drops an Exceptions count whose load started before a newer Exceptions load", () => {
    const earlier = reservePending();
    const later = reservePending();
    showPending(later, 4);
    showPending(earlier, 9);
    expect(pending.count).toBe(4);
  });

  it("shows no count when the latest refresh fails", async () => {
    showPending(reservePending(), 6);
    const calls = deferredCalls();
    const done = refreshPending();
    calls[0].reject(new Error("offline"));
    await done;
    expect(pending.count).toBe(0);
  });
});
