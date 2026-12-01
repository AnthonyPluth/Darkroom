<script lang="ts">
  import { onMount } from "svelte";
  import type { TransferDetail } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { FAILED_STAYS, TRASH_NOTE, itemLabel, moveProgress, thumbUrl } from "$lib/transfer";
  import Chip from "./Chip.svelte";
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
    </section>
    <section class="flex flex-col gap-3" aria-label="Photos in this move">
      <h2 class="label">Each photo</h2>
      <ul class="grid grid-cols-2 gap-2.5 min-[480px]:grid-cols-3 md:grid-cols-5 xl:grid-cols-6">
        {#each found.items as item (item.id)}
          {@const label = itemLabel(item)}
          <li class="flex flex-col gap-1">
            <span class="relative block aspect-[4/3] overflow-hidden rounded-md border border-line bg-raised">
              <img class="absolute inset-0 size-full object-cover {item.state === 'trashed' ? 'opacity-60' : ''}" src={thumbUrl(item.photo)} alt="" loading="lazy" />
            </span>
            <span class="flex flex-wrap items-center gap-1.5">
              <Chip tone={label.tone} label={label.label} />
              {#if item.live}<span class="text-xs text-ink-muted">Live Photo</span>{/if}
            </span>
            {#if item.reason !== null}<span class="text-xs text-ink-muted">{item.reason}</span>{/if}
          </li>
        {/each}
      </ul>
    </section>
  {/if}
</div>
