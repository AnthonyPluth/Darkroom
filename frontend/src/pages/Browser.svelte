<script lang="ts">
  import { onMount } from "svelte";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { BROWSER_INTRO, SETUP_PATH } from "$lib/nav.svelte";
  import { askedFor, shownBy, type Failed, type Start } from "$lib/remoteBrowser";
  import { scheduleLive, workerChip } from "$lib/view";
  import Chip from "../components/Chip.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";

  const REFRESH_MS = 10_000;
  const OPENING_MS = 1_500;
  const fromSetup = new URLSearchParams(location.search).get("from") === "setup";
  let viewer: HTMLElement | undefined = $state();
  let frame: HTMLIFrameElement | undefined = $state();
  let frameFocused = $state(false);
  let fullscreen = $state(false);
  let canFullscreen = $state(false);
  let viewerError = $state("");
  let start: Start | null = $state.raw(null);

  const loader = new Loader(async (signal) => {
    const [view, accounts, jobs] = await Promise.all([
      apiCall<"GET /api/browser/view">("/api/browser/view", { failed: "Couldn't load the remote browser", signal }),
      apiCall<"GET /api/accounts">("/api/accounts", { failed: "Couldn't load the Google accounts", signal }),
      apiCall<"GET /api/browser/jobs">("/api/browser/jobs", { failed: "Couldn't load the browser jobs", signal }),
    ]);
    return { view, accounts: accounts.accounts, jobs: jobs.jobs, now: nowSeconds() };
  });
  const shown = $derived.by(() => {
    if (loader.current.kind !== "ready") return null;
    const { view, accounts, jobs, now } = loader.current.data;
    return shownBy(start, { accounts, jobs, workerLastSeen: view.worker_last_seen, now });
  });
  const opening = $derived(shown !== null && (shown.panel.kind === "opening" || shown.opening.length > 0));

  async function signIn(accountId: number): Promise<void> {
    start = { accountId, step: "asking", at: nowSeconds() };
    const at = start.at;
    await act(async () => {
      const { job } = await apiCall<"POST /api/accounts/{id}/sign-in">(`/api/accounts/${accountId}/sign-in`, { method: "POST", failed: "Darkroom couldn't start the sign-in" });
      start = job === null ? { accountId, step: "not_needed" } : { accountId, step: "asked", at, jobId: job.id };
    }, { onError: (message) => { start = { accountId, step: "refused", message }; } });
    await loader.load(true);
  }

  function pressed(accountId: number): void {
    void signIn(accountId);
    viewer?.focus();
  }

  onMount(() => {
    canFullscreen = Boolean(document.fullscreenEnabled);
    const changed = () => { fullscreen = document.fullscreenElement === viewer; };
    const focusChanged = () => queueMicrotask(() => { frameFocused = Boolean(frame && document.activeElement === frame); });
    document.addEventListener("fullscreenchange", changed);
    document.addEventListener("focusin", focusChanged);
    document.addEventListener("focusout", focusChanged);
    window.addEventListener("focus", focusChanged);
    window.addEventListener("blur", focusChanged);
    const asked = askedFor(location.search);
    void loader.load();
    if (asked !== null) void signIn(asked);
    const polling = loader.every(REFRESH_MS);
    const hurrying = loader.every(OPENING_MS, () => opening);
    return () => {
      polling();
      hurrying();
      document.removeEventListener("fullscreenchange", changed);
      document.removeEventListener("focusin", focusChanged);
      document.removeEventListener("focusout", focusChanged);
      window.removeEventListener("focus", focusChanged);
      window.removeEventListener("blur", focusChanged);
    };
  });

  async function toggleFullscreen(): Promise<void> {
    if (!viewer) return;
    const target = viewer;
    viewerError = "";
    await act(() => fullscreen ? document.exitFullscreen() : target.requestFullscreen(), {
      onError: () => { viewerError = "Couldn't change full screen. Use Open in new tab to get a larger view."; },
    });
  }

  function host(address: string): string {
    return new URL(address).host;
  }
</script>

