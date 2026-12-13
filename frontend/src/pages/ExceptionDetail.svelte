<script lang="ts">
  import { onDestroy } from "svelte";
  import type { ExceptionDetail, ExceptionSent, PersonView } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { actGet } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { backTo, chipOf, detailFacts, metaLine, openDecision, runHint, stepLine, timelineOf, youText, type Moment } from "$lib/exceptionDetail";
  import { backfillLabels, backfillLive, backfillMore, backfillSend, darkroomLine } from "$lib/exceptions";
  import { nowSeconds } from "$lib/format";
  import { actionLabels, isHoldAction, type HoldShape } from "$lib/holds";
  import { Loader } from "$lib/loader.svelte";
  import { exceptionDetailOf, followLink, router } from "$lib/nav.svelte";
  import { refreshPending } from "$lib/pending.svelte";
  import { RunWatch, askRun, failedRun, isOpen, ranAtLine, runnable } from "$lib/runs.svelte";
  import BackfillActions from "../components/BackfillActions.svelte";
  import BackfillLive from "../components/BackfillLive.svelte";
  import BackfillMore from "../components/BackfillMore.svelte";
  import BackfillSend from "../components/BackfillSend.svelte";
  import Chip from "../components/Chip.svelte";
  import HoldActions from "../components/HoldActions.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";

  type Shown = { kind: "found"; detail: ExceptionDetail; people: PersonView[]; now: number } | { kind: "missing" };

  const dots: Record<Moment["tone"], string> = {
    ok: "border-ok bg-ok-bg",
    warn: "border-warn bg-warn-bg",
    bad: "border-danger bg-danger-bg",
    neutral: "border-line-strong bg-canvas",
    next: "border-dashed border-ink bg-canvas",
  };

  const watch = new RunWatch();
  let running = $state(false);
  let runError = $state("");
  let askedHere = $state(false);
  let gone = false;

  onDestroy(() => {
    gone = true;
    watch.stop();
    loader.stop();
  });

  async function found(kind: string, id: number, signal: AbortSignal): Promise<ExceptionDetail | null> {
    try {
      return await apiCall<"GET /api/exceptions/{kind}/{id}">(`/api/exceptions/${kind}/${id}`, { failed: "Couldn't load this photo", signal });
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 404) return null;
      throw failure;
    }
  }

  const loader = new Loader<Shown>(async (signal) => {
    const target = exceptionDetailOf(router.path);
    if (target === null) return { kind: "missing" };
    const [detail, people] = await Promise.all([found(target.kind, target.id, signal), apiCall<"GET /api/people">("/api/people", { failed: "Couldn't load the people", signal })]);
    return detail === null ? { kind: "missing" } : { kind: "found", detail, people: people.people, now: nowSeconds() };
  }, (shown) => {
    if (shown.kind === "found") follow(shown.detail);
  });

  $effect(() => {
    void router.path;
    runError = "";
    askedHere = false;
    void loader.load();
  });

  const shown = $derived(loader.current.kind === "ready" ? loader.current.data : null);
  const detail = $derived(shown?.kind === "found" ? shown.detail : null);
  const back = $derived(backTo(router.search, detail?.state ?? null));

  async function watchRun(ask: () => Promise<number>): Promise<void> {
    if (running) return;
    running = true;
    runError = "";
    const ended = await actGet(async () => watch.follow([await ask()]), { onError: (message) => (runError = message) });
    if (gone) return;
    running = false;
    if (ended !== null) changed();
  }

  function follow(current: ExceptionDetail): void {
    const latest = watch.latest(current.kind, current.id, current.last_run);
    if (latest !== null && isOpen(latest) && !running) void watchRun(async () => latest.id);
  }

  function runNow(current: ExceptionDetail): void {
    askedHere = true;
    void watchRun(() => askRun(current.kind, current.id, watch));
  }

  function sent(reply: ExceptionSent): void {
    askedHere = true;
    watch.note(reply.run);
    changed();
    void watchRun(async () => reply.run.id);
  }

  function changed(): void {
    void refreshPending();
    void loader.load(true);
  }
</script>

