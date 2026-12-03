<script lang="ts">
  import { onMount } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import type { TransferCamera, TransferCameraMoves, TransferCameras, TransferList, TransferPhotos } from "$lib/api-types";
  import { act, actGet } from "$lib/act";
  import { ApiError } from "$lib/api";
  import { apiCall } from "$lib/contract";
  import { ago, nowSeconds } from "$lib/format";
  import { Loader, type Loaded } from "$lib/loader.svelte";
  import {
    ESTIMATE_NOTE, HIDE_HELP, HOW_IT_GOES, INTRO, KEY_NOTHING_MOVED, KEY_TITLE, NOT_CARRIED, PHOTOS_ONLY, PREVIEW_NOTE, RECENT, TRASH_NOTE, UTC_DAYS, blockedReason, confirmSentence, confirmTitle,
    countLabel, hidNotice, hiddenLink, moveLabel, moveStatus, photoCount, previewSentence, rangeText, recentLine, spanLabel, summarySentence, thumbUrl, unfinishedLine,
  } from "$lib/transfer";
  import CameraMove from "../components/CameraMove.svelte";
  import Confirm from "../components/Confirm.svelte";
  import LoadFailed from "../components/LoadFailed.svelte";
  import MoveProgress from "../components/MoveProgress.svelte";

  let chosen = $state<string | null>(null);
  let from = $state("");
  let to = $state("");
  let recipient = $state("");
  let preparing = $state<number | null>(null);
  let hiddenOpen = $state(false);
  let undo = $state<{ id: string; label: string } | null>(null);
  let hideFailed = $state<string | null>(null);
  let pending = $state.raw<{ id: string; hide: boolean; row: TransferCamera | undefined }[]>([]);
  const rows = new SvelteMap<string, TransferCamera>();
  const sending = new SvelteMap<string, Promise<boolean>>();
  let grid = $state.raw<Loaded<TransferPhotos>>({ kind: "loading" });
  let generation = 0;
  let watching = $state<number | null>(null);
  let confirming = $state(false);
  let blocked = $state<string | null>(null);

  const confirmed: { id: string; hide: boolean; row: TransferCamera | undefined }[] = [];
  const loader = new Loader(async () => {
    const since = confirmed.length;
    const data = await apiCall<"GET /api/transfer/cameras">("/api/transfer/cameras", { failed: "Couldn't load the cameras" });
    return confirmed.slice(since).reduce(reapplied, data);
  }, () => rows.clear());
  const recent = new Loader<TransferList>(() => apiCall<"GET /api/transfer/transfers">("/api/transfer/transfers", { failed: "Couldn't load the recent moves" }));

  const unfinished = new Loader<TransferCameraMoves>(() => apiCall<"GET /api/transfer/moves">("/api/transfer/moves", { failed: "Couldn't load the moves still being prepared" }));

  onMount(() => {
    void unfinished.load();
    void loader.load();
    void recent.load();
  });

  async function startMove(): Promise<void> {
    const camera = chosen;
    if (camera === null) return;
    blocked = null;
    try {
      const made = await apiCall<"POST /api/transfer/cameras/{camera}/move">(`/api/transfer/cameras/${camera}/move`, {
        method: "POST",
        body: { recipient: Number(recipient), since: from, until: to },
        failed: "Couldn't start the move",
      });
      preparing = made.id;
    } catch (error) {
      if (error instanceof ApiError && error.data.code === "not_admin") blocked = error.message;
      else throw error;
    }
  }

  function listed(a: { id: string; label: string; count: number }, b: { id: string; label: string; count: number }): number {
    const first = a.label.toLowerCase();
    const second = b.label.toLowerCase();
    if (a.count !== b.count) return b.count - a.count;
    if (first !== second) return first < second ? -1 : 1;
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  }

  function turned(data: TransferCameras, id: string, hide: boolean, row: TransferCamera | undefined): TransferCameras {
    if (hide ? data.hidden.some((tucked) => tucked.id === id) : data.cameras.some((camera) => camera.id === id)) return data;
    const card = row ?? data.cameras.find((camera) => camera.id === id);
    const tucked = data.hidden.find((found) => found.id === id) ?? (card === undefined ? undefined : { id, label: card.label, count: card.count });
    const cameras = data.cameras.filter((camera) => camera.id !== id);
    const hidden = data.hidden.filter((found) => found.id !== id);
    if (hide && tucked !== undefined) hidden.push(tucked);
    if (!hide && card !== undefined) cameras.push(card);
    return { ...data, cameras: cameras.sort(listed), hidden: hidden.sort(listed) };
  }

  function reapplied(data: TransferCameras, change: { id: string; hide: boolean; row: TransferCamera | undefined }): TransferCameras {
    const listed = data.cameras.some((camera) => camera.id === change.id) || data.hidden.some((tucked) => tucked.id === change.id);
    return listed ? turned(data, change.id, change.hide, change.hide ? undefined : change.row) : data;
  }

  function arranged(data: TransferCameras): TransferCameras {
    return pending.reduce((shown, choice) => turned(shown, choice.id, choice.hide, choice.row), data);
  }

  function hiddenNow(id: string): boolean {
    return loader.current.kind === "ready" && arranged(loader.current.data).hidden.some((tucked) => tucked.id === id);
  }

  async function setHidden(id: string, label: string, hide: boolean): Promise<void> {
    hideFailed = null;
    const undoBefore = undo;
    const shownNow = loader.current.kind === "ready" ? arranged(loader.current.data).cameras.find((camera) => camera.id === id) : undefined;
    const choice = { id, hide, row: shownNow ?? rows.get(id) ?? pending.findLast((earlier) => earlier.id === id && earlier.row !== undefined)?.row };
    pending = [...pending, choice];
    undo = hide ? { id, label } : null;
    const shown = undo;
    const previous = sending.get(id) ?? Promise.resolve(true);
    const request = previous.then(() =>
      act(
        async () => {
          if (hide) await apiCall<"POST /api/transfer/cameras/{camera}/hide">(`/api/transfer/cameras/${id}/hide`, { method: "POST", failed: "Couldn't hide the camera" });
          else await apiCall<"POST /api/transfer/cameras/{camera}/show">(`/api/transfer/cameras/${id}/show`, { method: "POST", failed: "Couldn't show the camera" });
        },
        { onError: (message) => (hideFailed = message) },
      ),
    );
    sending.set(id, request);
    const done = await request;
    if (sending.get(id) === request) sending.delete(id);
    pending = pending.filter((earlier) => earlier !== choice);
    if (!done) {
      if (undo === shown) undo = undoBefore;
      if (undo?.id === id && !hiddenNow(id)) undo = null;
      return;
    }
    confirmed.push(choice);
    if (loader.current.kind === "ready") loader.current = { kind: "ready", data: turned(loader.current.data, id, hide, choice.row) };
    if (hide && choice.row !== undefined) rows.set(id, choice.row);
    if (!hide && choice.row === undefined) void loader.load(true);
  }

  function leave(): void {
    watching = null;
    preparing = null;
    chosen = null;
    generation++;
    void loader.load(true);
    void recent.load(true);
    void unfinished.load(true);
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
    grid = data === null ? { kind: "error", message } : { kind: "ready", data };
  }

  async function open(id: string): Promise<void> {
    chosen = id;
    blocked = null;
    from = "";
    to = "";
    recipient = "";
    await loadGrid();
  }

  function back(): void {
    chosen = null;
    generation++;
  }
