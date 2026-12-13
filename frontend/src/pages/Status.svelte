<script lang="ts">
  import { onMount } from "svelte";
  import { apiCall } from "$lib/contract";
  import { describeEvent, detailOfEvent } from "$lib/events";
  import { countAddress } from "$lib/exceptions";
  import { ago, buildName, count, nowSeconds, when } from "$lib/format";
  import { headline, importsRunning, needsLook, personLink, personNeeds, pixelsLine } from "$lib/glance";
  import { workCard } from "$lib/inProgress";
  import { Loader } from "$lib/loader.svelte";
  import { followLink } from "$lib/nav.svelte";
  import { releasePending, reservePending, showPending } from "$lib/pending.svelte";
  import { alertChip, syncthingCard } from "$lib/view";
  import Chip from "../components/Chip.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import ProgressBar from "../components/ProgressBar.svelte";
  import RetentionWaiting from "../components/RetentionWaiting.svelte";

  const loader = new Loader(async (signal) => {
    const generation = reservePending();
    const [status, events, exceptions] = await Promise.all([
      apiCall<"GET /api/status">("/api/status", { failed: "Couldn't load the status", signal }),
      apiCall<"GET /api/events">("/api/events?limit=10", { failed: "Couldn't load the events", signal }),
      apiCall<"GET /api/exceptions">(countAddress({ state: "needs_you", type: null, person: null, source: null }), { failed: "Couldn't load the exceptions", signal }),
    ]).catch((failure: unknown) => {
      releasePending(generation);
      throw failure;
    });
    showPending(generation, exceptions.total);
    return { status, events: events.events, counts: exceptions.counts, waiting: exceptions.total, now: nowSeconds() };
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
</script>

<div class="flex flex-col gap-6">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Status</h1>
    {#if loader.current.kind === "ready"}
      <p class="text-ink-muted">
        {headline(loader.current.data.status.alerts.length, loader.current.data.waiting)}
        {loader.current.data.status.worker_last_seen === null
          ? "The browser worker has not reported yet."
          : `The browser worker was last seen ${ago(loader.current.data.status.worker_last_seen, loader.current.data.now)}.`}
      </p>
    {/if}
  </div>

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const data = loader.current.data}
    {@const syncthing = data.status.syncthing}
    {@const card = syncthingCard(syncthing, data.now)}
    {@const looking = needsLook(syncthing.pixels, data.now)}
    {@const running = importsRunning(data.status.in_progress)}
    {@const tiles = [
      { name: "Photos that need you", number: data.waiting, path: "/exceptions", open: "Open Exceptions", line: null, need: data.waiting > 0 },
      { name: "Darkroom is on it", number: data.counts.state.on_it ?? 0, path: "/exceptions?state=on_it", open: null, line: null, need: false },
      { name: "Imports running", number: running.count, path: "/exports", open: null, line: running.line, need: false },
      { name: "Pixels needing a look", number: looking, path: "/people", open: "Open People", line: null, need: false },
    ]}
    <section class="grid grid-cols-2 gap-2.5 md:grid-cols-4" aria-label="At a glance">
      {#each tiles as tile (tile.name)}
        <a class="flex flex-col gap-0.5 rounded-lg border bg-surface px-4 py-3 {tile.need ? 'border-accent' : 'border-line'}" href={tile.path} onclick={(e) => followLink(e, tile.path)}>
          <span class="text-ink-muted">{tile.name}</span>
          <b class="text-[1.75rem] leading-8 tabular-nums">{tile.number}</b>
          {#if tile.open !== null}<span class="self-start text-sm font-semibold underline underline-offset-4">{tile.open}</span>{/if}
          {#if tile.line !== null}<span class="text-sm text-ink-muted">{tile.line}</span>{/if}
        </a>
      {/each}
    </section>

    {#if data.status.alerts.length > 0}
      <section class="flex flex-col gap-2.5" aria-label="Open alerts">
        <h2 class="label">Needs you, {data.status.alerts.length}</h2>
        {#each data.status.alerts as alert (alert.id)}
          {@const chip = alertChip(alert.kind)}
          <div class="flex flex-col gap-2.5 rounded-lg border border-accent bg-surface p-4 md:flex-row md:items-center md:justify-between md:gap-4 md:px-5">
            <div class="flex flex-col gap-1">
              <div><Chip tone={chip.tone} label={chip.label} /></div>
              <p class="font-bold">{alert.message}</p>
              <p class="text-ink-muted">Opened {ago(alert.opened, data.now)}.</p>
            </div>
            {#if alert.kind === "sign_in_needed" || alert.kind === "wrong_account"}
              <a class="btn btn-primary" href="/browser" onclick={(e) => followLink(e, "/browser")}>Open remote browser</a>
            {/if}
          </div>
        {/each}
      </section>
    {/if}

    {#if data.status.in_progress.length > 0}
      <section class="flex flex-col gap-2.5" aria-label="In progress">
        <h2 class="label">In progress</h2>
        {#each data.status.in_progress.map(workCard) as card (card.key)}
          <article class="card" aria-label={card.heading}>
            <h3 class="text-md font-semibold">{card.heading}</h3>
            {#if card.progress}<ProgressBar progress={card.progress} name="Progress of {card.heading}" />{/if}
            {#if card.line !== null}<p class="text-ink-muted">{card.line}</p>{/if}
            {#if card.reason !== null}<p class="text-sm text-warn">{card.reason}</p>{/if}
            <a class="font-semibold underline" href={card.link.path} onclick={(e) => followLink(e, card.link.path)}>{card.link.label}</a>
          </article>
        {/each}
      </section>
    {/if}

    <section class="flex flex-col gap-2.5" aria-label="People">
      <h2 class="label">People</h2>
      {#if data.status.people.length === 0}
        <div class="card">
          <p>No one has been added yet.</p>
          <a class="btn btn-primary self-start" href="/people" onclick={(e) => followLink(e, "/people")}>Add the first person</a>
        </div>
      {:else}
        <div class="grid gap-4">
          {#each data.status.people as person (person.id)}
            {@const waiting = data.counts.person[String(person.id)] ?? 0}
            {@const needs = personNeeds(person, waiting, data.now)}
            {@const link = personLink(person, waiting)}
            <article class="card" aria-label={person.name}>
              <div class="flex items-center justify-between gap-3">
                <h3 class="text-md font-semibold">{person.name}</h3>
                {#if needs.length > 0}<Chip tone="warn" label="Needs attention" />{:else}<Chip tone="ok" label="Healthy" />{/if}
              </div>
              <dl class="grid grid-cols-[7.5rem_minmax(0,1fr)] gap-x-3 gap-y-2 md:grid-cols-[8.5rem_minmax(0,1fr)]">
                <dt class="text-ink-muted">Originals</dt>
                <dd>{count(person.indexed, "photo")}, {person.with_gps} with GPS, {person.unknown_time} without a time</dd>
                <dt class="text-ink-muted">Last import</dt>
                <dd>{person.last_import === null ? "None yet" : when(person.last_import, data.now)}</dd>
                {#if needs.length > 0}
                  <dt class="text-ink-muted">Needs you</dt>
                  <dd><a class="font-semibold underline" href={link} onclick={(e) => followLink(e, link)}>{needs.join(", ")}</a></dd>
                {/if}
              </dl>
            </article>
          {/each}
        </div>
      {/if}
    </section>

    <section class="card" aria-label="Immich check">
      <h2 class="text-md font-semibold">Immich check</h2>
      <p>See how the photos in your Immich library compare with Darkroom's records.</p>
      <a class="self-start font-semibold underline" href="/immich-check" onclick={(e) => followLink(e, "/immich-check")}>Open Immich check</a>
    </section>

    <RetentionWaiting />

    <section class="card" aria-label="Syncthing">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-md font-semibold">Syncthing</h2>
        <Chip tone={card.tone} label={card.label} />
      </div>
      {#if syncthing.pixels.length > 0}
        <p>{card.line} {pixelsLine(syncthing.pixels.length, looking)}</p>
      {:else}
        <p>{card.line}</p>
        <p class="text-ink-muted">No Pixel is paired yet.</p>
        <a class="self-start font-semibold underline" href="/people" onclick={(e) => followLink(e, "/people")}>Open People</a>
      {/if}
    </section>

    <section class="card" aria-label="Recent events">
      <h2 class="text-md font-semibold">Recent events</h2>
      {#if data.events.length === 0}
        <p class="text-ink-muted">Nothing has happened yet.</p>
      {:else}
        <ul>
          {#each data.events as event (event.id)}
            <li class="flex flex-col gap-0.5 border-t border-raised py-2.5 first:border-t-0 md:grid md:grid-cols-[8rem_minmax(0,1fr)] md:gap-3">
              <span class="text-ink-muted">{when(event.time, data.now)}</span>
              {#if detailOfEvent(event)}
                {@const address = detailOfEvent(event) ?? ""}
                <a class="underline" href={address} onclick={(click) => followLink(click, address)}>{describeEvent(event)}</a>
              {:else}
                <span>{describeEvent(event)}</span>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
    </section>

    <section class="card" aria-label="About">
      <h2 class="text-md font-semibold">About</h2>
      <dl class="grid grid-cols-[7.5rem_minmax(0,1fr)] gap-x-3 gap-y-2 md:grid-cols-[8.5rem_minmax(0,1fr)]">
        <dt class="text-ink-muted">Version</dt>
        {#if version.current.kind === "ready"}
          <dd>{buildName(version.current.data)}</dd>
        {:else if version.current.kind === "error"}
          <dd class="text-ink-muted">Couldn't load the version</dd>
        {:else}
          <dd class="text-ink-muted">Loading...</dd>
        {/if}
      </dl>
    </section>
  {/if}
</div>