<div class="flex flex-col gap-4">
  <a class="inline-flex min-h-11 items-center self-start font-semibold" href={back.href} onclick={(event) => followLink(event, back.href)}>{back.label}</a>

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else if shown?.kind === "missing" || detail === null}
    <div class="flex flex-col gap-1">
      <h1 class="text-xl font-bold tracking-tight">Photo not found</h1>
      <p class="text-ink-muted">There is no photo at this address.</p>
    </div>
  {:else if shown?.kind === "found"}
    {@const people = shown.people}
    {@const now = shown.now}
    {@const chip = chipOf(detail)}
    {@const name = detail.name ?? "Unknown file"}
    {@const decision = openDecision(detail)}
    {@const latest = watch.latest(detail.kind, detail.id, detail.last_run)}
    {@const result = ranAtLine(latest)}
    {@const failed = latest !== null && !isOpen(latest) && failedRun(latest)}
    {@const canRun = runnable({ ...detail, ids: [] })}
    {@const step = detail.state === "finished" ? null : stepLine(detail.step, now)}
    {@const you = youText(detail)}
    {@const actions = detail.state === "needs_you" ? detail.actions.filter(isHoldAction) : []}
    {@const undoable = detail.state === "on_it" && detail.actions.includes("undo") && decision !== null}
    {@const facts = detailFacts(detail, people, now)}
    {@const backfillItem = detail.kind === "backfill"}
    {@const checks = backfillItem && detail.state === "needs_you" && detail.actions.includes("check_again")}
    {@const sends = backfillItem && detail.state === "needs_you" && backfillSend(detail.actions) !== null}
    {@const lives = backfillItem && detail.state === "needs_you" && backfillLive(detail.actions).length > 0}
    {@const more = backfillItem && detail.state === "needs_you" && backfillMore(detail.actions).length > 0}
    {@const decides = backfillItem && (detail.actions.includes("leave_out") || detail.actions.includes("undo"))}
    {@const ranHere = backfillItem && !canRun}
    {@const ranShown = ranHere && (checks || sends || lives || more || askedHere)}
    {@const moments = timelineOf(detail, people, now)}
    <div class="flex flex-col gap-1">
      <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1">
        <h1 class="font-mono text-xl font-bold break-all">{name}</h1>
        <Chip tone={chip.tone} label={chip.label} />
      </div>
      <p class="text-ink-muted">{metaLine(detail, people, now)}</p>
    </div>

    <div class="grid gap-4 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)] lg:items-start">
      <div class="flex min-w-0 flex-col gap-3">
        <img class="block h-48 w-full rounded-lg border border-line bg-raised object-cover md:h-60" src="/api/exceptions/{detail.kind}/{detail.id}/thumb" alt={name} />

        <section class="card md:p-5" aria-labelledby="wrong-heading">
          <h2 id="wrong-heading" class="text-md font-semibold">What is wrong</h2>
          <p>{detail.wrong}</p>
          {#if detail.state !== "finished"}
            <div class="flex flex-col gap-1.5 rounded-lg border border-line bg-canvas p-3">
              <span class="label">What Darkroom does next, by itself</span>
              <p>{detail.state === "on_it" ? (detail.next?.sentence ?? darkroomLine(detail)) : darkroomLine(detail)}</p>
              {#if step}
                <p class="text-sm text-ink-muted">{step}</p>
              {/if}
              {#if canRun}
                <div class="flex flex-wrap items-center gap-x-3 gap-y-1.5">
                  <button type="button" class="btn btn-primary" disabled={running} onclick={() => runNow(detail)}>Run now</button>
                  <span class="text-sm text-ink-muted">{runHint(detail)}</span>
                </div>
              {/if}
              {#if result && !ranHere}
                <p role="status" class="border-l-3 pl-2.5 text-sm {failed ? 'border-danger' : 'border-ok'}" data-failed={failed ? "true" : undefined}>{result}</p>
              {/if}
              {#if !ranHere}
                <FormError message={runError} />
              {/if}
            </div>
          {/if}
          {#if you || actions.length || undoable || lives || more || sends || checks || decides || (ranShown && (result || runError))}
            <div class="flex flex-col gap-1.5 rounded-lg border border-line bg-canvas p-3">
              <span class="label">What you can do</span>
              {#if you}
                <p>{you}</p>
              {/if}
              {#if detail.hold && (actions.length || undoable)}
                {@const shape: HoldShape["hold"] = detail.hold.hold === "declined" ? "unusable" : detail.hold.hold}
                {#key `${detail.state}-${detail.hold.decisions.length}`}
                  <div class="self-stretch md:self-start">
                    <HoldActions id={detail.id} hold={shape} facts={detail.hold.facts} {actions} {name} {changed} {undoable}
                      undoLabel={decision ? `Undo ${actionLabels[decision.action]}` : "Undo"} />
                  </div>
                {/key}
              {/if}
              {#if lives || more || sends || checks || decides}
                <div class="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-start">
                  {#if lives}
                    {#key `${detail.state}-${detail.backfill?.decisions.length ?? 0}`}
                      <BackfillLive id={detail.id} offered={detail.actions} {sent} blocked={running} companions={detail.backfill?.companions ?? []} />
                    {/key}
                  {/if}
                  {#if more}
                    {#key `${detail.state}-${detail.backfill?.decisions.length ?? 0}`}
                      <BackfillMore id={detail.id} offered={detail.actions} {sent} decided={() => changed()} imported={() => changed()} exportId={detail.export_id}
                        blocked={running} accounts={detail.backfill?.accounts ?? []} />
                    {/key}
                  {/if}
                  {#if sends}
                    {#key `${detail.state}-${detail.backfill?.decisions.length ?? 0}`}
                      <BackfillSend id={detail.id} offered={detail.actions} {sent} blocked={running} />
                    {/key}
                  {/if}
                  {#if checks}
                    <button type="button" class="btn w-full md:w-auto" disabled={running} onclick={() => runNow(detail)}>{backfillLabels.check_again}</button>
                  {/if}
                  {#if decides}
                    {#key `${detail.state}-${detail.backfill?.decisions.length ?? 0}`}
                      <BackfillActions id={detail.id} offered={detail.actions} changed={() => changed()} blocked={running} undoLabel={`Undo ${backfillLabels.leave_out}`} />
                    {/key}
                  {/if}
                </div>
              {/if}
              {#if ranShown && result}
                <p role="status" class="border-l-3 pl-2.5 text-sm {failed ? 'border-danger' : 'border-ok'}" data-failed={failed ? "true" : undefined}>{result}</p>
              {/if}
              {#if ranHere}
                <FormError message={runError} />
              {/if}
            </div>
          {/if}
        </section>

        <section class="card md:p-5" aria-labelledby="details-heading">
          <h2 id="details-heading" class="text-md font-semibold">Details</h2>
          <dl class="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-1.5 md:grid-cols-[11rem_minmax(0,1fr)]">
            {#each facts as fact (fact.label)}
              <dt class="text-ink-muted">{fact.label}</dt>
              <dd class="min-w-0 wrap-break-word" class:text-ink-muted={fact.muted}>{fact.value}{#if fact.code}<span class="ml-1.5 font-mono text-xs text-ink-muted">{fact.code}</span>{/if}</dd>
            {/each}
          </dl>
        </section>
      </div>

      <section class="card md:p-5" aria-labelledby="timeline-heading">
        <div class="flex items-center justify-between gap-3">
          <h2 id="timeline-heading" class="text-md font-semibold">Timeline</h2>
          <span class="text-sm text-ink-muted">Newest last</span>
        </div>
        {#if moments.length === 0}
          <p class="text-ink-muted">Nothing recorded yet.</p>
        {:else}
          <ol class="flex flex-col">
            {#each moments as moment, index (index)}
              <li class="relative grid grid-cols-[1rem_minmax(0,1fr)] gap-2.5 pb-3.5 before:absolute before:top-4 before:bottom-0 before:left-[0.4375rem] before:w-0.5 before:bg-line last:pb-0 last:before:hidden">
                <span aria-hidden="true" class="mt-0.5 block size-4 rounded-full border-2 {dots[moment.tone]}" data-tone={moment.tone}></span>
                <div class="flex min-w-0 flex-col gap-0.5">
                  <span class="text-[0.8125rem] text-ink-muted">{moment.when}</span>
                  <span>{moment.text}</span>
                  {#if moment.code}
                    <code class="font-mono text-xs wrap-break-word text-ink-muted">{moment.code}</code>
                  {/if}
                </div>
              </li>
            {/each}
          </ol>
        {/if}
      </section>
    </div>
  {/if}
</div>