</script>

<div class="flex flex-col gap-6 max-md:[&_.btn]:min-h-[44px] max-md:[&_.input]:min-h-[44px]">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Move photos</h1>
    <p class="text-ink-muted">{INTRO}</p>
  </div>

  {#snippet dateInputs()}
    <div class="flex flex-col gap-3 md:flex-row md:items-end">
      <div class="flex flex-col gap-1 md:w-48">
        <label class="label" for="transfer-from">From</label>
        <input id="transfer-from" type="date" class="input" bind:value={from} onchange={() => loadGrid()} />
      </div>
      <div class="flex flex-col gap-1 md:w-48">
        <label class="label" for="transfer-to">To</label>
        <input id="transfer-to" type="date" class="input" bind:value={to} onchange={() => loadGrid()} />
      </div>
    </div>
  {/snippet}

  {#snippet recentMoves()}
  {#if recent.current.kind === "error"}
    <section class="flex flex-col gap-3" aria-label="Recent moves">
      <h2 class="label">{RECENT}</h2>
      <LoadFailed message={recent.current.message} retry={() => recent.load()} />
    </section>
  {:else if (recent.current.kind === "ready" && recent.current.data.transfers.length > 0) || (unfinished.current.kind === "ready" && unfinished.current.data.moves.length > 0)}
    <section class="flex flex-col gap-3" aria-label="Recent moves">
      <h2 class="label">{RECENT}</h2>
      <ul class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
        {#if unfinished.current.kind === "ready"}
          {#each unfinished.current.data.moves as pending (`camera-${pending.id}`)}
            <li>
              <button type="button" class="card h-full w-full cursor-pointer text-left hover:bg-raised md:p-5" onclick={() => (preparing = pending.id)}>
                <span class="text-md font-semibold">{unfinishedLine(pending)}</span>
                <span class="text-sm text-ink-muted">{moveStatus(pending)}</span>
              </button>
            </li>
          {/each}
        {/if}
        {#if recent.current.kind === "ready"}
          {@const listed = new Set(unfinished.current.kind === "ready" ? unfinished.current.data.moves.map((pending) => pending.transfer) : [])}
          {#each recent.current.data.transfers.filter((move) => !listed.has(move.id)) as move (move.id)}
            <li>
              <button type="button" class="card h-full w-full cursor-pointer text-left hover:bg-raised md:p-5" onclick={() => (watching = move.id)}>
                <span class="text-md font-semibold">{recentLine(move)}</span>
                <span class="text-sm text-ink-muted">{ago(move.started, nowSeconds())}, {move.counts.trashed} of {move.counts.total} moved{move.counts.refused > 0 ? `, ${move.counts.refused} failed` : ""}</span>
              </button>
            </li>
          {/each}
        {/if}
      </ul>
    </section>
  {/if}
  {#if unfinished.current.kind === "error"}
    <section class="flex flex-col gap-3" aria-label="Moves being prepared">
      <LoadFailed message={unfinished.current.message} retry={() => unfinished.load()} />
    </section>
  {/if}
  {/snippet}

  {#if preparing !== null}
    {#key preparing}<CameraMove id={preparing} back={leave} />{/key}
  {:else if watching !== null}
    {#key watching}<MoveProgress id={watching} back={leave} />{/key}
  {:else if loader.current.kind === "loading"}
    <p role="status" class="text-ink-muted">Loading...</p>
  {:else if loader.current.kind === "error"}
    <LoadFailed message={loader.current.message} retry={() => loader.load()} />
    {#if chosen === null}{@render recentMoves()}{/if}
  {:else}
    {@const data = arranged(loader.current.data)}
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
              <li class="flex flex-col gap-2">
                <button type="button" class="card h-full w-full cursor-pointer text-left hover:bg-raised md:p-5" onclick={() => open(camera.id)}>
                  <span class="flex items-baseline justify-between gap-3">
                    <span class="text-md font-semibold">{camera.label}</span>
                    <span class="text-ink-muted tabular-nums">{countLabel(camera.count, camera.estimate)}</span>
                  </span>
                  {#if camera.first !== ""}<span class="text-sm text-ink-muted">{spanLabel(camera.first, camera.last)}</span>{/if}
                  {#if camera.approximate}<span class="text-sm text-ink-muted">{UTC_DAYS}</span>{/if}
                  <span class="grid grid-cols-3 gap-2" aria-hidden="true">
                    {#each camera.samples as sample (sample)}
                      <img class="aspect-[4/3] w-full rounded-sm border border-line bg-raised object-cover" src={thumbUrl(sample)} alt="" loading="lazy" />
                    {/each}
                  </span>
                </button>
                <button type="button" class="btn self-start" aria-label="Hide {camera.label}" onclick={() => setHidden(camera.id, camera.label, true)}>Hide</button>
              </li>
            {/each}
          </ul>
          <p class="text-sm text-ink-muted">{PHOTOS_ONLY}</p>
        {/if}
        {#if hideFailed !== null}<p role="alert" class="text-sm text-warn">{hideFailed}</p>{/if}
        {#if undo !== null}
          {@const hid = undo}
          <p role="status" class="flex flex-wrap items-center gap-3 text-sm">
            <span>{hidNotice(hid.label)}</span>
            <button type="button" class="btn" onclick={() => setHidden(hid.id, hid.label, false)}>Undo</button>
          </p>
        {/if}
        {#if data.hidden.length > 0}
          <div class="flex flex-col gap-3">
            <button type="button" class="btn self-start" aria-expanded={hiddenOpen} onclick={() => (hiddenOpen = !hiddenOpen)}>{hiddenLink(data.hidden.length)}</button>
            {#if hiddenOpen}
              <section class="card md:p-5" aria-label="Hidden cameras">
                <p class="text-sm text-ink-muted">{HIDE_HELP}</p>
                <ul class="flex flex-col gap-2">
                  {#each data.hidden as tucked (tucked.id)}
                    <li class="flex flex-wrap items-center justify-between gap-3">
                      <span>{tucked.label} <span class="text-ink-muted tabular-nums">{photoCount(tucked.count)}</span></span>
                      <button type="button" class="btn" aria-label="Show {tucked.label}" onclick={() => setHidden(tucked.id, tucked.label, false)}>Show</button>
                    </li>
                  {/each}
                </ul>
              </section>
            {/if}
          </div>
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
        <section class="card md:p-5" aria-label="Review photos">
          {@render dateInputs()}
          <LoadFailed message={grid.message} retry={() => loadGrid()} />
        </section>
      {:else}
        {@const found = grid.data}
        {@const person = found.recipients.find((other) => String(other.id) === recipient)?.name ?? null}
        {@const reason = blockedReason(found.total, person)}
        {@const range = rangeText(from, to)}
        <section class="card md:p-5" aria-label="Review photos">
          <div class="flex flex-col gap-1">
            <h2 class="text-md font-semibold">{found.camera.label}</h2>
            <p class="text-sm text-ink-muted">{countLabel(found.camera.count, found.camera.estimate)}{found.camera.first === "" ? "" : `, ${spanLabel(found.camera.first, found.camera.last)}`}</p>
            {#if found.camera.approximate}<p class="text-sm text-ink-muted">{UTC_DAYS}</p>{/if}
          </div>
          {@render dateInputs()}
          {#if found.total === 0}
            <p class="text-ink-muted">No photos from this camera fall in those dates.</p>
          {:else if found.photos.length === 0}
            <p role="status" class="text-sm text-ink-muted">{previewSentence(0, found.total)}</p>
            <p class="text-sm text-ink-muted">{PREVIEW_NOTE}</p>
          {:else}
            <p role="status" class="text-sm text-ink-muted">{previewSentence(found.photos.length, found.total, found.camera.estimate)}</p>
            <p class="text-sm text-ink-muted">{PREVIEW_NOTE}</p>
            {#if found.camera.estimate}<p class="text-sm text-ink-muted">{ESTIMATE_NOTE}</p>{/if}
            <ul class="grid grid-cols-2 gap-2.5 min-[480px]:grid-cols-3 md:grid-cols-5 xl:grid-cols-6" aria-label="Photos">
              {#each found.photos as photo (photo.id)}
                <li class="flex flex-col gap-1">
                  <span class="relative block aspect-[4/3] overflow-hidden rounded-md border border-line bg-raised">
                    <img class="absolute inset-0 size-full object-cover" src={thumbUrl(photo.id)} alt="" loading="lazy" />
                  </span>
                  <span class="truncate font-mono text-xs text-ink-muted">{photo.name}</span>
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
          <p>{summarySentence(found.total, person, found.camera.label, range)}</p>
          <p class="text-sm text-ink-muted">{NOT_CARRIED}</p>
          <div class="flex flex-col gap-2 md:flex-row md:items-center md:gap-4">
            <button type="button" class="btn btn-primary" disabled={reason !== null} aria-describedby="transfer-blocked" onclick={() => (confirming = true)}>{moveLabel(found.total)}</button>
            {#if reason !== null}<p id="transfer-blocked" class="text-sm text-ink-muted">{reason}</p>{/if}
          </div>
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
            title={confirmTitle(found.total, person)}
            message={confirmSentence(found.total, person, found.camera.label, range)}
            more={[NOT_CARRIED, HOW_IT_GOES, TRASH_NOTE]}
            confirm={moveLabel(found.total)}
            run={() => startMove()}
            done={() => (confirming = false)}
          />
        {/if}
      {/if}
    {/if}
  {/if}
</div>
