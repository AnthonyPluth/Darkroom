<script lang="ts">
  import type { Snippet } from "svelte";

  let { title, sub = null, children }: { title: string; sub?: string | null; children?: Snippet } = $props();
</script>

<header class="dr-band">
  <h1>{title}</h1>
  {#if sub}<p class="dr-sub">{sub}</p>{/if}
  {@render children?.()}
</header>
