<script lang="ts">
  import { onDestroy } from "svelte";
  import type { ExceptionRow, ExceptionRun, Exceptions, ImportTick } from "$lib/api-types";
  import { actGet, ignoreFailure } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import {
    PAST_THE_LAST_PAGE, addressOf, backFromCompare, checkable, compareAddress, countAddress, detailAddress, emptyLine, exportLine, filtersOf, groupAddress, groupKey, heading, listAddress, personOptions, SHOWN_AT_FIRST, sourceOptions, stateLabels, STATES, sum, typeOptions,
    type ExceptionState, type Filters,
  } from "$lib/exceptions";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { followLink, router } from "$lib/nav.svelte";
  import { refreshPending, releasePending, reservePending, showPending } from "$lib/pending.svelte";
  import { RUN_FAILED, RunWatch, askRun, finishedAt, isOpen, runKey, runnable, tally, tickLine, type RunView } from "$lib/runs.svelte";
  import Chip from "../components/Chip.svelte";
  import ComparePair from "../components/ComparePair.svelte";
  import ExceptionItem from "../components/ExceptionItem.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";


  type Expanded = { rows: ExceptionRow[]; page: number; more: boolean; stale: boolean; total: number };

  const filters = $derived(filtersOf(router.search));
  const filtered = $derived(filters.type !== null || filters.person !== null || filters.source !== null || filters.exportId != null);
  let showAll = $state(false);
  let expanded = $state<Record<string, Expanded>>({});
  let opening = $state<string | null>(null);
  let groupError = $state("");
  let loads = 0;

  type Batch = { open: boolean; error: string; ended: ExceptionRun[] | null };
  const ALL = "all";
  const watch = new RunWatch();
  let batches = $state<Record<string, Batch>>({});
  let gone = false;
  const TICK_MS = 10_000;
  let tick = $state<{ read: ImportTick; at: number } | null>(null);
  let ticks = 0;

  async function readTick(): Promise<void> {
    const turn = ++ticks;
    const found = await actGet(() => apiCall<"GET /api/imports/tick">("/api/imports/tick", { failed: "Couldn't read the import tick" }), { onError: ignoreFailure });
    if (found !== null && turn === ticks && !gone) tick = { read: found, at: nowSeconds() };
  }

  $effect(() => {
    if (filters.state !== "on_it" || filters.compare !== null) return;
    const timer = setInterval(() => void readTick(), TICK_MS);
    return () => clearInterval(timer);
  });

  onDestroy(() => {
    gone = true;
    watch.stop();
    loader.stop();
  });

  const loader = new Loader(async (signal) => {
    loads += 1;
    const wanted = filtersOf(router.search);
    const unfiltered = wanted.type === null && wanted.person === null && wanted.source === null && wanted.exportId == null;
    const generation = unfiltered ? reservePending() : null;
    try {
      const [list, people, tabs, read] = await Promise.all([
        apiCall<"GET /api/exceptions">(listAddress(wanted), { failed: "Couldn't load the exceptions", signal }),
        apiCall<"GET /api/people">("/api/people", { failed: "Couldn't load the people", signal }),
        wanted.type === null ? null : apiCall<"GET /api/exceptions">(countAddress({ ...wanted, type: null }), { failed: "Couldn't load the exceptions", signal }),
        wanted.state === "on_it" ? apiCall<"GET /api/imports/tick">("/api/imports/tick", { failed: "Couldn't read the import tick", signal }) : null,
      ]);
      if (generation !== null) showPending(generation, list.counts.state.needs_you ?? 0);
      ticks += 1;
      tick = null;
      return { list, tabs: (tabs ?? list).counts.state, people: people.people, tick: read, now: nowSeconds() };
    } catch (failure) {
      if (generation !== null) releasePending(generation);
      throw failure;
    }
  });

  const tabCounts = $derived(loader.current.kind === "ready" ? loader.current.data.tabs : null);

  $effect(() => {
    void router.search;
    if (filters.compare !== null) return;
    showAll = false;
    expanded = {};
    groupError = "";
    void loader.load();
  });

  function go(next: Omit<Filters, "compare">): void {
    router.go(addressOf(next));
  }

  function tab(state: ExceptionState): string {
    return addressOf({ state, type: null, person: filters.person, source: filters.source, exportId: filters.exportId });
  }

  async function recount(group: ExceptionRow | null = null, every = false): Promise<void> {
    void refreshPending();
    if (loader.current.kind !== "ready") return;
    const groups = every ? loader.current.data.list.rows.filter((row) => row.id === null && expanded[groupKey(row)]) : group === null ? [] : [group];
    for (const each of groups) {
      const key = groupKey(each);
      if (expanded[key]) expanded = { ...expanded, [key]: { ...expanded[key], stale: true } };
    }
    const chosen = filtersOf(router.search);
    const started = loads;
    const found = await actGet(() => apiCall<"GET /api/exceptions">(countAddress(chosen)), { onError: ignoreFailure });
    const tabs = chosen.type === null ? found : await actGet(() => apiCall<"GET /api/exceptions">(countAddress({ ...chosen, type: null })), { onError: ignoreFailure });
    if (found !== null && tabs !== null && started === loads && loader.current.kind === "ready") {
      loader.current = { kind: "ready", data: { ...loader.current.data, tabs: tabs.counts.state, list: { ...loader.current.data.list, counts: found.counts, total: found.total } } };
    }
    await Promise.all(groups.map((each) => resize(each, started)));
  }

  async function resize(group: ExceptionRow, started: number): Promise<void> {
    const key = groupKey(group);
    if (!expanded[key]) return;
    const sized = await actGet(() => apiCall<"GET /api/exceptions">(groupAddress(group, PAST_THE_LAST_PAGE, filters.exportId)), { onError: ignoreFailure });
    const open = expanded[key];
    if (sized !== null && open && started === loads) {
      expanded = { ...expanded, [key]: { ...open, total: sized.total, more: open.more || (open.page + 1) * sized.page_size < sized.total } };
    }
  }

  async function expand(row: ExceptionRow, page = 0): Promise<void> {
    const key = groupKey(row);
    opening = key;
    groupError = "";
    const before = expanded[key];
    const pages = await actGet(async () => {
      const found: Exceptions[] = [];
      for (let next = before?.stale ? 0 : page; next <= page; next++) {
        found.push(await apiCall<"GET /api/exceptions">(groupAddress(row, next, filters.exportId), { failed: "Couldn't load these photos" }));
      }
      return found;
    }, { onError: (m) => (groupError = m) });
    opening = null;
    if (pages === null) return;
    const rows = [...(before?.rows ?? [])];
    const seen: Record<string, boolean> = Object.fromEntries(rows.map((member) => [keyOf(member), true]));
    for (const member of pages.flatMap((found) => found.rows)) {
      if (!seen[keyOf(member)]) {
        seen[keyOf(member)] = true;
        rows.push(member);
      }
    }
    const last = pages[pages.length - 1];
    expanded = { ...expanded, [key]: { rows, page, more: (page + 1) * last.page_size < last.total, stale: false, total: last.total } };
  }

  async function runBatch(key: string, ask: (fail: (m: string) => void) => Promise<number[]>, group: ExceptionRow | null): Promise<void> {
    if (batches[key]?.open) return;
    batches = { ...batches, [key]: { open: true, error: "", ended: null } };
    let message = "";
    const fail = (m: string) => (message ||= m);
    const ended = await actGet(async () => {
      const ids = await ask(fail);
      return ids.length || !message ? watch.follow(ids) : null;
    }, { onError: fail });
    if (gone) return;
    batches = { ...batches, [key]: { open: false, error: message, ended } };
    if (ended !== null) void recount(group, key === ALL);
    void readTick();
  }

  function ask(row: ExceptionRow, id: number): Promise<number> {
    return askRun(row.kind, id, watch);
  }

  function batchKey(row: ExceptionRow): string {
    return row.id === null ? `group-${groupKey(row)}` : `item-${runKey(row.kind, row.id)}`;
  }

  function runRow(row: ExceptionRow, group: ExceptionRow | null): Promise<void> {
    const id = row.id;
    if (id === null) {
      return runBatch(batchKey(row), async (fail) => {
        const ids: number[] = [];
        for (const member of row.ids) {
          const queued = await actGet(() => ask(row, member), { onError: fail });
          if (queued === null) break;
          ids.push(queued);
        }
        return ids;
      }, row);
    }
    return runBatch(batchKey(row), async () => [await ask(row, id)], group);
  }

  function resume(row: ExceptionRow, group: ExceptionRow | null): Promise<void> {
    const last = row.id === null ? null : watch.latest(row.kind, row.id, row.last_run);
    if (last === null || !isOpen(last)) return Promise.resolve();
    return runBatch(batchKey(row), async () => [last.id], group);
  }

  function followRun(row: ExceptionRow, group: ExceptionRow | null, run: ExceptionRun): Promise<void> {
    watch.note(run);
    return runBatch(batchKey(row), async () => [run.id], group);
  }

  function runAll(): void {
    void runBatch(ALL, async () => (await apiCall<"POST /api/exceptions/run-all">("/api/exceptions/run-all", { method: "POST", failed: RUN_FAILED })).ids, null);
  }

  function runOf(row: ExceptionRow, group: ExceptionRow | null, now: number): RunView | null {
    if (!runnable(row) && !checkable(row)) return null;
    const batch = batches[batchKey(row)];
    const latest = row.id === null ? null : watch.latest(row.kind, row.id, row.last_run);
    const ended = row.id === null ? (batch?.ended ?? null) : null;
    return {
      latest, busy: (batch?.open ?? false) || (batches[ALL]?.open ?? false), error: batch?.error ?? "",
      last: ended === null ? null : `${ago(finishedAt(ended, now), now)}: ${tally(ended)}.`, start: () => runRow(row, group), resume: () => resume(row, group),
      follow: (run) => followRun(row, group, run),
    };
  }

  type Shown = { row: ExceptionRow; group: ExceptionRow | null };

  function rowsOf(list: Exceptions): Shown[] {
    return list.rows.flatMap((row): Shown[] => {
      const open = row.id === null ? expanded[groupKey(row)] : undefined;
      return open ? open.rows.map((member) => ({ row: member, group: row })) : [{ row, group: null }];
    });
  }

  let comparing = $state<number | null>(null);

  function keyOf(row: ExceptionRow): string {
    return row.id === null ? `group-${groupKey(row)}` : `${row.kind}-${row.id}`;
  }
