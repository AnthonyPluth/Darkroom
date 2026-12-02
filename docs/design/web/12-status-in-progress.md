# Status: In progress (signed off 2026-12-02, #713)

Signed off by the owner in the session of 2026-12-02, in two steps: to the written design (issue #713's body), "yes, that's exactly what I had in mind"; then to boards of the Status page at 1280 and 440 wide, "mockups look great". The boards were mock images shown in that session, built from the app's own classes with the existing "Importing now" card as their model; they are not committed, because the only images this repository keeps are the ones `make verify` writes (`docs/screenshots/status-desktop.png` and `docs/screenshots/status-phone.png` show the section as built, on demo data). `frontend/src/pages/Status.svelte` is built to this spec, and `frontend/src/lib/inProgress.ts` holds the copy.

It replaces the "Importing now" section of Status. Nothing else on the page changes, the "Files waiting to be freed" card included. No token, colour or class was added: the section uses `label`, `card`, the `ProgressBar` component, `text-ink-muted`, `text-warn` and the underlined link, as the other cards on Status do.

## The section

- Heading "In progress" in the page's section-label style, after the alerts and before People, where "Importing now" was.
- Absent when nothing is in progress.
- One card per piece of work, for the whole household (every person's work, not only the signed-in person's).
- A card is: a heading; then either the progress bar (its title at the left and its detail at the right on desktop, the detail under the title on phone) or one muted line; then, for a move that is waiting, its reason in one line in the warning colour; then a link to the page where the work can be acted on.
- It refreshes on the page's existing 10-second timer. No rate and no time left are shown.
- Numbers of 1,000 and more are written with a thousands separator ("4,200 of 10,000"). Other pages keep their own style.
- A card names a person (the receiver of a move, or whose backfill it is) and nothing else about a photo: no photo, file name, path, key or camera name is shown or sent in the reply.

## The cards, in this order

| Card | Heading | Bar or line | Detail | Link |
| --- | --- | --- | --- | --- |
| A move that is not finished, one per move | Moving photos to <receiver> | bar "<moved> of <total> moved" | "<n> failed", only when some failed | Open Move photos |
| A camera move still finding photos, one per move | Finding photos for a move to <receiver> | line "<found> found so far"; the move's waiting reason under it when it has one | | Open Move photos |
| An export being imported, one per export | Import of the export of <day> | bar "Part <i> of <n>" | "<done> of <total> photos" (or "1 photo"), only once the part's photos are listed | Open Exports |
| A backfill that is on with photos left, one per person | Backfill to Immich for <person> | bar "<done> of <total> done" | "<left> left", then ", <n> need a look" (or "1 needs a look") when there are exceptions | Open People |
| Released held photos not yet in Immich, one card | Held photos waiting to upload | line "<n> released, not yet in Immich" | | Open Review |
| An export being downloaded by the browser worker, one per export | Downloading the export of <day> | bar "Part <i> of <n>" | "<x> of <y> GB", only when the server has every part's size | Open Exports |

## What the numbers are

- **Move.** Moved is the photos trashed from the sender's library after their copy was checked; failed is the photos refused; the bar counts both as done, as the Move photos page does. It leaves when the move is finished.
- **Finding.** The photos found so far; the reason is the one the Move photos page shows ("Waiting, will try again: ..."). It leaves when the move has its photos or fails.
- **Import.** Part <i> is the part being imported and <n> the export's parts. The photos are those of that part: the photos and videos in its zip, and how many of them have an outcome. The whole export's photo count is not known until every part has been read, so the card cannot give it. The bar follows the part's photos. While the export is being finished, after every part is in, the card keeps what "Importing now" showed: the finishing step and its count ("Finishing: Sending to Immich", "1,200 of 4,000").
- **Backfill.** Done is the photos mapped to Immich, left the local photos still to process, and the exceptions those that need a look; the total is the three added up. The numbers are those the People page shows.
- **Held photos.** Held photos released with a derived offset or Google's time whose upload to Immich has not been committed yet.
- **Download.** Part <i> is the part being downloaded, or, between two parts, the next one not yet downloaded. The gigabytes (10^9 bytes, one decimal) are those downloaded of the export's total, counted from the sizes Takeout listed and the bytes the worker reported.

## Phone and desktop

The cards fill the column at both widths. On desktop a bar's title and detail share a line; on phone the detail goes under the title. The link is always the card's last line.

## Where the built page differs from the boards

- The boards drew one card of each kind. On demo data there are two "Finding photos" cards (two camera moves are still finding photos), two import cards (one importing a part, one being finished) and two download cards.
- The import card on the boards showed "1,840 of 6,200 photos" without saying whose photos; as built they are the photos of the part being imported, since the export's total is not known yet.
- The demo numbers are small next to the boards' (for example "3 of 8 moved"); the wording is the same.
- The boards showed a calm page ("Nothing needs you"); on demo data the alerts come first and the section sits under them, as the spec says.
