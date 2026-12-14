<script lang="ts">
  import { onMount } from "svelte";
  import { act } from "$lib/act";
  import type { SettingsBody, SettingsView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { Loader } from "$lib/loader.svelte";
  import { alertsOffAfter, bounds, DRY_RUN, NUMBER_LABELS, numberProblem, REMOVAL_DRY_RUN, REMOVAL_KEPT, REMOVAL_OFF, removalSentence, SETTINGS_INTRO, type NumberName } from "$lib/settings";
  import AssistantsSection from "../components/AssistantsSection.svelte";
  import Chip from "../components/Chip.svelte";
  import Confirm from "../components/Confirm.svelte";
  import Field from "../components/Field.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import FormError from "../forms/FormError.svelte";

  type Part = "removal" | "alerts" | "imports" | "pixels" | "assistants";

  const loader = new Loader<SettingsView>((signal) => apiCall<"GET /api/settings">("/api/settings", { failed: "Couldn't load the settings", signal }), (data) => fill(data));
  let numbers = $state<Record<NumberName, number | null>>({ third_copy_min_age_days: null, third_copy_per_run: null, import_stall_minutes: null, pixel_folder_cap_gb: null });
  let errors = $state<Record<Part, string>>({ removal: "", alerts: "", imports: "", pixels: "", assistants: "" });
  let saved = $state<Part | null>(null);
  let busy = $state(false);
  let confirming = $state(false);

  onMount(() => {
    void loader.load();
    return () => loader.stop();
  });

  function fill(data: SettingsView): void {
    numbers = {
      third_copy_min_age_days: data.third_copy_min_age_days.value,
      third_copy_per_run: data.third_copy_per_run.value,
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
    {@const on = view.third_copy_removal.on}
    <section class="card flex flex-col gap-4" aria-label="Third copies">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <h2 class="text-md font-semibold">Third copies</h2>
        <Chip tone={on ? "warn" : "neutral"} label={on ? "Removal on" : "Removal off"} />
      </div>
      <p>{on ? removalSentence(view) : REMOVAL_OFF}</p>
      <p class="text-sm text-ink-muted">To see which files would go, run <code>{DRY_RUN}</code>. It deletes nothing.</p>
      <div>
        {#if on}
          <button type="button" class="btn" disabled={busy} onclick={() => void save("removal", { third_copy_removal: false })}>Turn removal off</button>
        {:else}
          <button type="button" class="btn" disabled={busy} onclick={() => (confirming = true)}>Turn removal on…</button>
        {/if}
      </div>
      <form class="flex flex-col gap-4 border-t border-raised pt-4" onsubmit={(event) => saveNumbers(event, "removal", view, ["third_copy_min_age_days", "third_copy_per_run"])}>
        {@render numberField("third_copy_min_age_days", view)}
        {@render numberField("third_copy_per_run", view)}
        <div class="flex flex-wrap items-center gap-3">
          <button type="submit" class="btn" disabled={busy}>Save limits</button>
          {@render savedNote("removal")}
        </div>
      </form>
      <FormError message={errors.removal} />
    </section>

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

    <Confirm
      bind:open={confirming}
      title="Turn on third-copy removal?"
      message={removalSentence(view)}
      more={[REMOVAL_KEPT, REMOVAL_DRY_RUN]}
      confirm="Turn removal on"
      run={() => send({ third_copy_removal: true })}
      done={() => {
        confirming = false;
        saved = "removal";
      }}
    />

    <AssistantsSection
      acting={{ on: view.assistants_act.on, busy, saved: saved === "assistants", error: errors.assistants, turn: (on) => void save("assistants", { assistants_act: on }) }}
    />
  {/if}
</div>
