<script lang="ts">
  import { onMount } from "svelte";
  import type { AlertView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { describeEvent, detailOfEvent } from "$lib/events";
  import { listAddress } from "$lib/exceptions";
  import { ago, buildName, nowSeconds, when } from "$lib/format";
  import { needsLook, pixelsLine } from "$lib/glance";
  import { workCard } from "$lib/inProgress";
  import { Loader } from "$lib/loader.svelte";
  import { followLink } from "$lib/nav.svelte";
  import { releasePending, reservePending, showPending } from "$lib/pending.svelte";
  import { heldHeadline, heldTag, holdCount, bandSub, alertAction, personRoute, type Hold } from "$lib/route";
  import { alertChip, syncthingCard } from "$lib/view";
  import Chip from "../components/Chip.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import PageBand from "../components/PageBand.svelte";
  import RetentionWaiting from "../components/RetentionWaiting.svelte";

  const loader = new Loader(async (signal) => {
    const generation = reservePending();
    const [status, events, exceptions] = await Promise.all([
      apiCall<"GET /api/status">("/api/status", { failed: "Couldn't load the status", signal }),
      apiCall<"GET /api/events">("/api/events?limit=10", { failed: "Couldn't load the events", signal }),
      apiCall<"GET /api/exceptions">(listAddress({ state: "needs_you", type: null, person: null, source: null }), { failed: "Couldn't load the exceptions", signal }),
    ]).catch((failure: unknown) => {
      releasePending(generation);
      throw failure;
    });
    showPending(generation, exceptions.total);
    return { status, events: events.events, rows: exceptions.rows, counts: exceptions.counts, waiting: exceptions.total, now: nowSeconds() };
  });
  const version = new Loader((signal) => apiCall<"GET /api/version">("/api/version", { failed: "Couldn't load the version", signal }));

  const REFRESH_MS = 10_000;

  onMount(() => {
    void loader.load();
    void version.load();
    const polling = loader.every(REFRESH_MS);
    return () => {
      polling();
      version.stop();
    };
  });

  function unowned(alerts: readonly AlertView[], people: readonly { alerts: readonly AlertView[] }[]): AlertView[] {
    const owned = new Set(people.flatMap((person) => person.alerts.map((alert) => alert.id)));
    return alerts.filter((alert) => !owned.has(alert.id));
  }

</script>

{#snippet plate(hold: Hold)}
  <div class="dr-hold">
    {#if hold.count !== null}<b>{holdCount(hold)}</b>{/if}
    <p>{hold.reason}</p>
    {#if hold.action}
      {@const action = hold.action}
      <a class="btn btn-primary" href={action.path} onclick={(e) => followLink(e, action.path)}>{action.label}</a>
    {/if}
    {#if hold.messages.length > 0}
      <details>
        <summary>Details</summary>
        <ul>
          {#each hold.messages as message (message)}
            <li>{message}</li>
          {/each}
        </ul>
      </details>
    {/if}
  </div>
{/snippet}

<div class="dr">
  {#if loader.current.kind === "ready"}
    {@const data = loader.current.data}
    <PageBand title={heldHeadline(data.waiting)} sub={bandSub(data.counts.state.on_it ?? 0, data.status.alerts.length, data.waiting)} />
  {:else}
    <PageBand title="Status" />
  {/if}

  <div class="dr-main">
    {#if loader.current.kind === "loading"}
      <p role="status" class="text-ink-muted">Loading...</p>
    {:else if loader.current.kind === "error"}
      <LoadFailed message={loader.current.message} retry={() => loader.load()} />
    {:else}
      {@const data = loader.current.data}
      {@const syncthing = data.status.syncthing}
      {@const card = syncthingCard(syncthing, data.now)}
      {@const looking = needsLook(syncthing.pixels, data.now)}
      {@const loose = unowned(data.status.alerts, data.status.people)}
      <div class="dr-cols">
        <div class="dr-col">
          {#if loose.length > 0}
            <section class="dr-card held" aria-label="Open alerts">
              <div class="dr-rh"><h2>Needs you</h2><span class="dr-tag">{loose.length}</span></div>
              {#each loose as alert (alert.id)}
                {@const action = alertAction(alert, data.status.people.flatMap((person) => person.accounts))}
                <div class="dr-hold" data-kind={alert.kind}>
                  <p><span class="sr-only">{alertChip(alert.kind).label}: </span>{alert.message} <span class="text-sm font-medium text-muted">Opened {ago(alert.opened, data.now)}.</span></p>
                  {#if action}<a class="btn btn-primary" href={action.path} onclick={(e) => followLink(e, action.path)}>{action.label}</a>{/if}
                </div>
              {/each}
            </section>
          {/if}

          <section class="contents" aria-label="People">
            {#if data.status.people.length === 0}
              <div class="dr-card">
                <p class="font-semibold">No one has been added yet.</p>
                <div class="mt-3"><a class="btn btn-primary" href="/people" onclick={(e) => followLink(e, "/people")}>Add the first person</a></div>
              </div>
            {:else}
              {#each data.status.people as person (person.id)}
                {@const route = personRoute(person, data.rows, data.now)}
                <article class="dr-card" class:held={route.holds.length > 0} aria-label={person.name}>
                  <div class="dr-rh">
                    <h3>{person.name}</h3>
                    <span class="dr-tag" class:ok={route.since === null}>{heldTag(route.since, data.now)}</span>
                  </div>
                  {#each route.routes as line (line.name)}
                    <ol class="dr-line" data-reached={line.reached} aria-label={line.label}>
                      {#each line.stops as stop (stop.name)}
                        <li class="dr-st {stop.state === 'reached' ? '' : stop.state}"><i aria-hidden="true"></i>{stop.name}{#if stop.state === "stop"}<span class="sr-only">, held here</span>{/if}</li>
                      {/each}
                    </ol>
                  {/each}
                  {#each route.holds as hold (hold.key)}
                    {@render plate(hold)}
                  {/each}
                </article>
              {/each}
            {/if}
          </section>
        </div>

        <div class="dr-col">
          {#if data.status.in_progress.length > 0}
            {@const jobs = data.status.in_progress.map(workCard)}
            <section class="dr-card" aria-label="In progress">
              <div class="dr-rh"><h2>In progress</h2><small>{jobs.length === 1 ? "1 job" : `${jobs.length} jobs`}</small></div>
              <div class="mt-2.5">
                {#each jobs as job (job.key)}
                  {@const shown = job.progress?.detail ?? job.progress?.title ?? null}
                  <article class="dr-job" aria-label={job.heading}>
                    <a href={job.link.path} onclick={(e) => followLink(e, job.link.path)}>{job.heading}</a>
                    {#if shown !== null}<span>{shown}</span>{:else}<span></span>{/if}
                    {#if job.progress}
                      {@const progress = job.progress}
                      <span class="dr-bar" role="progressbar" aria-label="Progress of {job.heading}" aria-valuemin="0" aria-valuemax="100" aria-valuenow={progress.percent ?? undefined}
                        aria-valuetext={progress.detail === null ? progress.title : `${progress.title}, ${progress.detail}`}>{#if progress.percent !== null}<b style="width: {progress.percent}%"></b>{/if}</span>
                      {#if progress.detail !== null}<p>{progress.title}</p>{/if}
                    {/if}
                    {#if job.line !== null}<p>{job.line}</p>{/if}
                    {#if job.reason !== null}<p class="warn">{job.reason}</p>{/if}
                  </article>
                {/each}
              </div>
            </section>
          {/if}

          <details class="dr-more">
            <summary>More detail</summary>
            <section class="dr-card" aria-label="Syncthing">
              <div class="dr-rh"><h2>Syncthing</h2><Chip tone={card.tone} label={card.label} /></div>
              <div class="mt-2 flex flex-col gap-2 text-[14px]">
                {#if syncthing.pixels.length > 0}
                  <p>{card.line} {pixelsLine(syncthing.pixels.length, looking)}</p>
                {:else}
                  <p>{card.line}</p>
                  <p class="text-muted">No Pixel is paired yet.</p>
                  <a class="self-start font-semibold underline underline-offset-4" href="/people" onclick={(e) => followLink(e, "/people")}>Open People</a>
                {/if}
              </div>
            </section>

            <RetentionWaiting />

            <section class="dr-card" aria-label="Immich check">
              <div class="dr-rh"><h2>Immich check</h2></div>
              <div class="mt-2 flex flex-col gap-2 text-[14px]">
                <p>See how the photos in your Immich library compare with Darkroom's records.</p>
                <a class="inline-flex min-h-[44px] items-center self-start font-semibold underline underline-offset-4" href="/immich-check" onclick={(e) => followLink(e, "/immich-check")}>Open Immich check</a>
              </div>
            </section>

            <section class="dr-card" aria-label="Recent events">
              <div class="dr-rh"><h2>Recent events</h2></div>
              {#if data.events.length === 0}
                <p class="mt-2 text-[14px] text-muted">Nothing has happened yet.</p>
              {:else}
                <ul class="mt-1.5 text-[14px]">
                  {#each data.events as event (event.id)}
                    <li class="flex flex-col gap-0.5 border-t border-line py-2.5 first:border-t-0">
                      <span class="text-[13px] text-muted">{when(event.time, data.now)}</span>
                      {#if detailOfEvent(event)}
                        {@const address = detailOfEvent(event) ?? ""}
                        <a class="underline underline-offset-4" href={address} onclick={(click) => followLink(click, address)}>{describeEvent(event)}</a>
                      {:else}
                        <span>{describeEvent(event)}</span>
                      {/if}
                    </li>
                  {/each}
                </ul>
              {/if}
            </section>

            <section class="dr-card" aria-label="About">
              <div class="dr-rh"><h2>About</h2></div>
              <dl class="mt-2 grid grid-cols-[7.5rem_minmax(0,1fr)] gap-x-3 gap-y-2 text-[14px]">
                <dt class="text-muted">Version</dt>
                {#if version.current.kind === "ready"}
                  <dd>{buildName(version.current.data)}</dd>
                {:else if version.current.kind === "error"}
                  <dd class="text-muted">Couldn't load the version</dd>
                {:else}
                  <dd class="text-muted">Loading...</dd>
                {/if}
                <dt class="text-muted">Browser worker</dt>
                <dd>{data.status.worker_last_seen === null ? "The browser worker has not reported yet." : `Last seen ${ago(data.status.worker_last_seen, data.now)}.`}</dd>
              </dl>
            </section>
          </details>
        </div>
      </div>
    {/if}
  </div>
</div>
