<script lang="ts">
  import { onMount } from "svelte";
  import type { TransferList, TransferPhotos } from "$lib/api-types";
  import { actGet } from "$lib/act";
  import { ApiError } from "$lib/api";
  import { apiCall } from "$lib/contract";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader, type Loaded } from "$lib/loader.svelte";
  import {
    HOW_IT_GOES, INTRO, KEY_NOTHING_MOVED, KEY_TITLE, NOTHING_NEW, NOT_CARRIED, PARTIAL, PHOTOS_ONLY, RECENT, TRASH_NOTE, UTC_DAYS, blockedReason, confirmSentence,
    confirmTitle, photoCount, recentLine, selectedIds, selectedSentence, spanLabel, summarySentence, thumbUrl, toggled,
  } from "$lib/transfer";
  import Confirm from "../components/Confirm.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import MoveProgress from "../components/MoveProgress.svelte";

  let chosen = $state<string | null>(null);
  let from = $state("");
  let to = $state("");
  let recipient = $state("");
  let unticked = $state.raw<ReadonlySet<string>>(new Set());
  let grid = $state.raw<Loaded<TransferPhotos>>({ kind: "loading" });
  let generation = 0;
  let watching = $state<number | null>(null);
  let confirming = $state(false);
  let blocked = $state<string | null>(null);
  let notice = $state<string | null>(null);

  const loader = new Loader(() => apiCall<"GET /api/transfer/cameras">("/api/transfer/cameras", { failed: "Couldn't load the cameras" }));
  const recent = new Loader<TransferList>(() => apiCall<"GET /api/transfer/transfers">("/api/transfer/transfers", { failed: "Couldn't load the recent moves" }));

  onMount(() => {
    void loader.load();
    void recent.load();
  });

  async function startMove(ids: string[]): Promise<void> {
    blocked = null;
    notice = null;
    try {
      const made = await apiCall<"POST /api/transfer/transfers">("/api/transfer/transfers", {
        method: "POST",
        body: { recipient: Number(recipient), photos: ids },
        failed: "Couldn't start the move",
      });
      if (made.transfer === null) notice = NOTHING_NEW;
      else watching = made.transfer.id;
    } catch (error) {
      if (error instanceof ApiError && error.data.code === "not_admin") blocked = error.message;
      else throw error;
    }
  }

  function leave(): void {
    watching = null;
    chosen = null;
    generation++;
    void loader.load(true);
    void recent.load(true);
  }

  async function loadGrid(): Promise<void> {
    const camera = chosen;
    if (camera === null) return;
    const mine = ++generation;
    grid = { kind: "loading" };
    const query = [from === "" ? "" : `from=${from}`, to === "" ? "" : `to=${to}`].filter((part) => part !== "").join("&");
    const base = `/api/transfer/cameras/${camera}/photos` as const;
    const address = query === "" ? base : (`${base}?${query}` as const);
    let message = "";
    const data = await actGet(() => apiCall<"GET /api/transfer/cameras/{camera}/photos">(address, { failed: "Couldn't load the photos" }), { onError: (m) => (message = m) });
    if (mine !== generation) return;
    unticked = new Set();
    grid = data === null ? { kind: "error", message } : { kind: "ready", data };
  }

  async function open(id: string): Promise<void> {
    chosen = id;
    blocked = null;
    notice = null;
    from = "";
    to = "";
    recipient = "";
    await loadGrid();
  }

  function back(): void {
    chosen = null;
    generation++;
  }

  function tick(all: boolean, ids: readonly string[]): void {
    unticked = all ? new Set() : new Set(ids);
  }
</script>

