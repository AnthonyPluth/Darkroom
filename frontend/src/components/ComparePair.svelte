<script lang="ts">
  import { onMount, untrack } from "svelte";
  import type { ReviewSummary } from "$lib/api-types";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { nowSeconds, when } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { refreshPending } from "$lib/pending.svelte";
  import { viewport } from "$lib/viewport.svelte";
  import { camera, canUndo, compared, decidedBy, decisionChip, decisionDetail, frame, pairLabel, personName, savedSentence, size, undoUnavailable, wallClock } from "$lib/review";
  import Chip from "./Chip.svelte";
  import LoadFailed from "./LoadFailed.svelte";
  import Table from "./Table.svelte";
  import FormError from "../forms/FormError.svelte";

  type Saved = { id: number; message: string };

  let { start, exportId = null, current = $bindable(null) }: { start: number; exportId?: number | null; current?: number | null } = $props();

  let saved = $state<Saved | null>(null);
  let busy = $state(false);
  let error = $state("");
  let reassignTo = $state("");
  const noDecisions = $derived(exportId === null ? "No decisions yet." : `No decisions for Takeout export #${exportId} yet.`);
  let skipped: number[] = [];
  let after: number | null = untrack(() => (start > 1 ? start - 1 : null));

  function pendingPage(from: number | null, signal: AbortSignal) {
    const within = exportId === null ? "" : `&export=${exportId}`;
    return apiCall<"GET /api/review">(`/api/review?status=pending${within}${from === null ? "" : `&after=${from}`}`, { failed: "Couldn't load the review queue", signal });
  }

  const loader = new Loader(async (signal) => {
    let from = after;
    let skips = skipped;
    const [firstPage, resolved, people] = await Promise.all([
      pendingPage(from, signal),
      apiCall<"GET /api/review">(`/api/review?status=kept_both${exportId === null ? "" : `&export=${exportId}`}`, { failed: "Couldn't load the past decisions", signal }),
      apiCall<"GET /api/people">("/api/people", { failed: "Couldn't load the people", signal }),
    ]);
    let pending = firstPage;
    let first = pending.reviews.find((review) => !skips.includes(review.id));
    while (!first && pending.reviews.length > 0 && pending.before + pending.reviews.length < pending.pending) {
      from = pending.reviews[pending.reviews.length - 1].id;
      pending = await pendingPage(from, signal);
      first = pending.reviews.find((review) => !skips.includes(review.id));
    }
    if (!first) {
      skips = [];
      if (from !== null) {
        from = null;
        pending = await pendingPage(null, signal);
      }
      first = pending.reviews[0];
    }
    const position = first ? pending.before + pending.reviews.indexOf(first) + 1 : 0;
    const detail = first ? await apiCall<"GET /api/review/{id}">(`/api/review/${first.id}`, { failed: "Couldn't load the pair", signal }) : null;
    const past = [...resolved.reviews].sort((a, b) => (b.resolved_at ?? 0) - (a.resolved_at ?? 0));
    return {
      pending: pending.reviews, pendingCount: pending.pending, position, detail, past, people: people.people, now: nowSeconds(),
      from, skips, reassignTo: String(detail?.default_person_id ?? detail?.served_people[0]?.id ?? ""),
    };
  }, (data) => {
    after = data.from;
    skipped = data.skips;
    reassignTo = data.reassignTo;
    current = data.detail?.review.id ?? null;
    void refreshPending();
  });

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });

  async function refresh(): Promise<void> {
    await loader.load(true);
  }

  async function keep(id: number, name: string | null): Promise<void> {
    error = "";
    const ok = await act(() => apiCall<"POST /api/review/{id}/resolve">(`/api/review/${id}/resolve`, { method: "POST", body: { action: "keep_both" } }), {
      busy: (on) => (busy = on), onError: (m) => (error = m),
    });
    if (ok) {
      saved = { id, message: savedSentence(name) };
      await refresh();
    }
  }

  async function skip(id: number): Promise<void> {
    error = "";
    skipped = [...skipped, id];
    await refresh();
  }

  async function keepFor(id: number, name: string | null, personId: number): Promise<void> {
    error = "";
    let kept: ReviewSummary | null = null;
    const ok = await act(async () => {
      kept = (await apiCall<"POST /api/review/{id}/resolve">(`/api/review/${id}/resolve`, { method: "POST", body: { action: "keep_both" } })).review;
      if (kept.kept_item_id !== null && kept.kept_person_id !== personId) {
        await apiCall<"POST /api/media/{id}/reassign">(`/api/media/${kept.kept_item_id}/reassign`, { method: "POST", body: { person_id: personId } });
      }
    }, { busy: (on) => (busy = on), onError: (m) => (error = m) });
    if (ok || kept !== null) saved = { id, message: savedSentence(name) };
    await refresh();
  }

  async function undo(id: number): Promise<void> {
    error = "";
    const ok = await act(() => apiCall<"POST /api/review/{id}/undo">(`/api/review/${id}/undo`, { method: "POST" }), {
      busy: (on) => (busy = on), onError: (m) => (error = m),
    });
    if (ok) {
      if (saved?.id === id) saved = null;
      await refresh();
    }
  }

