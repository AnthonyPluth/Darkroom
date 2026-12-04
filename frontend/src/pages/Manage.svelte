<script lang="ts">
  import { followLink, SETUP_PAGES } from "$lib/nav.svelte";
</script>

<div class="flex flex-col gap-6">
  <div class="flex flex-col gap-1">
    <h1 class="text-xl font-bold tracking-tight">Setup</h1>
    <p class="text-ink-muted">Pages for setting Darkroom up and changing how it runs. Status links straight to any of them when one needs you.</p>
  </div>

  <div class="card">
    <nav aria-label="Setup pages" class="flex flex-col">
      {#each SETUP_PAGES as item (item.path)}
        <a
          href={item.path}
          class="grid min-h-14 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 border-t border-raised py-3.5 first:border-t-0 first:pt-0"
          onclick={(event) => followLink(event, item.path)}
        >
          <b class="font-semibold">{item.label}</b>
          <span class="row-span-2 text-ink-muted" aria-hidden="true">›</span>
          <span class="text-sm text-ink-muted">{item.intro}</span>
        </a>
      {/each}
    </nav>
  </div>
</div>
