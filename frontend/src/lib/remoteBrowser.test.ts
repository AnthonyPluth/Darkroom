import { describe, expect, it } from "vitest";
import { familyAccount, joAccount, queuedConnect, waitingConnect } from "../test/server";
import { askedFor, shownBy, signInPath, SLOW_SECONDS, type Seen, type Start } from "./remoteBrowser";

const NOW = 1_000;
const seen = (over: Partial<Seen> = {}): Seen => ({ accounts: [joAccount, familyAccount], jobs: [], workerLastSeen: 995, now: NOW, ...over });
const mine = { ...queuedConnect, id: 9, account_id: 11, created: NOW };
const asked: Start = { accountId: 11, step: "asked", at: NOW, jobId: 9 };
const kind = (start: Start | null, over: Partial<Seen>) => shownBy(start, seen(over)).panel.kind;

describe("the address a sign-in is asked for with", () => {
  it("carries the account, and setup's way back", () => {
    expect(signInPath(11)).toBe("/browser?sign_in=11");
    expect(signInPath(11, true)).toBe("/browser?from=setup&sign_in=11");
    for (const path of [signInPath(11), signInPath(11, true)]) expect(askedFor(path.slice(path.indexOf("?")))).toBe(11);
  });

  it("asks for nothing unless it names an account by number", () => {
    for (const search of ["", "?from=setup", "?sign_in=", "?sign_in=0", "?sign_in=-1", "?sign_in=1.5", "?sign_in=me", "?sign_in=99999999999999999999"]) expect(askedFor(search), search).toBeNull();
  });
});

describe("what the Remote browser page shows", () => {
  it("shows the viewer only while a job runs or waits for a person", () => {
    expect(kind(null, {})).toBe("closed");
    expect(kind(null, { jobs: [{ ...queuedConnect, kind: "status" }] })).toBe("closed");
    expect(kind(null, { jobs: [{ ...queuedConnect, status: "done" }, { ...queuedConnect, status: "failed" }] })).toBe("closed");
    expect(kind(null, { jobs: [{ ...queuedConnect, kind: "status", status: "running" }] })).toBe("viewer");
    expect(kind(null, { jobs: [waitingConnect] })).toBe("viewer");
  });

  it("opens from the press until Google's page waits for the person", () => {
    expect(kind({ accountId: 11, step: "asking", at: NOW }, {})).toBe("opening");
    expect(kind(asked, {})).toBe("opening");
    expect(kind(asked, { jobs: [mine] })).toBe("opening");
    expect(kind(asked, { jobs: [{ ...mine, status: "running" }] })).toBe("opening");
    expect(kind(asked, { jobs: [{ ...mine, status: "waiting_for_user", message: "sign_in" }] })).toBe("viewer");
    expect(kind(asked, { jobs: [{ ...mine, status: "running", message: "signed in" }] })).toBe("viewer");
  });

  it("shows the viewer as soon as the browser is open, while the sign-in still counts as opening", () => {
    const open = { ...mine, status: "running", started: NOW, browser_opened: NOW + 1 };
    const shown = shownBy(asked, seen({ jobs: [open] }));
    expect(shown.panel).toEqual({ kind: "viewer" });
    expect(shown.opening.map((each) => each.account.id)).toEqual([11]);
    expect(shown.needed).toEqual([]);
    expect(kind({ accountId: 11, step: "asking", at: NOW }, { jobs: [open] })).toBe("viewer");
    expect(kind(null, { jobs: [open] })).toBe("viewer");
  });

  it("shows one account's open browser while the other account's opening stays a card, whichever was pressed", () => {
    const signedOut = { ...joAccount, session_state: "needs_sign_in" };
    const jobs = [mine, { ...queuedConnect, account_id: 10, status: "running", started: NOW, browser_opened: NOW + 1 }];
    for (const start of [asked, null]) {
      const shown = shownBy(start, seen({ accounts: [signedOut, familyAccount], jobs }));
      expect(shown.panel).toEqual({ kind: "viewer" });
      expect(shown.opening.map((each) => each.account.id)).toEqual([10, 11]);
      expect(shown.needed).toEqual([]);
    }
  });

  it("says the worker is gone rather than show its open browser", () => {
    expect(kind(asked, { jobs: [{ ...mine, status: "running", browser_opened: NOW }], workerLastSeen: NOW - 121 })).toBe("no_worker");
  });

  it("names the account whose sign-in was pressed when two are opening", () => {
    const both = { jobs: [mine, { ...queuedConnect, account_id: 10, created: NOW }] };
    const shown = shownBy(asked, seen(both));
    expect(shown.panel).toMatchObject({ kind: "opening", opening: { account: familyAccount } });
    expect(shown.opening.map((each) => each.account.id)).toEqual([10]);
  });

  it("calls an opening slow only after a while", () => {
    expect(shownBy(asked, seen({ now: NOW + SLOW_SECONDS - 1, workerLastSeen: NOW })).panel).toMatchObject({ slow: false });
    expect(shownBy(asked, seen({ now: NOW + SLOW_SECONDS, workerLastSeen: NOW })).panel).toMatchObject({ slow: true });
  });

  it("gives up on a worker that isn't heard from, and only while something should open", () => {
    expect(kind(asked, { workerLastSeen: null })).toBe("no_worker");
    expect(kind(asked, { workerLastSeen: NOW - 121 })).toBe("no_worker");
    expect(kind(null, { workerLastSeen: null })).toBe("closed");
  });

  it("drops a failure once the account no longer needs a sign-in", () => {
    const refused: Start = { accountId: 11, step: "refused", message: "Darkroom is busy" };
    expect(shownBy(refused, seen()).panel).toEqual({ kind: "failed", failed: { account: familyAccount, happened: "Darkroom is busy." } });
    expect(shownBy(refused, seen({ accounts: [{ ...familyAccount, session_state: "ok" }] })).panel).toEqual({ kind: "closed" });
  });
});
