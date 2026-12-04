<script lang="ts">
  import type { ExceptionRow, Exceptions } from "$lib/api-types";
  import { actGet, ignoreFailure } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import {
    PAST_THE_LAST_PAGE, addressOf, BASE, compareAddress, countAddress, emptyLine, filtersOf, groupAddress, groupKey, heading, listAddress, PAST_DECISIONS, personOptions, SHOWN_AT_FIRST, sourceOptions, stateLabels, STATES, sum, typeOptions,
    type ExceptionState, type Filters,
  } from "$lib/exceptions";
  import { nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { followLink, router } from "$lib/nav.svelte";
  import { refreshPending, releasePending, reservePending, showPending } from "$lib/pending.svelte";
  import Chip from "../components/Chip.svelte";
  import ComparePair from "../components/ComparePair.svelte";
  import ExceptionItem from "../components/ExceptionItem.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";

  const backAddress = `${BASE}?type=possible_duplicate`;

  type Expanded = { rows: ExceptionRow[]; page: number; more: boolean; stale: boolean; total: number };

  const filters = $derived(filtersOf(router.search));
  const filtered = $derived(filters.type !== null || filters.person !== null || filters.source !== null);
  let showAll = $state(false);
  let expanded = $state<Record<string, Expanded>>({});
  let opening = $state<string | null>(null);
  let groupError = $state("");
  let loads = 0;

  const loader = new Loader(async () => {
    loads += 1;
    const wanted = filtersOf(router.search);
    const unfiltered = wanted.type === null && wanted.person === null && wanted.source === null;
    const generation = unfiltered ? reservePending() : null;
    try {
      const [list, people, tabs] = await Promise.all([
        apiCall<"GET /api/exceptions">(listAddress(wanted), { failed: "Couldn't load the exceptions" }),
        apiCall<"GET /api/people">("/api/people", { failed: "Couldn't load the people" }),
        wanted.type === null ? null : apiCall<"GET /api/exceptions">(countAddress({ ...wanted, type: null }), { failed: "Couldn't load the exceptions" }),
      ]);
      if (generation !== null) showPending(generation, list.counts.state.needs_you ?? 0);
      return { list, tabs: (tabs ?? list).counts.state, people: people.people, now: nowSeconds() };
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
    return addressOf({ state, type: null, person: filters.person, source: filters.source });
  }

  async function recount(): Promise<void> {
    void refreshPending();
    expanded = Object.fromEntries(Object.entries(expanded).map(([key, open]) => [key, { ...open, stale: true }]));
    if (loader.current.kind !== "ready") return;
    const chosen = filtersOf(router.search);
    const started = loads;
    const found = await actGet(() => apiCall<"GET /api/exceptions">(countAddress(chosen)), { onError: ignoreFailure });
    const tabs = chosen.type === null ? found : await actGet(() => apiCall<"GET /api/exceptions">(countAddress({ ...chosen, type: null })), { onError: ignoreFailure });
    if (found !== null && tabs !== null && started === loads && loader.current.kind === "ready") {
      loader.current = { kind: "ready", data: { ...loader.current.data, tabs: tabs.counts.state, list: { ...loader.current.data.list, counts: found.counts, total: found.total } } };
    }
    const groups = loader.current.kind === "ready" ? loader.current.data.list.rows.filter((row) => row.id === null && expanded[groupKey(row)]) : [];
    for (const group of groups) {
      const sized = await actGet(() => apiCall<"GET /api/exceptions">(groupAddress(group, PAST_THE_LAST_PAGE)), { onError: ignoreFailure });
      const open = expanded[groupKey(group)];
      if (sized !== null && open && started === loads) {
        expanded = { ...expanded, [groupKey(group)]: { ...open, total: sized.total, more: (open.page + 1) * sized.page_size < sized.total } };
      }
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
        found.push(await apiCall<"GET /api/exceptions">(groupAddress(row, next), { failed: "Couldn't load these photos" }));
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

  type Shown = { row: ExceptionRow; group: ExceptionRow | null };

  function rowsOf(list: Exceptions): Shown[] {
    return list.rows.flatMap((row): Shown[] => {
      const open = row.id === null ? expanded[groupKey(row)] : undefined;
      return open ? open.rows.map((member) => ({ row: member, group: row })) : [{ row, group: null }];
    });
  }

  function keyOf(row: ExceptionRow): string {
    return row.id === null ? `group-${groupKey(row)}` : `${row.kind}-${row.id}`;
  }
</script>

{#if filters.compare !== null}
  <div class="flex flex-col gap-4">
    <a class="inline-flex min-h-11 items-center self-start font-semibold" href={backAddress} onclick={(event) => followLink(event, backAddress)}>← Exceptions</a>
    {#key filters.compare}
      <ComparePair start={filters.compare} />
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
      <section class="flex flex-col gap-3" aria-label="Filters">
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
              <ExceptionItem row={entry.row} people={data.people} now={data.now} compare={(id) => router.go(compareAddress(id))}
                expand={(row) => expand(row)} changed={recount} expanding={opening === groupKey(entry.row)} />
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
        <a class="inline-flex min-h-11 items-center self-start font-semibold underline" href={PAST_DECISIONS} onclick={(event) => followLink(event, PAST_DECISIONS)}>Past decisions</a>
      {/if}
    {/if}
  </div>
{/if}
