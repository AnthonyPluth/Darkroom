<script lang="ts">
  import { act } from "$lib/act";
  import type { ImmichChanged, ImmichPersonView, PersonView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { followLink } from "$lib/nav.svelte";
  import { PEOPLE_LINK } from "$lib/sameShot";
  import { HELD_LABEL } from "$lib/view";
  import { session } from "$lib/session.svelte";
  import { backfillFacts, backfillSentence, givenUpNote, sentenceOf, switchChip, switchSentence, switchSince, switchWaiting } from "$lib/view";
  import Chip from "../components/Chip.svelte";

  let { person, view, now, onchanged }: { person: PersonView; view: ImmichPersonView; now: number; onchanged: () => Promise<void> } = $props();

  let busy = $state(0);
  let error = $state("");
  let notice = $state("");

  const sw = $derived(view.switch);
  const bf = $derived(view.backfill);
  const chip = $derived(switchChip(sw.state));
  const since = $derived(switchSince(sw, now));
  const sameShotLine = $derived(bf.exceptions.some((row) => row.reason === "same_shot"));
  const mine = $derived(session.current.kind === "signed-in" && person.email !== null && session.current.me.email.toLowerCase() === person.email.toLowerCase());

  async function change(request: () => Promise<ImmichChanged>): Promise<boolean> {
    error = "";
    notice = "";
    const reply = await act(async () => {
      const done = await request();
      notice = done.notes.join(" ");
    }, { busy: (on) => (busy += on ? 1 : -1), onError: (message) => (error = message) });
    await onchanged();
    return reply;
  }

  const backfill = (on: boolean) => apiCall<"POST /api/people/{id}/managed-backfill">(`/api/people/${person.id}/managed-backfill`, { method: "POST", body: { on } });
</script>

<section class="card" aria-label="Immich, {person.name}">
  <div class="flex flex-col gap-1">
    <h2 class="text-md font-semibold">Immich: {person.name}</h2>
    <p class="text-ink-muted">Where this person's new imports go, and the backfill of their older photos.</p>
  </div>

  {#if error}
    <p role="alert" class="rounded-md border border-danger bg-danger-bg px-3 py-2.5 whitespace-pre-line text-danger">{error}</p>
  {/if}
  {#if notice}
    <p role="status" class="rounded-md border border-line bg-surface px-3 py-2.5">{notice}</p>
  {/if}

  <div class="grid gap-3.5 md:grid-cols-2">
    <div class="flex flex-col gap-3 rounded-md border border-line bg-canvas p-3" role="group" aria-label="Managed imports, {person.name}">
      <div class="flex items-center justify-between gap-3">
        <b>Managed imports</b>
        <Chip tone={chip.tone} label={chip.label} />
      </div>
      <p>{switchSentence(sw.state)}</p>
      {#if sw.waiting}
        <p class="text-warn">{switchWaiting(sw.waiting)}</p>
      {/if}
      {#if sw.side_effect}<p class="text-ink-muted">{sw.side_effect}</p>{/if}
      {#if since}<p class="text-ink-muted">{since}</p>{/if}
      {#if sw.given_up.length > 0}<p class="text-ink-muted">{givenUpNote(sw.given_up)}</p>{/if}
    </div>

    <div class="flex flex-col gap-3 rounded-md border border-line bg-canvas p-3" role="group" aria-label="Backfill, {person.name}">
      <div class="flex items-center justify-between gap-3">
        <b>Backfill</b>
        <Chip tone={bf.on ? "ok" : "neutral"} label={bf.on ? "On" : "Off"} />
      </div>
      <p>{backfillSentence(bf)}</p>
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
        {#each backfillFacts(bf, now) as fact (fact.label)}
          <dt class="text-ink-muted">{fact.label}</dt>
          <dd class="tabular-nums">
            {fact.value}
            {#if fact.label === HELD_LABEL && mine && !sameShotLine}
              <a class="underline" href="/same-shot" onclick={(event) => followLink(event, "/same-shot")}>{PEOPLE_LINK}</a>
            {/if}
          </dd>
        {/each}
      </dl>
      <div class="flex flex-col gap-1">
        <span class="label">Exceptions</span>
        {#if bf.exceptions.length === 0}
          <p class="text-ink-muted">None.</p>
        {:else}
          <ul class="flex flex-col gap-1.5">
            {#each bf.exceptions as row (row.reason)}
              <li>
                <b class="tabular-nums">{row.count}</b> {sentenceOf(row.text)}
                {#if row.reason === "same_shot" && mine}
                  <a class="underline" href="/same-shot" onclick={(event) => followLink(event, "/same-shot")}>{PEOPLE_LINK}</a>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </div>
      <div class="flex justify-end">
        {#if bf.on}
          <button type="button" class="btn" disabled={busy > 0} aria-label="Stop backfill for {person.name}" onclick={() => void change(() => backfill(false))}>Stop backfill</button>
        {:else}
          <button type="button" class="btn btn-primary" disabled={busy > 0} aria-label="Start backfill for {person.name}" onclick={() => void change(() => backfill(true))}>Start backfill</button>
        {/if}
      </div>
    </div>
  </div>
</section>
