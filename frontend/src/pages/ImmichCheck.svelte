<script lang="ts">
  import { onMount } from "svelte";
  import type { ParityLine, ParityReport } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader } from "$lib/loader.svelte";
  import { followLink, pageFor } from "$lib/nav.svelte";
  import {
    CHECK_AGAIN, CHECKING, DISAGREE, DISAGREE_NONE, DISAGREE_NOTE, DISAGREE_TITLE, FAILED, FULL, INTRO, LOADING_NOTE, MATCHED, MATCHED_NOTE, NOTHING_TO_COMPARE, OPEN,
    QUICK, RECORDED, WAITING, WAITING_NONE, WAITING_NOTE, WAITING_TITLE, TITLE, cappedNote, matchedOf, recordedLine, verdict,
  } from "$lib/parity";
  import Chip from "../components/Chip.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";

  const loader = new Loader(async (signal) => ({ report: await apiCall<"GET /api/parity">("/api/parity", { failed: FAILED, signal }), now: nowSeconds() }));
  let again = $state(false);

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });

  async function recheck(): Promise<void> {
    again = true;
    await loader.load(true);
    again = false;
  }

  function target(line: ParityLine): { path: string; label: string } | null {
    return line.link !== null && pageFor(line.link.path) !== null ? line.link : null;
  }
</script>

{#snippet lines(list: readonly ParityLine[], name: string)}
  <ul aria-label={name}>
    {#each list as line (line.code)}
      {@const where = target(line)}
      <li class="flex flex-col gap-1 border-t border-raised py-2.5 first:border-t-0 md:grid md:grid-cols-[4.5rem_minmax(0,1fr)_auto] md:items-baseline md:gap-3">
        <b class="tabular-nums">{line.count}</b>
        <span>{line.text}</span>
        {#if where !== null}
          <a class="font-semibold underline" href={where.path} onclick={(event) => followLink(event, where.path)}>{OPEN} {where.label}</a>
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

<div class="flex flex-col gap-6">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">{TITLE}</h1>
    <p class="text-ink-muted">{INTRO}</p>
  </div>

  {#if loader.current.kind === "loading"}
    <div role="status" class="flex flex-col gap-1">
      <p class="text-ink-muted">Loading...</p>
      <p class="text-ink-muted">{LOADING_NOTE}</p>
    </div>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const data = loader.current.data}
    {@const report: ParityReport = data.report}
    {#if !report.ready}
      <section class="card" aria-label={NOTHING_TO_COMPARE}>
        <h2 class="text-md font-semibold">{NOTHING_TO_COMPARE}</h2>
        <p>{report.reason}</p>
        {#if report.code === "no_key"}
          <a class="self-start font-semibold underline" href="/people" onclick={(event) => followLink(event, "/people")}>Open People</a>
        {:else if report.code === "refused"}
          <button type="button" class="btn self-start" disabled={again} onclick={recheck}>{again ? CHECKING : CHECK_AGAIN}</button>
        {/if}
      </section>
    {:else}
      <section class="flex flex-col gap-2.5" aria-label="Counts">
        <div class="grid gap-4 md:grid-cols-3">
          <div class="card" aria-label={MATCHED}>
            <span class="text-ink-muted">{MATCHED}</span>
            <b class="text-xl tabular-nums">{report.at_parity}</b>
            <span class="text-ink-muted">{matchedOf(report)}. {MATCHED_NOTE}</span>
          </div>
          <div class="card" aria-label={DISAGREE}>
            <span class="text-ink-muted">{DISAGREE}</span>
            <b class="text-xl tabular-nums">{report.mismatch_total}</b>
            <span class="text-ink-muted">{DISAGREE_NOTE}</span>
          </div>
          <div class="card" aria-label={WAITING}>
            <span class="text-ink-muted">{WAITING}</span>
            <b class="text-xl tabular-nums">{report.exception_total}</b>
            <span class="text-ink-muted">{WAITING_NOTE}</span>
          </div>
        </div>
        <p class="flex flex-wrap items-center gap-2 font-semibold" role="status">
          <Chip tone={report.stopped || report.mismatch_total > 0 ? "bad" : report.exception_total > 0 ? "warn" : "ok"} label={report.stopped ? "Incomplete" : report.mismatch_total > 0 ? "Disagrees" : report.exception_total > 0 ? "Waiting" : "Matches"} />
          {verdict(report)}
        </p>
        {#if report.capped}<p class="text-ink-muted">{cappedNote(report.limit)}</p>{/if}
      </section>

      <section class="card" aria-label={DISAGREE_TITLE}>
        <h2 class="text-md font-semibold">{DISAGREE_TITLE}</h2>
        {#if report.mismatches.length === 0}
          <p class="text-ink-muted">{DISAGREE_NONE}</p>
        {:else}
          {@render lines(report.mismatches, DISAGREE_TITLE)}
        {/if}
      </section>

      <section class="flex flex-col gap-2.5" aria-label={WAITING_TITLE}>
        <h2 class="label">{WAITING_TITLE}, {report.exception_total}</h2>
        {#if report.sections.length === 0}
          <div class="card"><p class="text-ink-muted">{WAITING_NONE}</p></div>
        {:else}
          {#each report.sections as section (section.group)}
            <article class="card" aria-label={section.title}>
              <h3 class="text-md font-semibold">{section.title}, {section.count}</h3>
              {@render lines(section.lines, section.title)}
            </article>
          {/each}
        {/if}
      </section>

      <section class="card" aria-label="About this check">
        <h2 class="text-md font-semibold">About this check</h2>
        <p class="text-ink-muted">{RECORDED}: {recordedLine(report)}.</p>
        <p class="text-ink-muted">{QUICK}</p>
        <p class="text-ink-muted">{FULL}</p>
        <div class="flex flex-wrap items-center gap-3">
          <button type="button" class="btn" disabled={again} onclick={recheck}>{again ? CHECKING : CHECK_AGAIN}</button>
          {#if report.checked_at !== null}<span class="text-ink-muted">Checked {ago(report.checked_at, data.now)}.</span>{/if}
        </div>
      </section>
    {/if}
  {/if}
</div>
