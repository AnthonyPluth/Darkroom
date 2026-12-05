<script lang="ts">
  import { onMount } from "svelte";
  import { followLink } from "$lib/nav.svelte";
  import type { ExceptionDetail, ExceptionRow, ExceptionSent, PersonView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { backfillLabels, darkroomLine, holdButtons, photos, rowMeta, sinceLine, typeLabel, youLine } from "$lib/exceptions";
  import { holdFacts, isHoldAction, type HoldShape } from "$lib/holds";
  import { failedRun, isOpen, nextTry, ranLine, type RunView } from "$lib/runs.svelte";
  import FormError from "../forms/FormError.svelte";
  import BackfillActions from "./BackfillActions.svelte";
  import BackfillLive from "./BackfillLive.svelte";
  import BackfillMore from "./BackfillMore.svelte";
  import BackfillSend from "./BackfillSend.svelte";
  import Chip from "./Chip.svelte";
  import HoldActions from "./HoldActions.svelte";

  let { row, people, now, compare, expand, changed, expanding = false, run = null, details = null }: {
    row: ExceptionRow; people: readonly Pick<PersonView, "id" | "name">[]; now: number;
    compare: (id: number) => void; expand: (row: ExceptionRow) => void; changed: () => void; expanding?: boolean; run?: RunView | null; details?: string | null;
  } = $props();

  const failures = ["still_differs", "still_unusable"];
  let detail = $state<ExceptionDetail | null>(null);
  let detailFailed = $state(false);
  let backfillNow = $state<ExceptionDetail | null>(null);

  const group = $derived(row.count > 1 || row.id === null);
  const name = $derived(group ? photos(row.count) : (row.name ?? "Unknown file"));
  const thumbId = $derived(row.id ?? row.ids[0] ?? null);
  const single = $derived(!group && row.kind === "hold" && row.id !== null);
  const backfillOne = $derived(!group && row.kind === "backfill" && row.id !== null);
  const backfillOffered = $derived(backfillNow ? backfillNow.actions : row.actions);
  const checking = $derived(backfillOne && row.state === "needs_you" && backfillOffered.includes("check_again"));
  const held = $derived(detail?.hold && detail.hold.hold !== "declined" ? detail.hold : null);
  const shape = $derived<HoldShape | null>(held ? { hold: held.hold as HoldShape["hold"], facts: held.facts, bytes_verified_at: held.receipt.bytes_verified_at } : null);
  const shown = $derived(shape ? holdFacts(shape) : []);
  const offered = $derived(detail ? detail.actions : row.actions);
  const buttons = $derived(detail ? (detail.state === "needs_you" ? detail.actions.filter(isHoldAction) : []) : holdButtons(row));
  const undoable = $derived(single && offered.includes("undo"));
  const latest = $derived(held?.decisions.filter((decision) => decision.state === "recorded" || decision.state === "applied" || failures.includes(decision.result ?? "")).at(-1) ?? null);
  const start = $derived(detail?.state === "on_it" && latest && !failures.includes(latest.result ?? "") ? latest : null);
  const outcome = $derived(detail?.state === "needs_you" && latest && failures.includes(latest.result ?? "") ? latest : null);
  const you = $derived(backfillOne && backfillNow !== null ? youLine({ ...row, actions: backfillOffered }) : youLine(row));
  const runLine = $derived(run ? ranLine(run.latest, now) : null);
  const runFailed = $derived(run?.latest ? !isOpen(run.latest) && failedRun(run.latest) : false);
  const tryLine = $derived(row.state === "on_it" ? nextTry(detail?.step.next_try_at ?? row.next?.due_at, now) : null);
  const labelId = $derived(`exception-${row.kind}-${row.id ?? `group-${row.type}-${row.person_id ?? "none"}-${row.source}`}`);

  let turns = 0;

  async function load(): Promise<void> {
    if ((!single && !(backfillOne && row.state === "needs_you")) || row.id === null) return;
    const turn = ++turns;
    try {
      const found = await apiCall<"GET /api/exceptions/{kind}/{id}">(`/api/exceptions/${row.kind}/${row.id}`);
      if (turn !== turns) return;
      if (backfillOne) backfillNow = found;
      else detail = found;
      detailFailed = false;
    } catch {
      if (turn === turns) detailFailed = true;
    }
  }

  function decided(): void {
    changed();
    void load();
  }

  function backfillDecided(found: ExceptionDetail): void {
    turns += 1;
    backfillNow = found;
    detailFailed = false;
    changed();
  }

  async function backfillSent(reply: ExceptionSent): Promise<void> {
    backfillDecided(reply.exception);
    if (!run) return;
    await run.follow(reply.run);
    void load();
  }

  async function runNow(): Promise<void> {
    if (!run) return;
    await run.start();
    void load();
  }

  onMount(() => {
    if (single) void load();
    if (run?.latest && isOpen(run.latest)) void run.resume().then(load);
  });
</script>

<li class="grid min-w-0 gap-2.5 border-t border-raised py-3.5 first:border-t-0 first:pt-0 md:grid-cols-[minmax(0,17rem)_minmax(0,1fr)_auto] md:items-start md:gap-5" aria-labelledby={labelId}>
  <div class="flex min-w-0 items-start gap-3">
    <span class="relative block size-12 flex-none md:size-14">
      {#if group}
        <span aria-hidden="true" class="absolute -top-1 left-1 block size-full rounded-sm border border-line bg-raised"></span>
      {/if}
      <span class="relative block size-full overflow-hidden rounded-sm border border-line bg-raised">
        {#if thumbId !== null}
          <img class="size-full object-cover" src="/api/exceptions/{row.kind}/{thumbId}/thumb" alt="" loading="lazy" />
        {/if}
      </span>
    </span>
    <div class="flex min-w-0 flex-col gap-0.5">
      <h3 id={labelId} class="font-mono font-semibold break-all">{name}</h3>
      <span class="text-sm text-ink-muted">{rowMeta(row, people)}</span>
      <span class="text-sm text-ink-muted">{sinceLine(row, now)}</span>
    </div>
  </div>
  <div class="flex min-w-0 flex-col gap-3">
    <div class="self-start"><Chip tone={row.state === "needs_you" ? "warn" : "neutral"} label={typeLabel(row.type)} /></div>
    <p>{row.wrong}</p>
    {#if runLine}
      <p role="status" class="border-l-3 pl-2.5 text-sm {runFailed ? 'border-danger' : 'border-ok'}" data-failed={runFailed ? "true" : undefined}>{runLine}</p>
    {/if}
    {#if run?.error}
      <FormError message={run.error} />
    {/if}
    {#if detailFailed}
      <FormError message="Couldn't load this photo's details. Reload the page to try again." />
    {/if}
    {#if shown.length}
      <dl class="grid grid-cols-1 gap-x-3 md:grid-cols-[8.25rem_minmax(0,1fr)] md:gap-y-1">
        {#each shown as [label, value] (label)}
          <dt class="text-sm text-ink-muted">{label}</dt>
          <dd class="mb-1 min-w-0 wrap-break-word md:mb-0">{value}</dd>
        {/each}
      </dl>
    {/if}
    <dl class="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-3 gap-y-1 md:grid-cols-[7rem_minmax(0,1fr)]">
      <dt class="text-sm text-ink-muted">{row.state === "on_it" ? "Next" : "Darkroom"}</dt>
      <dd>{darkroomLine(row)}{tryLine ? ` ${tryLine}` : ""}</dd>
      {#if run?.last}
        <dt class="text-sm text-ink-muted">Last run</dt>
        <dd>{run.last}</dd>
      {/if}
      {#if you}
        <dt class="text-sm text-ink-muted">You</dt>
        <dd>{you}</dd>
      {/if}
    </dl>
  </div>
  <div class="flex min-w-0 flex-col gap-2 md:max-w-80 md:flex-row md:flex-wrap md:justify-end">
    {#if backfillOne && row.id !== null && row.state === "needs_you"}
      <BackfillLive id={row.id} offered={backfillOffered} sent={backfillSent} blocked={run?.busy ?? false} companions={backfillNow?.backfill?.companions ?? null} />
      <BackfillMore id={row.id} offered={backfillOffered} sent={backfillSent} decided={backfillDecided} imported={decided} exportId={row.export_id}
        blocked={run?.busy ?? false} accounts={backfillNow?.backfill?.accounts ?? null} />
      <BackfillSend id={row.id} offered={backfillOffered} sent={backfillSent} blocked={run?.busy ?? false} />
    {/if}
    {#if run && (row.state === "on_it" || checking)}
      <button type="button" class="btn w-full md:w-auto" disabled={run.busy} onclick={runNow}>{row.state === "on_it" ? "Run now" : backfillLabels.check_again}</button>
    {/if}
    {#if group}
      <button type="button" class="btn w-full md:w-auto" disabled={expanding} onclick={() => expand(row)}>Show the {row.count}</button>
    {:else if row.kind === "review" && row.state === "needs_you" && row.id !== null}
      {@const pairId = row.id}
      <button type="button" class="btn btn-primary w-full md:w-auto" onclick={() => compare(pairId)}>Compare</button>
    {:else if backfillOne && row.id !== null && (backfillOffered.includes("leave_out") || backfillOffered.includes("undo"))}
      <BackfillActions id={row.id} offered={backfillOffered} changed={backfillDecided} blocked={run?.busy ?? false} said="Left out of Immich. Darkroom keeps the file as it is." />
    {:else if single && row.id !== null && (buttons.length || undoable || start)}
      <HoldActions id={row.id} hold={shape?.hold ?? (row.type as HoldShape["hold"])} facts={held?.facts ?? null} actions={buttons} {name} changed={decided}
        {start} {outcome} {undoable} factsReady={shape !== null} />
    {/if}
    {#if details !== null && (single || backfillOne)}
      {@const address = details}
      <a class="btn w-full md:w-auto" href={address} onclick={(event) => followLink(event, address)}>Details</a>
    {/if}
  </div>
</li>
