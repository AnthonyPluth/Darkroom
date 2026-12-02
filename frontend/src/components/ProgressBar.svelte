<script lang="ts">
  import type { Progress } from "$lib/progress";

  let { progress, name }: { progress: Progress; name: string } = $props();
</script>

<div class="flex flex-col gap-1.5">
  <div class="flex flex-col gap-0.5 md:flex-row md:items-baseline md:justify-between md:gap-3">
    <span class="font-semibold">{progress.title}</span>
    {#if progress.detail !== null}<span class="text-ink-muted tabular-nums">{progress.detail}</span>{/if}
  </div>
  <div
    class="h-2.5 w-full overflow-hidden rounded-full bg-raised"
    role="progressbar"
    aria-label={name}
    aria-valuemin="0"
    aria-valuemax="100"
    aria-valuenow={progress.percent ?? undefined}
    aria-valuetext={progress.detail === null ? progress.title : `${progress.title}, ${progress.detail}`}
  >
    {#if progress.percent !== null}<b class="block h-full bg-ink" style="width: {progress.percent}%"></b>{/if}
  </div>
</div>
