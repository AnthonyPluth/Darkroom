<script lang="ts">
  import { untrack } from "svelte";
  import { act } from "$lib/act";
  import type { AccountView, PersonView } from "$lib/api-types";
  import { apiCall } from "$lib/contract";
  import { passwordHint, passwordWarning } from "$lib/view";
  import Field from "../components/Field.svelte";
  import FormError from "./FormError.svelte";

  let { account, people, onsaved, oncancel, ondelete }: {
    account: AccountView | null;
    people: PersonView[];
    onsaved: () => void;
    oncancel: () => void;
    ondelete?: () => void;
  } = $props();

  const first = untrack(() => account);
  let email = $state(first?.email ?? "");
  let defaultPerson = $state(first?.default_person_id ?? untrack(() => people)[0]?.id ?? 0);
  let password = $state("");
  let removePassword = $state(false);
  const kept = first !== null && first.google_password !== "none";
  const warning = first ? passwordWarning(first.google_password) : null;
  const moving = $derived(kept && first !== null && email.trim().toLowerCase() !== first.email);
  let busy = $state(false);
  let error = $state("");

  async function submit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    error = "";
    const body = { email, default_person_id: defaultPerson, ...(password ? { google_password: password } : {}) };
    const patch = removePassword && !password ? { ...body, google_password: null } : body;
    const saved = await act(
      () =>
        first
          ? apiCall<"PATCH /api/accounts/{id}">(`/api/accounts/${first.id}`, { method: "PATCH", body: patch })
          : apiCall<"POST /api/accounts">("/api/accounts", { method: "POST", body }),
      { busy: (on) => (busy = on), onError: (message) => (error = message) },
    );
    if (saved) onsaved();
  }
</script>

<form class="flex flex-col gap-4" onsubmit={submit}>
  <Field label="Google account email">
    {#snippet children(field)}
      <input id={field.id} class="input" name="email" type="email" required maxlength="254" bind:value={email} />
    {/snippet}
  </Field>
  <Field label="Default person" hint="Google-only photos from this account go to this person.">
    {#snippet children(field)}
      <select id={field.id} aria-describedby={field.describedby} class="input" name="default_person_id" bind:value={defaultPerson}>
        {#each people as person (person.id)}
          <option value={person.id}>{person.name}</option>
        {/each}
      </select>
    {/snippet}
  </Field>
  <Field label="Google password" hint={passwordHint(first?.google_password ?? "none")}>
    {#snippet children(field)}
      {#if warning}<p class="text-warn">{warning}</p>{/if}
      {#if moving}<p class="text-warn">Changing the email removes the saved password.</p>{/if}
      <input id={field.id} aria-describedby={field.describedby} class="input" name="google_password" type="password" autocomplete="new-password" maxlength="200" bind:value={password} />
    {/snippet}
  </Field>
  {#if kept}
    <label class="flex items-center gap-2">
      <input type="checkbox" name="remove_google_password" class="size-5" disabled={password !== ""} bind:checked={removePassword} />
      <span>Remove the saved password</span>
    </label>
  {/if}
  <FormError message={error} />
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      {#if first && ondelete}
        <button type="button" class="btn btn-danger" onclick={ondelete}>Delete account</button>
      {/if}
    </div>
    <div class="flex gap-3">
      <button type="button" class="btn" onclick={oncancel}>Cancel</button>
      <button type="submit" class="btn btn-primary" disabled={busy}>{first ? "Save" : "Add account"}</button>
    </div>
  </div>
</form>
