<script lang="ts">
  import { tick } from "svelte";
  import type { HoldFacts, HoldResolution, HoldResolveBody } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { actionLabels, formLabels, isFormAction, knownOffset, offsetDefaults, offsetMinutes, resolutionText, tomorrowDate, type FormAction, type HoldAction, type HoldShape } from "$lib/holds";
  import FormError from "../forms/FormError.svelte";

  let { id, hold, facts, actions, name, changed, start = null, outcome = null, undoable = false, factsReady = true, undoLabel = "Undo" }: {
    id: number; hold: HoldShape["hold"]; facts: HoldFacts | null; actions: HoldAction[]; name: string; changed: () => void;
    start?: HoldResolution | null; outcome?: HoldResolution | null; undoable?: boolean; factsReady?: boolean; undoLabel?: string;
  } = $props();

  const offsetError = "Enter a UTC offset in whole hours, from −12 to +14.";
  const captureError = "Enter a date from 1 Jan 1900 through tomorrow, a local time, and its UTC offset.";
  let editing = $state<FormAction | null>(null);
  let sign = $state<string>(offsetDefaults.sign);
  let hours = $state<number | undefined>(offsetDefaults.hours);
  let date = $state("");
  let time = $state("");
  let busy = $state(false);
  let error = $state("");
  let saved = $state<HoldResolution | null | undefined>(undefined);
  const resolution = $derived(saved === undefined ? start : saved);
  const undoOnly = $derived(saved === undefined && resolution === null && undoable);
  const outcomeText = $derived(saved === undefined && outcome ? resolutionText(outcome) : null);
  let form = $state<HTMLFormElement>();
  let box = $state<HTMLElement>();
  let trigger: HTMLButtonElement | null = null;

  const message = $derived(resolution ? resolutionText(resolution) : null);

  async function open(action: FormAction, button: HTMLButtonElement): Promise<void> {
    trigger = button;
    date = time = error = "";
    sign = offsetDefaults.sign;
    hours = offsetDefaults.hours;
    editing = action;
    await tick();
    form?.querySelector<HTMLElement>("input, select")?.focus();
  }

  async function cancel(): Promise<void> {
    editing = null;
    error = "";
    await tick();
    trigger?.focus();
  }

  function failed(reason: string, failure: unknown): void {
    error = failure instanceof ApiError && [404, 409].includes(failure.status) ? `${reason} Reload the page to see where it is now.` : reason;
  }

  async function record(body: HoldResolveBody): Promise<void> {
    if (busy) return;
    error = "";
    let found: HoldResolution | null = null;
    const ok = await act(async () => {
      found = (await apiCall<"POST /api/holds/{id}/resolve">(`/api/holds/${id}/resolve`, { method: "POST", body })).resolution;
    }, { busy: (on) => (busy = on), onError: failed });
    if (ok && found) {
      editing = null;
      saved = found;
      changed();
      await tick();
      box?.querySelector<HTMLElement>("button")?.focus();
    }
  }

  async function undo(): Promise<void> {
    if (busy) return;
    error = "";
    const ok = await act(() => apiCall<"POST /api/holds/{id}/undo">(`/api/holds/${id}/undo`, { method: "POST" }), { busy: (on) => (busy = on), onError: failed });
    if (ok) {
      saved = null;
      changed();
      await tick();
      box?.querySelector<HTMLElement>("button")?.focus();
    }
  }

  function choose(action: HoldAction, button: HTMLButtonElement): void {
    const known = action === "record_offset" ? knownOffset({ hold, facts }) : null;
    if (known !== null) void record({ action, offset_minutes: known });
    else if (isFormAction(action)) void open(action, button);
    else void record({ action });
  }

  function submit(event: SubmitEvent): void {
    event.preventDefault();
    if (editing === null || busy) return;
    const offset = offsetMinutes(sign, hours);
    if (editing === "capture_time") {
      if (offset === null || !date || date < "1900-01-01" || date > tomorrowDate() || !time) {
        error = captureError;
        return;
      }
      void record({ action: editing, offset_minutes: offset, taken_local: `${date}T${time.length === 5 ? `${time}:00` : time}` });
    } else if (offset === null) {
      error = offsetError;
    } else {
      void record({ action: editing, offset_minutes: offset });
    }
  }
</script>

<div class="flex min-w-0 flex-col gap-2" bind:this={box}>
  {#if undoOnly}
    <button type="button" class="btn w-full md:w-auto md:self-end" disabled={busy} onclick={undo}>{undoLabel}</button>
  {:else if resolution}
    <p role="status" class="font-semibold">{message ?? `Saved for ${name}.`}</p>
    {#if resolution.can_undo}
      <button type="button" class="btn w-full md:w-auto md:self-end" disabled={busy} onclick={undo}>Undo</button>
    {:else}
      <p class="text-sm text-ink-muted">Already sent to Immich, so it can’t be undone.</p>
    {/if}
  {:else}
    {#if outcomeText}
      <p role="status" class="font-semibold">{outcomeText}</p>
    {/if}
    {#if editing !== null}
      <form class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3" bind:this={form} onsubmit={submit} novalidate>
        <fieldset class="flex min-w-0 flex-col gap-2" disabled={busy} aria-describedby={error ? `hold-error-${id}` : undefined}>
          <legend class="font-semibold">{actionLabels[editing]}</legend>
          {#if editing === "capture_time"}
            <div class="grid grid-cols-2 gap-2">
              <label class="label">Date <input type="date" class="input" bind:value={date} min="1900-01-01" max={tomorrowDate()} required /></label>
              <label class="label">Local time <input type="time" class="input" bind:value={time} step="1" required /></label>
            </div>
          {/if}
          <div class="grid grid-cols-2 gap-2">
            <label class="label">Sign
              <select class="input" bind:value={sign} required>
                <option value="+">+</option>
                <option value="-">−</option>
              </select>
            </label>
            <label class="label">Hours
              <input type="number" inputmode="numeric" class="input" bind:value={hours} min="0" max="14" step="1" required />
            </label>
          </div>
          <p class="text-sm text-ink-muted">Whole hours, UTC−12 to UTC+14.</p>
        </fieldset>
        <div class="flex flex-col gap-2 sm:flex-row">
          <button type="submit" class="btn btn-primary" disabled={busy}>{formLabels[editing]}</button>
          <button type="button" class="btn" disabled={busy} onclick={cancel}>Cancel</button>
        </div>
      </form>
    {/if}
    <div class="flex flex-col gap-2 md:flex-row md:flex-wrap md:justify-end">
      {#each actions as action (action)}
        <button type="button" class="btn w-full md:w-auto" class:btn-primary={(isFormAction(action) && action !== "record_offset") || action === "drop_description"}
          class:hidden={action === editing} disabled={busy || (!factsReady && (action === "record_offset" || action === "use_google"))} onclick={(event) => choose(action, event.currentTarget)}>{actionLabels[action]}</button>
      {/each}
    </div>
  {/if}
  <div id="hold-error-{id}">
    <FormError message={error} />
  </div>
</div>
