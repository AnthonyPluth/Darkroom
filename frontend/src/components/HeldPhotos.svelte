<script lang="ts">
  import { onMount, tick } from "svelte";
  import type { Holds, PersonView } from "$lib/api-types";
  import { act } from "$lib/act";
  import { ApiError } from "$lib/api";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { personName } from "$lib/review";
  import LoadFailed from "./LoadFailed.svelte";
  import HeldPhoto from "./HeldPhoto.svelte";
  import FormError from "../forms/FormError.svelte";

  let { people, onCount }: { people: readonly Pick<PersonView, "id" | "name">[]; onCount: (count: number | null) => void } = $props();
  let after: number | null = null;
  let more = $state(false);
  let conflict = $state("");
  let saved = $state<{ id: number; name: string }[]>([]);
  let away = $state<number[]>([]);
  let heading = $state<HTMLElement>();
  let list = $state<HTMLElement>();
  const loader: Loader<Holds & { hasMore: boolean }> = new Loader(async () => {
    const cursor = after;
    const shown = loader.current.kind === "ready" ? loader.current.data.holds : [];
    let page = await apiCall<"GET /api/holds">(cursor === null ? "/api/holds" : `/api/holds?after=${cursor}`);
    let holds = merged(cursor === null ? [] : shown, page.holds);
    while (cursor === null && holds.length < shown.length && page.holds.length > 0) {
      const before = holds.length;
      page = await apiCall<"GET /api/holds">(`/api/holds?after=${holds[holds.length - 1].id}`);
      holds = merged(holds, page.holds);
      if (holds.length === before) break;
    }
    return { ...page, holds, hasMore: page.holds.length > 0 };
  });

  function merged(prior: Holds["holds"], next: Holds["holds"]): Holds["holds"] {
    const seen = new Set(prior.map((row) => row.id));
    return [...prior, ...next.filter((row) => !seen.has(row.id))];
  }

  $effect(() => onCount(loader.current.kind === "ready" ? loader.current.data.total : null));
  onMount(() => void refresh());

  async function refresh(message = "", justSaved?: { id: number; name: string }): Promise<void> {
    conflict = message;
    after = null;
    if (justSaved) {
      saved = [...saved.filter((entry) => entry.id !== justSaved.id), justSaved];
      await remove(justSaved.id);
    }
    await loader.load(loader.current.kind === "ready");
  }

  function control(id: number): HTMLElement | null {
    const card = `article[aria-labelledby="held-name-${id}"]`;
    return list?.querySelector<HTMLElement>(`${card} button:not(.hidden), ${card} input, ${card} select`) ?? null;
  }

  async function focusBeside(id: number): Promise<void> {
    const rows = loader.current.kind === "ready" ? loader.current.data.holds.filter((row) => row.id === id || !away.includes(row.id)) : [];
    const at = rows.findIndex((row) => row.id === id);
    const next = at === -1 ? undefined : (rows[at + 1] ?? rows[at - 1]);
    await tick();
    ((next ? control(next.id) : null) ?? heading)?.focus();
  }

  async function hide(id: number): Promise<void> {
    if (away.includes(id)) return;
    away = [...away, id];
    await focusBeside(id);
  }

  async function show(id: number): Promise<void> {
    if (!away.includes(id)) return;
    away = away.filter((hidden) => hidden !== id);
    await tick();
    control(id)?.focus();
  }

  async function remove(id: number): Promise<void> {
    if (loader.current.kind !== "ready") return;
    const rows = loader.current.data.holds;
    if (!rows.some((row) => row.id === id)) return;
    const moved = away.includes(id);
    if (!moved) await focusBeside(id);
    loader.current = { kind: "ready", data: { ...loader.current.data, holds: rows.filter((row) => row.id !== id), total: Math.max(0, loader.current.data.total - 1) } };
    away = away.filter((hidden) => hidden !== id);
  }

  async function undoSaved(entry: { id: number; name: string }): Promise<void> {
    let failure = "";
    let gone = false;
    const ok = await act(() => apiCall<"POST /api/holds/{id}/undo">(`/api/holds/${entry.id}/undo`, { method: "POST" }), {
      onError: (reason, error) => {
        failure = reason;
        gone = error instanceof ApiError && [404, 409].includes(error.status);
      },
    });
    if (ok || gone) saved = saved.filter((kept) => kept.id !== entry.id);
    if (ok || gone) await refresh(failure);
    else conflict = failure;
  }

  async function loadMore(): Promise<void> {
    if (more || loader.current.kind !== "ready") return;
    after = loader.current.data.holds.at(-1)?.id ?? null;
    if (after === null) return;
    more = true;
    try {
      await loader.load(true);
    } finally {
      more = false;
    }
  }
</script>

<section class="card scroll-mt-4 md:p-5 max-md:[&_.btn]:min-h-[44px] max-md:[&_.input]:min-h-[44px]" id="held-photos" aria-labelledby="held-photos-heading">
  <h2 id="held-photos-heading" class="text-md font-semibold outline-none" tabindex="-1" bind:this={heading}>Held photos</h2>
  <FormError message={conflict} />
  {#each saved as entry (entry.id)}
    <p role="status">Saved for {entry.name}. <button type="button" class="underline underline-offset-4 max-md:min-h-[44px]" onclick={() => undoSaved(entry)}>Undo</button></p>
  {/each}
  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading held photos…</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message="Couldn’t load held photos." retry={() => refresh()} />
  {:else}
    {@const data = loader.current.data}
    {#if data.holds.every((row) => away.includes(row.id))}
      <p class="text-ink-muted">No held photos.</p>
    {/if}
    {#if data.holds.length > 0}
      <div class="flex flex-col" bind:this={list}>
        {#each data.holds as row (row.id)}
          <HeldPhoto {row} person={personName(people, row.person_id)} {refresh} {hide} {show} away={away.includes(row.id)} />
        {/each}
      </div>
      {#if data.hasMore && data.holds.length < data.total}
        <button type="button" class="btn self-start" disabled={more} onclick={loadMore}>Load more held photos</button>
      {/if}
    {/if}
  {/if}
</section>
