<script lang="ts">
  import { Popover } from "bits-ui";
  import type { Me } from "$lib/api-types";
  import { exceptionDetailOf, followLink, MANAGE_PATH, navCurrent, pageFor, PAGES, router, underSetup } from "$lib/nav.svelte";
  import { notePending, pending } from "$lib/pending.svelte";
  import { displayName } from "$lib/session.svelte";
  import ImmichCheck from "./pages/ImmichCheck.svelte";
  import Imports from "./pages/Imports.svelte";
  import Logs from "./pages/Logs.svelte";
  import Manage from "./pages/Manage.svelte";
  import Browser from "./pages/Browser.svelte";
  import ExceptionDetail from "./pages/ExceptionDetail.svelte";
  import Exceptions from "./pages/Exceptions.svelte";
  import Exports from "./pages/Exports.svelte";
  import People from "./pages/People.svelte";
  import Placeholder from "./pages/Placeholder.svelte";
  import Settings from "./pages/Settings.svelte";
  import Status from "./pages/Status.svelte";
  import Transfer from "./pages/Transfer.svelte";

  let { me }: { me: Me } = $props();
  const page = $derived(pageFor(router.path));
  const current = $derived(navCurrent(page));
  const backToSetup = $derived(underSetup(page) && new URLSearchParams(router.search).get("from") !== "setup");

  $effect(() => {
    void router.path;
    void notePending();
  });
</script>

{#snippet signOut()}
  <form method="post" action="/auth/logout">
    <button type="submit" class="btn w-full">Sign out</button>
  </form>
{/snippet}

{#snippet account(trigger: string, align: "start" | "end", side: "top" | "bottom")}
  <Popover.Root>
    <Popover.Trigger class={trigger} aria-label="Account: {displayName(me)}" data-testid={side === "top" ? "signed-in-as" : undefined}>{displayName(me)}</Popover.Trigger>
    <Popover.Portal>
      <Popover.Content {align} {side} sideOffset={8} class="z-50 flex w-64 flex-col gap-3 rounded-lg border border-line bg-surface p-4 text-sm">
        <p class="text-ink-muted">Signed in as<br /><b class="break-words text-ink">{displayName(me)}</b></p>
        {@render signOut()}
      </Popover.Content>
    </Popover.Portal>
  </Popover.Root>
{/snippet}

{#snippet badge()}
  {#if pending.count > 0}<span class="ml-1 rounded-[9px] bg-hold px-1.5 text-xs leading-[18px] font-bold text-bg tabular-nums" aria-label="{pending.count} waiting">{pending.count}</span>{/if}
{/snippet}

<div class="min-h-dvh min-[900px]:flex">
  <aside class="hidden w-55 flex-none border-r-[1.5px] border-line bg-card min-[900px]:block">
    <div class="sticky top-0 flex h-dvh flex-col gap-1 px-3.5 py-5.5">
      <a href="/" class="flex min-h-[44px] items-center px-2.5 pb-2 text-lg font-extrabold" onclick={(event) => followLink(event, "/")}>Darkroom</a>
      <nav aria-label="Main">
        <ul class="flex flex-col gap-1">
          {#each PAGES as item (item.path)}
            <li>
              <a
                href={item.path}
                aria-current={current === item.path ? "page" : undefined}
                class="flex min-h-[44px] items-center rounded-[10px] px-2.5 text-[15px] font-semibold text-muted hover:bg-raised hover:text-ink aria-[current=page]:bg-brand aria-[current=page]:text-on-brand"
                onclick={(event) => followLink(event, item.path)}
              >{item.label}{#if item.path === "/exceptions"}{@render badge()}{/if}</a>
            </li>
          {/each}
        </ul>
      </nav>
      <div class="mt-auto">
        {@render account("flex min-h-[44px] w-full items-center rounded-[10px] px-2.5 text-left text-[15px] font-semibold text-muted hover:bg-raised hover:text-ink", "start", "top")}
      </div>
    </div>
  </aside>

  <div class="flex min-w-0 flex-1 flex-col">
    <header class="flex items-center justify-between gap-3 bg-brand px-4.5 pt-1.5 text-on-brand min-[900px]:hidden">
      <a href="/" class="flex min-h-[44px] items-center text-[15px] font-bold" onclick={(event) => followLink(event, "/")}>Darkroom</a>
      {@render account("flex min-h-[44px] min-w-[44px] max-w-[60%] items-center justify-end truncate font-medium opacity-90", "end", "bottom")}
    </header>

    <main class="min-w-0 flex-1 pb-18 min-[900px]:pb-0">
      {#if page?.path === "/"}
        <Status />
      {:else if page?.path === "/exceptions" && exceptionDetailOf(router.path) === null}
        <Exceptions />
      {:else}
        <div class="px-4 pt-5 pb-6 md:px-10 md:py-8">
          {#if backToSetup}
            <a class="mb-6 flex min-h-[44px] w-fit items-center font-semibold" href={MANAGE_PATH} onclick={(event) => followLink(event, MANAGE_PATH)}>← Setup</a>
          {/if}
          {#if page?.path === "/people"}
            <People />
          {:else if page?.path === "/imports"}
            <Imports />
          {:else if page?.path === "/exceptions"}
            <ExceptionDetail />
          {:else if page?.path === "/exports"}
            <Exports />
          {:else if page?.path === "/browser"}
            <Browser />
          {:else if page?.path === "/transfer"}
            <Transfer />
          {:else if page?.path === "/immich-check"}
            <ImmichCheck />
          {:else if page?.path === "/settings"}
            <Settings />
          {:else if page?.path === "/logs"}
            <Logs />
          {:else if page?.path === MANAGE_PATH}
            <Manage />
          {:else if page}
            <Placeholder title={page.label} />
          {:else}
            <Placeholder title="Page not found" note="There is no page at this address." />
          {/if}
        </div>
      {/if}
    </main>

    <nav aria-label="Main tabs" class="fixed inset-x-0 bottom-0 z-30 border-t-[1.5px] border-line bg-card min-[900px]:hidden">
      <ul class="grid grid-cols-4">
        {#each PAGES as item (item.path)}
          <li>
            <a
              href={item.path}
              aria-current={current === item.path ? "page" : undefined}
              class="flex min-h-[50px] items-center justify-center px-1 pt-[13px] pb-[15px] text-center text-[13px] leading-tight font-semibold text-muted aria-[current=page]:font-extrabold aria-[current=page]:text-route aria-[current=page]:shadow-[inset_0_3px_0_var(--color-route)] focus-visible:-outline-offset-3"
              onclick={(event) => followLink(event, item.path)}
            >{item.label}{#if item.path === "/exceptions"}{@render badge()}{/if}</a>
          </li>
        {/each}
      </ul>
    </nav>
  </div>
</div>
