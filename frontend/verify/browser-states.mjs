import { readFileSync } from "node:fs";

export const BROWSER_STATES = { browser: "needed", "browser-opening": "opening", "browser-failed": "failed", "browser-closed": "closed", "browser-waiting": "waiting" };
export const QUEUED_LOOKS = 2;

const SIGN_IN = /\/api\/accounts\/(\d+)\/sign-in$/;

export function browserJobs(state, seconds) {
  let job = null;
  let looks = 0;
  const made = (accountId, status, message = "") => ({
    id: 9001, account_id: accountId, kind: "connect", status, created: seconds, started: status === "queued" ? null : seconds, heartbeat: status === "queued" ? null : seconds,
    finished: status === "failed" ? seconds : null, message, needs_check: false, checked: null, has_capture: false, capture_files: [],
  });
  return {
    signIn(accountId) {
      job = made(accountId, "queued");
      looks = 0;
      return { job };
    },
    list(neededId) {
      if (state === "waiting") job ??= made(neededId, "waiting_for_user", "sign_in");
      if (job?.status === "queued" && state === "failed") job = made(job.account_id, "failed", "the worker stopped reporting");
      if (job?.status === "queued" && state === "needed" && ++looks > QUEUED_LOOKS) job = made(job.account_id, "waiting_for_user", "sign_in");
      return { jobs: job === null ? [] : [job] };
    },
  };
}

export async function prepareBrowserPreview(ctx, base, now, state = "needed") {
  const viewer = new URL("/__verify/browser-preview", base).href;
  const seconds = new Date(now).getTime() / 1000;
  const jobs = browserJobs(state, seconds);
  const accounts = async () => (await (await ctx.request.get(`${base}/api/accounts`)).json()).accounts;
  await ctx.route(`${base}/api/browser/view`, (route) => route.fulfill({ json: { vnc_url: viewer, worker_last_seen: seconds, on_screen_job: null } }));
  await ctx.route(viewer, (route) => route.fulfill({ contentType: "text/html", body: readFileSync(new URL("./browser-preview.html", import.meta.url), "utf8") }));
  await ctx.route(SIGN_IN, (route) => route.fulfill({ status: 201, json: jobs.signIn(Number(SIGN_IN.exec(route.request().url())[1])) }));
  await ctx.route(`${base}/api/browser/jobs`, async (route) => route.fulfill({ json: jobs.list((await accounts()).find((account) => account.session_state === "needs_sign_in")?.id) }));
  if (state === "closed") await ctx.route(`${base}/api/accounts`, async (route) => route.fulfill({ json: { accounts: (await accounts()).map((account) => ({ ...account, session_state: "ok" })) } }));
}
