# Immich check (approved 2026-12-01, relayed)

Approved by the owner on 2026-12-01 as shown (the page, the Status card and all the copy; own photos only; the capped quick check, with the full check staying on the command line), answering a direct question in the coordinating session, relayed by it and not the owner's own text. No per-photo lists for now. The approval is relayed from an in-session answer, so no issue or comment links to it. A full check as a background job is a separate follow-up and is not built here. `frontend/src/pages/ImmichCheck.svelte` is built to it, and `frontend/src/lib/parity.ts` holds the copy.

The page is at `/immich-check`. It is not in the main navigation or the phone tab bar (the phone bar has seven tabs already); it is reached from a card on Status. Images from `make verify` on demo data: `docs/screenshots/immich-check-desktop.png` and `docs/screenshots/immich-check-phone.png`, with the states in the `immich-check` flow. It uses only the existing tokens and classes (`card`, `btn`, `label`, the `ink`, `raised` and chip tones); no token was added or changed.

It is the report `python run.py managed-parity` prints, for the signed-in person's own photos only, read only, in plain words. It shares the command's code (`darkroom/domain/managed_parity.py` and `managed_parity_command.py`); only the wording and the page differ.

## Screens

1. **Header.** "Immich check" and "Compares the photos Darkroom recorded as sent to Immich with what Immich holds right now. This page only reads: nothing on it changes anything."
2. **Counts first.** Three cards: "Match Immich" (the number that match, then "of N records checked. Same photo, same file, still in Immich."), "Disagree" (the number, then "Immich differs from what Darkroom recorded.") and "Waiting or held" (the number, then "Not in Immich yet, or waiting for a decision."). Under them one sentence with a chip: "Immich disagrees with Darkroom about N photos." (chip Disagrees), or "Everything that was compared matches Immich. N photos are still waiting or held." (chip Waiting), or "Everything that was compared matches Immich. Nothing is waiting." (chip Matches), or "Immich stopped answering partway through, so this check is incomplete. Try again in a moment." (chip Incomplete). When only part of a large library was compared: "Showing the first 200 records. Larger libraries are checked in part here, so the rest was not compared."
3. **Where Immich disagrees.** One row per kind with its count and a plain sentence ("Immich has no such photo that you can read", "The photo is in Immich's trash", and so on); "Immich agrees with everything that was compared." when none.
4. **What is waiting or held, N.** One card per group ("Held photos, 5", "Waiting in Review, 1", "Not matched to Immich yet, 4", "Same shot as a photo Immich already has", "Google exports", and the others in `managed_parity_view.EXCEPTION_TITLE`), one row per reason with its count, and where the person can settle it a link: "Open Review" for held photos and a photo waiting in Review, "Open Exports" for an export not finished, and "Open Same-shot photos" for a same-shot photo, shown only where that page exists. "Nothing is waiting or held." when none.
5. **About this check.** "Recorded by Darkroom: N sent records, N mapped photos, N Live Photos." "This is a quick check. It asks Immich about each photo's record but does not download the originals again, so it does not prove the files are identical." "The full check, which also downloads every original again, runs from the command line on the server: python run.py managed-parity." The button "Check again" and "Checked 2 minutes ago."

No file name, path, checksum, Immich ID or record number is shown anywhere: only counts and fixed sentences. Per-photo lists with thumbnails are not part of this proposal, because the command's report is counts per reason.

## States

- Loading: "Loading..." and "Asking Immich about your photos. This can take a few seconds."
- Nothing to compare: a card "Nothing to compare yet" with the reason: "Darkroom has no person for this sign-in, so there is nothing to compare"; "You have no Immich user and key saved, so there is nothing to compare with Immich yet" with "Open People"; or "Immich did not accept this person's user and key: ..." with "Check again".
- Failed (Immich unreachable, a server error): the message and "Try again", as every page does.

## Phone and desktop

Counts are three cards in a row from 768 px and one column below; each reason row is its count, its sentence and its link, in one line from 768 px and stacked below.
