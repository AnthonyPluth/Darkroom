<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import { act } from "$lib/act";
  import type { LogLine, Logs } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import {
    FAILED, FILTER, FILTER_HINT, LOADING_OLDER, LOGS_INTRO, NOTHING, OLDER, REFRESH, REFRESHING, TITLE, TYPING_PAUSE_MS, fieldsOf, lineKey, logsAddress, noneMatch, stampOf,
  } from "$lib/logs";
  import Field from "../components/Field.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";

  let filter = $state("");
  let asked = "";
  let lines = $state.raw<LogLine[]>([]);
  let older = $state<number | null>(null);
  let shownFor = $state("");
  let refreshing = $state(false);
  let loadingOlder = $state(false);
  let olderError = $state("");
  let pause: ReturnType<typeof setTimeout> | undefined;

  const loader = new Loader<Logs>((signal) => {
    asked = filter;
    return apiCall<"GET /api/logs">(logsAddress(asked), { failed: FAILED, signal });
  }, (data) => {
    lines = data.lines;
    older = data.older;
    shownFor = asked;
    olderError = "";
  });

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });
  onDestroy(() => clearTimeout(pause));

  function typed(): void {
    clearTimeout(pause);
    pause = setTimeout(() => void loader.load(true), TYPING_PAUSE_MS);
  }

  async function refresh(): Promise<void> {
    clearTimeout(pause);
    refreshing = true;
    await loader.load(true);
    refreshing = false;
  }

  async function loadOlder(): Promise<void> {
    if (older === null) return;
    const before = older;
    const forFilter = shownFor;
    olderError = "";
    await act(async () => {
      const page = await apiCall<"GET /api/logs">(logsAddress(forFilter, before), { failed: FAILED });
      if (shownFor !== forFilter || older !== before) return;
      lines = [...lines, ...page.lines];
      older = page.older;
    }, { busy: (on) => (loadingOlder = on), onError: (message) => (olderError = message) });
  }
</script>

<div class="flex flex-col gap-6">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">{TITLE}</h1>
    <p class="text-ink-muted">{LOGS_INTRO}</p>
  </div>

  <div class="flex flex-col gap-3 md:flex-row md:items-start">
    <div class="md:max-w-md md:flex-1">
      <Field label={FILTER} hint={FILTER_HINT}>
        {#snippet children({ id, describedby })}
          <input {id} aria-describedby={describedby} type="search" class="input" autocomplete="off" spellcheck="false" maxlength="200" bind:value={filter} oninput={typed} />
        {/snippet}
      </Field>
    </div>
    <button type="button" class="btn self-start md:mt-7" disabled={refreshing} onclick={refresh}>{refreshing ? REFRESHING : REFRESH}</button>
  </div>

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    <section class="card" aria-label="Log lines">
      {#if lines.length === 0}
        <p class="text-ink-muted">{shownFor.trim() ? noneMatch(shownFor) : NOTHING}</p>
      {:else}
        <ul aria-label="Log lines, newest first">
          {#each lines as line, index (lineKey(line, index))}
            <li class="flex min-w-0 flex-col gap-1 border-t border-raised py-2.5 first:border-t-0 first:pt-0 md:grid md:grid-cols-[9.5rem_5.5rem_minmax(0,1fr)] md:gap-3">
              <span class="flex gap-2 text-sm text-ink-muted tabular-nums md:contents">
                <time datetime={new Date(line.time * 1000).toISOString()}>{stampOf(line.time)}</time>
                <span class="break-all">{line.process}</span>
              </span>
              <div class="flex min-w-0 flex-col gap-1">
                <span class="font-semibold break-words">{line.event}</span>
                {#if fieldsOf(line).length > 0}
                  <dl class="flex flex-wrap gap-x-4 gap-y-0.5 font-mono text-sm text-ink-muted">
                    {#each fieldsOf(line) as field (field.name)}
                      <div class="flex min-w-0 max-w-full gap-1">
                        <dt>{field.name}</dt>
                        <dd class="min-w-0 break-all whitespace-pre-wrap text-ink">{field.value}</dd>
                      </div>
                    {/each}
                  </dl>
                {/if}
              </div>
            </li>
          {/each}
        </ul>
      {/if}
      {#if older !== null}
        <button type="button" class="btn self-start" disabled={loadingOlder} onclick={loadOlder}>{loadingOlder ? LOADING_OLDER : OLDER}</button>
      {/if}
      <FormError message={olderError} />
    </section>
  {/if}
</div>