</script>

<div class="flex flex-col gap-6">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Possible duplicates</h1>
    {#if loader.current.kind === "ready"}
      {@const count = loader.current.data.pendingCount}
      <p class="text-ink-muted">
        {count === 0
          ? `${exportId === null ? "Nothing to review." : `No pair from Takeout export #${exportId} is waiting.`} Pairs that look like the same photo saved twice show up here.`
          : `${count === 1 ? "1 pair looks" : `${count} pairs look`} like the same photo saved twice. Nothing is removed until you decide.`}
      </p>
    {/if}
  </div>

  {#if saved}
    {@const savedId = saved.id}
    <div role="status" class="flex flex-col gap-2 rounded-md border border-ok bg-ok-bg p-3 md:flex-row md:items-center md:justify-between md:gap-4 md:py-2 md:pr-2 md:pl-4">
      <span class="flex items-center gap-2 font-semibold"><span aria-hidden="true" class="block size-2 flex-none rounded-full bg-ok"></span>{saved.message}</span>
      <button type="button" class="btn" disabled={busy} onclick={() => undo(savedId)}>Undo</button>
    </div>
  {/if}

  <FormError message={error} />

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const data = loader.current.data}
    {#if data.detail}
      {@const pair = data.detail}
      {@const pairId = pair.review.id}
      {@const choices = pair.served_people}
      <section class="card md:p-5" aria-label="Current pair">
        <div class="flex items-center justify-between gap-2">
          <h2 class="text-md font-semibold">Pair {data.position} of {data.pendingCount}</h2>
          <Chip tone="warn" label="Likely re-encode" />
        </div>
        <div class="grid grid-cols-2 gap-2.5 md:gap-6">
          {#each [{ key: "library", label: "In library", alt: "The photo already in the library" }, { key: "export", label: "From export", alt: "The photo from the export" }] as side (side.key)}
            {@const fields = side.key === "library" ? pair.library : pair.export}
            {@const other = side.key === "library" ? pair.export : pair.library}
            <div class="flex min-w-0 flex-col gap-3">
              <div class="relative flex h-38 items-end overflow-hidden rounded-md border border-line bg-raised p-2 md:h-75 md:p-3">
                {#if fields && (side.key === "library" || pair.export.held)}
                  <img class="absolute inset-0 size-full object-contain" src="/api/review/{pairId}/thumb/{side.key}" alt={side.alt} />
                {/if}
                <span class="relative rounded-sm bg-ink px-2 py-0.5 text-xs font-semibold text-surface">{side.label}</span>
              </div>
              {#if fields}
                <dl class="grid grid-cols-1 gap-0 md:grid-cols-[110px_minmax(0,1fr)] md:gap-x-3 md:gap-y-1.5">
                  <dt class="mt-1.5 text-xs text-ink-muted md:mt-0 md:text-base">File</dt>
                  <dd class="font-mono text-sm break-all">{fields.name ?? "Unknown"}</dd>
                  <dt class="mt-1.5 text-xs text-ink-muted md:mt-0 md:text-base">Size</dt>
                  <dd class:text-ink-muted={fields.bytes === null}>{fields.bytes === null ? "Not checked yet" : side.key === "export" ? compared(fields.bytes, other?.bytes ?? null) : size(fields.bytes)}</dd>
                  <dt class="mt-1.5 text-xs text-ink-muted md:mt-0 md:text-base">Capture time</dt>
                  <dd class:text-ink-muted={wallClock(fields.captured_local) === null}>{wallClock(fields.captured_local) ?? "Unknown"}</dd>
                  <dt class="mt-1.5 text-xs text-ink-muted md:mt-0 md:text-base">Camera</dt>
                  <dd>{camera(fields)}</dd>
                  <dt class="mt-1.5 text-xs text-ink-muted md:mt-0 md:text-base">{fields.is_video ? "Length" : "Dimensions"}</dt>
                  <dd>{frame(fields)}</dd>
                  {#if side.key === "library" && pair.library}
                    <dt class="mt-1.5 hidden text-xs text-ink-muted md:mt-0 md:block md:text-base">Person</dt>
                    <dd class="hidden md:block">{personName(data.people, pair.library.person_id)}</dd>
                  {:else}
                    <dt class="mt-1.5 hidden text-xs text-ink-muted md:mt-0 md:block md:text-base">Person</dt>
                    <dd class="hidden md:block">Unmatched</dd>
                  {/if}
                </dl>
              {:else}
                <p class="text-ink-muted">The library photo is no longer there.</p>
              {/if}
            </div>
          {/each}
        </div>
        <div class="flex flex-col gap-3 border-t border-raised pt-4 md:flex-row md:flex-wrap md:items-end">
          <button type="button" class="btn btn-primary" disabled={busy || !pair.export.held} onclick={() => keep(pairId, pair.review.name)}>Keep both</button>
          <button type="button" class="btn" disabled={busy} onclick={() => skip(pairId)}>Skip</button>
          {#if choices.length > 1}
            <div class="hidden flex-1 md:block"></div>
            <div class="flex flex-col gap-1 border-t border-raised pt-3 md:border-0 md:pt-0">
              <label class="label" for="reassign-to">Reassign to</label>
              <select id="reassign-to" class="input md:w-auto" bind:value={reassignTo}>
                {#each choices as person (person.id)}
                  <option value={String(person.id)}>{person.name}</option>
                {/each}
              </select>
            </div>
            <button type="button" class="btn" disabled={busy || !pair.export.held}
              onclick={() => keepFor(pairId, pair.review.name, Number(reassignTo || String(pair.default_person_id ?? choices[0].id)))}>Reassign</button>
          {/if}
        </div>
        <p class="text-sm text-ink-muted">
          Keep both stores the two files. Skip leaves the pair for later.
          {#if choices.length > 1}Reassign keeps both and gives the export file to the person you choose.{/if}
        </p>
        {#if !pair.export.held}<p class="text-sm text-ink-muted">The export's held copy is gone, so both files can't be kept.</p>{/if}
      </section>
    {/if}
  {/if}

  {#if loader.current.kind === "ready"}
    {@const data = loader.current.data}
    <section class="card md:p-5" aria-label="Past decisions">
      <h2 class="text-md font-semibold">Past decisions</h2>
      {#if viewport.desktop}
        <Table label="Past decisions" columns={["When", "Pair", "Decision", "By", ""]} rows={data.past} empty={noDecisions}>
          {#snippet row(review)}
            {@const chip = decisionChip(review, data.people)}
            <tr>
              <td data-label="When">{review.resolved_at === null ? "" : when(review.resolved_at, data.now)}</td>
              <td data-label="Pair"><span class="font-mono text-sm break-all">{pairLabel(review)}</span></td>
              <td data-label="Decision"><Chip tone={chip.tone} label={chip.label} /></td>
              <td data-label="By" class:text-ink-muted={decidedBy(review, data.people) === null}>{decidedBy(review, data.people) ?? "—"}</td>
              <td class="md:text-right">
                {#if canUndo(review, data.now)}
                  <button type="button" class="btn w-full md:w-auto" disabled={busy} aria-label="Undo {pairLabel(review)}" onclick={() => undo(review.id)}>Undo</button>
                {:else}
                  <span class="text-ink-muted">{undoUnavailable(review)}</span>
                {/if}
              </td>
            </tr>
          {/snippet}
        </Table>
      {:else if data.past.length === 0}
        <p class="text-ink-muted">{noDecisions}</p>
      {:else}
        <ul class="flex flex-col" aria-label="Past decisions">
          {#each data.past as review (review.id)}
            {@const chip = decisionChip(review, data.people, true)}
            <li class="flex flex-col gap-2 border-t border-raised py-3 first:border-0 first:pt-0">
              <div class="flex items-center justify-between gap-2">
                <span class="font-mono text-sm break-all">{pairLabel(review)}</span>
                <Chip tone={chip.tone} label={chip.label} />
              </div>
              <p class="text-sm text-ink-muted">{decisionDetail(review, data.people, review.resolved_at === null ? "" : when(review.resolved_at, data.now))}</p>
              {#if canUndo(review, data.now)}
                <button type="button" class="btn w-full" disabled={busy} aria-label="Undo {pairLabel(review)}" onclick={() => undo(review.id)}>Undo</button>
              {:else}
                <span class="text-ink-muted">{undoUnavailable(review)}</span>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
    </section>

  {/if}

</div>
