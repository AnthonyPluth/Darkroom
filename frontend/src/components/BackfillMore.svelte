<script lang="ts">
  import { tick } from "svelte";
  import type { ExceptionAccount, ExceptionDetail, ExceptionSent } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { backfillLabels, backfillMore, type BackfillMore } from "$lib/exceptions";
  import FormError from "../forms/FormError.svelte";

  let { id, offered, sent, decided, imported, exportId = null, blocked = false, accounts = null }: {
    id: number; offered: readonly string[]; sent: (reply: ExceptionSent) => void; decided: (detail: ExceptionDetail) => void; imported: () => void;
    exportId?: number | null; blocked?: boolean; accounts?: readonly ExceptionAccount[] | null;
  } = $props();

  const failures: Record<BackfillMore, string> = {
    send_new: "Couldn't send a new copy",
    send_to_immich: "Couldn't send it to Immich",
    source_account: "Couldn't record the Google account",
    off_pixels: "Couldn't leave it off the Pixels",
    retry_pixels: "Couldn't retry moving the Pixel copies",
    send_alone: "Couldn't send it without its companions",
    retry_import: "Couldn't retry the export's import",
  };
  const choices = $derived(backfillMore(offered));
  let choosing = $state(false);
  let loaded = $state<readonly ExceptionAccount[] | null>(null);
  let picked = $state<number | null>(null);
  let busy = $state(false);
  let error = $state("");
  let said = $state("");
  let form = $state<HTMLFormElement>();
  let box = $state<HTMLElement>();
  const candidates = $derived(accounts ?? loaded ?? []);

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

  async function leaveOff(): Promise<void> {
    if (busy) return;
    error = "";
    let found: ExceptionDetail | null = null;
    const ok = await act(async () => {
      found = (await apiCall<"POST /api/exceptions/backfill/{id}/off-pixels">(`/api/exceptions/backfill/${id}/off-pixels`, { method: "POST", failed: failures.off_pixels })).exception;
    }, { busy: (on) => (busy = on), onError: failed });
    if (!ok || found === null) return;
    decided(found);
  }

  async function importAgain(): Promise<void> {
    if (busy || exportId === null) return;
    error = "";
    const chosen = exportId;
    const ok = await act(async () => {
      await apiCall<"POST /api/exports/{id}/import">(`/api/exports/${chosen}/import`, { method: "POST", failed: failures.retry_import });
    }, { busy: (on) => (busy = on), onError: failed });
    if (!ok) return;
    said = "Darkroom is importing the export again and backfills this photo once that import finishes.";
    imported();
  }

  async function open(): Promise<void> {
    error = "";
    picked = null;
    if (accounts === null) {
      const ok = await act(async () => {
        loaded = (await apiCall<"GET /api/exceptions/{kind}/{id}">(`/api/exceptions/backfill/${id}`, { failed: "Couldn't load the Google accounts" })).backfill?.accounts ?? [];
      }, { busy: (on) => (busy = on), onError: failed });
      if (!ok) return;
    }
    if (candidates.length === 0) {
      error = "No Google account serves this person now. Reload the page to see where it is now.";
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

  function choose(action: BackfillMore): void {
    const failure = failures[action];
    if (action === "source_account") void open();
    else if (action === "off_pixels") void leaveOff();
    else if (action === "retry_import") void importAgain();
    else if (action === "send_new") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/new-copy">(`/api/exceptions/backfill/${id}/new-copy`, { method: "POST", failed: failure }));
    else if (action === "send_to_immich") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/send-to-immich">(`/api/exceptions/backfill/${id}/send-to-immich`, { method: "POST", failed: failure }));
    else if (action === "retry_pixels") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/retry-pixels">(`/api/exceptions/backfill/${id}/retry-pixels`, { method: "POST", failed: failure }));
    else void send(() => apiCall<"POST /api/exceptions/backfill/{id}/send-alone">(`/api/exceptions/backfill/${id}/send-alone`, { method: "POST", failed: failure }));
  }

  function submit(event: SubmitEvent): void {
    event.preventDefault();
    if (busy) return;
    if (picked === null) {
      error = "Choose the Google account this photo came from.";
      return;
    }
    const body = { account_id: picked };
    void send(() => apiCall<"POST /api/exceptions/backfill/{id}/source-account">(`/api/exceptions/backfill/${id}/source-account`, { method: "POST", body, failed: failures.source_account }));
  }
</script>

{#if choices.length || said}
  <div class="flex min-w-0 flex-col gap-2 md:contents" bind:this={box}>
    {#if said}
      <p role="status" class="font-semibold md:basis-full">{said}</p>
    {:else if choosing}
      <form class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3 md:basis-full" bind:this={form} onsubmit={submit} novalidate>
        <fieldset class="flex min-w-0 flex-col gap-2" disabled={busy} aria-describedby={error ? `more-error-${id}` : undefined}>
          <legend class="font-semibold">{backfillLabels.source_account}</legend>
          {#each candidates as candidate (candidate.id)}
            <label class="flex min-h-11 items-center gap-2.5">
              <input type="radio" name="account-{id}" value={candidate.id} bind:group={picked} />
              <span class="break-all">{candidate.email}</span>
            </label>
          {/each}
          <p class="text-sm text-ink-muted">Darkroom never sends this photo back to the Pixels of the account it came from. Immich keeps its copy as it is.</p>
        </fieldset>
        <div class="flex flex-col gap-2 sm:flex-row">
          <button type="submit" class="btn btn-primary" disabled={busy || blocked}>Use this account</button>
          <button type="button" class="btn" disabled={busy} onclick={cancel}>Cancel</button>
        </div>
      </form>
    {:else}
      {#each choices as action, index (action)}
        <button type="button" class="btn w-full md:w-auto" class:btn-primary={index === 0} disabled={busy || blocked || (action === "retry_import" && exportId === null)}
          onclick={() => choose(action)}>{backfillLabels[action]}</button>
      {/each}
    {/if}
    {#if error}
      <div id="more-error-{id}" class="md:basis-full">
        <FormError message={error} />
      </div>
    {/if}
  </div>
{/if}
