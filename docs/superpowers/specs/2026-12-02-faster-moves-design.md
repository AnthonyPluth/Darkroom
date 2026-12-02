# Faster photo moves that don't hang the app

## Intent

Moving a camera's photos to another person is slow and the app stalls while a move runs. Make moves quick and keep every page responsive during one. This is the first of several performance passes; the rest follow as separate pull requests.

## Goals

- A move's speed is limited by Immich and the disk, not by Darkroom's schedule.
- A running move does not slow other pages or other jobs.
- The progress page shows no photos while a move is found or carried out: a progress bar and counts only (the owner's decision of 2026-12-02). Every other page looks as it does today.

## Non-goals and anti-goals

- No change to what is checked before a photo goes to the trash (promise 2). A faster engine that skips or weakens a check is a failure.
- No new token or colour. The only design change is the progress page losing its photo tiles.
- No cleanup outside the move code in this pull request.

## What is slow today (from the code, not yet measured)

- The engine runs once a minute, takes 5 photos and moves each one step, so a photo needs three runs: about 100 photos an hour.
- Finding a camera's photos plans 25 at a time with one Immich call per photo, and copying waits until finding ends.
- On PostgreSQL the engine takes the global write lock and commits about ten times per photo, one row each.
- The progress page fetches every photo of the move every 5 seconds and draws a tile for each; each tile's thumbnail request makes an Immich call even when the browser already has the picture.
- Counts load every row; the recent moves list does so for up to 20 moves.
- Each trashed photo drops the cached camera list for both people, so the camera page re-surveys Immich again and again during a move.

## Approaches

1. **Batch and run continuously (chosen).** Keep one engine thread. Carry each photo through copy, re-check and trash in one pass, work through the queue on a time budget, and write each stage's records for a group of photos in one transaction. Smallest change to the safety-critical order of operations.
2. **Parallel workers.** Several photos downloading and uploading at once. Faster again, but concurrent writers under the global write lock and concurrent trash calls need new crash tests. Left for a second step if 1 is not enough.
3. **Only raise the constants** (bigger batch, shorter tick). Cheap, but keeps three runs per photo and ten commits per photo, and does nothing for the page.

## Design

- **Engine:** `run_transfer` loops until a time budget is spent instead of taking 5 items; an item advances through all its states in one pass. State changes for a group are written in one transaction per stage. A record is still committed before the Immich call it guards, and "trashed" only after Immich confirms; one `transfer_item_trashed` event per photo. Per-photo bookkeeping writes with no safety meaning are done once per group.
- **Finding photos:** read a page of assets from Immich in one call where the API allows, and write the page in one transaction.
- **Counts:** `GROUP BY` in the database for the summary, the detail and the recent list.
- **Progress page:** the "Each photo" grid goes. The page keeps its progress bar, counts and notes, and the server's reply carries counts only. Photos that failed are summarised as text, one line per distinct reason with how many photos it applies to, with no thumbnails. `docs/design/web/09-transfer.md` is updated to match.
- **Thumbnails:** on the camera list and the preview grid, a picture the browser already holds is answered without an Immich call.
- **Camera list cache:** dropped once per group of moved photos, not once per photo.

## Left to the builder

Group size, the time budget, and whether one bulk Immich read exists for planning; each chosen by measuring against the demo data and a PostgreSQL test database.

## Checked by

Existing `tests/test_transfer_engine.py` crash-at-every-step tests keep passing unchanged; new tests for a crash mid-group at each stage, for counts, and for the unchanged-poll reply; `make check`, `make test-pg`, and `make verify` with new images of the progress page at both widths and the other Transfer images unchanged.
