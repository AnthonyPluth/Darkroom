# Exceptions page, consolidation and navigation (signed off)

**Status: signed off by the owner on 2026-12-04 ("design looks great"), with the answers and the one change in section 5 (AGENTS.md, promise 6); the simpler navigation in section 2.7 was approved the same day ("Yeah that grouping sounds good") and is recorded in its own section of `docs/DECISIONS.md` ("Navigation", 2026-12-04). Nothing here is built yet; section 4 is the order of the build pull requests.** The mock-ups in `mockups/` are static HTML that the app never serves; the images in `images/` were rendered from them at make verify's widths (phone 440, desktop 1280) with make verify's Chromium, and show the design as signed off with the owner's answers applied. The "before" images are make verify's own, in `docs/screenshots/`.

Where it lives: the design-signoff skill names no place for proposals, so this one is in `docs/design/proposals/exceptions/` (`[tool.fleet] image-homes` allows images under `docs/design/`). The sign-off is recorded in `docs/DECISIONS.md` ("Exceptions page", 2026-12-04) and in the table of `docs/design/web/README.md`, which points here. The pages are built against these images and this text.

The owner's complaints this answers, verbatim:

- "cluttered and hard to follow. Data is shown in multiple places"
- "The exception process is unworkable - I can't filter by exception type and it's impossible to debug what's going on with photos that are stuck"
- logs give minimal debugging information
- auto-resolvable exceptions wait for an 'import tick' and get missed

## 1. Audit

Walked every page on the demo data (`tools/control start --with-import`, all eight pages at phone and desktop width; no console errors). Source references are to `main` at f59e7cc.

### 1.1 Numbers and statuses shown in more than one place

| What | Where it appears (page, component) | API field behind each | Notes |
| --- | --- | --- | --- |
| Held photos | Review header link "5 held photos" and the Held photos section (`pages/Review.svelte`, `components/HeldPhotos.svelte`); Immich check "Held photos, 5" (`pages/ImmichCheck.svelte`); Status In progress "Held photos waiting to upload, 3 released" (`lib/inProgress.ts` `heldLine`); Exports part "Holding 23 items" and the "Held" stat (`pages/Exports.svelte`); Status "Files waiting to be freed" (`components/RetentionWaiting.svelte`) | `GET /api/holds` `total`; `GET /api/parity` (cached view, `domain/managed_parity_view.py`); `Status.in_progress[kind=held].released` (`domain/in_progress.py` `held`, from `offset_release.unsent_due`); `ExportView.held_waiting_sidecar` / `held_waiting_export`; `GET /api/retention` | "Held" means four different things: a photo waiting for the owner, a photo released by Google's time and waiting to send, an item waiting for its sidecar, and a zip kept on disk. The three counts on Review, Immich check and Status are computed by three different queries and can disagree |
| Backfill exceptions | Status In progress backfill card "3 need a look" (`backfillProgress`); People › Immich: <name> › Backfill › Exceptions list (`people/PersonImmich.svelte`); Immich check "Older photos not matched to Immich, 3" | `InProgressBackfill.exceptions`; `ImmichBackfillView.exceptions[]` (reason, text, count); `GET /api/parity` | Counts only, in three places; no photo is ever named, and no action exists on any of them. The count mixes reasons Darkroom retries itself (`pending`, `mismatch`, `export_unfinished`, `live_photo`, `no_gps`, `embedded_motion`, `unusable_recheck`: `backfill.REVISIT`) with ones that need the owner |
| Review pairs waiting | Nav badge (`lib/pending.svelte.ts`, refreshed on every route change); Review header "3 pairs look like…"; Review "Pair 1 of 3"; Imports "Sent to review" per run (link); Exports › Earlier exports "2 sent to review"; Immich check "Waiting in Review, 1" | `GET /api/review?status=pending` `pending` (twice); `ImportView.review`; `ExportView` via `GET /api/imports`; `GET /api/parity` | Immich check says 1 while Review says 3 (it counts only managed receipts) |
| An import's progress | Status In progress "Import of the export of 3 Jun 2026, Finishing: Sending to Immich 1,200 of 4,000"; Exports › Earlier exports (same bar); Imports › Runs (same bar) | `InProgressImport.finishing`; `ExportView.finishing`; `ImportView` via `lib/progress.ts` `runProgress` | The same bar on three pages |
| A download's progress | Status In progress "Downloading the export of 14 Jun, Part 2 of 3, 4.4 of 8.1 GB"; Exports › current export parts table | `InProgressDownload`; `ExportPartDetail.progress` | |
| Google account session | Status › person card chip ("Sign-in needed"); Status › Needs you alert; People › Google accounts table chip and Sign in button; Exports › account card chip | `PersonStatus.accounts[].session_state`; `AlertView` (`sign_in_needed`); `AccountView.session_state` (twice) | One fact, four places; only People and Exports offer the fix |
| Schedule end | Status › person card "Schedule ends 5 Jul 2026"; Exports › account card "Schedule ends"; Status alert "Not renewed" | `AccountState.schedule_end`; `AccountView.schedule_end`; alert | |
| Pixel / Syncthing state | Status › person card chips per Pixel; Status › Syncthing card rows (chip and sentence); People › Pixels table (chip, sentence, Pair again); Status alert "Folder held" | `PersonStatus.pixels[].syncthing`; `Status.syncthing.pixels[]`; `GET /api/pixels` `syncthing[]`; `AlertView` | The same chip and sentence three times; the actions are only on People |
| Managed imports switch waiting | Status alert "Needs a look: Switching blair's imports…"; People › Immich: <name> › Managed imports warning line | `AlertView`; `ImmichSwitchView.waiting` | |
| Missing GPS | Status › person "2 with GPS"; Imports › Runs "Missing GPS" column; Imports › Missing GPS list | `PersonStatus.with_gps`; `ImportView.missing_gps`; `GET /api/media?gps=none` `total` | Three different counts (per person, per run, per range) |
| Unmatched | Status › person "Unmatched 0 originals"; Imports › Runs "Unmatched by person" | `PersonStatus.unmatched`; `ImportView` (`unmatchedTotal`) | |
| Last import | Status › person "Last import"; Imports › Runs; Exports "Last export" | `PersonStatus.last_import`; `ImportView.started`; `ExportSchedule.last_export_at` | |
| Needs attention | Status "Needs you, 6" list; each Status person card "Needs attention" chip | `Status.alerts`; `PersonStatus.alerts` | The chip repeats the alerts, without saying which |

