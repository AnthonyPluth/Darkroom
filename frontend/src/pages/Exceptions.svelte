<script lang="ts">
  import { onDestroy } from "svelte";
  import type { ExceptionRow, ExceptionRun, Exceptions, ImportTick } from "$lib/api-types";
  import { actGet, ignoreFailure } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import {
    PAST_THE_LAST_PAGE, INTRO, addressOf, backFromCompare, checkable, compareAddress, countAddress, detailAddress, emptyLine, exportLine, filterLine, filtersOf, groupAddress, groupKey, heading, listAddress,
    personLabel, SHOWN_AT_FIRST, stateLabels, STATES, typeLabel, type ExceptionState,
  } from "$lib/exceptions";
  import { thousands } from "$lib/inProgress";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { followLink, router } from "$lib/nav.svelte";
  import { refreshPending, releasePending, reservePending, showPending } from "$lib/pending.svelte";
  import { RUN_FAILED, RunWatch, askRun, finishedAt, isOpen, runKey, runnable, tally, tickLine, type RunView } from "$lib/runs.svelte";
    import ComparePair from "../components/ComparePair.svelte";
  import ExceptionItem from "../components/ExceptionItem.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import PageBand from "../components/PageBand.svelte";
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
    shownGroups = {};
    expanded = {};
    groupError = "";
    void loader.load();
  });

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

  let comparing = $state<number | null>(null);

  type Group = { key: string; head: ExceptionRow; rows: ExceptionRow[]; count: number };
  let shownGroups = $state<Record<string, boolean>>({});

  function groupsOf(rows: readonly ExceptionRow[]): Group[] {
    const found: Group[] = [];
    for (const row of rows) {
      const key = groupKey(row);
      const group = found.find((known) => known.key === key);
      if (group === undefined) found.push({ key, head: row, rows: row.id === null ? [] : [row], count: row.count });
      else if (row.id !== null) {
        group.rows.push(row);
        group.count += row.count;
      }
    }
    return found;
  }

  function show(group: Group): void {
    if (group.head.id === null) void expand(group.head);
    else shownGroups = { ...shownGroups, [group.key]: true };
  }

  function hide(group: Group): void {
    if (group.head.id === null) {
      expanded = Object.fromEntries(Object.entries(expanded).filter(([key]) => key !== group.key));
    } else {
      shownGroups = { ...shownGroups, [group.key]: false };
    }
  }

  function keyOf(row: ExceptionRow): string {
    return row.id === null ? `group-${groupKey(row)}` : `${row.kind}-${row.id}`;
  }
</script>

