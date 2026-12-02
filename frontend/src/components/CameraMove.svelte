<script lang="ts">
  import { onMount } from "svelte";
  import type { TransferCameraMoveView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { FINDING, KEY_NOTHING_MOVED, KEY_TITLE, NOTHING_NEW, foundSoFar } from "$lib/transfer";
  import LoadFailed from "./LoadFailed.svelte";
  import MoveProgress from "./MoveProgress.svelte";

  const REFRESH_MS = 2000;

  let { id, back }: { id: number; back: () => void } = $props();

  const loader = new Loader<TransferCameraMoveView>(() => apiCall<"GET /api/transfer/moves/{move}">(`/api/transfer/moves/${id}`, { failed: "Couldn't load the move" }));

  onMount(() => {
    void loader.load();
    const timer = setInterval(() => {
      if (loader.current.kind === "ready" && loader.current.data.state !== "resolving") return;
      void loader.poll();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  });
</script>

{#if loader.current.kind === "loading"}
  <p role="status" class="text-ink-muted">Loading...</p>
{:else if loader.current.kind === "error"}
  <LoadFailed message={loader.current.message} retry={() => loader.load()} />
{:else}
  {@const found = loader.current.data}
  <div class="flex flex-col gap-4">
    {#if found.state === "resolving"}
      <section class="card md:p-5" aria-label="Finding photos">
        <p role="status">{FINDING}</p>
        <p class="text-sm text-ink-muted">{foundSoFar(found.found)}</p>
        {#if found.reason !== null}<p class="text-sm text-warn">{found.reason}</p>{/if}
      </section>
    {:else if found.state === "failed"}
      <section class="card md:p-5" aria-label="The move stopped">
        {#if found.code === "not_admin"}
          <h2 class="text-md font-semibold">{KEY_TITLE}</h2>
          <p role="alert">{found.reason}</p>
          <p class="text-sm text-ink-muted">{KEY_NOTHING_MOVED}</p>
        {:else}
          <h2 class="text-md font-semibold">The move stopped</h2>
          <p role="alert">{found.reason}</p>
          <p class="text-sm text-ink-muted">Photos already planned are shown below and carry on. Start the move again to pick up the rest.</p>
        {/if}
      </section>
    {:else if found.transfer === null}
      <section class="card md:p-5" aria-label="Nothing to move">
        <p role="status">{NOTHING_NEW}</p>
      </section>
    {/if}
    {#if found.transfer !== null}
      {#key found.transfer.id}<MoveProgress id={found.transfer.id} {back} />{/key}
    {:else}
      <div><button type="button" class="btn" onclick={back}>All cameras</button></div>
    {/if}
  </div>
{/if}
