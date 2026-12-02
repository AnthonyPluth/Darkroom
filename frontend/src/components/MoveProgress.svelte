<script lang="ts">
  import { onMount } from "svelte";
  import type { TransferDetail } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { FAILED_STAYS, TRASH_NOTE, failureLine, moveProgress } from "$lib/transfer";
  import LoadFailed from "./LoadFailed.svelte";
  import ProgressBar from "./ProgressBar.svelte";

  const REFRESH_MS = 5000;

  let { id, back }: { id: number; back: () => void } = $props();

  const loader = new Loader<TransferDetail>(() => apiCall<"GET /api/transfer/transfers/{transfer}">(`/api/transfer/transfers/${id}`, { failed: "Couldn't load the move" }));

  onMount(() => {
    void loader.load();
    const timer = setInterval(() => {
      if (loader.current.kind === "ready" && loader.current.data.transfer.state === "finished") return;
      void loader.poll();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  });
</script>

<div class="flex flex-col gap-4">
  <div>
    <button type="button" class="btn" onclick={back}>All cameras</button>
  </div>
  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const found = loader.current.data}
    {@const counts = found.transfer.counts}
    <section class="card md:p-5" aria-label="Progress">
      <h2 class="text-md font-semibold">{found.transfer.state === "finished" ? "Moved to" : "Moving to"} {found.transfer.recipient}</h2>
      <ProgressBar progress={moveProgress(found.transfer)} name="Photos moved" />
      <p class="text-sm text-ink-muted">{TRASH_NOTE}</p>
      {#if counts.refused > 0}<p class="text-sm text-warn">{FAILED_STAYS}</p>{/if}
      {#if found.failures.length > 0}
        <ul class="flex flex-col gap-1 text-sm text-ink-muted">
          {#each found.failures as failure (`${failure.waiting}-${failure.reason}`)}
            <li>{failureLine(failure)}</li>
          {/each}
        </ul>
      {/if}
    </section>
  {/if}
</div>
