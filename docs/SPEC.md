# Darkroom — Spec

Source of truth: the "Photo Coordinator Service — Spec" doc (as of 2026-10-31), the Immich-first decisions (#199), the storage-ownership decision in #259, and the one-container decisions in #284. This file distinguishes each new target from the existing implementation; #259 and #284 are design changes, not completed migrations.

## Overview

**Owner decision, 2026-11-09 (#259): Immich owns and organises the library; Darkroom only coordinates it.** The target has no second permanent photo library in `originals/` or `google-only/`. Takeout extras reach Immich-managed storage through its API. The owner-approved upload, verification, retention, Pixel and migration rules are in [Immich-managed storage](design/immich-managed-storage.md); sign-off is recorded on #259. Implementation follow-ups may proceed, while production uploads, cleanup and migration remain gated on live validation, safety review and the applicable backup/restore evidence.

**Owner decisions, 2026-11-09 (#284): one container for everything.** Darkroom is to be a one-stop shop that is dead simple to run: one container holding the app, the Takeout browser and the Pixel transport (Syncthing), coordinated by Darkroom, with no secret or internal address set by hand. Immich stays separate, as #259 says. The [single-container design](design/single-container.md) records the owner's answers of 2026-11-10 (the browser moves in first; one unprivileged user for everything); the runtime below is still two containers and a hand-configured Syncthing.

**Current implementation, retained until cutover:** the paragraph and detailed implementation sections below describe the file-based system that is still in the code. Their permanent-copy, external-library and losing-copy-deletion rules are superseded as a target by #259, but must not be removed from the runtime before the new safety checks and migration are approved.

Darkroom (working name) keeps one complete, deduplicated photo library per family member in Immich. Each person's iPhone backs up to Immich with Immich's own iOS app and clears its backed-up photos with Immich's own "clear backed-up photos" feature; Darkroom ships no iPhone app. Darkroom reads each new asset from Immich and writes a copy once into the person's `originals/` on Unraid. Google Takeout exports fill the gaps, and a browser worker automates Takeout, so the only manual work is an occasional Google sign-in. A transient per-Pixel folder, synced by Syncthing, carries new photos to each person's Pixel, which uploads them to Google Photos; Darkroom deletes a photo's copy from that folder once a Takeout match proves Google has it, and Syncthing carries the deletion to the Pixel.

**Goals**

- One Immich library per person, organized by person and Google account.
- A one-time full Takeout per account for history, then incremental exports for anything that never passes through Immich's app.
- Dedupe across sources, preferring the original from Immich while keeping Google-only metadata such as added locations.
- Complete GPS and capture times, so Waypoint can match photos to any trip.
- Bare minimum on the iPhones: Immich's own app backs up each photo and clears it afterwards, with no Darkroom code on the phone. Google Photos via the Pixels stays the off-site backup.

**Non-goals**

- Replacing Google Photos or the Pixel backup flow.
- Daily scraping of the Google Photos web app.
- Editing, albums or face tagging. Immich already handles those.
- An iPhone app, or gating what Immich's app clears from a phone. Darkroom no longer decides when a photo may leave an iPhone.
- Waypoint's trip matching. That is a separate spec, and Waypoint reads Immich directly.

## Current setup

New photos already pass through the home network on their way to Google, so the home copy can be the source of truth. Google Takeout only has to fill the gaps.

| Piece | Role |
| --- | --- |
| iPhones → Möbius Sync → Pixel 1s | Today each iPhone syncs photos through Möbius Sync (a Syncthing client) to an original Pixel, which uploads to Google Photos at original quality for free. Möbius Sync comes off the iPhones when Immich's app takes over |
| Google Photos | Off-site backup. Only copy of anything that never passed through Syncthing: older photos, shared albums, other devices |
| Unraid | Docker host and storage. Becomes the Pixels' Syncthing peer in this design |
| Traefik + Pocket ID | Reverse proxy and OIDC login. Groups: `parents`, `family` |
| Tailscale | Remote access to internal-only services |
| Immich | New. Runs on Unraid, one user per person. Its own iOS app is the only thing on the iPhones |

Darkroom changes the chain this way: Immich's iOS app replaces Möbius Sync as what takes photos off the iPhone, Darkroom copies them from Immich into the person's `originals/` and into a transient folder per Pixel, and Unraid syncs that folder to the Pixel with Syncthing. The Pixels and Google Photos stay as they are. Darkroom isn't deployed yet, so everyone switches at once, with no pilot phase.

## Immich-managed storage target (#259)

The ownership decision is accepted; the detailed design and implementation are not yet approved or deployed. Approval is recorded on [issue #259](https://github.com/AnthonyPluth/Darkroom/issues/259) before any implementation issues are opened. The [design](design/immich-managed-storage.md) is the complete proposal and evidence record.

| Area | Target and current gate |
| --- | --- |
| Library | Immich-managed assets, one owner per person. No new external-library destination and no direct Darkroom access to Immich's media storage |
| Takeout import | Pair and dedupe in `_inbox/`, upload original bytes plus missing-field XMP through the person's key, then verify owner, Immich's reported checksum and file size (no download; the parity report keeps one), metadata and required compound resources before committing a receipt |
| Disk retention | For an Immich-managed import (always on, no setting: `DARKROOM_MANAGED_RELEASE_VERIFIED` is ignored with one warning): a Takeout ZIP is removed as soon as the import is finished, every media entry in it is either confirmed by a fresh Immich read under the write lock (the person's, present, not trashed, offline or external, checksum equal) or copied first into the held store with its SHA-1 checked against the ledger, and the local file proof passes. A photo held for review, pending, unresolved, mismatched, not enriched or not yet uploaded no longer keeps the whole ZIP: only its bytes are kept (the held copy, or the review hold it already has) until it is confirmed in Immich, and then a fresh read releases them. A copy that does not match, a failed write or a full disk keeps the ZIP. Held copies and resolved review holds go as soon as Immich confirms their photo. There is no age, recovery point, restore rehearsal or boundary acceptance (owner decisions of 2026-11-29 and 2026-12-01, `docs/DECISIONS.md`: Immich holds the only copy once the photos are gone from Google). Unresolved imports/reviews remain pinned with alerts; no age-only deletion. `_pixels/` remains bounded transient transport, `_browser/` remains service state, and there is no new permanent media cache |
| Seeing what waits | Approved 2026-12-01 (relayed, #685): Status shows the signed-in person's exports that still have files waiting to be freed, each reason in plain words with a count (`GET /api/retention`, read only), from the same function as `python run.py retention status` |
| Matching and quality | Match owner-scoped Immich asset IDs/checksums and cached fingerprints. Retain automatic tier 1/2 proof and the preference for the higher-quality photo. Proposed first version never deletes/replaces an Immich asset (the one exception is #669's transfer, which moves a source photo to Immich's trash only after the receiving person's copy is verified; see DECISIONS.md): distinct-byte quality conflicts need owner resolution rather than silently inheriting #234's local unlink authority |
| Pixels | Fetch and verify the Immich original for placement or requeue. Preserve the cap, per-destination proof and late-phone rules; retain source origins so a Takeout upload does not loop back into its own Google account |
| Credentials | Per-person encrypted API keys, owner-bound and scoped for reads/downloads/uploads. No admin-key upload fallback or asset-delete grant; existing-asset metadata updates require a separately verified and approved path |
| Migration | Expand the catalogue/receipts first; freeze old writers/deletion jobs, backfill and verify existing files and dependent rows, then cut over. Retain historical `duplicate_removals` and Pixel state. Old photo folders are owner-managed archives, never automatically deleted by migration. Per-owner parity before the cutover is `python run.py managed-parity --person <slug>` (#652): read-only, it re-reads Immich and exits 0 only with every mapped asset's ID, checksum and read-back bytes and every Live Photo link at parity and no exception left |

```mermaid
flowchart LR
  takeout[Google Takeout] --> inbox[Temporary inbox]
  inbox --> darkroom[Darkroom: match and verify]
  darkroom -->|owner-scoped API upload| immich[Immich-managed library]
  immich -->|catalogue and verified original reads| darkroom
  darkroom --> pixels[Transient Pixel folders]
  pixels --> google[Google Photos]
  google --> takeout
```

The upload spike is incomplete on a live server. Pinned v3.3.6 API/source inspection establishes endpoint/schema expectations, not successful deployment behaviour. The previous [#202 spike](design/immich-reconcile.md) observed reads and a checksum match, not an upload. Duplicate responses do not prove a new sidecar was applied; metadata preservation, compound uploads, ownership separation, proxy limits and crash recovery must pass the live gates in the design before enabling the new workflow.

Proposed replacements for promises 1 and 2 prohibit rewriting/replacing existing Immich originals and prohibit Darkroom trash/delete/purge calls. Cleanup may remove only authorised transient inbox/Pixel copies. These rules require provider allowlists, negative filesystem/API tests, privacy checks and a stronger-model safety review before implementation. The existing `AGENTS.md`/`SECURITY.md` rules remain enforced in current code; this spec does not grant new deletion authority.

Existing-asset enrichment (#574, design 2026-11-24) is being built in slices. The provider layer (slice 2, #653, widened on 2026-12-17) has one extra changing route, `PUT /api/assets/<id>`, reachable only from `EnrichReader.fill`, which sends a description, a place (both axes) or a capture time with its offset, only into fields Immich's own fresh read shows missing, for a key that lists exactly the import grants with `asset.update` (or an administrator's key). Since the owner's decision of 2026-12-22 it is on by default for every person with an Immich user and a saved key, with no opt-in and no key of its own; `python run.py enrichment off --person <slug>` turns it off for a person and `on` turns it back on, and neither touches the key. On 2026-12-17 the owner extended it to fill capture time and place on Darkroom's own `not_settled` holds (and on 2026-12-22 to photos Immich already had that are held `not_settled`), and waived the live spikes on #266 for building it and for switching it on. Slices 4 and 5 build the fill: the `enrichment` job plans, for each person who is not off or paused and whose key lists `all` or `asset.update`, the capture time (with its offset) and place that Immich shows as missing on their photos held `not_settled` or `not_enriched`, and sends each one as a single `PUT /api/assets/<id>` from `managed_enrich.send_one`, one photo at a time and never over a value Immich shows (never a description). Before the PUT a fresh read is stored as the before snapshot under the write lock; after it a separate read must show the sent values and nothing else changed before the photo's hold is handed back to the ordinary recheck. A read-back that differs or cannot be made, a change to anything not sent, a key Immich refuses or no longer accepts for its person, or three failed fills in a row pause the person with the `enrich:paused` alert; `python run.py enrichment resume --person <slug>` lifts the pause, and while paused their holds wait for the fill rather than being decided automatically. A key that may not edit photos sends nothing and opens the `enrich:permission` alert, which closes by itself once the key may. For a person who is off a gap stays a hold and nothing is written to Immich. See [the design](design/existing-asset-enrichment.md) and `docs/DECISIONS.md`.

Until implementation is complete, keep `PHOTOS_ROOT` on a dedicated Darkroom share, never Immich's storage. Immich's database/media backup and restore procedure becomes essential: a verified API receipt is not a backup, and the target no longer has `originals/` as an independent durable copy. The iPhone policy is unchanged.

## Single-container target (#284)

The decisions are the owner's, including the answers of 2026-11-10 to the design's open questions ([issue #284](https://github.com/AnthonyPluth/Darkroom/issues/284)); the detailed [design](design/single-container.md) carries them, and its assumptions about Syncthing, Chromium in the image and Unraid are unverified until the spikes it lists. Nothing below is implemented.

| Area | Target | Text in this spec it supersedes as a target |
| --- | --- | --- |
| Packaging | One image and one container: the app, the Takeout worker with Chrome, Xvfb and noVNC, and Syncthing, started and restarted by Darkroom's own init, all as one unprivileged user. The browser moves in first. The separate browser container stayed as a fallback for one minor release and was then removed (#327) | "Two containers on Unraid, from one repo" and the separate browser container's row under Deployment and stack; "One container" under the worker's Runtime, which meant the worker's own |
| Pixel transport | Darkroom runs Syncthing and derives its configuration from `pixels` and `pixel_people`: one Send Only folder per Pixel at `_pixels/<pixel id>/`, the `*.xmp` ignore pattern, device IDs learned by a QR scan plus approval in the web UI (never automatic), removal with the Pixel. After placing or pruning in a Pixel's folder Darkroom asks Syncthing to scan that folder, only when it is approved and unpaused (#793). Local discovery only, host networking on Unraid, a fresh Syncthing identity | The "Syncthing on Unraid" row under Deployment and stack; "Add `*.xmp` to Unraid's `.stignore`"; `.stignore` in phase 1 and "Syncthing as the Pixels' peer" in phase 5 as manual setup. The Pixels keep their own Syncthing app, and Send Only, the size cap, per-destination proof and pruning on the Takeout match (#199, #216) are unchanged |
| Browser token and addresses | The worker token is generated at every start and handed to the worker inside the container; `DARKROOM_URL` and `VNC_URL` disappear, and the remote browser view is served by the app behind its own sign-in | The token, `DARKROOM_URL` and `VNC_URL` settings in `docs/deploy/browser.md`, and the separate Traefik route for the noVNC view under Runtime notes |
| Other settings | The secret key is generated; the public address, sign-in details, Immich address and alert email are asked once in a first-run wizard, open to the first visitor from a private address until the first sign-in; environment variables still override | Setting these by hand in `.env` as the only way |
| Storage | One appdata folder holds the database, the key, the browser profiles and Syncthing's identity; the working folders (`_inbox/`, `_pixels/`) are a second mapping | `_browser/<account>/` on the photo share |
| Security position | The owner accepts the browser sharing the container because the deployment is local-only. Everything runs as one unprivileged user (owner decision), so file permissions separate nothing inside the container and promises 1 and 2 rest on the Semgrep rules, tests and provider boundaries. Chrome's sandbox and its seccomp profile stay (one manual step on Unraid), and deep scan #54 gets scoped re-scans after the browser phase and the Syncthing phase | The two-container boundary described in `docs/deploy/browser.md`, as a target |

Promises 1 to 6 in `AGENTS.md` are unchanged; the design shows how each holds and names the checks that must exist first. No screen (the wizard, pairing, transport status) is built before the owner signs off its design.

## Architecture

**Current implementation:** this diagram and the permanent-copy flow below describe the pre-#259 runtime. The approved ownership target is above; its detailed design remains pending sign-off.

Two sources feed one deduplicated library per person, and Waypoint reads it through Immich.

```mermaid
flowchart TD
  iphone["iPhones<br/>Immich iOS app"] -->|backup, and clearing backed-up photos| immich["Immich<br/>1 user and library per person"]
  immich -->|reconcile: new assets| darkroom["Darkroom: reconcile, ingest, dedupe"]
  darkroom -->|copy once| orig["Originals<br/>on Unraid"]
  darkroom -->|transient copy| outbox["Per-Pixel folder<br/>on Unraid"]
  outbox -->|Syncthing, Send Only| pixel["Pixel 1s<br/>free original upload"]
  pixel -->|upload| gphotos["Google Photos<br/>off-site backup"]
  darkroom -.->|prune after a Takeout match| outbox
  gphotos -->|Takeout export| worker["Browser worker<br/>scheduled Takeout"]
  worker -->|download| inbox["Takeout inbox<br/>zip parts on Unraid"]
  inbox -->|import| darkroom
  darkroom -->|google-only items, XMP sidecars, rescan| immich
  immich -->|trip photos| waypoint["Waypoint<br/>photos on any trip"]
```

Immich's iOS app uploads into Immich's own storage. Darkroom reads each new asset from Immich and writes a copy once into the person's `originals/` (the permanent copy, never touched again) and into the transient folder of each Pixel that serves the person. It also writes Google-only items and XMP sidecars, then triggers a rescan. Darkroom does not tell the iPhones anything: Immich's app decides what it clears.

## Takeout browser worker

The worker drives Google Takeout in a real browser, reusing a session you sign in to by hand. It never types a 2FA code, and types a Google password only when a household member saved it for that account, only into Google's own password prompt for that same account, and once per prompt. One scheduled export per account covers both needs: its first archive is the full library (the one-time backfill), and later archives contain only new or changed items.

**Runtime** (current implementation; #284's target moves these processes into the one Darkroom container, see [the design](design/single-container.md#4-the-browser-in-the-container))

- One container: Chromium driven by Playwright, running headed on a virtual display (Xvfb), with noVNC for remote viewing.
- One persistent browser profile per Google account, stored on Unraid.
- Jobs for different accounts run at the same time, at most 3 at once, each in its own Chrome; one account never has two jobs at once. Sign-ins and other short jobs go before downloads, and one of the worker's loops never takes a download, so a sign-in never waits for another account's download. Pressing Sign in opens Google's sign-in on the Remote browser page at once, and a finished sign-in is followed by a check of that account's exports, which carries on an interrupted download ([browser.md](deploy/browser.md#signing-in-to-google)). When two jobs wait for a person, the one that has waited longest is the window on the Remote browser, and the page names that account and tells the others they are waiting for the window ([browser.md](deploy/browser.md#jobs-for-several-accounts-at-once)).
- Runs from the home connection, a few visits a week at most.

**Jobs**

| Job | When | What it does |
| --- | --- | --- |
| Connect account | Onboarding, and whenever a session expires | Opens Takeout in the noVNC view. You sign in, including 2FA; if a password is saved for the account, the worker fills in Google's password prompt when you reach it. The worker confirms the session and saves the profile |
| Create schedule | Once per account, and again once a schedule has ended unrenewed | Google Photos only, download link by email, .zip, 50 GB parts, scheduled export (every month for 1 year; the first export has everything, later ones only new and updated items). When Takeout already shows a monthly schedule, the job records it (its dates come from the banner's "Export N of M will start on …" text) and creates nothing; renewing always creates a new one |
| Check status | Daily | Reads the Takeout downloads page for new exports. No Gmail access needed. Each export's creation and expiry times, its part list and Google's own count of each part's downloads come from the structured data Takeout embeds in the page it already loaded (no extra request), when that data passes its checks and agrees with the page's text; otherwise the page's text is used as before and the job's message says so in fixed words ([browser.md](deploy/browser.md#takeouts-embedded-data)). The links that are clicked always come from the page's own links |
| Download | When an export is ready | Downloads every part to the person's inbox on Unraid, one part at a time per export (the next starts when the one before has been kept or has failed; different accounts' exports download at the same time). Verifies the part count and runs a zip integrity test |
| Renew | About 3 weeks before the schedule ends, or on request (`POST /api/accounts/{id}/schedule/renew`) | Creates the next year's schedule and records the new end date |
| Renew now | When the owner asks (the Renew now button on the Exports page), from 3 weeks before the schedule ends (so also after a failed renewal, and after the end) | Queues one renew job through the same path as the daily watch and closes the "not renewed" alert until that job's outcome. Refused before the window (which also covers a schedule just renewed), while a schedule or renew job is open or awaiting the Takeout check answer, with no schedule, and when the account needs sign-in |

**Limits it must respect**

- No new part starts while the share has less than 300x10^9 bytes free, nor while the parts still downloading in every job and this one would need more than is free with 1 GB to spare (downloads for several accounts can run at once). The worker asks Darkroom about free space before it opens any Takeout page (the job's first sign-in check included) and again with the attempt; Darkroom answers either with `paused_for_space`, and the worker asks again every 5 minutes, so a pause loads no Takeout page however long it lasts. A pause spends no attempt and none of Google's downloads; parts already downloading finish, a part that has used its attempts or downloads still gives up, a free-space reading that fails pauses nothing, and the expiry alerts still come.
- Each archive expires after about 7 days and can be downloaded only 5 times. Retries are capped at 2 per part, then it alerts instead of burning the rest. An export whose download jobs fail 3 times (a job that started a download and failed before every part was downloaded, or a job that had nothing left to download and only had to finish a complete export; a job that fails right after downloading the last part is not counted) is marked failed, which frees the account.
- A download job that fails only because its worker went away ("the worker stopped reporting": its lease expired, or a new worker told Darkroom it had started while the job was still open, as when the container is restarted or updated) is an interruption, not one of those 3, and records an `export_download_interrupted` event. The part it was downloading still uses the attempt, because Google counted the download, so the cap of 3 attempts per part holds and a worker that keeps dying on one part stops with 2 of Google's 5 downloads left for a retry. An export gets at most 3 interruptions; after that a job lost either way counts as a failed job again, so a worker that keeps crashing still ends with the export failed (at most 6 download jobs). Only Darkroom makes an interruption, in its own lease check or when a new worker says it has started (`POST /internal/browser/started`, which ends every job still open from the worker before it), and the cap of 3 counts both together: a worker that reports a failure with the same words uses a try.
- Each part counts the downloads that ended at Google's sign-in prompt on their own (`sign_in_prompts`), and the worker's give-up message uses that count, so a retried or interrupted part is never said to have met prompts it did not meet.
- **Retry download** (`POST /api/exports/{id}/retry-download`, the Retry download button) puts a failed download back without editing the database. It refuses, changing nothing, an export that has expired in Takeout (by status or by its expiry time), one already downloaded or imported, one whose import failed (that is retried on the Imports page), one missing a listed part, one whose stopped download job is still open (the worker has not reported yet; try again in a few minutes), and one with a part that has used all 5 of Google's downloads (the reply names the part and says to ask Takeout for a new export). Otherwise it sets the failed-job and interruption counts to 0, sets the export to downloading, puts the parts that are failed, downloading or corrupt back to waiting, gives every part not yet downloaded its attempts back (a part left waiting by failed jobs can have used all 3), queues one download job and records an `export_download_retried` event. An export whose every part is downloaded but whose finish failed is retried the same way: the job only finishes it. It never changes a part's downloads used or sign-in prompts and never touches a downloaded part or its file. An export that is already downloading again is left as it is, and two presses at once queue one job.
- Google often asks you to verify it's you before a download, sometimes by asking for the password again when a part's link is clicked (in the same tab or a new one). The job pauses, raises an alert linking to the Remote browser page for that account (emailed to the owner when Resend is set up, otherwise shown on the status page), and resumes after you sign in. Each part click and each prompt is recorded as an event in fixed words with the minutes since the previous click and the last answered prompt, so the export's history shows how long Google's window is ([browser.md](deploy/browser.md#reading-googles-verification-window-from-the-event-log)). The job downloads one part of an export at a time and clicks nothing while it waits at a prompt ([browser.md](deploy/browser.md#one-part-at-a-time-per-export)). Such a prompt does not use up one of the part's attempts, but the click still counts as one of Google's downloads; if the part's download starts by itself once you have signed in, the job keeps it rather than clicking again.
- When the status check reads Google's own count of a part's downloads (which includes downloads made outside Darkroom), a part not yet downloaded takes Google's count as its count toward the 5, lower or higher, except while the part is downloading (Google's count may not include that click yet, so it can only raise) and while a download job for the export is open; the download job reads the count again before each part's first attempt in a job and sends it with the attempt. When Google's count is unknown, Darkroom's own count stands.
- Alerts repeat at 24 hours and again at 4 days, so an export never expires unnoticed. An alert about an export that is about to expire is closed, before the alert tick sends it again, once the export has expired or been downloaded.

**Resilience**

- All page selectors live in one module, so a Google UI change is a one-file fix.
- Every failure saves a screenshot and page snapshot, linked from the alert and the status page.

## Ingest pipeline

**Current implementation:** `originals/`, `google-only/` placement and external-library rescans below remain live until migration. The #259 target replaces them with API uploads, owner-scoped receipts and verified temporary retention; see [the import protocol](design/immich-managed-storage.md#3-import-and-verification-protocol).

Every photo, from either source, ends up in one per-person index with a hash, a fingerprint, a capture time and a location. Nothing a later part or the export's finish could still need is deleted: a part is read as it downloads, and its scratch copies (short-lived copies of zip entries the part's zip still holds) are deleted after each batch. A part's zip is freed once its proof holds (phase 2 of [per-part ingest](design/per-part-ingest.md), #487: every entry has a verified outcome, what still waits is copied into the held store first, and the delete is journalled), and the held copies once the export is imported and every held item's outcome is verified again. In the owner's words (#424, decisions 1 and 4): "Free a part's zip once its proof passes (amend promise 2 and the #259 retention clock): yes (phase 2, PP-10)." "Held copies after the export completes: free them at completion, not after 14 days. This differs from the design's recommendation (14 days). It also deletes staging before the 14-day rule, so the promise 2 amendment for decision 1 must cover the held store too, and PP-8 and PP-10 need to say what proves it is safe to free at completion (every held item decided and placed or recorded)." The design advised keeping held copies 14 days; the owner chose completion (docs/DECISIONS.md). A held copy whose item has no decision of its own (a repeat of an earlier export, or an item only in Trash) is kept. A zip whose proof doesn't hold, and review holds, stay until 14 days after the export is finished. Phase 2 stays off for Immich-managed imports until the #259 design's recovery-point proof exists.

**Immich assets (continuous)**

- A reconcile job polls Immich for each person's new or changed assets: hourly as the fallback, and at once when a check run every minute (one small search per person for assets updated since that person's last reconciled window) finds one Darkroom does not already hold or did not upload itself. That woken run handles only those people's new assets; the retries and the backfill stay with the hourly run (#793), except that turning on a person's Immich backfill, or Run all now, runs the backfill for the people asked for at once. Assumed (to confirm in the spike, [#202](https://github.com/AnthonyPluth/Darkroom/issues/202)): the API lists a user's assets with a stored SHA-1 checksum and tells uploads from the Immich app (device assets) apart from assets of an external library.
- For each new asset it reads the original from Immich, checks the bytes against the stored SHA-1 (assumed to be the original's SHA-1, #202), writes the original once to the person's `originals/` and indexes it: fingerprint, EXIF time and GPS. It also writes a transient copy for each Pixel that serves the person.
- Never modifies or moves an original once it is saved. Immich moving or deleting its own file, or the iPhone clearing the photo, does not touch the copy.

**Takeout side (per export)**

1. **Read each part as it downloads** (#424). A part is queued when it is downloaded and checked, and parts ingest one at a time per account, in any order, with a part of a later export waiting for the earlier exports of the account. Darkroom lists the part's entries into a ledger, keeps each sidecar's text there and streams the media into a scratch folder a batch at a time, so there is no full staging copy of the export. Once the part is ingested and its proof holds (every entry placed, held for review, skipped by an automatic, unreversed decision or copied into the held store, each verified on disk, and every sidecar's text recorded), its zip is freed at the next import tick (#487). Takeout can put a photo in one part and its JSON sidecar in another: a photo pairs with a sidecar from any part read so far, and an item that needs something from a later part (its sidecar, an edited copy's original, tier 2's check against the export's other items) is held and decided when the export finishes, after its last part is ingested. A finish a restart or a crash stops part-way picks up at its first unfinished item (#647): an entry measured and saved is not measured again, decided entries and filled sidecars stay as they are, the count of unreadable and repaired sidecars carries on from the last sidecar counted, and an upload to Immich with a committed receipt is not sent or read again; it produces the decisions, files and counts an uninterrupted finish does. An export that had started unpacking before this was built (stage `unpacked` or later, or a staging folder) finishes the old way, with all its parts unpacked together into staging; one that had not started, including one that failed before unpacking, is read part by part. The route is decided once per export and recorded.
2. **Pair** each media file with its JSON sidecar. Takeout truncates long names and adds suffixes such as `-edited` and `(1)`, so follow the matching rules immich-go already implements rather than inventing new ones.
3. **Read metadata** from the file's EXIF, with what the person corrected in Google Photos winning (#438): `photoTakenTime` (UTC), `geoData` (location; `geoDataExif` only when `geoData` is zero) and description. A place the sidecar has replaces the file's own EXIF place in the record. A date corrected in Google Photos (a `photoTakenTime` more than 14 hours from the file's own capture time) is carried into XMP only: the record's capture time stays the file's own, so matching against the phone copy and the `google-only/YYYY/MM/` folder use it (see Time zones). A sidecar value that agrees with the file's changes nothing. The EXIF value is the fallback where the sidecar has none. A sidecar is read as UTF-8, or as UTF-16 when it starts with a UTF-16 byte-order mark or its first bytes are UTF-16 text; a UTF-8 byte-order mark is dropped. Bytes that are not valid in that encoding are replaced (the time and place survive; a caption may show a replacement character, which then reaches the photo's XMP), and the run counts the sidecar as repaired. Replacing rather than guessing a legacy encoding such as Latin-1 or cp1252 is #443's choice, and repairing such captions is out of its scope. Read with a guessed encoding, a broken UTF-8 file would turn every accented character into the wrong one. A sidecar larger than 1 MiB, one that can't be opened as a plain file in staging, or one whose text still isn't a JSON object is treated as absent: the photo is imported with what its own file says, and the run counts the sidecar as unreadable. An error reading a sidecar that is there (an I/O error) fails its item instead, so a retry can import it later. The `import_done` event names both counts in fixed words, and neither names a file.
4. **Fingerprint**: SHA-1 of the file bytes, a perceptual hash (pHash and dHash) for images, duration for videos. Near-duplicate groups are built from the two hashes and only ever suggest: they confirm nothing and never feed eligibility.
5. **Dedupe** against the person's index (next section).
6. **Place** Google-only items in the person's `google-only/YYYY/MM/` folder. Fill metadata gaps with XMP sidecars, never by rewriting files.
7. **Rescan** that person's Immich library through the API, then report counts.
8. **Clean up**: for a per-part export, each zip as soon as its proof holds (step 1), the held copies once the export is imported and every held item's outcome is verified again, and any zip still kept and the review holds 14 days after the export is finished; for an export read the old way, or an Immich-managed import, its staging and zip parts 14 days after its import finished (a managed import's ZIP instead goes as soon as every photo in it is confirmed in Immich or copied into the held store, and its held copies and resolved holds as soon as Immich confirms their photo; see Disk retention).

**Time zones**

- Store every capture time as UTC plus an offset. Use the EXIF offset when present, otherwise look it up from the GPS position, otherwise mark it unknown.
- A Takeout item whose EXIF has a wall-clock time but no offset and no position, and whose sidecar has a `photoTakenTime` instant (#437): the two agree when the wall clock minus the instant is a whole number of quarter hours, give or take 2 seconds of rounding, between −12:00 and +14:00 (the offsets in use today, half- and quarter-hour zones included). Then that difference is the offset (`time_source` `sidecar_offset`), the EXIF wall clock is kept and the instant is that wall clock at that offset; the difference wins over an offset looked up from the sidecar's position. Otherwise the two disagree (a scan dated by the scanner, a date corrected in Google, #438) and are never mixed: the record keeps the EXIF wall clock with no instant and no offset (`unknown`), so the dedupe tiers and the `google-only/YYYY/MM/` folder use the wall clock alone, and the sidecar stays in `sidecar_json`. Nothing guesses a zone. The managed capture time of an Immich-managed upload or backfill reads the same difference when no place is known (2026-11-29, `docs/DECISIONS.md`); with a place, the place's zone must agree.
- A managed photo held `unknown_offset` whose clock and Google's instant disagree entirely (a hand-set date, #536) may be released by the owner with "Use Google's time" on its Held photos card: Google's instant is taken as the capture time at +00:00 and the hand-set clock is ignored, in the upload's XMP only and never in the media bytes; it is offered only where Google has an instant and the two do not agree by a real zone offset, and is not offered (and is refused) when the place Immich would show is in another zone then (`docs/DECISIONS.md`, "Use Google's time").
- A managed photo whose file has no clock at all and whose Google capture time is usable (a real time from 1900 to a day ahead, not zero) takes Google's instant as its capture time at +00:00 when it is first worked out, with no card and no button, and a photo already held for that reason is released the same way by the next release tick; it is recorded as `google` (not an owner's choice) with a `managed_hold_auto_google` event. A file that has a clock but no offset, and a file with no clock and no usable Google time, still go to review (owner decision of 2026-12-01, "if there's no time on the photo clock and a time is provided by Google, just use the Google time and exclude the photo from review", recorded on [#536](https://github.com/AnthonyPluth/Darkroom/issues/536#issuecomment-7314713007); `docs/DECISIONS.md`, "A file with no clock takes Google's time at once").
- A managed video whose own time is a UTC instant with no zone, and is under 5 seconds from a usable Google capture time, is treated the same way and is not held; a wall clock under 5 seconds from a whole zone offset away from Google's instant takes that offset (owner decision of 2026-12-02; `docs/DECISIONS.md`, "A clock that agrees with Google's time to under 5 seconds is not held").
- A managed file whose own time is a UTC instant (a video's QuickTime date) with no place giving a zone, and no usable Google capture time, is never held for want of an offset: that instant is its capture time at +00:00, carried in the upload's XMP only; a Live Photo's video takes its still's offset instead when the still has one. Photos already held for that reason are released by the next release tick (owner decision of 2026-12-04, "We know what time the photo was taken in UTC"; `docs/DECISIONS.md`, "A file's own UTC instant is its capture time").
- A managed file with no clock of its own (no wall clock, no UTC instant) and no usable Google capture time, whose name is a Pixel camera name (`PXL_YYYYMMDD_HHMMSSmmm`, with any suffix such as `.MP`, `.PORTRAIT`, `~2` or `-edited` before the extension), takes the name's time as its capture instant: Pixel camera names are in UTC, so it is taken at +00:00 (or at the zone of a known place at that instant, as for Google's time), carried in the upload's XMP only, recorded as `filename` with a `managed_hold_auto_filename` event. The name must be a real date and time from 1900 to a day ahead. A file's own clock and Google's usable time keep their precedence, and no other timestamped name (`IMG_`, `VID_`, `Screenshot_`, WhatsApp) is read. Photos already held `no_instant` or `unknown_offset` for that reason are released by the next release tick (owner request of 2026-12-04, "the filename has the timestamp - could we just use this instead?"; `docs/DECISIONS.md`, "A Pixel file name's UTC time is the capture time").
- A file with an instant of its own (an EXIF offset, a looked-up offset, a video's QuickTime UTC date) keeps it whatever the sidecar says (#438): Google's corrected date never replaces the matching time. It is carried into XMP only, and is recomputed from `sidecar_json` there. A QuickTime video (a UTC instant) whose place Google moved across zones likewise keeps the file's own wall clock, offset and month folder; only the corrected place is carried.
- Items indexed before #438 keep the place they were given until their file is read again; a Google edit they already had is not applied to them.
- A sidecar a Live Photo video borrows from its still (#442) only fills what the video lacks: it corrects no place or date the video has (#438), in the record and in XMP, at placement, in a later refresh, in a reassign and in the carry before a losing copy is deleted (the row records it in `media_items.sidecar_from_still`, migration 0041; a later export that replaces the sidecar JSON decides by its own provenance and the flag is stored with the JSON it describes, either way, and a refresh still never writes a date or re-adds a removed value). Known limitation: an own sidecar that arrives later does not correct a place the borrowed one carried that differed from the video's own GPS, because a refresh only updates what Darkroom wrote. Likewise, when a later export gives a video its own sidecar in place of the one it borrowed, the stored JSON is the incoming one whole (not the baseline of item 71), so a value only the borrowed one had is not kept; in every other provenance change the baseline is kept as before; if the video's own place or description first arrives in a still later export, the sidecar already holds the earlier kind's value and the refresh does not replace it.
- A file whose time came from a lookup on its own GPS (`gps_lookup`) keeps that lookup and its instant at the file's own position even when the sidecar's place replaced the record's place (#438): the phone index resolves the same wall clock there, and matching must see the same time on both sides.
- What is carried into XMP follows the same rule, for a Takeout copy's own sidecar and for a matched phone original's (#438): a place the sidecar has that differs from the file's own GPS is written, and so is a `photoTakenTime` more than 14 hours from the file's own date, as `DateCreated`, judged against the file's capture time at the file's own place (what the index resolves, `media.date_corrected_by`; a wall clock that two instants could mean, in a daylight-saving overlap, is a correction only if both are more than 14 hours away; with no position and no offset at all, only if every offset from −12:00 to +14:00 leaves it more than 14 hours away, so a wall clock is never compared to UTC directly), so a place Google moved is no date correction by itself; a date the file lacks is still written only for a Takeout copy. A correction takes the zone of Google's position, the file's position or the file's own offset; with none known it is written as the clock with no offset, never `+00:00` (#445). Never over a value already in the XMP, and never into the media.
- For a still, a `CreateDate` without a `DateTimeOriginal` or `CreationDate` (what a scanner or an editor writes) is no capture date when the sidecar has an instant: the sidecar's time is used, and the placed copy's XMP gets that date. A managed upload with no place takes that `CreateDate` as the photo's clock when it and the sidecar's instant differ by a real zone offset (DECISIONS, "Google's time sets the offset when no place is known"); the record is unchanged.
  The XMP date (`XMP-photoshop:DateCreated`) is written as the local time at the position's offset when there is a position (the sidecar's, else the file's own), and as the UTC clock time with no offset when there is none (#445); Darkroom never writes an offset it did not look up.
- A video's QuickTime creation date (exiftool's `QuickTime`, `Track…` and `Media…` groups) is already UTC (#436): it is stored as that instant (`time_source` `quicktime_utc`), with the offset of the GPS position at that instant (EXIF, or for a Takeout item the sidecar's) or none, and a wall-clock time only when the offset is known. A date that carries its own offset (Apple's `Keys:CreationDate`, an EXIF date with `OffsetTime*`) wins over it; a QuickTime date of zero or 1904-01-01 is no date. Items indexed before #436 keep the time they were given until their file is read again. `python run.py reread-video-times --apply` (#452) re-reads the phone index's videos once and corrects only their time fields, where the new reading is a QuickTime UTC date. It is run before the Takeout import (`docs/runbook.md`).
- Waypoint needs this to match photos to trips that cross time zones.

## Legacy library import (#217)

**Current implementation:** #259 keeps legacy input read-only but proposes importing missing resources into Immich rather than making new permanent `originals/legacy/` copies. Existing records, sources and Pixel obligations need the explicit migration in the design.

Each person may have a folder of photos from the old Google Photos sync. It is imported once, per person, after that person's Takeout import, and never changes.

- **Source:** `python run.py import-legacy --person SLUG --dir /path` sets the person's legacy folder (an absolute path that overlaps neither the photo folder nor another person's legacy folder) and imports it. Darkroom only reads it: no write, rename or delete, and the Semgrep rule `darkroom-originals-read-only` covers it. It should also be mounted read-only into the container; that is deployment configuration, not added yet. Links and hidden files are skipped.
- **Matching:** each file is fingerprinted (SHA-1, perceptual hashes, EXIF) and goes through the existing dedupe tiers against what proves Google has a photo of that person: the Takeout items of the Google accounts that serve them, and their originals that an unreversed automatic tier 1 or 2 decision confirms. A file is `matched` at tier 1 or 2 (proven in Google) and `unmatched` otherwise, including a tier 4 near match, which stays for review. A file that cannot be read or copied is `failed`. A camera RAW file (`.cr2`, `.cr3`, `.nef`, `.nrw`, `.arw`, `.srf`, `.sr2`, `.raf`, `.orf`, `.rw2`, `.pef`, `.srw`, `.raw`; not `.dng`) gets no perceptual hash and matches only another RAW at tier 2, never the JPEG or HEIC of the same shot (#439): a RAW whose only proof is that JPEG is `unmatched`, so it is copied into `originals/legacy/` and offered to the Pixel queue, while a RAW with the same SHA-1 as a proof is still `matched` at tier 1. Before #439 such a RAW matched the JPEG at tier 2 and was only recorded. The accounts that count are those that serve the person now plus those of imported exports they own. Another person's Takeout never counts.
- **Result:** every file is recorded once in `legacy_files` with its status, tier and the item it matched. An unmatched file gets a copy under the person's `originals/legacy/` (written once through `paths.write_once`, named with a SHA-1 prefix) unless the person already has an original with the same SHA-1. A matched file is only recorded.
- **Pixel queue:** an unmatched original is offered to a `PixelQueue` (a narrow interface). `import-legacy` uses `PixelFolderQueue`, which calls `pixel_folder.queue` for every Pixel that serves the person; the Pixel job (hourly, and at once when an Immich reconcile or the backfill queues a copy, #793, or a Pixel or the folder limit is changed) copies it into each folder within the size cap. Every run offers every unmatched original again, so a Pixel added later gets the files already imported (queueing is idempotent per Pixel). A person no Pixel serves queues nothing, and `legacy-report` says no Pixel serves them. A queue error marks the file failed, to be tried again.
- **Report:** `python run.py legacy-report` prints, per person, how many legacy files are matched, not in Google, sent to the Pixel folder and waiting for it. Failed files count as not backed up. Whether "everything is backed up" is true is the not-backed-up count (unmatched plus failed) reaching zero.
- **Re-runs:** a file already recorded is not read again, so a second run changes nothing; a new, failed or changed (size or time) file is handled again, and an earlier copy in `originals/legacy/` stays. A matched file is checked every run: when the match that proved it is reversed, it becomes unmatched, is copied and offered to the Pixel queue (owner decision 3). A file that stops being media loses its record. The queued count comes from the Pixel copies that exist for Pixels that serve the person now.

## Dedupe rules

**Current implementation:** these tiers remain relevant, but the local-path placement/deletion consequences below are not the #259 target. The [quality proposal](design/immich-managed-storage.md#5-matching-and-the-higher-quality-rule) distinguishes exact-byte receipts, accepted policy matches and owner-resolved Immich duplicates. It does not authorise deleting an Immich asset.

The original from Immich always wins. A Takeout copy only adds a file when nothing matches, plus any metadata the original lacks. Immich won't do this for us: external libraries deliberately allow identical files in different locations.

Matching runs against everyone the export's Google account serves, in this order, and stops at the first hit:

| Order | Match when | Result |
| --- | --- | --- |
| 1. Exact | Same SHA-1 | Skip the Takeout copy. Copy Google-only metadata (location, description) to an XMP sidecar if the original lacks it |
| 2. Same shot | Same capture time to the second (sub-second when both have it), same camera make and model, and same dimensions (photos) or duration (videos), with exactly one candidate. Two or more candidates, such as a burst, go to review | Same as exact |
| 3. Edited copy | A Takeout `-edited` file whose pair matched at 1 or 2 | Skip by default. Setting: keep as its own asset |
| 4. Likely re-encode | Perceptual hash within threshold and capture time within 2 seconds | Review queue, never auto-skipped |
| 5. No match | Nothing above | Google-only: placed in `google-only/` with sidecar metadata |

**Rules**

- Dedupe auto-deletes nothing. Every decision is stored with its tier and reason, and can be reversed from the review queue. The one deletion that follows a match is resolving a Takeout copy once the Immich original arrives (below).
- A matched item belongs to the person whose Immich user holds the original (assumed to be the asset's owner, #202). A Google-only item goes to the person who owned the export when it was created (the account's default person at that moment; old exports without an owner use the current default) and can be reassigned from the review queue. Matching never crosses Google accounts, so the same photo can still land in two people's libraries, for example from a shared album.
- A tier 1 or 2 match also records that Google has the original (`confirmed_in_google`). No iPhone deletion rests on it any more, since Immich's own app clears photos. The flag is the signal for pruning a Pixel's transient folder (decided on [#199](https://github.com/AnthonyPluth/Darkroom/issues/199), question 6): only an unreversed automatic tier 1 or 2 decision counts, and waiting up to about two months for a Takeout export is acceptable because the Pixel has the space.
- Tier 2 needs exactly one candidate both ways: when another item of the same export also qualifies for the same Immich item, both go to review. An edited copy (`-edited`) is never matched at tier 2, since it would prove only that Google has the edit; byte-identical copies still match at tier 1.

## Storage, Syncthing and Immich

**Current implementation:** this folder tree and external-library configuration remain in use until the [#259 migration](design/immich-managed-storage.md#9-migration-and-rollback-sequence). The target has no active permanent `originals/` or `google-only/` tree, no rescan destination for new imports and no direct Immich storage mount in Darkroom.

Each person gets one folder tree on Unraid, and the originals in it are written once (never modified or moved; the only one ever deleted is an Immich original that loses to a better Takeout copy, below). Darkroom is the only thing that writes to these folders. Immich's own upload storage is separate from them (assumed, #202).

```text
/mnt/user/photos/
  <person>/
    originals/          Copied once from Immich by Darkroom, never changed
    google-only/YYYY/MM Items found only in Takeout
  _pixels/<pixel id>/<person>/   Copies on their way to a Pixel, one part per person it serves (#216)
  _inbox/<person>/      Downloaded Takeout parts and staging
  _browser/<account>/   Saved browser profiles
```

**Syncthing**

**Current implementation:** Syncthing is installed and configured by hand as described here. Under #284 Darkroom runs and configures it ([the design](design/single-container.md#7-syncthing-integration)); the rules about Send Only, pruning, the cap and `*.xmp` stay the same.

- Unraid shares each Pixel's transient folder with that Pixel as Send Only, so nothing on the Pixel can change Unraid's copy. The Pixel keeps its Syncthing app and settings. Pixels have limited space (about 128 GB), so the folder is not a permanent store: photos wait there until Google Photos has backed them up, then leave the synced folder.
- Pruning is Darkroom deleting the transient per-Pixel copy: removing a photo from a synced folder removes it from the Pixel on the next sync, so Syncthing carries the deletion. This is a deletion path on Unraid that may touch only the per-Pixel folder, never `originals/` (promises 1 and 2 in AGENTS.md are restated for it), and it has its own check: Semgrep's `darkroom-pixel-prune-one-remover` and `darkroom-pixel-prune-one-caller`, and `tests/test_pixel_paths.py` (#216).
- The signal for when Darkroom may delete is the Takeout match: the item's `confirmed_in_google` (an unreversed automatic tier 1 or 2 decision), not a fixed delay, a report from the Pixel or a manual check ([#199](https://github.com/AnthonyPluth/Darkroom/issues/199), question 6). Up to about two months of waiting is acceptable. Removing a photo from a device doesn't remove the Google Photos copy once it has been backed up (confirmed by the owner). The deletion never touches `originals/`, which keeps the permanent copy. Confirmation has to be per destination Pixel and Google account, not a single per-item flag, so that a match in one account doesn't empty the folder of a Pixel that backs up to another (#199, owner decision 1). Darkroom keeps one `pixel_copies` row per Pixel and photo, and prunes a copy only on an unreversed automatic tier 1 or 2 match in the Takeout of that Pixel's Google account, for the same person (#216). A photo that arrives through Immich is sent even when a match already exists (owner decision 5), so its copy is pruned only once Google has it after the copy was placed: a match from a Takeout that Google created since, or a later Takeout that contains it again.
- The folder is capped by size (the Pixel folder limit on the Settings page, default 50 GB): photos are copied oldest first while they fit, and the next ones wait until earlier ones are pruned. A photo larger than the cap goes in only when the folder is empty. Reversing the match of a pruned photo puts it back in the queue, copied again from `originals/`. A Pixel can't be deleted while anything is queued for it or in its folder (#199, owner decisions 3 and 4). The job runs hourly, and at once after the limit is changed or a Pixel is added, paired, given another account or people, unpaired, deleted or has its folder shared again. A lower limit removes nothing: it only makes the next photos wait.
- The permanent copies are copies, not hardlinks: the transient folder and `originals/` are separate files.
- A Pixel copy's modified and access times are the photo's recorded capture instant (`media_items.captured_utc`), or, for a photo with no clock of its own (a screenshot, an image from a message), the time Immich gives it (its `dateTimeOriginal`, else its `fileCreatedAt`), recorded as `media_items.immich_taken_utc` when the reconcile stores or catalogues the photo, or read once from Immich when a copy needs it and none is recorded (a photo Immich gives no time is recorded as having none, `pixel_folder.IMMICH_TIME_ABSENT`, and a recorded time that can't be used is not asked for again). Never a time after the run, and never a time Darkroom wrote or fetched a file; with none of these, the copy keeps the time it was written. Syncthing carries the modified time to the Pixel, and Google Photos dates a file with no EXIF clock by it. The time is set on the staged copy before it is published, and each hourly run, after every Pixel is pruned and filled, resets a placed copy whose modified time differs, for at most `pixel_folder.RESTAMP_SECONDS` (300 s; the rest wait for the next run): first every copy whose time is recorded, then those that need Immich's, starting each hour at a different one of them, and after a failed read of a person's Immich none of that person's others that run, only for a plain single-linked file in that Pixel's folder, opened without following links, with the size and SHA-1 Darkroom recorded; it changes no bytes and deletes nothing.
- Deleting or clearing a photo on an iPhone never reaches `originals/`: Darkroom only reads from Immich and writes copies.
- Add `*.xmp` to Unraid's `.stignore`, so the service's sidecars never sync to the Pixels.
- Möbius Sync comes off the iPhones when Immich's app is backing them up, so no phone is left uploading through both.

**Shared Pixels (optional)**

- By default each Pixel serves one person and backs up to that person's own Google account. Optionally, a Pixel can serve several people, set per Pixel in the web UI. The Pixel's transient folder must be turned on for backup in Google Photos there; how it is laid out for several people is left to the implementation issue.
- Google Photos on a Pixel backs up to one Google account, so everything that Pixel uploads lands in that account.
- No tags are written into files. Darkroom knows each original's owner from the Immich user that holds it, and Takeout copies match back by hash.

**Immich**

- One Immich user per person, and one external library per person owned by that user. The owner can't be changed after creation. Each person's iPhone backs up to that user with Immich's own iOS app, into Immich's own storage.
- Import paths: the person's `google-only/` folder. Whether `originals/` is imported too is for the spike to settle ([#202](https://github.com/AnthonyPluth/Darkroom/issues/202)): the app's own uploads already show in Immich, and importing the copy would show each photo twice. One library can hold several paths.
- Exclusion patterns: `**/.stfolder/**` and `**/.stversions/**`.
- Mount the photo share read-only in Immich. That keeps Darkroom as the single writer to it and blocks deletes from the Immich UI.
- Darkroom triggers a library rescan after each ingest. A nightly scheduled rescan is the backstop.
- Immich's iOS app does the backup and the clearing. Darkroom doesn't see or gate what it clears from a phone, and ships no app. iCloud Photos must be off on these iPhones: with it on, clearing a photo on the phone also removes it from iCloud and every other device.
- Clearing a photo from an iPhone with Immich's own function can happen at any time, with no Takeout wait, and Darkroom plays no part in it: Immich's app decides. The owner accepted the gap this leaves between Immich and Google Photos (via the Pixel), expected to be an hour or two at most (#199). Until Google has the photo, Immich's copy plus the copy in `originals/` are the only copies, so Immich's library and the Unraid share need to be durable (redundant storage and a backup).

**Assumptions about Immich to confirm in the spike ([#202](https://github.com/AnthonyPluth/Darkroom/issues/202))**

None of these has been checked on the running server; the design relies on them and the spike either confirms or changes each.

- The API lists a user's new or changed assets, and can tell the Immich app's uploads from external-library assets.
- The stored checksum is the SHA-1 of the original's bytes, and the original downloads byte-identical.
- Which photos "clear backed-up photos" removes, for example RAW+JPEG pairs and Live Photos, and how reliable the iOS background backup is.
- Whether importing `originals/` as well as Immich's own uploads shows duplicates.

## Web UI and notifications

Day to day you only hear from the service when it needs a sign-in or has finished an import. Everything else lives on its status page.

**Web UI** (internal only, Traefik + Pocket ID, `parents` group, reachable remotely over Tailscale)

- **People:** each person's Google accounts, Pixels, Immich user and session status, and for each person the Immich controls: where the person's new imports go (read only: Immich-managed imports are always on for a person who has a valid Immich user and key, and the card says why one is not ready yet) and the backfill (start or stop, progress and exceptions, the same as `run.py managed-backfill`). `python run.py managed-parity --person <slug>` (CLI only) is the read-only per-person parity and exception report the cutover needs (#652; `docs/runbook.md`). The per-iPhone check-in, uploads pending and photos eligible to delete went with the iPhone app (#201); a changed People page needs the owner's sign-off first (AGENTS.md, promise 6).
- **Exports:** schedule end date, last and next export, download progress per part.
- **Imports:** counts added, skipped as duplicates, sent to review, and missing GPS; the summary line also names the items already imported by an earlier export.
- **Review queue:** side-by-side thumbnails for likely re-encodes. Keep both, skip, or undo any past decision.
- **Same-shot photos (removed, #689):** a photo that looks like one Immich already holds with other bytes is no longer held for a decision; it uploads like any other photo (the owner's decision of 2026-12-02, relayed; the owner signed off the resulting screens "as shown" the same day, relayed, and agreed that the backfill's Live Photo edited copies upload too, as compounds). Exact duplicates (the same bytes), upload verification and trash safety are unchanged. A photo held by an earlier version is released and uploaded on the next finish tick. See [design/web/10-same-shot.md](design/web/10-same-shot.md).
- **Move photos (#669):** at `/transfer`, in the navigation. The signed-in person sees the cameras (EXIF make and model, with an "Unknown camera" group) found in their own Immich library with a count and sample thumbnails, then a grid of one camera's photos (all ticked, a date range, a receiving person who has an Immich key) and a summary of what a move will do. "Move N photos" asks again, then plans the move (the signed-in person's own photos only, at most 1000 at once, to one other person with an Immich key); planning writes only Darkroom's own ledger and sends nothing to Immich. The `transfers.tick` job then copies each photo into the receiver's library, checks the copy and only then moves the source to Immich's trash (docs/DECISIONS.md, "The transfer engine" and "Starting a transfer and watching it"). A progress page shows each photo's state and reason, and "Recent moves" lists the person's last moves. Thumbnails come through a session-authenticated proxy that serves only the signed-in person's own photos (a photo already moved is shown from the cache through the person's own transfer record), so no Immich key reaches the browser; the custody check runs on every request, the library listing is kept in memory for about two minutes per person, and each thumbnail is kept as derived data under `<data dir>/cache/transfer-thumbs/` (safe to delete, size-capped, never in a person's originals or the share).
- **Immich check (approved 2026-12-01, relayed):** at `/immich-check`, linked from Status. The signed-in person's own parity report in plain words and read only: the counts that match, that disagree and that are waiting or held, what disagrees and why, and where each waiting photo can be settled. It runs the same code as `python run.py managed-parity` but as a quick check (at most 200 records, no download of originals, cached for 60 seconds); the command is still the full check (docs/runbook.md, "Immich parity report").
- **Remote browser:** the noVNC view, embedded, for sign-ins.

The web UI is dark mode only: one theme, with no light theme and no theme switch.

**Alerts** — an alert is recorded as an event and shown on the status page. When Resend is set up (`RESEND_API_KEY`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO`; [docs/deploy/alerts-email.md](deploy/alerts-email.md)) it is also emailed to the one owner address; without it nothing is delivered and the event is `alert_disabled`. The events below keep their timing. An alert carries only its kind and an id, never an email address, name or file name, and the email carries only the kind's fixed title, a fixed line and a link to `DARKROOM_PUBLIC_URL`.

| Event | Alert |
| --- | --- |
| Sign-in or verification needed | Immediately, repeated at 24 hours and 4 days |
| Export imported | Summary: added, skipped, in review, missing GPS |
| Originals unmatched after a full export cycle | Per person and Pixel: check that the Pixel's transient folder is backed up in Google Photos |
| Schedule ending | About 3 weeks before, then a confirmation once renewed |
| Schedule renewal failed | When the renewal fails, or the owner finds no new schedule in Takeout after an unconfirmed one: it did not happen, is not retried and the end date stands; once the schedule has ended, Create schedule makes a new one. It replaces the ending alert (a deliberate departure from #40's "leave the ending alert open", whose text promises a renewal that will not come), repeated at 24 hours and 4 days. Renew now (the Exports page's button, or the account's schedule route) queues a new attempt on request (the Renew now row of the Takeout jobs table) |
| Schedule renewal not confirmed | When Darkroom cannot tell whether the renewal worked (Takeout did not confirm it, or the worker was lost): look in Takeout and answer on the Exports page. "Takeout has the new schedule" records it (ending a year after the renew job started, which must be after the current end) and confirms it like a renewal; "Takeout has no new schedule" turns it into "Schedule renewal failed". Darkroom does not retry, so it creates no second schedule. Same repeats |
| Failure (download, unpack, page change) | Immediately, with a link to the screenshot |

## Data model

**Current implementation:** these are the existing records. #259 proposes additive asset/resource and receipt references before removing local-path dependencies; it preserves decision, `duplicate_removals` and `pixel_copies` history. No schema or historical migration changes in the design task.

A single database is enough: SQLite by default, in the data folder, or PostgreSQL when `DATABASE_URL` says so ([docs/deploy/postgres.md](deploy/postgres.md)). Photos never enter it, only their index and the decisions made about them.

| Entity | Key fields |
| --- | --- |
| Person | name, Immich user ID, Immich API key (secret), originals path, google-only path |
| Pixel | name, Syncthing device ID, Google account, people served (one by default, several optional), transient folder (`_pixels/<id>/`) |
| PixelCopy | Pixel, media item, person, state (queued, placed, pruned), name in the folder, size, SHA-1, queued, placed and pruned at, times re-queued, always send (#216) |
| ImmichAsset (replaces PhoneAsset) | person, Immich asset ID, stored checksum, SHA-1 of the copy, copied to `originals/` at, copied to each Pixel's folder at |
| GoogleAccount | email, default person (owns Google-only items of exports created while they were the default), browser profile path, session state (ok / needs sign-in), schedule end date |
| Export | account, kind (initial full / incremental), ready at, expires at, part count, status |
| ExportPart | export, part number, size, downloads used (of 5), status |
| MediaItem | person, source (Immich / Takeout), path, SHA-1, pHash, dHash, capture time (UTC) + offset, dimensions or duration, camera make and model, latitude, longitude, GPS source (EXIF / Google / none), confirmed in Google (yes / no; the signal for pruning a Pixel's folder, #199), raw sidecar JSON |
| DedupeDecision | Takeout item, matched item, tier, reason, decided by (auto / you), decided at |
| DuplicateRemoval | person, the Takeout decision, kept and removed item with their paths and SHA-1, the removed copy's source, rule (identical / phone better / Takeout better), tier, state (pending / removed / refused), reason, created and removed at |
| Event | time, type, subject, detail. Feeds alerts and the status page |

The `Device` records (iPhone name, sign-in token, last check-in) and the push tokens went with the iPhone app (#201, migration 0025).

## Deployment and stack

**Current implementation:** the access table and admin/rescan key below describe today's service. Under #259, Immich owns its own storage exclusively; Darkroom retains only its service state and transient working/Pixel folders and uses per-person API keys. Container mounts and obsolete settings change only in approved implementation follow-ups.

#284's target is one container that also holds the browser worker and Syncthing ([design](design/single-container.md#3-target-architecture)); the table and notes below describe what is deployed today.

Same stack and repo conventions as Waypoint and Runway (AnthonyPluth/Waypoint, AnthonyPluth/Runway), so the same tooling, CI and Claude setup carry over. Two containers on Unraid, from one repo.

| Component | Runs | Access |
| --- | --- | --- |
| `darkroom` | Web UI, API, reconcile and ingest worker, scheduler; the Playwright job runner with Chromium on Xvfb and noVNC, started by its init (the separate browser container was removed, #327, and the app-only image, #400) | `photos/` and appdata read-write; Immich's API |
| Syncthing on Unraid | Sends each Pixel's transient folder to that Pixel, Send Only | The transient folders, read-only |
| Immich (existing stack) | Library, search, map, and the backend for the iPhones' Immich app | `photos/` read-only; its own upload storage |

**Stack**

- Backend: Python 3.15, Poetry, SQLAlchemy + Alembic on SQLite (the default) or PostgreSQL, in-app OIDC sign-in with Pocket ID (as Waypoint does). A web session lasts until sign-out, an admin revoke (`run.py revoke-sessions`) or loss of access, which a daily background check against the provider's refresh token detects; a session the provider gave no refresh token for ends after 30 days.
- Frontend: Svelte 5, Vite, Tailwind 4, bits-ui.
- Browser: Playwright for Python.
- Media: exiftool for EXIF and XMP sidecars, Pillow + imagehash for perceptual hashes, a GPS-to-time-zone lookup library.
- Quality: ruff, mypy, import-linter, Semgrep, pre-commit, coverage, plus `CLAUDE.md` / `AGENTS.md`.

**Runtime notes**

- Chromium starts only for a job and exits afterwards, so the browser container sits idle almost all the time.
- Internal-only Traefik route, reached remotely over Tailscale. The noVNC view sits behind the same sign-in.
- Immich keys: an admin key for library rescans, and a per-person key for reads (a non-admin user's key with exactly an approved set of grants, or an administrator user's own key with any grants: #620), including the reconcile job's reads of originals, which can be several GB for a video.
- The iPhones talk to Immich, not to Darkroom, so Darkroom's own route carries no upload traffic.

## Risks and mitigations

The table below describes the current copy-based safeguards. The #259 target removes the independent `originals/` copy and requires verified API receipts plus Immich database/media backup and a rehearsed restore. It cannot reuse the current local-copy mitigation as a backup claim. [The design](design/immich-managed-storage.md#6-replacement-safety-promises-and-checks) lists the new failure and deletion checks.

Darkroom no longer deletes anything from the iPhones, so the one step that can lose a photo is Immich's own clearing, which Darkroom can't gate. The browser automation is the most fragile part, so everything downstream of the inbox works without it: a hand-downloaded export runs through the same pipeline.

| Risk | Mitigation |
| --- | --- |
| A photo is cleared from an iPhone before Google has it | Accepted by the owner (#199): clearing happens in Immich's app at any time, Darkroom plays no part, and the gap to Google (via the Pixel) should be an hour or two at most. Immich's copy and the copy in `originals/` are the only ones until Google has it, so Immich's library and the Unraid share need redundant storage and a backup |
| Immich's storage is lost, or its upload is incomplete | The copy in `originals/` is checked against Immich's stored checksum (assumed to be the original's SHA-1, #202) when written, and Immich's library is backed up |
| iCloud Photos is on, so clearing a photo on the phone removes it everywhere | Confirm it is off on every iPhone before Immich's app is allowed to clear photos |
| Large uploads from a phone fail through a proxy | A Cloudflare-proxied hostname caps request bodies at 100 MB on its Free and Pro plans, so big videos would fail. Point the Immich app at the LAN or Tailscale address, an unproxied hostname, or a plan without the cap |
| A Pixel's transient folder is never pruned, or is pruned too early | Pruning acts on the Takeout match, which can take up to about two months (accepted, the Pixel has the space). Pruning deletes only the per-Pixel copy, only after an unreversed automatic tier 1 or 2 decision, `originals/` is never part of that folder, and the deletion gets its own Semgrep rule and test before it ships |
| The Pixel's transient folder isn't turned on for backup in Google Photos | Its photos never reach Google. Darkroom alerts after a full export cycle with no match |
| Google changes the Takeout pages and the worker breaks | Selectors in one module, screenshot on failure, alert. Fallback: download the parts by hand into the inbox |
| Google flags the automation | Headed browser, saved profile, home IP, a few visits a week; a password is typed only if someone saved it, once per prompt |
| An export expires before it's downloaded (about 7 days, 5 downloads per part) | Daily status check, alerts at 24 hours and 4 days, 3 attempts and at most 5 of Google's downloads per part (a click that ends at Google's password prompt uses a download but not an attempt; Google's own count, read by the status check and by the download job before each attempt, is the count toward the 5 whenever it is known and the part is not downloading) |
| Immich's iOS background backup lags | Assumed to be a delay, not a loss (#202 checks how reliable it is). Darkroom copies each asset once Immich has it |
| Renewing the schedule triggers another full export | Dedupe makes it safe. Plan disk headroom of about twice the largest library during an import |
| A wrong dedupe match hides a photo | Only the losing copy of an automatic tier 1 or 2 pair is deleted, after the kept copy is checked; other decisions are reversible, and Google still holds every original |
| No alert channel is set up, so a sign-in prompt goes unseen | Alerts are emailed to the owner through Resend when it is set up (docs/deploy/alerts-email.md); otherwise they show on the status page only |

## Phases

These phases record the #199 implementation, including the existing local losing-copy behaviour. The future storage change follows [#259's separate bounded PR sequence](design/immich-managed-storage.md#9-migration-and-rollback-sequence), with owner sign-off recorded on #259 and the live API/safety gates still required before enabling the relevant workflow. Approved implementation follow-ups begin in #265 and #266.

Build ingest before the browser worker: a hand-downloaded export gives real data to build against, and the backfill lands sooner. Everyone switches to Immich's app at once, since Darkroom isn't deployed yet.

1. **Infrastructure (no code).** Immich on Unraid with one user per person and Immich's iOS app on each iPhone, redundant storage and a backup for Immich's library, iCloud Photos confirmed off, large uploads working, one external library per person for `google-only/`, `.stignore` set. Done when each person's photos show in Immich with GPS.
2. **Service skeleton.** New repo on the Waypoint conventions: people, accounts, Pocket ID sign-in, status page, alert policy, originals indexer.
3. **Ingest and dedupe.** Run on one hand-downloaded export: pairing, metadata, dedupe tiers, `google-only/` placement, XMP sidecars, review queue. Done when one account's history is fully imported.
4. **Browser worker.** Connect account via noVNC, create the schedule, daily status check, downloads within Google's limits, re-auth alerts.
5. **Immich reconcile.** The spike (#202) first, then the job that reads new Immich assets, writes `originals/` once and the Pixels' transient folders, and Syncthing as the Pixels' peer. Done when Möbius Sync is off every iPhone and new photos still reach Google Photos.
6. **Pruning and alerts.** Pruning a Pixel's transient folder on a Takeout match, with its own Semgrep rule and test first; and the alert channel, email through Resend (decided; docs/deploy/alerts-email.md).
7. **Steady state.** Incremental imports, schedule renewal.
8. **Waypoint integration.** Separate spec: match Immich photos to any trip by date and GPS, with the itinerary as the location fallback.

Order of the first imports: Takeout first, then the legacy library, then the Immich reconcile (#199, decision 2), and the reconcile resolves the Takeout copies already placed in `google-only/` so that a photo Immich holds is not stored twice (owner decisions of Nov 7, #234).

**Resolving Takeout copies (#234).** The owner's decision of Nov 7, in full: "Let's make sure we're not storing duplicate images permanently - figure out which one is higher quality and keep that one. If both images are identical, get rid of the duplicate." On how the duplicate goes: "if a duplicate exists on Unraid, delete the duplicate", with no trash area. Once in each reconcile run, after it has stored that run's phone originals and before any of them is offered to a Pixel, the reconcile matches that person's `google-only/` items against the originals it stored in `originals/immich/`, with the dedupe tiers (SHA-1 first, then tier 2; an ambiguous shot, tier 3 or 4 never count). A Takeout item takes part only when every decision naming it is an unreversed automatic tier 5 for that person and none is for an edited copy (read from the decision's export path, not the library name). For each pair it keeps one copy and deletes the other with its `.xmp`, and nothing else:

- Identical (same SHA-1): the phone original stays and the Takeout copy goes.
- Otherwise: the Takeout copy wins only with strictly more pixels (width times height). At equal resolution the phone original stays, whatever the file size or metadata, since Google's copy can be a re-encode that is larger without being better.
- A phone original is deleted only when nothing depends on it: no dedupe decision matches it, no Pixel copy of it was placed or pruned, it is not confirmed, and every Pixel of the person uploads to the Google account whose Takeout the copy came from (that account already has the better copy). Otherwise both stay. A deleted phone original is not sent to a Pixel and its queued copies are dropped; a kept one is sent as before (decision 5) and keeps its `confirmed_in_google`. Only phone items carry that flag, so deleting a Takeout copy loses no confirmation.
- Before a Takeout copy goes, its Google metadata (location, description) fills the kept original's XMP sidecar where the original has no value of its own, through the same sidecar writer as a tier 1 or 2 match. If that can't be written or checked, nothing is deleted. When the phone original goes, the kept Takeout copy keeps its own sidecar.

The kept copy must be present, a regular file in the same person's library and have the SHA-1 Darkroom recorded before anything is deleted. Each removal is recorded (`duplicate_removals`) before anything is written or deleted, and every condition above is checked again under the database's write lock right before the delete (on PostgreSQL the same guarantee: every write transaction takes one database-wide advisory lock at its first write, so an import cannot commit between the check and the delete; see [docs/deploy/postgres.md](deploy/postgres.md)), so a crash is finished on the next run, and a removal whose keeper or conditions changed is refused with an event, never leaving zero copies. Each deletion is a `duplicate_removed` event; a failed or refused one has its own event and is counted in the `immich_reconciled` event. Re-running changes nothing, and a retried import never places a removed Takeout copy again.

## Open questions

- [ ] Owner sign-off on #259's quality/deletion boundary, retention, Pixel routing and migration/rollback proposal, followed by its live upload/metadata gates. See [approval and remaining gates](design/immich-managed-storage.md#10-approval-and-remaining-gates).
- [x] Ingest each Takeout part as soon as it downloads, and free its zip once nothing in it exists only there? Answered by the owner on [#424](https://github.com/AnthonyPluth/Darkroom/issues/424) (decisions 1 to 12; docs/DECISIONS.md records decisions 1 and 4): [per-part ingest](design/per-part-ingest.md). Phase 1 is built and on for every export (parts are read as they download). Phase 2 (#487) is built too: a part's zip is freed once its proof holds and the held copies when the export is finished, after the owner amended promise 2; it stays off for Immich-managed imports.
- [x] #284's open questions, answered by the owner on 2026-11-10. See [the answers](design/single-container.md#11-the-owners-answers); two known gaps from review remain there.
- [ ] Who is included: how many people, and which Google accounts, iPhones and Pixel belong to each?
- [ ] Is iCloud Photos off on every iPhone? Immich's clearing depends on it.
- [x] Which alert channel replaces the app's push? Email through Resend to one owner address ([#199](https://github.com/AnthonyPluth/Darkroom/issues/199), question 3; docs/DECISIONS.md).
- [ ] What can the reconcile job rely on in Immich (asset listing and ownership, stored checksum, original download, what "clear backed-up photos" removes, duplicates when `originals/` is imported)? The spike, [#202](https://github.com/AnthonyPluth/Darkroom/issues/202).
- [ ] Does renewing a scheduled export start again with a full export, or carry on incrementally?
- [ ] Are Takeout copies byte-identical to the originals on Unraid (tier 1), or does Google change their metadata (tier 2)?
- [ ] Live Photos: does Takeout export both the photo and its video, so both halves can be matched?
- [ ] Does Takeout include photos others shared into albums? If so, should they go only to the owner's library?
- [ ] Confirm Immich reads XMP sidecars from a read-only external library, and that sidecar values override embedded EXIF.
- [ ] Keep Google's edited copies as their own assets, or skip them?
- [ ] Final name: Darkroom, or something else?

## Sources

- [Google Takeout help: delivery methods and archive expiry](https://goo.gle/2QoCz4N)
- [Takeout limits: scheduled exports, 7-day expiry, 5 downloads per archive](https://www.cloudspress.com/?p=413545)
- [Android Authority: Incremental Takeout for Google Photos](https://androidauthority.com/google-photos-incremental-takeout-3673297/)
- [9to5Google: Google Photos scheduled export](https://9to5google.com/2026/06/01/google-photos-schedule-export/)
- [Design: ingest from Immich's own app (#199)](https://github.com/AnthonyPluth/Darkroom/issues/199)
- [Design: Immich owns the library (#259)](design/immich-managed-storage.md)
- [Design: one container for everything (#284)](design/single-container.md)
- [Immich docs: external libraries](https://immich.app/docs/features/libraries)
- [Immich docs (v1.119): library owner and external asset metadata](https://v1.119.1.archive.immich.app/docs/features/libraries)
- [Immich docs (v1.120): multiple import paths and exclusion patterns](https://v1.120.0.archive.immich.app/docs/features/libraries)
- [Immich docs (v1.102): duplicate handling in external libraries](https://v1.102.0.archive.immich.app/docs/features/libraries)