{#snippet groupCard(group: Group, data: { now: number; people: readonly { id: number; name: string }[] })}
  {@const backend = group.head.id === null ? expanded[group.key] : undefined}
  {@const open = group.head.id === null ? backend !== undefined : group.rows.length === 1 || shownGroups[group.key] === true}
  {@const members = group.head.id === null ? (backend?.rows ?? []) : group.rows}
  {@const headRun = group.head.id === null ? runOf(group.head, null, data.now) : null}
  {@const titleId = `group-${group.key}`}
  <section class="dr-card" class:held={open && filters.state === "needs_you"} aria-labelledby={titleId}>
    <div class="dr-grp">
      <span class="n" class:on={filters.state === "on_it"}>{thousands(group.count)}</span>
      <h3 id={titleId}>{typeLabel(group.head.type)}</h3>
      <p>{personLabel(data.people, group.head.person_id)}. {group.head.wrong}</p>
      {#if group.count > 1}
        <div class="dr-grp-act">
          {#if open}
            <button type="button" class="btn" aria-expanded="true" onclick={() => hide(group)}>Hide</button>
          {:else}
            <button type="button" class="btn btn-primary" aria-expanded="false" disabled={opening === group.key} onclick={() => show(group)}>Show {thousands(group.count)}</button>
          {/if}
        </div>
      {/if}
    </div>
    {#if headRun && filters.state === "on_it"}
      <div class="dr-acts">
        <button type="button" class="btn" disabled={headRun.busy} onclick={headRun.start}>Run now</button>
      </div>
      {#if headRun.last}<p class="mt-2 text-sm text-muted">Last run: {headRun.last}</p>{/if}
      {#if headRun.error}<div class="mt-2"><FormError message={headRun.error} /></div>{/if}
    {/if}
    {#if open || (group.head.id !== null && members.length > 0)}
      <ul hidden={!open}>
        {#each members as row (keyOf(row))}
          <ExceptionItem {row} now={data.now} compare={(id) => router.go(compareAddress(id, filters))}
            changed={() => recount(group.head.id === null ? group.head : null)} run={runOf(row, group.head.id === null ? group.head : null, data.now)}
            details={(row.kind === "hold" || row.kind === "backfill") && row.id !== null ? detailAddress(row.kind, row.id, filters) : null} />
        {/each}
      </ul>
      {#if backend?.more}
        <div class="mt-3"><button type="button" class="btn" disabled={opening !== null} onclick={() => expand(group.head, backend.page + 1)}>Show more of the {thousands(backend.total)}</button></div>
      {/if}
    {/if}
  </section>
{/snippet}

{#if filters.compare !== null}
  <div class="flex flex-col gap-4 px-4 pt-5 pb-6 md:px-10 md:py-8">
    <a class="inline-flex min-h-[44px] items-center self-start font-semibold" href={backFromCompare(filters)} onclick={(event) => followLink(event, backFromCompare(filters))}>← Exceptions</a>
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
  <div class="dr">
    <PageBand title={loader.current.kind === "ready" ? heading(filters.state, loader.current.data.list.total) : "Exceptions"} sub={INTRO}>
      <nav aria-label="Exception state" class="dr-seg">
        {#each STATES as state (state)}
          <a href={tab(state)} aria-current={filters.state === state ? "page" : undefined} onclick={(event) => followLink(event, tab(state))}>
            {`${stateLabels[state]} `}{#if tabCounts}<span class="tabular-nums">{thousands(tabCounts[state] ?? 0)}</span>{/if}
          </a>
        {/each}
      </nav>
    </PageBand>

    <div class="dr-main">
      <div class="dr-wide flex flex-col gap-3">
        {#if loader.current.kind === "loading"}
          <p role="status" class="text-muted">Loading...</p>
        {:else if loader.current.kind === "error"}
          <LoadFailed message={loader.current.message} retry={() => loader.load()} />
        {:else}
          {@const data = loader.current.data}
          {@const list = data.list}
          {@const groups = groupsOf(list.rows)}
          {@const visible = showAll ? groups : groups.slice(0, SHOWN_AT_FIRST)}
          {#if data.tick}
            {@const ticked = tick ?? { read: data.tick, at: data.now }}
            {@const all = batches[ALL]}
            <section class="dr-card" aria-labelledby="tick-heading">
              <div class="dr-rh">
                <div class="flex min-w-0 flex-col gap-0.5">
                  <h2 id="tick-heading">Import tick</h2>
                  <p class="text-[14px] text-muted">{tickLine(ticked.read, ticked.at)}</p>
                </div>
                <button type="button" class="btn flex-none" disabled={all?.open} onclick={runAll}>Run all now</button>
              </div>
              {#if all?.ended}
                <p role="status" class="mt-2 border-l-3 border-ok pl-2.5 text-sm">Ran now, {ago(finishedAt(all.ended, data.now), data.now)}: {tally(all.ended)}.</p>
              {/if}
              <FormError message={all?.error ?? ""} />
            </section>
          {/if}
          {#if filters.exportId != null}
            {@const everyExport = addressOf({ ...filters, exportId: null })}
            <p class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[14px]">
              <span class="text-muted">{exportLine(filters.exportId)}</span>
              <a class="inline-flex min-h-[44px] items-center font-semibold underline underline-offset-4" href={everyExport} onclick={(event) => followLink(event, everyExport)}>Show every export</a>
            </p>
          {/if}
          {#if filters.type !== null || filters.person !== null || filters.source !== null}
            {@const everything = addressOf({ ...filters, type: null, person: null, source: null })}
            <p class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[14px]">
              <span class="text-muted">{filterLine(filters, data.people)}</span>
              <a class="inline-flex min-h-[44px] items-center font-semibold underline underline-offset-4" href={everything} onclick={(event) => followLink(event, everything)}>Show all</a>
            </p>
          {/if}
          <FormError message={groupError} />
          {#if groups.length === 0}
            <div class="dr-card"><p class="text-muted">{emptyLine(filters.state, filtered)}</p></div>
          {:else}
            {#each visible as group (group.key)}
              {@render groupCard(group, data)}
            {/each}
            {#if !showAll && groups.length > SHOWN_AT_FIRST}
              <div><button type="button" class="btn" onclick={() => (showAll = true)}>Show {groups.length - SHOWN_AT_FIRST} more</button></div>
            {/if}
          {/if}
          {#if filters.type === "possible_duplicate"}
            <a class="inline-flex min-h-[44px] items-center self-start font-semibold underline underline-offset-4" href={compareAddress(null, filters)} onclick={(event) => followLink(event, compareAddress(null, filters))}>Past decisions</a>
          {/if}
        {/if}
      </div>
    </div>
  </div>
{/if}
