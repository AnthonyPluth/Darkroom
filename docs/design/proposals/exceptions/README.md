# Exceptions page and consolidation (proposal, not signed off)

**Status: a draft for the owner's sign-off (AGENTS.md, promise 6). Nothing here is built, and nothing in the running app changes.** The mock-ups in `mockups/` are static HTML that the app never serves; the images in `images/` were rendered from them at make verify's widths (phone 440, desktop 1280) with make verify's Chromium. The "before" images are make verify's own, in `docs/screenshots/`.

Where it lives: the design-signoff skill names no place for proposals, so this one is in `docs/design/proposals/exceptions/` (`[tool.fleet] image-homes` allows images under `docs/design/`). Once signed off, the boards move to `docs/design/web/` with a row in its README, like the other boards.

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
| Last tick step that touched the photo, its outcome (unchanged / failed / not reached), how many unchanged tries, and when the next try is due | `tick_steps.Rest` (in memory in the imports job, lost on restart); `finish step` log lines carry counts and the slowest receipt number only | No; not even in the logs per photo |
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
3. **The back-off.** A receipt that a step read without it changing then waits 1, 2, 4… minutes, up to an hour (a day for a held photo whose copy was read again), between tries (`tick_steps.Rest`), and that memory is lost on a restart. Nothing on screen says any of this: the hold looks exactly like one that needs the owner.

## 2. Proposal

### 2.1 One Exceptions page

Replaces Review in the navigation (same place, same badge, which now counts what needs the owner). Three tabs:

- **Needs you**: only items Darkroom will not finish without the owner (the six hold kinds while they offer an action, possible duplicates, backfill exceptions that no run retries, `pixel_refused`).
- **Darkroom is on it**: items Darkroom will finish by itself (decisions saved and being applied, holds due for automatic acceptance, read-backs waiting on Immich, offset releases, retried backfill reasons such as `pending`, items waiting for a sidecar or the rest of their export). Shown as "in progress", never as needing the owner. Large groups collapse to one row ("16 photos · Waiting for Immich").
- **Settled**: read-only record of what ended without being sent (`declined`, skipped) and gaps recorded for enrichment, so a photo never silently disappears.

Filters on each tab: **Type** as pills with counts (counts for the tab and the other filters), **Person** and **Source** (Import, Kept from Review, Backfill, Pixel) as selects with counts. Filters live in the URL so a link from Status or People opens a filtered view.

Each row says, in plain words: what is wrong; **Darkroom:** what it will do next by itself and when (or "Waits for you. It never guesses a time zone."); **You:** what the owner can do; then the actions the API returns for that row, and **Details**.

![Exceptions, Needs you, desktop](images/exceptions-needs-you-desktop.png)
![Exceptions, Needs you, phone](images/exceptions-needs-you-phone.png)
![Exceptions, Darkroom is on it, desktop](images/exceptions-on-it-desktop.png)
![Exceptions, Darkroom is on it, phone](images/exceptions-on-it-phone.png)

Before (make verify, `main`): [Review desktop](../../../screenshots/review-desktop.png), [Review phone](../../../screenshots/review-phone.png), and the counts on [People desktop](../../../screenshots/people-desktop.png) and [Immich check desktop](../../../screenshots/immich-check-desktop.png).

Possible duplicates keep their side-by-side comparison: **Compare** opens today's Current pair view for that pair (its layout unchanged), and Past decisions moves under Settled.

### 2.2 A detail view per photo

`/exceptions/<kind>/<id>`: what is wrong; what Darkroom does next, when, and why it hasn't yet (how long the tick waited on the earlier steps, "not reached: its step used its own 4 minutes first", tries and the back-off wait); **Run now**; what the owner can do; the facts (hold kind and code, the facts the hold recorded, receipt state, upload outcome, sends, the decision and who made it, enrichment gap); a **timeline** of the photo's events, decisions, read-back results and tick steps, newest last, with the next step drawn dashed; and **Copy details for a bug report**, which copies the codes and numbers (no file name) so a stuck photo can be reported without reading logs.

![Exception detail, desktop](images/exception-detail-desktop.png)
![Exception detail, phone](images/exception-detail-phone.png)

