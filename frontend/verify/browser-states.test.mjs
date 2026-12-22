import { describe, expect, it } from "vitest";
import { BROWSER_STATES, browserJobs, QUEUED_LOOKS } from "./browser-states.mjs";
import { PAGES } from "./verify.mjs";

const statuses = (jobs, looks) => Array.from({ length: looks }, () => jobs.list(1).jobs.map((job) => [job.account_id, job.status])).flat();

describe("the made-up browser jobs of the Remote browser pages", () => {
  it("has a state for each of the page's visits, and a visit for each state", () => {
    expect(Object.keys(BROWSER_STATES)).toEqual(PAGES.filter((name) => name.startsWith("browser")));
  });

  it("has no job until someone signs in, then opens and waits for them", () => {
    const jobs = browserJobs("needed", 100);
    expect(jobs.list(1)).toEqual({ jobs: [] });
    expect(jobs.signIn(1).job).toMatchObject({ account_id: 1, kind: "connect", status: "queued" });
    expect(statuses(jobs, QUEUED_LOOKS + 1)).toEqual([...Array(QUEUED_LOOKS).fill([1, "queued"]), [1, "waiting_for_user"]]);
  });

  it("stays opening, fails or already waits, as the page asks", () => {
    const opening = browserJobs("opening", 100);
    opening.signIn(1);
    expect(new Set(statuses(opening, 20).map(([, status]) => status))).toEqual(new Set(["queued"]));
    const failed = browserJobs("failed", 100);
    failed.signIn(1);
    expect(failed.list(1).jobs[0]).toMatchObject({ status: "failed", message: "the worker stopped reporting" });
    expect(browserJobs("waiting", 100).list(3).jobs[0]).toMatchObject({ account_id: 3, status: "waiting_for_user", message: "sign_in" });
    expect(browserJobs("refused", 100).list(3).jobs[0]).toMatchObject({ account_id: 3, status: "waiting_for_user", message: "verify" });
    const loading = browserJobs("loading", 100);
    loading.signIn(1);
    expect(loading.list(1, 2).jobs).toMatchObject([{ account_id: 1, status: "running", browser_opened: 100, message: "" }]);
    const two = browserJobs("two", 100);
    two.signIn(1);
    expect(two.list(1, 2).jobs).toMatchObject([{ id: 9002, account_id: 2, status: "queued", browser_opened: null }, { id: 9001, account_id: 1, status: "running", browser_opened: 100 }]);
    expect(browserJobs("closed", 100).list(undefined)).toEqual({ jobs: [] });
  });
});
