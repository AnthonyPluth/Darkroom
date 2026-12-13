<script lang="ts">
  import { onMount } from "svelte";
  import type { AssistantConnection, Assistants } from "$lib/api-types";
  import { ASSISTANTS_INTRO, assistantName, CONNECT_STEPS, connectionLine, disconnectMessage, NO_CONNECTIONS } from "$lib/assistants";
  import { apiCall } from "$lib/contract";
  import { nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { copyText } from "../setup/wizard";
  import Confirm from "./Confirm.svelte";
  import LoadFailed from "./LoadFailed.svelte";

  const loader = new Loader<Assistants>((signal) => apiCall<"GET /api/assistants">("/api/assistants", { failed: "Couldn't load the assistant connections", signal }));
  let ending = $state<AssistantConnection | null>(null);
  let confirming = $state(false);
  let copied = $state(false);

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });

  async function copy(url: string): Promise<void> {
    copied = await copyText(url);
  }

  function disconnect(connection: AssistantConnection): void {
    ending = connection;
    confirming = true;
  }
</script>

<section class="card flex flex-col gap-4" aria-label="Assistants">
  <div class="flex flex-col gap-1">
    <h2 class="text-md font-semibold">Assistants</h2>
    <p class="text-sm text-ink-muted">{ASSISTANTS_INTRO}</p>
  </div>
  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const view = loader.current.data}
    {#if view.url}
      <div class="flex flex-col gap-2">
        <p>{CONNECT_STEPS}</p>
        <div class="flex flex-wrap items-center gap-3">
          <code class="break-all">{view.url}</code>
          <button type="button" class="btn" onclick={() => void copy(view.url ?? "")}>Copy address</button>
          {#if copied}<p role="status" class="text-sm text-ok">Copied.</p>{/if}
        </div>
      </div>
    {:else}
      <p class="text-ink-muted">{view.reason}</p>
    {/if}
    {#if view.connections.length === 0}
      <p class="text-sm text-ink-muted border-t border-raised pt-4">{NO_CONNECTIONS}</p>
    {:else}
      <ul class="flex flex-col border-t border-raised pt-4">
        {#each view.connections as connection (connection.id)}
          <li class="flex flex-wrap items-center justify-between gap-3 border-t border-raised py-3 first:border-t-0 first:pt-0">
            <span class="flex flex-col gap-1"><b class="font-semibold">{assistantName(connection)}</b><span class="text-sm text-ink-muted">{connectionLine(connection, nowSeconds())}</span></span>
            <button type="button" class="btn" aria-label="Disconnect: {assistantName(connection)}" onclick={() => disconnect(connection)}>Disconnect…</button>
          </li>
        {/each}
      </ul>
    {/if}
  {/if}
</section>

{#if ending}
  {@const connection = ending}
  <Confirm
    bind:open={confirming}
    title="Disconnect {assistantName(connection)}?"
    message={disconnectMessage(connection)}
    confirm="Disconnect"
    run={() => apiCall<"DELETE /api/assistants/{id}">(`/api/assistants/${connection.id}`, { method: "DELETE" })}
    done={() => {
      confirming = false;
      ending = null;
      void loader.load();
    }}
  />
{/if}