<div class="flex flex-col gap-6 max-md:[&_.btn]:min-h-[44px] max-md:[&_.input]:min-h-[44px]">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Move photos</h1>
    <p class="text-ink-muted">{INTRO}</p>
  </div>

  {#snippet recentMoves()}
  {#if recent.current.kind === "error"}
    <section class="flex flex-col gap-3" aria-label="Recent moves">
      <h2 class="label">{RECENT}</h2>
      <LoadFailed message={recent.current.message} retry={() => recent.load()} />
    </section>
  {:else if recent.current.kind === "ready" && recent.current.data.transfers.length > 0}
    <section class="flex flex-col gap-3" aria-label="Recent moves">
      <h2 class="label">{RECENT}</h2>
      <ul class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
        {#each recent.current.data.transfers as move (move.id)}
          <li>
            <button type="button" class="card h-full w-full cursor-pointer text-left hover:bg-raised md:p-5" onclick={() => (watching = move.id)}>
              <span class="text-md font-semibold">{recentLine(move)}</span>
              <span class="text-sm text-ink-muted">{ago(move.started, nowSeconds())}, {move.counts.trashed} of {move.counts.total} moved{move.counts.refused > 0 ? `, ${move.counts.refused} failed` : ""}</span>
            </button>
          </li>
        {/each}
      </ul>
    </section>
  {/if}
  {/snippet}

  {#if watching !== null}
    {#key watching}<MoveProgress id={watching} back={leave} />{/key}
  {:else if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
    {#if chosen === null}{@render recentMoves()}{/if}
  {:else}
    {@const data = loader.current.data}
    {#if !data.ready}
      <section class="card md:p-5" aria-label="Not ready">
        <h2 class="text-md font-semibold">Not ready yet</h2>
        <p role="status">{data.reason}</p>
      </section>
      {@render recentMoves()}
    {:else if chosen === null}
      <section class="flex flex-col gap-3" aria-label="Cameras">
        <h2 class="label">Cameras in your library</h2>
        {#if data.cameras.length === 0}
          <p class="text-ink-muted">No photos were found in your Immich library.</p>
        {:else}
          <ul class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            {#each data.cameras as camera (camera.id)}
              <li>
                <button type="button" class="card h-full w-full cursor-pointer text-left hover:bg-raised md:p-5" onclick={() => open(camera.id)}>
                  <span class="flex items-baseline justify-between gap-3">
                    <span class="text-md font-semibold">{camera.label}</span>
                    <span class="text-ink-muted tabular-nums">{photoCount(camera.count)}</span>
                  </span>
                  <span class="text-sm text-ink-muted">{spanLabel(camera.first, camera.last)}</span>
                  {#if camera.approximate}<span class="text-sm text-ink-muted">{UTC_DAYS}</span>{/if}
                  <span class="grid grid-cols-3 gap-2" aria-hidden="true">
                    {#each camera.samples as sample (sample)}
                      <img class="aspect-[4/3] w-full rounded-sm border border-line bg-raised object-cover" src={thumbUrl(sample)} alt="" loading="lazy" />
                    {/each}
                  </span>
                </button>
              </li>
            {/each}
          </ul>
          <p class="text-sm text-ink-muted">{PHOTOS_ONLY}</p>
          {#if !data.complete}<p class="text-sm text-warn">{PARTIAL}</p>{/if}
        {/if}
      </section>
      {@render recentMoves()}
    {:else}
      <div>
        <button type="button" class="btn" onclick={back}>All cameras</button>
      </div>
      {#if grid.kind === "loading"}
        <p role="status" class="text-ink-muted">Loading...</p>
      {:else if grid.kind === "error"}
        <LoadFailed message={grid.message} retry={() => loadGrid()} />
      {:else}
        {@const found = grid.data}
        {@const ids = found.photos.map((photo) => photo.id)}
        {@const picked = selectedIds(ids, unticked)}
        {@const person = found.recipients.find((other) => String(other.id) === recipient)?.name ?? null}
        {@const reason = blockedReason(picked.length, person)}
        <section class="card md:p-5" aria-label="Review photos">
          <div class="flex flex-col gap-1">
            <h2 class="text-md font-semibold">{found.camera.label}</h2>
            <p class="text-sm text-ink-muted">{photoCount(found.camera.count)}, {spanLabel(found.camera.first, found.camera.last)}</p>
            {#if found.camera.approximate}<p class="text-sm text-ink-muted">{UTC_DAYS}</p>{/if}
            {#if !found.complete}<p class="text-sm text-warn">{PARTIAL}</p>{/if}
          </div>
          <div class="flex flex-col gap-3 md:flex-row md:items-end">
            <div class="flex flex-col gap-1 md:w-48">
              <label class="label" for="transfer-from">From</label>
              <input id="transfer-from" type="date" class="input" bind:value={from} onchange={() => loadGrid()} />
            </div>
            <div class="flex flex-col gap-1 md:w-48">
              <label class="label" for="transfer-to">To</label>
              <input id="transfer-to" type="date" class="input" bind:value={to} onchange={() => loadGrid()} />
            </div>
            <div class="flex items-center gap-2 md:ml-auto">
              <button type="button" class="btn" onclick={() => tick(true, ids)}>Tick all</button>
              <button type="button" class="btn" onclick={() => tick(false, ids)}>Untick all</button>
            </div>
          </div>
          {#if found.photos.length === 0}
            <p class="text-ink-muted">No photos from this camera fall in those dates.</p>
          {:else}
            <p role="status" class="text-sm text-ink-muted">{selectedSentence(picked.length, found.total)}</p>
            <ul class="grid grid-cols-2 gap-2.5 min-[480px]:grid-cols-3 md:grid-cols-5 xl:grid-cols-6" aria-label="Photos">
              {#each found.photos as photo (photo.id)}
                {@const on = !unticked.has(photo.id)}
                <li>
                  <label class="flex cursor-pointer flex-col gap-1">
                    <span class="relative block aspect-[4/3] overflow-hidden rounded-md border border-line bg-raised {on ? '' : 'opacity-40'}">
                      <img class="absolute inset-0 size-full object-cover" src={thumbUrl(photo.id)} alt="" loading="lazy" />
                      <input
                        type="checkbox"
                        class="absolute top-1.5 left-1.5 size-6 accent-[var(--color-accent)]"
                        checked={on}
                        onchange={() => (unticked = toggled(unticked, photo.id))}
                      />
                    </span>
                    <span class="truncate font-mono text-xs text-ink-muted">{photo.name}</span>
                  </label>
                </li>
              {/each}
            </ul>
          {/if}
        </section>

        <section class="card md:p-5" aria-label="Confirm">
          <h2 class="text-md font-semibold">Who receives them</h2>
          {#if found.recipients.length === 0}
            <p class="text-ink-muted">No one else has an Immich key saved yet, so there is no one to move photos to.</p>
          {:else}
            <div class="flex flex-col gap-1 md:max-w-sm">
              <label class="label" for="transfer-recipient">Receiving person</label>
              <select id="transfer-recipient" class="input" bind:value={recipient}>
                <option value="">Choose a person</option>
                {#each found.recipients as other (other.id)}
                  <option value={String(other.id)}>{other.name}</option>
                {/each}
              </select>
            </div>
          {/if}
          <p>{summarySentence(picked.length, person)}</p>
          <p class="text-sm text-ink-muted">{NOT_CARRIED}</p>
          <div class="flex flex-col gap-2 md:flex-row md:items-center md:gap-4">
            <button type="button" class="btn btn-primary" disabled={reason !== null} aria-describedby="transfer-blocked" onclick={() => (confirming = true)}>Move {photoCount(picked.length)}</button>
            {#if reason !== null}<p id="transfer-blocked" class="text-sm text-ink-muted">{reason}</p>{/if}
          </div>
          {#if notice !== null}<p role="status" class="text-sm text-warn">{notice}</p>{/if}
        </section>
        {#if blocked !== null}
          <section class="card md:p-5" aria-label="Key cannot move photos">
            <h2 class="text-md font-semibold">{KEY_TITLE}</h2>
            <p role="alert">{blocked}</p>
            <p class="text-sm text-ink-muted">{KEY_NOTHING_MOVED}</p>
          </section>
        {/if}
        {#if person !== null}
          <Confirm
            bind:open={confirming}
            primary
            title={confirmTitle(picked.length, person)}
            message={confirmSentence(picked.length, person)}
            more={[NOT_CARRIED, HOW_IT_GOES, TRASH_NOTE]}
            confirm="Move {photoCount(picked.length)}"
            run={() => startMove(picked)}
            done={() => (confirming = false)}
          />
        {/if}
      {/if}
    {/if}
  {/if}
</div>
