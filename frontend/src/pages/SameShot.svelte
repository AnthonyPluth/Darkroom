<script lang="ts">
  import { onMount, tick } from "svelte";
  import type { SameShotBulkReply, SameShotList } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { BULK, BULK_RELOADED, EMPTY, INTRO, LOAD_FAILED, NOT_READY, TITLE, UNDO, bulkResult, bulkSentence, decidedLine, heading, type Choice } from "$lib/sameShot";
  import LoadFailed from "../components/LoadFailed.svelte";
  import SameShotCard from "../components/SameShotCard.svelte";
  import FormError from "../forms/FormError.svelte";

  const EAGER = 12;

  type Decided = { key: number; id: number; choice: Choice; error: string };

  const loader = new Loader(() => apiCall<"GET /api/same-shot">("/api/same-shot"));
  let errors = $state<Record<number, string>>({});
  let decided = $state<Decided[]>([]);
  let keys = 0;
  let notice = $state("");
  let bulkOpen = $state(false);
  let bulkBusy = $state(false);
  let bulkError = $state("");
  let bulkPanel = $state<HTMLElement>();
  let bulkTrigger: HTMLElement | null = null;

  onMount(() => void loader.load());

  const body = (choice: Choice) => (choice.kind === "upload" ? { action: "upload" as const } : { action: "represented" as const, asset_id: choice.asset });

  async function reload(): Promise<void> {
    await loader.load(true);
    if (loader.current.kind !== "ready") return;
    const present = new Set(loader.current.data.holds.map((row) => row.id));
    const gone = Object.entries(errors).filter(([id]) => !present.has(Number(id)));
    if (gone.length > 0) notice = gone[0][1];
    errors = Object.fromEntries(Object.entries(errors).filter(([id]) => present.has(Number(id))));
  }

  async function decide(id: number, choice: Choice): Promise<boolean> {
    notice = "";
    const { [id]: _cleared, ...rest } = errors;
    errors = rest;
    let refresh = false;
    const ok = await act(() => apiCall<"POST /api/same-shot/{id}/resolve">(`/api/same-shot/${id}/resolve`, { method: "POST", body: body(choice) }), {
      onError: (message, failure) => {
        errors = { ...errors, [id]: message };
        refresh = failure instanceof ApiError && [404, 409].includes(failure.status);
      },
    });
    if (ok) {
      decided = [{ key: ++keys, id, choice, error: "" }, ...decided];
      await loader.load(true);
    } else if (refresh) {
      await reload();
    }
    return ok;
  }

  async function undo(entry: Decided): Promise<void> {
    const note = (error: string) => (decided = decided.map((each) => (each.key === entry.key ? { ...each, error } : each)));
    note("");
    const ok = await act(() => apiCall<"POST /api/same-shot/{id}/resolve">(`/api/same-shot/${entry.id}/resolve`, { method: "POST", body: { action: "undo" } }), {
      onError: note,
    });
    if (ok) {
      decided = decided.filter((each) => each.key !== entry.key);
      await loader.load(true);
    }
  }

  async function openBulk(button: HTMLElement): Promise<void> {
    bulkTrigger = button;
    bulkError = "";
    bulkOpen = true;
    await tick();
    bulkPanel?.focus();
  }

  async function closeBulk(): Promise<void> {
    bulkOpen = false;
    await tick();
    bulkTrigger?.focus();
  }

  async function runBulk(ids: number[]): Promise<void> {
    if (bulkBusy) return;
    bulkError = "";
    notice = "";
    let done: SameShotBulkReply | null = null;
    let failure = "";
    bulkBusy = true;
    try {
      const ok = await act(async () => (done = await apiCall<"POST /api/same-shot/bulk">("/api/same-shot/bulk", { method: "POST", body: { hold_ids: ids } })), { onError: (message) => (failure = message) });
      if (ok && done !== null) {
        bulkOpen = false;
        notice = bulkResult(done);
        await loader.load(true);
      } else if (!ok) {
        bulkOpen = false;
        notice = `${failure} ${BULK_RELOADED}`;
        await loader.load(true);
      }
    } finally {
      bulkBusy = false;
    }
  }
</script>

{#snippet content(data: SameShotList)}
  {#if !data.ready}
    <section class="card md:p-5" aria-label={NOT_READY}>
      <h2 class="text-md font-semibold">{NOT_READY}</h2>
      <p role="status">{data.reason}</p>
    </section>
  {:else}
    {#if notice}<p role="status" class="rounded-md border border-line bg-surface px-3 py-2.5">{notice}</p>{/if}
    {#each decided as entry (entry.key)}
      <div class="flex flex-col gap-2 rounded-md border border-line bg-surface px-3 py-2.5 md:flex-row md:items-center md:justify-between" role="status">
        <p>{decidedLine(entry.choice)}</p>
        <button type="button" class="btn self-start" onclick={() => undo(entry)}>{UNDO.button}</button>
      </div>
      <FormError message={entry.error} />
    {/each}
    {#if data.holds.length === 0}
      <section class="card md:p-5" aria-label="Nothing waiting">
        <p class="text-ink-muted">{EMPTY}</p>
      </section>
    {:else}
      {#if data.bulk > 0}
        <section class="card md:p-5" aria-label="Settle several at once">
          <p>{bulkSentence(data.bulk)}</p>
          {#if bulkOpen}
            <div class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3" role="group" aria-labelledby="same-shot-bulk-title" tabindex="-1" bind:this={bulkPanel}>
              <h3 id="same-shot-bulk-title" class="font-semibold">{BULK.title}</h3>
              <p>{BULK.text}</p>
              <FormError message={bulkError} />
              <div class="flex flex-wrap items-center gap-3">
                <button type="button" class="btn btn-primary" disabled={bulkBusy} onclick={() => runBulk(data.holds.filter((row) => row.bulk).map((row) => row.id))}>{BULK.confirm}</button>
                <button type="button" class="btn" disabled={bulkBusy} onclick={closeBulk}>Cancel</button>
              </div>
            </div>
          {:else}
            <button type="button" class="btn self-start" onclick={(event) => openBulk(event.currentTarget)}>{BULK.button}</button>
          {/if}
        </section>
      {/if}
      <section class="card md:p-5" aria-labelledby="same-shot-heading">
        <h2 id="same-shot-heading" class="text-md font-semibold">{heading(data.holds.length, data.total)}</h2>
        <div class="flex flex-col">
          {#each data.holds as row, position (row.id)}
            <SameShotCard {row} early={position < EAGER} immichUrl={data.immich_url} error={errors[row.id] ?? ""} decide={(choice) => decide(row.id, choice)} />
          {/each}
        </div>
      </section>
    {/if}
  {/if}
{/snippet}

<div class="flex flex-col gap-6 max-md:[&_.btn]:min-h-[44px]">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">{TITLE}</h1>
    <p class="text-ink-muted">{INTRO}</p>
  </div>

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message="{LOAD_FAILED} {loader.current.message}" retry={() => loader.load()} />
  {:else}
    {@render content(loader.current.data)}
  {/if}
</div>
