<script lang="ts">
  import { tick } from "svelte";
  import type { ExceptionDetail } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { backfillLabels } from "$lib/exceptions";
  import FormError from "../forms/FormError.svelte";

  let { id, offered, changed, blocked = false, said = null, undoLabel = "Undo" }: {
    id: number; offered: readonly string[]; changed: (detail: ExceptionDetail) => void; blocked?: boolean; said?: string | null; undoLabel?: string;
  } = $props();

  let busy = $state(false);
  let error = $state("");
  let box = $state<HTMLElement>();

  const leaves = $derived(offered.includes("leave_out"));
  const undoes = $derived(offered.includes("undo"));

  function failed(reason: string, failure: unknown): void {
    error = failure instanceof ApiError && [404, 409].includes(failure.status) ? `${reason} Reload the page to see where it is now.` : reason;
  }

  async function decide(ask: () => Promise<{ exception: ExceptionDetail }>): Promise<void> {
    if (busy) return;
    error = "";
    let found: ExceptionDetail | null = null;
    const ok = await act(async () => {
      found = (await ask()).exception;
    }, { busy: (on) => (busy = on), onError: failed });
    if (!ok || found === null) return;
    changed(found);
    await tick();
    box?.querySelector<HTMLElement>("button")?.focus();
  }
</script>

<div class="flex min-w-0 flex-col gap-2" bind:this={box}>
  {#if undoes}
    {#if said}
      <p role="status" class="font-semibold">{said}</p>
    {/if}
    <button type="button" class="btn w-full md:w-auto md:self-end" disabled={busy} onclick={() => decide(() => apiCall<"POST /api/exceptions/backfill/{id}/undo">(`/api/exceptions/backfill/${id}/undo`, { method: "POST", failed: "Couldn't undo it" }))}>{undoLabel}</button>
  {:else if leaves}
    <button type="button" class="btn w-full md:w-auto" disabled={busy || blocked}
      onclick={() => decide(() => apiCall<"POST /api/exceptions/backfill/{id}/leave-out">(`/api/exceptions/backfill/${id}/leave-out`, { method: "POST", failed: "Couldn't leave it out of Immich" }))}>{backfillLabels.leave_out}</button>
  {/if}
  <div id="backfill-error-{id}">
    <FormError message={error} />
  </div>
</div>