</script>

{#if filters.compare !== null}
  <div class="flex flex-col gap-4">
    <a class="inline-flex min-h-11 items-center self-start font-semibold" href={backFromCompare(filters)} onclick={(event) => followLink(event, backFromCompare(filters))}>← Exceptions</a>
    {#if filters.exportId != null}
      {@const everyExport = compareAddress(comparing ?? (filters.compare > 0 ? filters.compare : null), { ...filters, exportId: null })}
      <p class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span>{exportLine(filters.exportId)}</span>
        <a class="font-semibold underline" href={everyExport} onclick={(event) => followLink(event, everyExport)}>Show every export</a>
      </p>
    {/if}
    {#key `${filters.compare}-${filters.exportId ?? ""}`}
      <ComparePair start={filters.compare} exportId={filters.exportId ?? null} bind:current={comparing} />
    {/key}
  </div>
{:else}
  <div class="flex flex-col gap-6">
    <div class="flex flex-col gap-1">
      <h1 class="text-xl font-bold tracking-tight">Exceptions</h1>
      <p class="text-ink-muted">Photos Darkroom can’t finish on its own, and what it is doing about the rest. Nothing here is removed until you decide.</p>
    </div>

    <nav aria-label="Exception state" class="flex overflow-x-auto border-b border-line">
      {#each STATES as state (state)}
        <a href={tab(state)} aria-current={filters.state === state ? "page" : undefined}
          class="-mb-px flex min-h-11 items-center gap-2 border-b-2 border-transparent px-3 py-2.5 font-semibold whitespace-nowrap text-ink-muted aria-[current=page]:border-ink aria-[current=page]:text-ink"
          onclick={(event) => followLink(event, tab(state))}>
          {stateLabels[state]}
          {#if tabCounts}<Chip tone={state === "needs_you" ? "warn" : "neutral"} label={String(tabCounts[state] ?? 0)} />{/if}
        </a>
      {/each}
    </nav>

    {#if loader.current.kind === "loading"}
      <p role="status" class="text-ink-muted">Loading...</p>
    {:else if loader.current.kind === "error"}
      <LoadFailed message={loader.current.message} retry={() => loader.load()} />
    {:else}
      {@const data = loader.current.data}
      {@const list = data.list}
      {@const types = typeOptions(list.counts.type, filters.type)}
      {@const persons = personOptions(list.counts.person, data.people, filters.person)}
      {@const sources = sourceOptions(list.counts.source, filters.source)}
      {@const shown = rowsOf(list)}
      {@const visible = showAll ? shown : shown.slice(0, SHOWN_AT_FIRST)}
      {#if data.tick}
        {@const ticked = tick ?? { read: data.tick, at: data.now }}
        {@const all = batches[ALL]}
        <section class="card md:p-5" aria-labelledby="tick-heading">
          <div class="flex items-center justify-between gap-3">
            <div class="flex min-w-0 flex-col gap-0.5">
              <h2 id="tick-heading" class="font-semibold">Import tick</h2>
              <p class="text-ink-muted">{tickLine(ticked.read, ticked.at)}</p>
            </div>
            <button type="button" class="btn flex-none" disabled={all?.open} onclick={runAll}>Run all now</button>
          </div>
          {#if all?.ended}
            <p role="status" class="border-l-3 border-ok pl-2.5 text-sm">Ran now, {ago(finishedAt(all.ended, data.now), data.now)}: {tally(all.ended)}.</p>
          {/if}
          <FormError message={all?.error ?? ""} />
        </section>
      {/if}
      <section class="flex flex-col gap-3" aria-label="Filters">
        {#if filters.exportId != null}
          {@const everyExport = addressOf({ ...filters, exportId: null })}
          <p class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <span>{exportLine(filters.exportId)}</span>
            <a class="font-semibold underline" href={everyExport} onclick={(event) => followLink(event, everyExport)}>Show every export</a>
          </p>
        {/if}
        <div class="flex flex-col gap-1.5">
          <span class="label" id="type-filter">Type</span>
          <div class="flex gap-1.5 overflow-x-auto pb-0.5 md:flex-wrap md:overflow-visible" role="group" aria-labelledby="type-filter">
            <button type="button" class="btn flex-none px-3 aria-pressed:border-ink aria-pressed:bg-ink aria-pressed:text-surface" aria-pressed={filters.type === null}
              onclick={() => go({ ...filters, type: null })}>All <span class="font-bold tabular-nums opacity-85">{sum(list.counts.type)}</span></button>
            {#each types as option (option.value)}
              <button type="button" class="btn flex-none px-3 aria-pressed:border-ink aria-pressed:bg-ink aria-pressed:text-surface" aria-pressed={filters.type === option.value}
                onclick={() => go({ ...filters, type: option.value })}>{option.label} <span class="font-bold tabular-nums opacity-85">{option.count}</span></button>
            {/each}
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2 md:flex md:gap-3">
          <div class="flex min-w-0 flex-col gap-1.5 md:min-w-48">
            <label class="label" for="person-filter">Person</label>
            <select id="person-filter" class="input" value={filters.person ?? ""} onchange={(event) => go({ ...filters, person: event.currentTarget.value || null })}>
              <option value="">Everyone ({sum(list.counts.person)})</option>
              {#each persons as option (option.value)}
                <option value={option.value}>{option.label} ({option.count})</option>
              {/each}
            </select>
          </div>
          <div class="flex min-w-0 flex-col gap-1.5 md:min-w-48">
            <label class="label" for="source-filter">Source</label>
            <select id="source-filter" class="input" value={filters.source ?? ""}
              onchange={(event) => go({ ...filters, source: (sources.find((option) => option.value === event.currentTarget.value)?.value ?? null) as Filters["source"] })}>
              <option value="">All sources ({sum(list.counts.source)})</option>
              {#each sources as option (option.value)}
                <option value={option.value}>{option.label} ({option.count})</option>
              {/each}
            </select>
          </div>
        </div>
      </section>

      <section class="card md:p-5" aria-labelledby="exceptions-heading">
        <div class="flex items-center justify-between gap-3">
          <h2 id="exceptions-heading" class="text-md font-semibold">{heading(filters.state, list.total)}</h2>
          <span class="hidden text-sm text-ink-muted md:inline">Oldest first</span>
        </div>
        <FormError message={groupError} />
        {#if shown.length === 0}
          <p class="text-ink-muted">{emptyLine(filters.state, filtered)}</p>
        {:else}
          <ul class="flex flex-col">
            {#each visible as entry (keyOf(entry.row))}
              <ExceptionItem row={entry.row} people={data.people} now={data.now} compare={(id) => router.go(compareAddress(id, filters))}
                expand={(row) => expand(row)} changed={() => recount(entry.group)} expanding={opening === groupKey(entry.row)} run={runOf(entry.row, entry.group, data.now)}
                details={(entry.row.kind === "hold" || entry.row.kind === "backfill") && entry.row.id !== null ? detailAddress(entry.row.kind, entry.row.id, filters) : null} />
            {/each}
          </ul>
          {#each list.rows.filter((row) => row.id === null && expanded[groupKey(row)]?.more) as group (groupKey(group))}
            {@const open = expanded[groupKey(group)]}
            {#if showAll || shown.length <= SHOWN_AT_FIRST}
              <button type="button" class="btn self-start" disabled={opening !== null} onclick={() => expand(group, open.page + 1)}>Show more of the {open.total}</button>
            {/if}
          {/each}
          {#if !showAll && shown.length > SHOWN_AT_FIRST}
            <button type="button" class="btn self-start" onclick={() => (showAll = true)}>Show {shown.length - SHOWN_AT_FIRST} more</button>
          {/if}
        {/if}
      </section>
      {#if filters.type === "possible_duplicate"}
        <a class="inline-flex min-h-11 items-center self-start font-semibold underline" href={compareAddress(null, filters)} onclick={(event) => followLink(event, compareAddress(null, filters))}>Past decisions</a>
      {/if}
    {/if}
  </div>
{/if}
