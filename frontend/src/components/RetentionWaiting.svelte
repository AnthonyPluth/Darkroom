<script lang="ts">
  import { onMount } from "svelte";
  import { apiCall } from "$lib/contract";
  import { onDay } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { INTRO, LOAD_FAILED, NOTHING_WAITING, reasonCount, SECTION_TITLE, summary, WORDING } from "$lib/retention";
  import Chip from "./Chip.svelte";
  import LoadFailed from "./LoadFailed.svelte";

  const loader = new Loader((signal) => apiCall<"GET /api/retention">("/api/retention", { failed: LOAD_FAILED, signal }));

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });
</script>

<section class="card" aria-label={SECTION_TITLE}>
  <h2 class="text-md font-semibold">{SECTION_TITLE}</h2>
  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const data = loader.current.data}
    {#if data.exports.length === 0}
      <p class="text-ink-muted">{NOTHING_WAITING}</p>
    {:else}
      <p class="text-ink-muted">{INTRO}</p>
      <p class="font-semibold">{summary(data.totals, data.exports)}</p>
      {#each data.exports as item (item.id)}
        {@const title = item.created_at === null ? "Export" : `Export of ${onDay(item.created_at)}`}
        <article class="flex flex-col gap-2.5 border-t border-raised pt-2.5" aria-label={title}>
          <h3 class="font-semibold">{title}</h3>
          <ul class="flex flex-col gap-2.5">
            {#each item.reasons as row (row.reason)}
              {@const wording = WORDING[row.reason]}
              <li class="flex flex-col gap-1 md:grid md:grid-cols-[13rem_6rem_minmax(0,1fr)] md:items-start md:gap-3">
                <span><Chip tone={wording.tone} label={wording.label} /></span>
                <span class="font-semibold">{reasonCount(row)}</span>
                <span class="text-ink-muted">{wording.line}</span>
              </li>
            {/each}
          </ul>
        </article>
      {/each}
    {/if}
  {/if}
</section>
