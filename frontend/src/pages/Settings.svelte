<script lang="ts">
  import { onMount } from "svelte";
  import { act } from "$lib/act";
  import type { SettingsBody, SettingsView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { alertsOffAfter, bounds, NUMBER_LABELS, numberProblem, SETTINGS_INTRO, type NumberName } from "$lib/settings";
  import AssistantsSection from "../components/AssistantsSection.svelte";
  import Chip from "../components/Chip.svelte";
  import Field from "../components/Field.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";

  type Part = "alerts" | "imports" | "pixels" | "assistants";

  const loader = new Loader<SettingsView>((signal) => apiCall<"GET /api/settings">("/api/settings", { failed: "Couldn't load the settings", signal }), (data) => fill(data));
  let numbers = $state<Record<NumberName, number | null>>({ import_stall_minutes: null, pixel_folder_cap_gb: null });
  let errors = $state<Record<Part, string>>({ alerts: "", imports: "", pixels: "", assistants: "" });
  let saved = $state<Part | null>(null);
  let busy = $state(false);

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });

  function fill(data: SettingsView): void {
    numbers = {
      import_stall_minutes: data.import_stall_minutes.value,
      pixel_folder_cap_gb: data.pixel_folder_cap_gb.value,
    };
  }

  async function send(body: SettingsBody): Promise<void> {
    const data = await apiCall<"POST /api/settings">("/api/settings", { method: "POST", body, failed: "Couldn't save the settings" });
    fill(data);
    loader.current = { kind: "ready", data };
  }

  async function save(part: Part, body: SettingsBody): Promise<void> {
    errors[part] = "";
    saved = null;
    const ok = await act(() => send(body), { busy: (on) => (busy = on), onError: (m) => (errors[part] = m) });
    if (ok) saved = part;
  }

  function saveNumbers(event: SubmitEvent, part: Part, view: SettingsView, names: NumberName[]): void {
    event.preventDefault();
    const problem = names.map((name) => numberProblem(name, view[name], numbers[name])).find((found) => found !== null);
    if (problem) {
      saved = null;
      errors[part] = problem;
      return;
    }
    void save(part, Object.fromEntries(names.map((name) => [name, numbers[name]])) as SettingsBody);
  }
</script>

{#snippet numberField(name: NumberName, view: SettingsView)}
  <Field label={NUMBER_LABELS[name]} hint={bounds(view[name])}>
    {#snippet children({ id, describedby })}
      <input {id} aria-describedby={describedby} type="number" inputmode="numeric" class="input max-w-40" min={view[name].least} max={view[name].most ?? undefined} step="1" required bind:value={numbers[name]} />
    {/snippet}
  </Field>
{/snippet}

{#snippet savedNote(part: Part)}
  {#if saved === part}<p role="status" class="text-sm text-ok">Saved.</p>{/if}
{/snippet}

<div class="flex flex-col gap-7">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Settings</h1>
    <p class="text-ink-muted">{SETTINGS_INTRO}</p>
  </div>

  {#if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
  {:else}
    {@const view = loader.current.data}
    <section class="card flex flex-col gap-4" aria-label="Alerts">
      <div class="flex flex-col gap-1">
        <h2 class="text-md font-semibold">Alerts</h2>
        <p class="text-sm text-ink-muted">An alert that is off is neither shown on Status nor emailed, and an open one closes. Darkroom's log and activity list still record the problem.</p>
      </div>
      <ul class="flex flex-col">
        {#each view.alerts as alert (alert.kind)}
          <li class="flex flex-wrap items-center justify-between gap-3 border-t border-raised py-3 first:border-t-0 first:pt-0">
            <span class="flex flex-wrap items-center gap-3"><b class="font-semibold">{alert.title}</b><Chip tone={alert.on ? "ok" : "neutral"} label={alert.on ? "On" : "Off"} /></span>
            <button type="button" class="btn" disabled={busy} aria-label="{alert.on ? 'Turn off' : 'Turn on'}: {alert.title}" onclick={() => void save("alerts", { alerts_off: alertsOffAfter(view, alert.kind, !alert.on) })}>{alert.on ? "Turn off" : "Turn on"}</button>
          </li>
        {/each}
      </ul>
      {@render savedNote("alerts")}
      <FormError message={errors.alerts} />
    </section>

    <section class="card flex flex-col gap-4" aria-label="Imports">
      <h2 class="text-md font-semibold">Imports</h2>
      <form class="flex flex-col gap-4" onsubmit={(event) => saveNumbers(event, "imports", view, ["import_stall_minutes"])}>
        {@render numberField("import_stall_minutes", view)}
        <div class="flex flex-wrap items-center gap-3">
          <button type="submit" class="btn" disabled={busy}>Save</button>
          {@render savedNote("imports")}
        </div>
      </form>
      <FormError message={errors.imports} />
    </section>

    <section class="card flex flex-col gap-4" aria-label="Pixels">
      <div class="flex flex-col gap-1">
        <h2 class="text-md font-semibold">Pixels</h2>
        <p class="text-sm text-ink-muted">Darkroom copies photos into each Pixel's folder only while it stays under this size; the next ones wait until earlier ones are confirmed and pruned.</p>
      </div>
      <form class="flex flex-col gap-4" onsubmit={(event) => saveNumbers(event, "pixels", view, ["pixel_folder_cap_gb"])}>
        {@render numberField("pixel_folder_cap_gb", view)}
        <div class="flex flex-wrap items-center gap-3">
          <button type="submit" class="btn" disabled={busy}>Save</button>
          {@render savedNote("pixels")}
        </div>
      </form>
      <FormError message={errors.pixels} />
    </section>

    <AssistantsSection
      acting={{ on: view.assistants_act.on, busy, saved: saved === "assistants", error: errors.assistants, turn: (on) => void save("assistants", { assistants_act: on }) }}
    />
  {/if}
</div>
