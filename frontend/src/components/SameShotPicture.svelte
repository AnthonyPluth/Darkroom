<script lang="ts">
  import { NO_PREVIEW } from "$lib/sameShot";

  let { src, label, eager = false }: { src: string; label: string; eager?: boolean } = $props();
  let failed = $state(false);
</script>

<div class="relative aspect-[4/3] w-full overflow-hidden rounded-md border border-line bg-raised">
  {#if failed}
    <p class="absolute inset-0 flex items-center justify-center p-2 text-center text-sm text-ink-muted">{NO_PREVIEW}</p>
  {:else}
    <img class="absolute inset-0 size-full object-cover" {src} alt={label} loading={eager ? "eager" : "lazy"} onerror={() => (failed = true)} />
  {/if}
</div>