### 1.2 Every place an exception, hold or "needs a look" item is shown

1. Status › Needs you: alerts, including the managed alerts "Needs a look" (backfill, switch) and "Folder held" (`Status.alerts`).
2. Status › In progress: the backfill card's "N need a look", and "Held photos waiting to upload".
3. Review › Held photos: the only list of individual held photos, with actions (`GET /api/holds`, 6 hold kinds).
4. Review › Current pair: possible duplicates, one at a time.
5. People › Immich: <name> › Backfill › Exceptions: counts by reason, no names, no actions.
6. People › Immich: <name> › Managed imports: the waiting reason and "given up" exports.
7. People › Pixels and Status › Syncthing: per-Pixel problems (folder held, refused, same device ID…).
8. Exports › current export: "Kept", "Couldn't read", "Import failed", "Holding N items", failed items with Retry.
9. Imports › Runs: "Sent to review", "Missing GPS", "Unmatched by person".
10. Immich check: disagreements and "What is waiting or held", by reason, with "Open Review" links for some.

There is no filter by exception type anywhere. `GET /api/holds` already takes `person` and `source`, but the web app never sends them (`components/HeldPhotos.svelte`), and it takes no `hold` (type) filter.

### 1.3 What a person can and cannot do with a held photo today

Can (Review › Held photos, `components/HeldPhoto.svelte`, `HOLD_ACTIONS` in `storage/models.py`): supply an offset, use Google's time, supply a capture time, send without the description, accept as it is, record an offset, check again, skip; undo a decision until it is sent; load more (100 at a time).

Cannot:

- filter or count by type, person or source; sort; search by file name;
- see a photo that is a backfill exception (26,000 for one person in production, per `docs/DECISIONS.md`), a Pixel copy Darkroom couldn't move (`pixel_refused`), or a photo released by Google's time and waiting to send: they exist only as counts;
- see a photo after deciding an offset or capture time: `holds.held()` hides a receipt with an open offset-type resolution, so it drops out of the list until the tick applies it, with nothing saying it is in flight;
- see what Darkroom will do next, or when; see why a decision saved hours ago hasn't been applied;
- see a photo's history (when it was imported, sent, held, decided, read back);
- see a thumbnail of a held photo (the board deliberately shows name and facts only);
- make Darkroom try now.

### 1.4 What the backend knows about a stuck photo but does not show

