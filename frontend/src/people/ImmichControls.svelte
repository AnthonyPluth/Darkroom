<script lang="ts">
  import { onMount } from "svelte";
  import type { PersonView } from "$lib/api-types";
  import { actGet, ignoreFailure } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { countAddress, tallyOf, type ExceptionState } from "$lib/exceptions";
  import { nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import PersonImmich from "./PersonImmich.svelte";

  const REFRESH_MS = 10_000;

  let { people }: { people: PersonView[] } = $props();

  const backfillCounts = (state: ExceptionState, signal: AbortSignal) =>
    actGet(() => apiCall<"GET /api/exceptions">(countAddress({ state, type: null, person: null, source: "backfill" }), { signal }), { onError: ignoreFailure });

  const loader = new Loader(async (signal) => {
    const [found, needsYou, onIt] = await Promise.all([
      apiCall<"GET /api/immich/people">("/api/immich/people", { failed: "Couldn't load the Immich settings", signal }),
      backfillCounts("needs_you", signal),
      backfillCounts("on_it", signal),
    ]);
    return { people: found.people, needsYou, onIt, now: nowSeconds() };
  });

  onMount(() => {
    void loader.load();
    return loader.every(REFRESH_MS);
  });
</script>

{#if people.length > 0}
  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading the Immich settings...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const data = loader.current.data}
    {#each people as person (person.id)}
      {@const view = data.people.find((found) => found.person_id === person.id)}
      {#if view}
        <PersonImmich {person} {view} exceptions={tallyOf(data.needsYou, data.onIt, person.id)} now={data.now} onchanged={() => loader.load(true)} />
      {/if}
    {/each}
  {/if}
{/if}
