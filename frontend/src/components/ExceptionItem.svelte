<script lang="ts">
  import { onMount } from "svelte";
  import { followLink } from "$lib/nav.svelte";
  import type { ExceptionDetail, ExceptionRow, ExceptionSent } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { backfillLabels, darkroomLine, holdButtons, photos, placeLine, sinceLine, youLine } from "$lib/exceptions";
  import { holdFacts, isHoldAction, type HoldShape } from "$lib/holds";
  import { failedRun, isOpen, nextTry, ranLine, type RunView } from "$lib/runs.svelte";
  import FormError from "../forms/FormError.svelte";
  import BackfillActions from "./BackfillActions.svelte";
  import BackfillLive from "./BackfillLive.svelte";
  import BackfillMore from "./BackfillMore.svelte";
  import BackfillSend from "./BackfillSend.svelte";
  import HoldActions from "./HoldActions.svelte";

  let { row, now, compare, changed, run = null, details = null }: {
    row: ExceptionRow; now: number; compare: (id: number) => void; changed: () => void; run?: RunView | null; details?: string | null;
  } = $props();

  let more = $state(false);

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

<li class="dr-ph" aria-labelledby={labelId}>
  <span class="th">
    {#if thumbId !== null}
      <img class="size-full object-cover" src="/api/exceptions/{row.kind}/{thumbId}/thumb" alt="" loading="lazy" />
    {/if}
  </span>
  <h4 id={labelId} class="self-end">
    {#if details !== null && (single || backfillOne)}
      {@const address = details}
      <a class="underline decoration-line underline-offset-4 hover:decoration-route" href={address} onclick={(event) => followLink(event, address)}>{name}</a>
    {:else}
      {name}
    {/if}
  </h4>
  <small class="self-start">{sinceLine(row, now)}. {placeLine(row)}</small>
  {#if runLine}
    <p role="status" class="dr-full border-l-3 pl-2.5 text-sm {runFailed ? 'border-danger' : 'border-ok'}" data-failed={runFailed ? "true" : undefined}>{runLine}</p>
  {/if}
  {#if run?.error}
    <div class="dr-full"><FormError message={run.error} /></div>
  {/if}
  {#if detailFailed}
    <div class="dr-full"><FormError message="Couldn't load this photo's details. Reload the page to try again." /></div>
  {/if}
  <div class="dr-acts">
    {#if backfillOne && row.id !== null && row.state === "needs_you"}
      <BackfillLive id={row.id} offered={backfillOffered} sent={backfillSent} blocked={run?.busy ?? false} companions={backfillNow?.backfill?.companions ?? null} />
      <BackfillMore id={row.id} offered={backfillOffered} sent={backfillSent} decided={backfillDecided} imported={decided} exportId={row.export_id}
        blocked={run?.busy ?? false} accounts={backfillNow?.backfill?.accounts ?? null} />
      <BackfillSend id={row.id} offered={backfillOffered} sent={backfillSent} blocked={run?.busy ?? false} />
    {/if}
    {#if run && (row.state === "on_it" || checking)}
      <button type="button" class="btn" disabled={run.busy} onclick={runNow}>{row.state === "on_it" ? "Run now" : backfillLabels.check_again}</button>
    {/if}
    {#if row.kind === "review" && row.state === "needs_you" && row.id !== null}
      {@const pairId = row.id}
      <button type="button" class="btn btn-primary" onclick={() => compare(pairId)}>Compare</button>
    {:else if backfillOne && row.id !== null && (backfillOffered.includes("leave_out") || backfillOffered.includes("undo"))}
      <BackfillActions id={row.id} offered={backfillOffered} changed={backfillDecided} blocked={run?.busy ?? false} said="Left out of Immich. Darkroom keeps the file as it is." />
    {:else if single && row.id !== null && (buttons.length || undoable || start)}
      <HoldActions id={row.id} hold={shape?.hold ?? (row.type as HoldShape["hold"])} facts={held?.facts ?? null} actions={buttons} {name} changed={decided}
        {start} {outcome} {undoable} factsReady={shape !== null} />
    {/if}
    <button type="button" class="btn" aria-expanded={more} aria-controls="{labelId}-more" onclick={() => (more = !more)}>Details</button>
  </div>
  {#if more}
    <div class="dr-more" id="{labelId}-more">
      <p>{row.wrong}</p>
      {#if shown.length}
        <dl>
          {#each shown as [label, value] (label)}
            <dt>{label}</dt>
            <dd>{value}</dd>
          {/each}
        </dl>
      {/if}
      <dl>
        <dt>{row.state === "on_it" ? "Next" : "Darkroom"}</dt>
        <dd>{darkroomLine(row)}{tryLine ? ` ${tryLine}` : ""}</dd>
        {#if run?.last}
          <dt>Last run</dt>
          <dd>{run.last}</dd>
        {/if}
        {#if you}
          <dt>You</dt>
          <dd>{you}</dd>
        {/if}
      </dl>
    </div>
  {/if}
</li>