### 2.3 Run now

A **Run now** on a row or the detail moves that photo to the front of the next import tick and wakes the tick if it is idle; "Run the automatic steps now" on the In progress tab wakes the tick for all of them. If a tick is running it says which step it is in and that the photo goes first in the next one. It never runs a step inside the web request (the steps take the account lock and can take minutes).

### 2.4 Consolidation plan

| Fact | The one place it lives | What replaces it elsewhere |
| --- | --- | --- |
| Held photos, backfill exceptions, Pixel refusals, review pairs (anything a photo is waiting on) | Exceptions | Status: one "Photos that need you, N" tile and "Darkroom is on it, N"; Status In progress loses "Held photos waiting to upload" and the backfill card's "need a look"; People › Backfill shows "N exceptions, open in Exceptions" (a filtered link) instead of the reason list; Immich check keeps its reason table (it is a check of Immich, read only) but every row with photos links to Exceptions filtered by that reason; Imports "Sent to review" links to Exceptions › Possible duplicate filtered by the run |
| The nav badge | Exceptions, counting Needs you | Review's badge goes with Review |
| An import's or download's progress | Status › In progress (the summary) and Exports (the parts) | Imports › Runs keeps only what each run added (counts) and the "Importing" chip, not a second progress bar; Exports › Earlier exports drops the finishing bar for the run already shown on Status and in the current export card |
| Google session and schedule | People › Google accounts (state and Sign in) and Exports (schedule) | Status person cards drop the account rows; the alert stays on Status with its button |
| Pixel / Syncthing per-Pixel state | People › Pixels (where Pair again and Share again are) | Status person cards drop the Pixel rows; Status › Syncthing keeps the service state and one line "1 up to date, 7 need a look on People" |
| Managed imports switch waiting | People › Immich: <name> | The Status alert stays (it is an alert) but its text links to People |
| Missing GPS | Imports › Missing GPS (the list) | Status person card keeps "N with GPS" as a count of originals; Imports run column unchanged |
| Needs attention per person | Status › Needs you | Each person card names what it is ("Sign-in, 7 photos, 2 Pixels") as a link, instead of a bare chip |

![Status, consolidated, desktop](images/status-consolidated-desktop.png)
![Status, consolidated, phone](images/status-consolidated-phone.png)

Before: [Status desktop](../../../screenshots/status-desktop.png), [Status phone](../../../screenshots/status-phone.png). These committed baselines show six alerts, including the two managed "Needs a look" alerts; `make verify PAGES="status …"` on `main` at f59e7cc now writes Status with four (those two alerts absent), so the Status baseline is out of date on `main`. This proposal does not refresh it.

Everything uses the existing tokens, card, chip, button, label and table; no token or colour is added. New elements are the tab strip (an underline in `ink` on the current tab), the type pills (the `aria-pressed` buttons Imports already uses for people) and the timeline (dots in the chip tones).

## 3. Backend and API work each part needs

