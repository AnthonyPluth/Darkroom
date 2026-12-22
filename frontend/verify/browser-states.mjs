import { readFileSync } from "node:fs";

export const BROWSER_STATES = { browser: "needed", "browser-opening": "opening", "browser-failed": "failed", "browser-closed": "closed", "browser-waiting": "waiting", "browser-loading": "loading", "browser-two": "two", "browser-refused": "refused" };
export const QUEUED_LOOKS = 2;
const SESSIONS = { closed: () => "ok", two: (account, index) => (index < 2 ? "needs_sign_in" : "ok") };

const SIGN_IN = /\/api\/accounts\/(\d+)\/sign-in$/;

export function browserJobs(state, seconds) {
  let job = null;
  let looks = 0;
  const opensAtOnce = state === "loading" || state === "two";
  const made = (accountId, status, message = "") => ({
    id: 9001, account_id: accountId, kind: "connect", status, created: seconds, started: status === "queued" ? null : seconds, heartbeat: status === "queued" ? null : seconds,
    finished: status === "failed" ? seconds : null, browser_opened: status === "running" || status === "waiting_for_user" ? seconds : null, message, needs_check: false, checked: null, has_capture: false, capture_files: [],
  });
  return {
    signIn(accountId) {
      job = made(accountId, "queued");
      looks = 0;
      return { job };
    },
    list(...neededIds) {
      if (state === "waiting" || state === "refused") job ??= made(neededIds[0], "waiting_for_user", state === "refused" ? "verify" : "sign_in");
      if (job?.status === "queued" && state === "failed") job = made(job.account_id, "failed", "the worker stopped reporting");
      if (job?.status === "queued" && state === "needed" && ++looks > QUEUED_LOOKS) job = made(job.account_id, "waiting_for_user", "sign_in");
      if (job?.status === "queued" && opensAtOnce) job = made(job.account_id, "running");
      if (job === null) return { jobs: [] };
      const others = state === "two" ? neededIds.filter((id) => id !== job.account_id).slice(0, 1) : [];
      return { jobs: [...others.map((id) => ({ ...made(id, "queued"), id: 9002 })), job] };
    },
  };
}

export async function prepareBrowserPreview(ctx, base, now, state = "needed") {
  const preview = new URL("/__verify/browser-preview", base).href;
  const viewer = state === "loading" || state === "two" ? `${preview}#loading` : preview;
  const seconds = new Date(now).getTime() / 1000;
  const jobs = browserJobs(state, seconds);
  const seeded = async () => (await (await ctx.request.get(`${base}/api/accounts`)).json()).accounts;
  const session = SESSIONS[state];
  const accounts = async () => (await seeded()).map((account, index) => (session ? { ...account, session_state: session(account, index) } : account));
  await ctx.route(`${base}/api/browser/view`, (route) => route.fulfill({ json: { vnc_url: viewer, worker_last_seen: seconds, on_screen_job: null } }));
  await ctx.route(preview, (route) => route.fulfill({ contentType: "text/html", body: readFileSync(new URL("./browser-preview.html", import.meta.url), "utf8") }));
  await ctx.route(SIGN_IN, (route) => route.fulfill({ status: 201, json: jobs.signIn(Number(SIGN_IN.exec(route.request().url())[1])) }));
  await ctx.route(`${base}/api/browser/jobs`, async (route) => {
    const needed = (await accounts()).filter((account) => account.session_state === "needs_sign_in").map((account) => account.id);
    await route.fulfill({ json: jobs.list(...needed) });
  });
  if (session) await ctx.route(`${base}/api/accounts`, async (route) => route.fulfill({ json: { accounts: await accounts() } }));
}