{#snippet failure(failed: Failed)}
  <p class="text-md font-semibold">Google's sign-in for {failed.account.email} didn't open</p>
  <p class="max-w-105 text-ink-muted">{failed.happened}</p>
  <button type="button" class="btn btn-primary min-h-13" onclick={() => pressed(failed.account.id)}>Try again</button>
{/snippet}

<div class="flex flex-col gap-5">
  {#if fromSetup}
    <a class="self-start font-semibold underline" href={SETUP_PATH}>Back to setup</a>
  {/if}
  {#if loader.current.kind === "loading"}
    <h1 class="text-xl font-bold tracking-tight">Remote browser</h1>
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <h1 class="text-xl font-bold tracking-tight">Remote browser</h1>
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else if shown}
    {@const data = loader.current.data}
    {@const panel = shown.panel}
    {@const chip = workerChip(data.view.worker_last_seen, data.now)}
    {@const waiting = data.accounts.filter((a) => data.jobs.some((j) => j.account_id === a.id && j.status === "waiting_for_user"))}
    {@const shownJob = data.jobs.find((j) => j.id === data.view.on_screen_job && j.status === "waiting_for_user")}
    {@const onScreen = waiting.length > 1 ? waiting.find((a) => a.id === shownJob?.account_id) : undefined}
    <div class="flex flex-wrap items-end justify-between gap-4">
      <div class="flex flex-col gap-1">
        <h1 class="text-xl font-bold tracking-tight">Remote browser</h1>
        <p class="text-ink-muted">{BROWSER_INTRO}</p>
      </div>
      <Chip tone={chip.tone} label={chip.label} />
    </div>

    {#if shown.notice}
      <p role="status" class="card">{shown.notice}</p>
    {/if}

    {#each waiting as account (account.id)}
      {@const job = data.jobs.find((j) => j.account_id === account.id && j.status === "waiting_for_user")}
      {@const reason = job?.message}
      <section class="flex flex-col gap-2.5 rounded-lg border border-accent bg-surface p-4 md:flex-row md:items-center md:justify-between md:gap-5 md:px-5" aria-label="Sign-in task">
        <div class="flex flex-col gap-1">
          <div class="flex flex-wrap items-center gap-2.5">
            <Chip tone="bad" label={reason === "wrong_account" ? "Wrong account" : "Sign-in needed"} />
            <b class="text-md">{reason === "wrong_account" ? `Switch to ${account.email}` : `Sign in to ${account.email}`}</b>
          </div>
          {#if onScreen && onScreen.id !== account.id}
          <p>Waiting for the window below, which shows {onScreen.email} now. Its window comes up once that sign-in is done.</p>
          {:else}
          <p>
            {#if onScreen}The window below is {account.email}'s.{/if}
            {#if reason === "wrong_account"}
              The browser is signed in to a different Google account. Sign out of it in the window below and sign in as {account.email}.
            {:else}
              {reason === "verify" ? "Google asked to verify this account." : "This account needs a Google sign-in."}
              Sign in in the window below as you normally would and finish any verification.
            {/if}
            When you can see the Google Takeout page, Darkroom confirms the account within a few seconds and keeps the session.
            {#if job?.kind === "connect" && scheduleLive(account, data.now)}
              It then checks this account's exports and carries on with any download that was waiting.
            {:else if job?.kind === "connect"}
              After Connect finishes, use Create schedule on the Exports page to set up exports.
            {:else}
              The waiting browser job then carries on.
            {/if}
          </p>
          {/if}
          {#if account.google_password === "refused" && reason !== "wrong_account"}
            <p class="text-warn">Google didn't accept the saved password. Save the right one with Edit on the <a class="underline" href="/people">People page</a>.</p>
          {/if}
        </div>
      </section>
    {/each}

    {#each shown.opening as each (each.account.id)}
      <p role="status" class="card">Opening Google's sign-in for {each.account.email}…</p>
    {/each}

    {#if shown.failed}
      <div role="alert" class="card items-start border-danger">{@render failure(shown.failed)}</div>
    {/if}

    {#if data.view.vnc_url}
      {#each shown.needed as account (account.id)}
        <section class="flex flex-col gap-2.5 rounded-lg border border-accent bg-surface p-4 md:flex-row md:items-center md:justify-between md:gap-5 md:px-5" aria-label="Sign-in needed">
          <div class="flex flex-col gap-1">
            <div class="flex flex-wrap items-center gap-2.5">
              <Chip tone="bad" label="Sign-in needed" />
              <b class="text-md">Sign in to {account.email}</b>
            </div>
            <p>Google signed this account out, so Darkroom can't fetch its exports until you sign in again.</p>
          </div>
          <button type="button" class="btn btn-primary min-h-13" aria-label="Sign in to {account.email}" onclick={() => pressed(account.id)}>Sign in</button>
        </section>
      {/each}
    {/if}

    <section bind:this={viewer} tabindex="-1" class="browser-view flex flex-col overflow-hidden rounded-lg border border-line bg-raised" aria-label="Remote browser view">
      {#if !data.view.vnc_url}
        <div class="flex h-90 flex-col items-center justify-center gap-2 p-5 text-center md:h-130">
          <p class="text-md font-semibold">The remote browser is not set up</p>
          <p class="max-w-105 text-ink-muted">Set DARKROOM_PUBLIC_URL to the address Darkroom is opened at and restart Darkroom.</p>
        </div>
      {:else if panel.kind === "viewer"}
        <div class="flex flex-wrap items-center justify-between gap-3 bg-canvas px-3 py-2 text-xs text-ink-muted">
          <span class="min-w-0 break-all rounded-full bg-raised px-3 py-1 font-mono text-ink-muted">{host(data.view.vnc_url)}</span>
          <div class="flex flex-wrap items-center gap-2">
            {#if canFullscreen}
              <button type="button" class="btn min-h-13" aria-pressed={fullscreen} onclick={toggleFullscreen}>{fullscreen ? "Exit full screen" : "Full screen"}</button>
            {/if}
            <a class="btn min-h-13" href={data.view.vnc_url} target="_blank" rel="noopener noreferrer">Open in new tab</a>
          </div>
        </div>
        {#if viewerError}<p role="alert" class="px-3 py-2 text-danger">{viewerError}</p>{/if}
        <iframe bind:this={frame} title="Remote browser" aria-label="Remote browser" src={data.view.vnc_url} allowfullscreen class="browser-frame w-full border-0" class:viewer-focused={frameFocused}></iframe>
      {:else}
        <div role={panel.kind === "failed" ? "alert" : "status"} class="flex h-90 flex-col items-center justify-center gap-2 p-5 text-center md:h-130">
          {#if panel.kind === "opening"}
            <p class="text-md font-semibold">Opening Google's sign-in for {panel.opening.account.email}…</p>
            <p class="max-w-105 text-ink-muted">
              {#if panel.slow}
                This is taking longer than usual. The browser may still be finishing something else; the sign-in opens here as soon as it can.
              {:else}
                It shows here in a few seconds.
              {/if}
            </p>
          {:else if panel.kind === "no_worker"}
            <p class="text-md font-semibold">The remote browser isn't responding</p>
            <p class="max-w-105 text-ink-muted">
              {panel.lastSeen === null ? "Darkroom hasn't heard from it yet." : `Darkroom last heard from it ${ago(panel.lastSeen, data.now)}.`}
              Google's sign-in for {panel.opening.account.email} opens here once it's back. If it stays like this, restart Darkroom.
            </p>
          {:else if panel.kind === "failed"}
            {@render failure(panel.failed)}
          {:else}
            <p class="text-md font-semibold">The remote browser is closed</p>
            <p class="max-w-105 text-ink-muted">{shown.needed.length > 0 ? "Press Sign in above and Google's sign-in opens here." : "It opens here when Google needs a sign-in. Nothing needs one now."}</p>
          {/if}
        </div>
      {/if}
    </section>
    <p class="text-sm text-ink-muted">This view needs Darkroom reachable on home Wi-Fi or Tailscale.</p>
  {/if}
</div>

<style>
  .browser-frame {
    height: max(36rem, calc(100dvh - 18rem));
  }
  .browser-frame:focus, .browser-frame.viewer-focused {
    outline: 3px solid var(--color-ink);
    outline-offset: -3px;
  }
  .browser-view:fullscreen {
    width: 100%;
    height: 100%;
    border: 0;
    border-radius: 0;
  }
  .browser-view:fullscreen .browser-frame {
    flex: 1;
    min-height: 0;
    height: auto;
  }
</style>
