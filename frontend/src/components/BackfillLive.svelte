<script lang="ts">
  import { tick } from "svelte";
  import type { ExceptionCompanion, ExceptionSent } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { backfillLabels, backfillLive, type BackfillLive } from "$lib/exceptions";
  import FormError from "../forms/FormError.svelte";

  let { id, offered, sent, blocked = false, companions = null }: {
    id: number; offered: readonly string[]; sent: (reply: ExceptionSent) => void; blocked?: boolean; companions?: readonly ExceptionCompanion[] | null;
  } = $props();

  const failures: Record<BackfillLive, string> = {
    companion: "Couldn't pair it with that companion",
    split: "Couldn't send them as separate items",
    half_alone: "Couldn't send the half that is here alone",
    accept_parts: "Couldn't accept Immich's parts",
    new_live: "Couldn't send the pair as a new Live Photo",
  };
  const choices = $derived(backfillLive(offered));
  let choosing = $state(false);
  let loaded = $state<readonly ExceptionCompanion[] | null>(null);
  let picked = $state<number | null>(null);
  let busy = $state(false);
  let error = $state("");
  let form = $state<HTMLFormElement>();
  let box = $state<HTMLElement>();
  const candidates = $derived(companions ?? loaded ?? []);

  function failed(reason: string, failure: unknown): void {
    error = failure instanceof ApiError && [404, 409].includes(failure.status) ? `${reason} Reload the page to see where it is now.` : reason;
  }

  async function send(ask: () => Promise<ExceptionSent>): Promise<void> {
    if (busy) return;
    error = "";
    let found: ExceptionSent | null = null;
    const ok = await act(async () => {
      found = await ask();
    }, { busy: (on) => (busy = on), onError: failed });
    if (!ok || found === null) return;
    choosing = false;
    sent(found);
  }

  async function open(): Promise<void> {
    error = "";
    picked = null;
    if (companions === null) {
      const ok = await act(async () => {
        loaded = (await apiCall<"GET /api/exceptions/{kind}/{id}">(`/api/exceptions/backfill/${id}`, { failed: "Couldn't load the companions" })).backfill?.companions ?? [];
      }, { busy: (on) => (busy = on), onError: failed });
      if (!ok) return;
    }
    if (candidates.length === 0) {
      error = "No photo is left to pair with this one. Reload the page to see where it is now.";
      return;
    }
    choosing = true;
    await tick();
    form?.querySelector<HTMLElement>("input")?.focus();
  }

  async function cancel(): Promise<void> {
    choosing = false;
    error = "";
    await tick();
    box?.querySelector<HTMLElement>("button")?.focus();
  }

  function choose(action: BackfillLive): void {
    const failure = failures[action];
    if (action === "companion") void open();
    else if (action === "split") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/split">(`/api/exceptions/backfill/${id}/split`, { method: "POST", failed: failure }));
    else if (action === "half_alone") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/half-alone">(`/api/exceptions/backfill/${id}/half-alone`, { method: "POST", failed: failure }));
    else if (action === "accept_parts") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/accept-parts">(`/api/exceptions/backfill/${id}/accept-parts`, { method: "POST", failed: failure }));
    else void send(() => apiCall<"POST /api/exceptions/backfill/{id}/new-live-photo">(`/api/exceptions/backfill/${id}/new-live-photo`, { method: "POST", failed: failure }));
  }

  function submit(event: SubmitEvent): void {
    event.preventDefault();
    if (busy) return;
    if (picked === null) {
      error = "Choose the photo that belongs with this one.";
      return;
    }
    const body = { companion_id: picked };
    void send(() => apiCall<"POST /api/exceptions/backfill/{id}/companion">(`/api/exceptions/backfill/${id}/companion`, { method: "POST", body, failed: failures.companion }));
  }
</script>

{#if choices.length}
  <div class="flex min-w-0 flex-col gap-2 md:contents" bind:this={box}>
    {#if choosing}
      <form class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3 md:basis-full" bind:this={form} onsubmit={submit} novalidate>
        <fieldset class="flex min-w-0 flex-col gap-2" disabled={busy} aria-describedby={error ? `live-error-${id}` : undefined}>
          <legend class="font-semibold">{backfillLabels.companion}</legend>
          {#each candidates as candidate (candidate.id)}
            <label class="flex min-h-11 items-center gap-2.5">
              <input type="radio" name="companion-{id}" value={candidate.id} bind:group={picked} />
              <span class="font-mono break-all">{candidate.name}</span>
            </label>
          {/each}
          <p class="text-sm text-ink-muted">From the same Takeout folder. Darkroom sends the two as one Live Photo; both files keep their bytes.</p>
        </fieldset>
        <div class="flex flex-col gap-2 sm:flex-row">
          <button type="submit" class="btn btn-primary" disabled={busy || blocked}>Send as one Live Photo</button>
          <button type="button" class="btn" disabled={busy} onclick={cancel}>Cancel</button>
        </div>
      </form>
    {:else}
      {#each choices as action, index (action)}
        <button type="button" class="btn w-full md:w-auto" class:btn-primary={index === 0} disabled={busy || blocked} onclick={() => choose(action)}>{backfillLabels[action]}</button>
      {/each}
    {/if}
    {#if error}
      <div id="live-error-{id}" class="md:basis-full">
        <FormError message={error} />
      </div>
    {/if}
  </div>
{/if}