| Fact | Where it is | Shown? |
| --- | --- | --- |
| Receipt state (`prepared`, `outcome_unknown`, `returned`, `bytes_verified`, `metadata_verified`, `committed`), `upload_outcome` (created or duplicate), `asset_id`, `send_attempts`, `send_lease_until`, `bytes_verified_at`, `metadata_verified_at` | `managed_import_receipts` | Only `bytes_verified_at` for `not_settled` |
| Every resolution, including undone and superseded ones, with `result` (`cleared`, `still_differs`, `still_unusable`, `rechecked`, `rehold:<hold>`), who decided, when applied | `managed_hold_resolutions` | Only the current open one |
| Whether a decision was made by Darkroom (`hold_automatic`) or a person | `managed_hold_auto_recorded` event + `hold_automatic.decided` | No |
| Events per photo (`managed_hold_resolved`, `managed_hold_auto_recorded`, `managed_hold_applied`, `managed_hold_undone`, `managed_enrichment_gap`, offset release, same-shot release, Google time used) | `events`, subject `receipt <id>` | Only the newest 10 events of all kinds on Status, with no filter (`GET /api/events?limit=`) |
| Last tick step that touched the photo, its outcome (unchanged / failed / not reached), how many unchanged tries, and when the next try is due | `tick_steps.Rest` (in memory in the imports job, lost on restart, when this was written; since slice 4 kept in `tick_attempts` and shown in the detail API's `step`, docs/DECISIONS.md "Exceptions: each photo's tick memory is kept"); `finish step` log lines carry counts and the slowest receipt number only | No; not even in the logs per photo |
| What the tick is doing now | `heartbeat` (`import_beat`, "finishing exports: <step>") | Only in the "job still running" log line |
| The next automatic step for a hold: auto-accept due (`hold_automatic.due`), read-back pending, offset release due (`offset_release.unsent_due`), same-shot release | Domain queries | No (only the released count on Status) |
| `pixel_refused` (mapped, but its Pixel copies could not be moved to the Immich original) | `managed_backfill_items.reason` | As a count on People and Immich check. There is no `pixel_refusal` field; this reason is the nearest thing |
| Enrichment gaps (fields Immich's copy lacks, recorded when a `not_enriched` hold is accepted) | `managed_enrichment_gaps` | Never |
| `declined` (copy in Immich's trash: not sent again, not an exception) | `managed_import_receipts.metadata_hold`, `managed_backfill_items.outcome` | Never; the photo silently stops appearing |
| `pending` (Immich unreachable or not finished; retried) and the other retried backfill reasons | `managed_backfill_items.reason` | Counted as exceptions that "need a look" |
| A backfill item's `since` and `checked_at` | `managed_backfill_items` | Only the person's "Last run" |
| Per-part `ingest_refusal` / `ingest_failure` codes, entry outcomes (`waiting_sidecar`, `waiting_export`, `failed`) | `export_parts`, `takeout_entries` | As part states and totals on Exports |

### 1.5 Why auto-resolvable exceptions get "missed"

Read from `darkroom/server/jobs.py` (`run_imports`) and `darkroom/domain/ingest/finish_export.py` (`finish_ready`): one 60-second "imports" job runs the switch, whole exports, zip freeing, part ingest and then nine finishing steps in order, each with its own 240-second budget (`tick_steps.STEP_SECONDS`; `tick_steps.isolated` gives every step a fresh one, so a step that uses its whole budget does not stop the later steps from running). "automatic hold resolutions" is the fourth of those nine, and "hold resolutions", which reads the accepted copy back from Immich, is the fifth. A new tick starts only after the previous one ends. The delay has three causes:

1. **A long tick.** A hold waits while everything before its step runs: part ingest, then "finish exports", "unfinished exports" and "kept photos", each of which may take up to its 240 seconds. During a big import one tick can take many minutes, and the hold looks untouched all that time.
2. **Its own step's budget.** "hold resolutions" (and the offset and same-shot steps) stops taking new receipts after its own 240 seconds; a receipt it didn't reach is first in line next tick (`tick_steps.Rest.within`). "automatic hold resolutions" itself records every due hold in one go and has no such cut-off.
3. **The back-off.** A receipt that a step read without it changing then waits 2, 4, 8… minutes (one minute doubled per unchanged try), up to an hour (a day for a held photo whose copy was read again), between tries (`tick_steps.Rest`), and that memory was lost on a restart (slice 4 keeps it in the database). Nothing on screen says any of this: the hold looks exactly like one that needs the owner.

## 2. The signed-off design

### 2.1 One Exceptions page

Exceptions replaces Review in the navigation, in Review's place and with its badge, which now counts what needs the owner (decision 1). Two tabs (decision 2):

- **Needs you**: only items Darkroom will not finish without the owner: the hold kinds while they offer an action, possible duplicates, and every backfill exception that no backfill run retries by itself (section 2.5), `pixel_refused` included.
- **Darkroom is on it**: items Darkroom will finish by itself: decisions saved and being applied, accepted copies being read back, read-backs waiting on Immich, offset releases, the retried backfill reasons (`pending`, `mismatch`, `export_unfinished`, `live_photo`, `no_gps`, `embedded_motion`, `unusable_recheck`), and items waiting for a sidecar or the rest of their export. Shown as "in progress", never as needing the owner.

More than 3 photos of one type, person and source collapse into one row ("16 photos · Waiting for Immich", with "Show the 16"); 3 or fewer are listed one by one (decision 6).

Filters on both tabs: **Type** as buttons with counts (counts for the tab and the other filters), **Person** and **Source** (Import, Kept from Review, Backfill, Pixel) as selects with counts. Filters live in the URL so a link from Status, People, Imports or Immich check opens a filtered view.

Each row has a thumbnail (decision 8; a stacked tile for a group) and says, in plain words: what is wrong; **Darkroom:** what it will do next by itself and when, or that it waits for the owner (for a backfill reason it does not retry, it says so: "Does not try it again by itself"); **You:** what the owner can do; then the actions the API returns for that row, **Run now** on the in-progress tab, and **Details**. After Run now the row shows the result in one line ("Ran now, 1 minute ago: sent to Immich. Immich hasn't read it yet.").

![Exceptions, Needs you, desktop](images/exceptions-needs-you-desktop.png)
![Exceptions, Needs you, phone](images/exceptions-needs-you-phone.png)
![Exceptions, Darkroom is on it, desktop](images/exceptions-on-it-desktop.png)
![Exceptions, Darkroom is on it, phone](images/exceptions-on-it-phone.png)

Before (make verify, `main`): [Review desktop](../../../screenshots/review-desktop.png), [Review phone](../../../screenshots/review-phone.png), and the counts on [People desktop](../../../screenshots/people-desktop.png) and [Immich check desktop](../../../screenshots/immich-check-desktop.png).

Possible duplicates keep their side-by-side comparison: **Compare** opens today's Current pair view for that pair, layout unchanged, with Past decisions (and their Undo) below it as today.

**Where finished items show, with no Settled tab.** A photo that leaves both tabs (declined because its copy is in Immich's trash, skipped, or cleared with an enrichment gap recorded) is not listed on any page. Its detail view stays reachable at its address and shows the outcome as the last timeline entry and in Details (declined, skipped and by whom, the gap's fields). The confirmation a row shows after Skip ("Skipped · Undo · Details") links there, and so does each Recent events line on Status that is about one photo. No new page is added. `python run.py managed-backfill status` keeps printing the declined count.

### 2.2 A detail view per photo

`/exceptions/<kind>/<id>`: a large thumbnail; what is wrong; what Darkroom does next, when, and why it hasn't yet (how long the tick spent on the steps before this photo's, "not reached: its step used its own 4 minutes first", tries and the back-off wait); **Run now**, with the result shown there when it is done; what the owner can do; **Details** of the error, with the technical codes shown by default beside the plain words (decision 9): hold kind and code, the hold's facts, receipt number and state, upload outcome, sends, the decision (who, when, its state and result), the last step that handled it and its outcome, the enrichment gap; and a **timeline** of the photo's events, decisions, read-back results, tick steps and Run now results, newest last, with the next step drawn dashed. There is no "copy for a bug report" button: the page shows the details of the error and nothing else (the owner's change).

![Exception detail, desktop](images/exception-detail-desktop.png)
![Exception detail, phone](images/exception-detail-phone.png)

### 2.3 Run now runs now

Run now runs the photo's step immediately (decision 4), not in the next tick. It does not run inside the web request, which would hold the database write lock and the account lock for as long as Immich takes to answer and could run past the request's time-out. Instead:

1. `POST /api/exceptions/<kind>/<id>/run` writes a run request (a row: the item, who asked, when, `queued`) and answers 202 with the request's id at once.
2. A dedicated job in the job runner, `exceptions.run_now`, on its own thread and woken at once by the request (an in-process event; a two-second poll of the table as the fallback), takes queued requests in order and runs just that photo's step: the automatic decision, the hold resolution's apply and read-back, the offset release, the same-shot release or send, or the backfill of that one item. It calls the same domain functions the tick calls for one receipt (`hold_automatic.record_one`, `hold_apply` for one resolution, `offset_release` for one receipt, `backfill` for one item), so every check before a send or a release is the same.
3. It takes the same locks those functions take today (the write lock first, the account lock around Immich), so it can't race the import tick on the same photo. If the tick holds the account, the run waits for it (the row says "Waiting for the import tick to free Avery's account"); it never skips the lock. As built (#762), the waiting request stays queued with "Waiting for an import of this photo's Google account to finish." while the job goes on to other requests, and is closed without starting after an hour; docs/DECISIONS.md has the details. It clears the photo's back-off wait first, so an unchanged photo is really tried, but keeps its count of tries: a Check again still ends after its fifth read (`tick_steps.Rest.polls`), and the wait after the run follows that count.
4. The request row records the step, outcome and a one-line result; the detail and the row poll `GET /api/exceptions/runs/<id>` every 2 seconds until it is done, then show the result and add it to the timeline.

"Run all now" on the in-progress tab queues every in-progress photo the same way, in the order the tick would take them.

The backend of this section is built (slice 9; `docs/DECISIONS.md`, "Exceptions: Run now runs a photo's step at once"). The waiting lines name no person ("Waiting for an import of this photo's Google account to finish."), and a run also waits for the tick to finish with the same photo.

### 2.4 Accepted on finding, and the hold steps first (decision 5)

- A `not_enriched` hold that `hold_automatic.decision_of` can decide is accepted (or its offset recorded) in the same transaction that records the hold, wherever the hold is recorded (the import's send, the kept-photo send, the backfill, the read-back). The read-back that clears it is queued as a Run now request at once, so it does not wait for a tick either. The tick's "automatic hold resolutions" step stays as a safety net for holds recorded before this change.
- In `finish_ready` the hold steps run before "finish exports": automatic hold resolutions, hold resolutions, offset releases, same-shot releases, same-shot uploads, then finish exports, unfinished exports, kept photos and release alerts. Each keeps its own 240-second budget.

### 2.5 Actions for backfill exceptions (decision 3)

The owner: "whatever actions are necessary to be able to get the photo/video into a good state". Every action leaves the person's originals as they are (promise 1) and writes metadata only as XMP or through the decisions Darkroom already sends (promise 5). "Leave it out of Immich" records the item as declined by the owner: not an exception, not in "Items left", never sent, and undoable from the detail. "Check again" runs that one item through the backfill now (section 2.3) and is offered on every reason below.

Today `backfill.left_to_do` revisits only the reasons in `backfill.REVISIT` (`pending`, `mismatch`, `export_unfinished`, `live_photo`, `no_gps`, `embedded_motion`, `unusable_recheck`); every other reason is never tried again by any run. So those reasons are listed under Needs you, and the row says Darkroom does not try them again by itself.

| Reason | Tab | Actions | Backend |
| --- | --- | --- | --- |
| `missing` (not a plain file in the folder any more) | Needs you | Check again (after putting it back); Leave it out of Immich | Check again: new (one-item backfill run). Leave out: new owner-declined outcome |
| `changed` (bytes differ from those recorded) | Needs you | Send it as it is now; Check again (after putting the old one back); Leave it out of Immich | Send as it is now: new; index the file again (`index.py`, new checksum, the original untouched) and backfill that item |
| `unreadable` (metadata could not be read) | Needs you | Supply the capture time (date, time, offset); Check again; Leave it out | Supply the time: new for backfill items; the hold resolutions' `capture_time` path, written as XMP |
| `name_refused` (Immich takes no file with this name) | Needs you | Send under a safe name; Leave it out | New: upload with a safe file name in the request; the file on disk keeps its name |
| `live_photo`, `live_ambiguous` (the companion can't be established) | `live_photo` on it (retried); `live_ambiguous` Needs you | Choose the companion (from the candidates in the same folder); Send the still and the video as separate items; Check again | New: record the owner's pairing or split as a decision the compound builder reads |
| `live_partial` (one half missing or already represented) | Needs you | Send the half that is here alone; Check again; Leave it out | New: as the motion-photo still that uploads alone (#743) |
| `compound_conflict` (Immich holds conflicting parts) | Needs you | Accept Immich's parts as they are; Send this pair as a new Live Photo; Check again | New: map to the existing assets, or upload as new, as a decision |
| `unusable` (offline, external library or another person's asset) | Needs you | Check again; Send a new copy to this person's library; Leave it out | Check again: new for backfill items (the import's `recheck` exists). Send a new copy: new |
| `not_in_immich` (the phone original is not recorded as stored in Immich) | Needs you | Send it to Immich; Check again | New: backfill the item as a Takeout-style upload |
| `no_source_account` (uploaded, but its Google account is unknown, so it never reaches a Pixel) | Needs you | Choose the Google account; Leave it off the Pixels | New: set the source account on the item |
| `pixel_refused` (its Pixel copies could not be moved to the Immich original) | Needs you | Retry moving the Pixel copies; Check again | New: retry `pixel_source` for the item's copies |
| `export_unfinished` (its export failed or expired) | On it while the export can be retried; Needs you once it expired | Retry the export's import (exists: `POST /api/exports/{id}/import`); for an expired export, Send without its companions | Send without companions: new |
| Hold reasons from `managed_metadata.REASONS` (`unknown_offset`, `no_instant`, `unwritable`, `not_enriched`, `not_linked`) and `not_settled` | Needs you, except `not_enriched` accepted on finding | The hold actions of `HOLD_ACTIONS` (exist for backfill receipts today); `not_linked`: Check again, Accept as it is | `not_linked` accept: new |
| `pending`, `mismatch`, `no_gps`, `embedded_motion`, `unusable_recheck`, and `same_shot` (revisited by `left_to_do` once its same-shot hold is released or when it has no receipt) | On it | Run now | Run now (section 2.3) |

### 2.6 Consolidation plan

| Fact | The one place it lives | What replaces it elsewhere |
| --- | --- | --- |
| Held photos, backfill exceptions, Pixel refusals, review pairs (anything a photo is waiting on) | Exceptions | Status: one "Photos that need you, N" tile and "Darkroom is on it, N"; Status In progress loses "Held photos waiting to upload" and the backfill card's "need a look" (decision 7); People › Backfill shows "N exceptions, open in Exceptions" (a filtered link) instead of the reason list; Immich check keeps its reason table (it is a check of Immich, read only) but every row with photos links to Exceptions filtered by that reason; Imports "Sent to review" links to Exceptions › Possible duplicate filtered by the run |
| The nav badge | Exceptions, counting Needs you | Review's badge goes with Review |
| An import's or download's progress | Status › In progress (the summary) and Exports (the parts) | Imports › Runs keeps only what each run added (counts) and the "Importing" chip, not a second progress bar; Exports › Earlier exports drops the finishing bar for the run already shown on Status and in the current export card |
| Google session and schedule | People › Google accounts (state and Sign in) and Exports (schedule) | Status person cards drop the account rows (decision 7); the alert stays on Status with its button |
| Pixel / Syncthing per-Pixel state | People › Pixels (where Pair again and Share again are) | Status person cards drop the Pixel rows (decision 7); Status › Syncthing keeps the service state and one line "1 up to date, 4 need a look on People" |
| Managed imports switch waiting | People › Immich: <name> | The Status alert stays (it is an alert) but its text links to People |
| Missing GPS | Imports › Missing GPS (the list) | Status person card keeps "N with GPS" as a count of originals; Imports run column unchanged |
| Needs attention per person | Status › Needs you | Each person card names what it is ("Sign-in, 5 photos, 2 Pixels") as a link, instead of a bare chip |

![Status, consolidated, desktop](images/status-consolidated-desktop.png)
![Status, consolidated, phone](images/status-consolidated-phone.png)

Before: [Status desktop](../../../screenshots/status-desktop.png), [Status phone](../../../screenshots/status-phone.png). These committed baselines show six alerts, including the two managed "Needs a look" alerts; `make verify PAGES="status …"` on `main` at f59e7cc now writes Status with four (those two alerts absent), so the Status baseline is out of date on `main`. This design does not refresh it.

Everything uses the existing tokens, card, chip, button, label and table; no token or colour is added. New elements are the tab strip (an underline in `ink` on the current tab), the type buttons (the `aria-pressed` buttons Imports already uses for people), the thumbnail tiles (the size of Imports' Missing GPS tiles in a row, full width on the detail), the one-line Run now result (a left rule in `ok`) and the timeline (dots in the chip tones).

### 2.7 Navigation: three pages and Setup

The owner, 2026-12-04: "For the redesign, maybe we could simplify the tabs a bit. Some of these tabs are tabs that only really get used at initial setup (imports, move photos, review?). Exports is visited far more often. After initial setup I'll probably never go back into several of the tabs". The coordinating session proposed the grouping below, and the owner answered "Yeah that grouping sounds good". The name "Setup" and People sitting under it were the coordinating session's recommendations, covered by that answer; they were not asked separately.

- **Main navigation, three entries:** Status, Exceptions (Review's replacement, carrying the badge) and Exports. Review is not a setup page: it becomes Exceptions and stays here.
- **One more entry, Setup**, below a rule in the rail and last in the phone bar. It holds the pages used mostly while setting Darkroom up: **People and devices** (the People page renamed; it holds the Google accounts and Pixels too), **Imports**, **Move photos**, **Browser** and **Immich check**. That is every page in `PAGES` and `UNLISTED` in `frontend/src/lib/nav.svelte.ts` today; none is left over. Immich check, unlisted today and reached only from Status, gets a place in the navigation here.
- **Phone bottom bar:** Status, Exceptions, Exports, Setup. Four entries instead of seven, so each label fits on one line.
- **Setup is a landing page**, not an expanding group in the rail. The phone bar has no room to expand a group, so a group would need a second pattern at phone width (a sheet or a menu), while one page that lists the five works the same at every width and has an address to link to. The page lists each one with its name and the intro line the page already has, and opens it. On a setup page the rail and the bar mark Setup as current, and the page starts with a "← Setup" link back.
- **The address is `/manage`, not `/setup`:** `/setup` is the first-run wizard's (`SETUP_PATH` in `nav.svelte.ts`; `App.svelte` shows the wizard instead of the app there), so the landing page can't use it. The label stays "Setup".
- **Every existing address keeps working.** The pages keep their own addresses (`/people`, `/imports`, `/transfer`, `/browser`, `/immich-check`), so bookmarks and links still open them; only where they are listed changes. The server already serves the app for any address without a dot (`darkroom/server/static.py`), so no server change is needed. `/review` opens Exceptions on Needs you, filtered to possible duplicates.
- **Links into setup pages stay.** Status cards and alerts that point at a setup page (a running backfill to People, a camera move to Move photos, an import to Imports, a sign-in to Browser, "Open Immich check") keep their links and open the page directly, not the landing page.
- **The pending badge** moves with Review's entry to Exceptions, in the rail and the bar, and counts what needs the owner (decision 1). Setup carries no badge: anything on a setup page that needs the owner is already a Status alert linking straight to it.

![Setup, desktop](images/setup-desktop.png)
![Setup, phone](images/setup-phone.png)

The other mock-ups show the same navigation, with Exceptions or Status as the current entry. Before: the seven-entry rail and bar on [Status desktop](../../../screenshots/status-desktop.png) and [Status phone](../../../screenshots/status-phone.png).

## 3. Backend and API work each part needs

| Part | Backend / API |
| --- | --- |
| Type filter on the existing list | `GET /api/holds?hold=<kind>` and a `counts` object (by hold, person, source) in `contract.Holds`; the web app sends `person` and `source`, which the route already takes |
| One Exceptions list | `GET /api/exceptions?state=needs_you|on_it&type=&person=&source=&after=` returning rows of one shape: `kind` (hold, review, backfill, pixel, part_entry), `id`, `type`, `state`, `person_id`, `source`, `name`, `since`, `wrong` (sentence), `next` (`{step, sentence, due_at}` or null), `retried` (whether Darkroom tries it again by itself), `actions`, `last_run`, plus `counts` and `total`. Built in a new `domain/exceptions.py` from `holds.listing`, open resolutions (including the offset-type ones `holds.held` hides today), `offset_release.unsent_due`, `managed_backfill_items` (split by `backfill.REVISIT`), `review_items` and the parts' waiting entries. More than 3 items of one type, person and source come back as one group row with its ids. No settled state |
| Thumbnails | `GET /api/exceptions/<kind>/<id>/thumb` through `domain/thumbs.py` and the thumbnail cache, as `GET /api/review/{id}/thumb/{side}` does: from the original for a backfill item, from the held copy or the part's zip for an import, a placeholder tile when none can be made. Session auth, same visibility as the list |
| Detail and timeline | `GET /api/exceptions/<kind>/<id>`: the receipt's state fields, every resolution row (undone and superseded included), the enrichment gap, the backfill item, declined or skipped outcome, its run requests and its events. Events need a subject query and an index `ix_events_subject` (migration); events about a backfill item or review pair get a stable subject too |
| Tick steps per photo | Persist what `tick_steps.Rest` keeps in memory: per receipt, the last step, outcome (`done`, `unchanged`, `failed`, `not_reached`), tries, last try and next try (a small table, e.g. `receipt_attempts`, migration). Record `not_reached` for receipts that step's own budget ran out before (later steps still run, each with its own budget), and when the step that handles the photo started in each tick, so the detail can show how long the tick spent on earlier steps first. The waits then survive restarts. Logs stay counts only (promise on private data); the per-photo story is in the database and the UI, not the logs |
| What the tick is doing now | `GET /api/imports/tick`: the heartbeat's current step and since when, and when the last tick ended |
| Run now, immediately | A `run_requests` table (item kind and id, asked by, asked at, state `queued`/`running`/`done`/`failed`, step, outcome, result line; migration); `POST /api/exceptions/<kind>/<id>/run` and `POST /api/exceptions/run-all` (session auth, one open request per item, 202 with the id); `GET /api/exceptions/runs/<id>`; the `exceptions.run_now` job on its own thread in `jobs.py`, woken by an in-process event the handler sets (the server needs a handle on the scheduler, which it doesn't have today) with a two-second poll as the fallback; one-item entry points in `hold_apply`, `offset_release`, `same_shot_apply` and `backfill`, taking the same locks as the tick and clearing the item's back-off first. Tests: the request answers without running the step, a run never overlaps the tick on one receipt, the checks before a send are the same |
| Accepted on finding | Call the `hold_automatic` decision in the transaction that records a `not_enriched` hold, at every place one is recorded, and queue a run request for its read-back; tests per path (import, kept, backfill, Live Photo halves) and that an owner's undo is still never overridden |
| Hold steps first | Reorder the `steps` tuple in `finish_ready`; tests that the order is the new one and that finishing exports still happens in the same tick |
| Navigation | None: the web app routes on its own, and the server already serves it for `/manage` |
| Backfill actions | Per section 2.5: one-item backfill run (Check again), owner-declined outcome with undo, index the file again, capture time for backfill items, safe upload name, companion choice and split, send a half alone, accept or re-send a compound, send a new copy for `unusable`, set the source account, retry Pixel copies, send without companions. Each is a decision row the backfill reads, recorded with an event naming the item |

## 4. Order of the build pull requests

1. **Holds filter**: `hold` query parameter and `counts` on `GET /api/holds`; tests. No UI change.
2. **Accept on finding**: decide `not_enriched` holds where they are recorded; tests per path.
3. **Hold steps first**: reorder `finish_ready`'s steps; tests.
4. **Per-photo tick memory**: persist each receipt's last step, outcome, tries and next try, with `not_reached`; migration and its test.
5. **Events by subject and the detail API**: `ix_events_subject` (migration), `GET /api/exceptions/<kind>/<id>` for holds.
6. **Exceptions list API**: `GET /api/exceptions` for holds, resolutions in flight and review pairs, with counts and groups of more than 3.
7. **Backfill and Pixel items in the list API**: backfill items split by `REVISIT`, `pixel_refused`, part entries waiting.
8. **Thumbnails API**: `GET /api/exceptions/<kind>/<id>/thumb`.
9. **Run now backend**: `run_requests` (migration), the routes, the `exceptions.run_now` job and the scheduler handle, one-item entry points; queue the read-back from accept on finding.
10. **Exceptions page, Needs you** (UI): the page, tabs, filters, rows with thumbnails; Review's held section and pairs move here; Exceptions takes Review's place and badge in today's navigation, and `/review` opens it; make verify page and flow.
11. **Darkroom is on it tab and Run now** (UI): grouped rows, Run now and Run all now with their results, the tick card.
12. **Detail view** (UI): thumbnail, details with codes, timeline, Run now result; Recent events and Skip confirmations link to it.
13. **Backfill actions, part 1**: Check again (one-item run) and Leave it out of Immich (owner-declined with undo), backend and buttons.
14. **Backfill actions, part 2**: Send it as it is now (`changed`), Supply the capture time (`unreadable`), Send under a safe name (`name_refused`).
15. **Backfill actions, part 3**: Live Photo choices (`live_ambiguous`, `live_partial`, `compound_conflict`).
16. **Backfill actions, part 4**: `unusable` new copy, `not_in_immich` send, `no_source_account` account choice, `pixel_refused` retry, `export_unfinished` send without companions.
17. **Consolidate Status**: the tiles, person cards without Pixel and Google rows, the backfill card without "need a look", the held card gone.
18. **Consolidate People, Imports, Exports and Immich check**: the filtered links and the removed duplicates, one page per pull request if the diff is large.
19. **Navigation: three pages and Setup** (UI): the rail and the phone bar with Status, Exceptions (with the badge) and Exports, then Setup; the Setup landing page at `/manage` listing People and devices, Imports, Move photos, Browser and Immich check; Setup marked current on those pages, with the "← Setup" link; People's label becomes "People and devices". Tests that every old address (`/people`, `/imports`, `/transfer`, `/browser`, `/immich-check`, `/review`) still opens its page, that `/setup` still opens the wizard, and that Status's links into setup pages still go straight there; make verify page for Setup and the navigation at both widths. It needs only pull request 10, so it can be built any time after it.

## 5. Decisions (owner, 2026-12-04)

The owner signed off the design ("design looks great") and answered the nine questions, relayed by the coordinating session on 2026-12-04 for pull request #747. The owner's words, by question:

1. Should Exceptions replace Review in the navigation? **"yes"**
2. Three tabs, and should Settled exist? **"Settled should not exist"**. Two tabs; where finished items show is in section 2.1.
3. Which actions for backfill exceptions? **"whatever actions are necessary to be able to get the photo/video into a good state"**. Section 2.5.
4. Run now: next tick, or at once? **"It should run now"**. Section 2.3.
5. Accept on finding, and hold steps before "finish exports"? **"yes, yes"**. Section 2.4.
6. Above how many photos does a group collapse? **"3"**: more than 3 collapse into one row.
7. Drop the Pixel and Google rows from Status person cards and the backfill card's "need a look"? **"yes"**
8. Thumbnails on rows and the detail? **"yes"**
9. Technical codes on the detail by default, or behind a toggle? **"show by default"**

And one change: **"get rid of the 'copy for a bug report' thing. Just show the details of the error. No one is going to be filing a bug report - this is an application just for me"**. The button is gone; the detail shows the error's details.

Navigation, the same day (section 2.7): the owner's words, **"For the redesign, maybe we could simplify the tabs a bit. Some of these tabs are tabs that only really get used at initial setup (imports, move photos, review?). Exports is visited far more often. After initial setup I'll probably never go back into several of the tabs"**, and, on the grouping the coordinating session proposed, **"Yeah that grouping sounds good"**. The name "Setup" and People under Setup were the coordinating session's recommendations, covered by that answer. Landing page rather than an expanding group, and the `/manage` address, are this design's choices (section 2.7).

Not decided, and kept as the design says until the owner asks otherwise: part ingest still runs before the finishing steps in each tick (the decision moves the hold steps before "finish exports" only; accept on finding and Run now keep holds from waiting on it).
