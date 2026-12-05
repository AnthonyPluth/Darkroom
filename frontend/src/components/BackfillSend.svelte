<script lang="ts">
  import { tick } from "svelte";
  import type { ExceptionSent } from "$lib/api-types";
  import { ApiError } from "$lib/api";
  import { act } from "$lib/act";
  import { apiCall } from "$lib/contract";
  import { backfillLabels, backfillSend } from "$lib/exceptions";
  import { offsetDefaults, offsetMinutes, tomorrowDate } from "$lib/holds";
  import FormError from "../forms/FormError.svelte";

  let { id, offered, sent, blocked = false }: {
    id: number; offered: readonly string[]; sent: (reply: ExceptionSent) => void; blocked?: boolean;
  } = $props();

  const captureError = "Enter a date from 1 Jan 1900 through tomorrow, a local time, and its UTC offset.";
  const failures = { send_as_is: "Couldn't send it as it is now", capture_time: "Couldn't save the capture time", safe_name: "Couldn't send it under a safe name" };
  const action = $derived(backfillSend(offered));
  let editing = $state(false);
  let sign = $state<string>(offsetDefaults.sign);
  let hours = $state<number | undefined>(offsetDefaults.hours);
  let date = $state("");
  let time = $state("");
  let busy = $state(false);
  let error = $state("");
  let form = $state<HTMLFormElement>();
  let trigger = $state<HTMLButtonElement>();

  function failed(reason: string, failure: unknown): void {
    error = failure instanceof ApiError && [404, 409].includes(failure.status) ? `${reason} Reload the page to see where it is now.` : reason;
  }

  async function send(ask: () => Promise<ExceptionSent>): Promise<void> {
    if (busy) return;
    error = "";
    let found: ExceptionSent | null = null;
    const ok = await act(async () => {
      found = await ask();
    }, { busy: (on) => (busy = on), onError: failed });
    if (!ok || found === null) return;
    editing = false;
    sent(found);
  }

  async function open(): Promise<void> {
    date = time = error = "";
    sign = offsetDefaults.sign;
    hours = offsetDefaults.hours;
    editing = true;
    await tick();
    form?.querySelector<HTMLElement>("input, select")?.focus();
  }

  async function cancel(): Promise<void> {
    editing = false;
    error = "";
    await tick();
    trigger?.focus();
  }

  function choose(): void {
    if (action === "capture_time") void open();
    else if (action === "send_as_is") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/send-as-is">(`/api/exceptions/backfill/${id}/send-as-is`, { method: "POST", failed: failures.send_as_is }));
    else if (action === "safe_name") void send(() => apiCall<"POST /api/exceptions/backfill/{id}/safe-name">(`/api/exceptions/backfill/${id}/safe-name`, { method: "POST", failed: failures.safe_name }));
  }

  function submit(event: SubmitEvent): void {
    event.preventDefault();
    if (busy) return;
    const offset = offsetMinutes(sign, hours);
    if (offset === null || !date || date < "1900-01-01" || date > tomorrowDate() || !time) {
      error = captureError;
      return;
    }
    const body = { offset_minutes: offset, taken_local: `${date}T${time.length === 5 ? `${time}:00` : time}` };
    void send(() => apiCall<"POST /api/exceptions/backfill/{id}/capture-time">(`/api/exceptions/backfill/${id}/capture-time`, { method: "POST", body, failed: failures.capture_time }));
  }
</script>

{#if action !== null}
  <div class="flex min-w-0 flex-col gap-2 md:contents">
    {#if editing}
      <form class="flex flex-col gap-3 rounded-md border border-line bg-raised p-3 md:basis-full" bind:this={form} onsubmit={submit} novalidate>
        <fieldset class="flex min-w-0 flex-col gap-2" disabled={busy} aria-describedby={error ? `send-error-${id}` : undefined}>
          <legend class="font-semibold">{backfillLabels.capture_time}</legend>
          <div class="grid grid-cols-2 gap-2">
            <label class="label">Date <input type="date" class="input" bind:value={date} min="1900-01-01" max={tomorrowDate()} required /></label>
            <label class="label">Local time <input type="time" class="input" bind:value={time} step="1" required /></label>
          </div>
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
          <p class="text-sm text-ink-muted">Whole hours, UTC−12 to UTC+14. Darkroom sends this time with the photo; the file keeps its bytes.</p>
        </fieldset>
        <div class="flex flex-col gap-2 sm:flex-row">
          <button type="submit" class="btn btn-primary" disabled={busy || blocked}>Send with this time</button>
          <button type="button" class="btn" disabled={busy} onclick={cancel}>Cancel</button>
        </div>
      </form>
    {:else}
      <button type="button" class="btn btn-primary w-full md:w-auto" bind:this={trigger} disabled={busy || blocked} onclick={choose}>{backfillLabels[action]}</button>
    {/if}
    {#if error}
      <div id="send-error-{id}" class="md:basis-full">
        <FormError message={error} />
      </div>
    {/if}
  </div>
{/if}
