<script lang="ts">
  import { tick } from "svelte";
  import type { SameShotView } from "$lib/api-types";
  import { CROWDED, consequence, IN_DARKROOM, IN_IMMICH, LEAVE, NOT_SETTLEABLE, REPRESENTED, UPLOAD, candidateFacts, candidateUrl, immichLink, photoUrl, settleable, sourceLine, takenLabel, type Choice } from "$lib/sameShot";
  import Chip from "./Chip.svelte";
  import SameShotPicture from "./SameShotPicture.svelte";
  import FormError from "../forms/FormError.svelte";

  let { row, immichUrl, error, early = false, decide }: { row: SameShotView; immichUrl: string | null; error: string; early?: boolean; decide: (choice: Choice) => Promise<boolean> } = $props();

  let choosing = $state<Extract<Choice, { kind: "represented" }> | null>(null);
  let busy = $state(false);
  let panel = $state<HTMLElement>();
  let trigger: HTMLElement | null = null;

  const source = $derived(sourceLine(row.source));

  async function choose(choice: Extract<Choice, { kind: "represented" }>, button: HTMLElement): Promise<void> {
    trigger = button;
    choosing = choice;
    await tick();
    panel?.focus();
  }

  async function cancel(): Promise<void> {
    choosing = null;
    await tick();
    trigger?.focus();
  }

  async function upload(): Promise<void> {
    if (busy) return;
    busy = true;
    try {
      await decide({ kind: "upload" });
    } finally {
      busy = false;
    }
  }

  async function confirm(): Promise<void> {
    if (choosing === null || busy) return;
    busy = true;
    try {
      if (!(await decide(choosing))) choosing = null;
    } finally {
      busy = false;
    }
  }
</script>

<article aria-labelledby="same-shot-{row.id}" class="flex min-w-0 flex-col gap-3 border-t border-line py-4 first-of-type:border-t-0 first-of-type:pt-0">
  <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
    <h3 id="same-shot-{row.id}" class="font-semibold">{takenLabel(row.taken)}</h3>
    {#if row.edited}<Chip tone="neutral" label="Edited copy" />{/if}
    {#if row.crowded}<Chip tone="warn" label="Too many to list" />{/if}
  </div>
  {#if source}<p class="text-sm text-ink-muted">{source}</p>{/if}

  <div class="flex min-w-0 flex-wrap items-start gap-4">
    <figure class="flex w-[calc(50%-0.5rem)] min-w-0 flex-col gap-1.5 md:w-60">
      <SameShotPicture eager={early} src={photoUrl(row.id)} label="{IN_DARKROOM}, {takenLabel(row.taken)}" />
      <figcaption class="text-sm font-semibold">{IN_DARKROOM}</figcaption>
    </figure>
    {#each row.candidates as candidate, position (candidate.asset_id)}
      {@const link = immichLink(immichUrl, candidate.asset_id)}
      <div class="flex w-[calc(50%-0.5rem)] min-w-0 flex-col gap-2 md:w-60" role="group" aria-label="{IN_IMMICH} {position + 1} of {row.candidates.length}">
        <figure class="flex min-w-0 flex-col gap-1.5">
          <SameShotPicture eager={early} src={candidateUrl(row.id, candidate.asset_id)} label="{IN_IMMICH}, photo {position + 1} of {row.candidates.length}" />
          <figcaption class="text-sm font-semibold">{IN_IMMICH}{row.candidates.length > 1 ? ` ${position + 1}` : ""}</figcaption>
        </figure>
        <dl class="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-sm">
          {#each candidateFacts(candidate) as [label, value] (label)}
            <dt class="text-ink-muted">{label}</dt>
            <dd class="text-right">{value}</dd>
          {/each}
        </dl>
        {#if settleable(candidate)}
          <button type="button" class="btn" disabled={busy || choosing !== null} onclick={(event) => choose({ kind: "represented", asset: candidate.asset_id }, event.currentTarget)}>{REPRESENTED.button}</button>
        {:else}
          <p class="text-sm text-ink-muted">{NOT_SETTLEABLE}</p>
        {/if}
        {#if link}<a class="text-sm underline" href={link} target="_blank" rel="noopener noreferrer">Open in Immich</a>{/if}
      </div>
    {/each}
    {#if row.crowded}
      <p class="min-w-0 flex-1 basis-60 text-ink-muted">{CROWDED}</p>
    {/if}
  </div>

  <div class="flex flex-wrap items-center gap-3 border-t border-line pt-3">
    <button type="button" class="btn btn-primary" disabled={busy || choosing !== null} onclick={upload}>{UPLOAD.button}</button>
    <p class="text-sm text-ink-muted">{LEAVE}</p>
  </div>

  {#if choosing !== null}
    <div class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3" role="group" aria-labelledby="same-shot-confirm-{row.id}" tabindex="-1" bind:this={panel}>
      <h4 id="same-shot-confirm-{row.id}" class="font-semibold">{REPRESENTED.title}</h4>
      <p>{consequence(choosing, row.candidates)}</p>
      <div class="flex flex-wrap items-center gap-3">
        <button type="button" class="btn btn-primary" disabled={busy} onclick={confirm}>{REPRESENTED.confirm}</button>
        <button type="button" class="btn" disabled={busy} onclick={cancel}>Cancel</button>
      </div>
    </div>
  {/if}
  <FormError message={error} />
</article>