| Part | Backend / API |
| --- | --- |
| Type filter on the existing list | `GET /api/holds?hold=<kind>` and a `counts` object (by hold, person, source) in `contract.Holds`; the web app sends `person` and `source`, which the route already takes |
| One Exceptions list | `GET /api/exceptions?state=needs_you|on_it|settled&type=&person=&source=&after=` returning rows of one shape: `kind` (hold, review, backfill, pixel, part_entry), `id`, `type`, `state`, `person_id`, `source`, `name`, `since`, `wrong` (sentence), `next` (`{step, sentence, due_at}` or null), `actions`, plus `counts` and `total`. Built in a new `domain/exceptions.py` from `holds.listing`, open resolutions (including the offset-type ones `holds.held` hides today), `hold_automatic.due`, `offset_release.unsent_due`, `managed_backfill_items` (exceptions vs `backfill.REVISIT`, `declined`), `review_items`, `managed_enrichment_gaps` and the parts' waiting entries. Groups of more than N items of one type, person and source come back as one group row |
| Detail and timeline | `GET /api/exceptions/<kind>/<id>`: the receipt's state fields, every resolution row, the enrichment gap, the backfill item, and its events. Events need `?subject=receipt <id>` on a new query and an index `ix_events_subject` (migration); events about a backfill item or review pair need a stable subject too |
| Tick steps per photo | Persist what `tick_steps.Rest` keeps in memory: per receipt, the last step, outcome (`done`, `unchanged`, `failed`, `not_reached`), tries, last try and next try (a small table, e.g. `receipt_attempts`, migration; or columns on `managed_import_receipts`). Record `not_reached` for receipts that step's own budget ran out before (later steps still run, each with its own budget), and when the step that handles the photo started in each tick, so the detail can show how long the tick spent on earlier steps first. This also makes the waits survive restarts, which today forgets them. Logs stay counts only (promise on private data); the per-photo story is in the database and the UI, not the logs |
| What the tick is doing now | `GET /api/imports/tick`: the heartbeat's current step and since when, and when the last tick ended |
| Run now | `POST /api/exceptions/<kind>/<id>/run-now` and `POST /api/imports/tick/run-now`: forget that receipt's wait (`Rest.forget`), put it first in its step's queue, and set the imports job's `next_due` to now (`Scheduler` has no wake today; the server needs a handle on the scheduler, which it doesn't have: `jobs.py` builds it apart from the handler). Session auth, rate-limited; returns 202 with what will happen |
| Stop missing automatic resolutions | Decide `hold_automatic.record_one` at the moment a `not_enriched` hold is recorded (in the same transaction that sets `metadata_hold`), so it never waits for a tick; and/or move "automatic hold resolutions" and "hold resolutions" before "finish exports" in `finish_ready`. Either changes behaviour, so it is an owner question below |
| Settled tab | Read-only listing of `declined` receipts and backfill items, skipped holds and `managed_enrichment_gaps` |

## 4. Suggested order of small pull requests

1. **Holds filter** (backend only): `hold` query parameter and `counts` on `GET /api/holds`; tests. No UI change.
2. **Per-receipt tick memory** (backend): persist the step outcome, tries and next try; `not_reached`; migration and its test; still no UI.
3. **Events by subject** (backend): `ix_events_subject`, `GET /api/exceptions/<kind>/<id>` for holds only.
4. **Exceptions list API**: `GET /api/exceptions` for holds, resolutions in flight and review pairs; then backfill and Pixel items; then part entries.
5. **Run now** (backend): the scheduler handle, the two routes, tests that it never runs a step in the request.
6. **Exceptions page, Needs you** (UI, after sign-off): the page, tabs, filters, rows; Review's held section and pairs move here; nav change; make verify page and flow.
7. **Darkroom is on it and Settled tabs** (UI).
8. **Detail view and timeline** (UI), with Copy details.
9. **Consolidation** (UI), one page per pull request: Status, then People, Imports, Exports, Immich check.
10. **Automatic resolution without a tick** (backend), if the owner agrees (question 5).

## 5. Questions for the owner

1. Should Exceptions replace Review in the navigation (pairs become one exception type with their comparison kept), or sit beside it (eight tabs on a phone)?
2. Are the three tabs right: Needs you, Darkroom is on it, Settled? Should Settled exist, or should declined and skipped photos stay out of sight?
3. Backfill exceptions that no run retries (`missing`, `changed`, `unreadable`, `name_refused`, `live_ambiguous`, `compound_conflict`, `not_in_immich`, `no_source_account`, `pixel_refused`) have no owner action today. List them under Needs you with only Details, or add actions (for example "Skip", "Check again now")? Which?
4. Run now: is "put it first in the next tick and wake the tick" enough, or do you want a photo's step run at once, even if that waits behind a running tick?
5. Should a `not_enriched` hold be accepted the moment it is found (no tick at all), and should the hold steps run before "finish exports" in each tick? Both change when Darkroom acts, not what it decides.
6. Groups: collapse more than how many photos of one type, person and source into one row (the mock-ups use one row for 16)?
7. The consolidation removes the Pixel and Google account rows from Status person cards and the "need a look" count from the backfill card. Agreed, or keep any of them?
8. Show a thumbnail on Exceptions rows and the detail (Review's held section deliberately shows none)?
9. Is the detail view's technical line (codes such as `not_enriched`, `bytes_verified`, receipt number) welcome, or should it be behind "Show technical details"?
