# Decisions

Answers to the owner's questions in issues #10, #199, #259 and #284, copied here as agents reach them. Until an item is answered, the proposed default in the issue applies. Historical decisions below describe the implementation they authorised; the #259 section records which storage assumptions are superseded as a target, without claiming that the migration has shipped, and the #284 section does the same for the one-container target.

| Item | Decision | Source |
| --- | --- | --- |
| 4. Google's edited copies | Skip (the default; unanswered): the `keep_edited_copies` setting defaults to false | #10, #24 |
| 5. Final name | Darkroom (the default; unanswered) | #10 |
| 9. Human-resolved tier-4 matches | Not proof (the default; unanswered): only automatic tier 1 and 2 decisions set `confirmed_in_google` | #10, #24 |
| 13. Tier-2 time when the offset is unknown | UTC when both sides have it, else wall-clock; a missing time on either side never matches (the default; unanswered) | #10, #24 |
| Immich-first intake (#199, option B) | Each iPhone backs up and clears its photos with Immich's own iOS app. Darkroom ships no iPhone app and decides nothing about what leaves a phone. Darkroom reads new assets from Immich | #199 |
| Deletion gap (#199, question 1) | Accepted: a photo can be cleared from an iPhone before Google has it, with Immich and the Unraid backup as the safety. Clearing happens at any time with Immich's own function and Darkroom plays no part; the gap to Google (via the Pixel) should be an hour or two at most | #199 |
| Copies and the Pixels' folder (#199, question 2) | Copies, not hardlinks. Darkroom writes the permanent copy into the person's `originals/` once. A separate transient folder per Pixel is synced by Syncthing and emptied once Google has the photos, because a Pixel has about 128 GB. `originals/` is no longer sent to the Pixel | #199 |
| Alert channel (#199, question 3) | The owner chose ntfy first (Nov 7, built in #241), then decided on Nov 8 that alerts go by email through Resend to ONE owner address instead of ntfy; ntfy is removed (#258). Alerts are also recorded as events and shown on the status page; without the three `RESEND_API_KEY`, `ALERT_EMAIL_FROM` and `ALERT_EMAIL_TO` settings nothing is emailed | #199, #258 |
| Rollout (#199, question 4) | Everyone at once: Darkroom isn't deployed yet, so there is no pilot phase | #199 |
| iOS code (#199, question 5) | Remove it: the app and its workflows in #200, the device, upload, push and cleanup backend in #201 | #199, #200, #201 |
| Pruning a Pixel's folder (#199, question 6) | Pruning is Darkroom deleting the transient per-Pixel copy; Syncthing carries the deletion to the Pixel, and `originals/` keeps the permanent copy. It may touch only the per-Pixel folder, held by its own Semgrep rules and tests (#216). The signal for when it may delete is the Takeout match (`confirmed_in_google`, an unreversed automatic tier 1 or 2 decision), replacing the fixed-delay, Pixel-report and by-hand options; waiting up to about two months is acceptable because the Pixel has the space. Removing a photo from a device doesn't remove the Google Photos copy once backed up | #199 |
| Immich behaviour the design relies on | Assumptions until the spike confirms them on the running server (asset listing and ownership, stored checksum, original download, what Immich's clearing removes) | #202 |
| Legacy-library import (#199, #217) | One-time, per person, read-only, after that person's Takeout import. A legacy file with no unreversed tier 1 or 2 match in that person's Takeout is not in Google: it is copied once into the person's `originals/legacy/` and queued for the Pixel folder. A matched file is recorded and not copied | #199, #217 |
| Per-destination confirmation (#199, Nov 6, decision 1) | A photo counts as confirmed for a Pixel only through an unreversed automatic tier 1 or 2 match in the Takeout of the Google account that Pixel uploads to; another person's Takeout never counts | #199, #216 |
| First-run order (#199, Nov 6, decision 2) | Takeout first, then the legacy library, then the Immich reconcile; only unmatched files reach the Pixels | #199 |
| Wrong match found after pruning (#199, Nov 6, decision 3) | Reversing the match re-queues the photo into that person's Pixel folder, copied from `originals/` | #199, #216 |
| Pixel flooding (#199, Nov 6, decision 4) | The per-Pixel folder is capped by size (`PIXEL_FOLDER_CAP_GB`, default 50); the next photos go in only after earlier ones are confirmed and pruned | #199, #216 |
| Late Immich photos (#199, Nov 6, decision 5) | Every photo that arrives in Immich is sent to the Pixel, even if that person's Takeout already has a match | #199, #216 |
| Duplicates on Unraid (#234, Nov 7) | In the owner's words: "Let's make sure we're not storing duplicate images permanently - figure out which one is higher quality and keep that one. If both images are identical, get rid of the duplicate." On how it goes: "if a duplicate exists on Unraid, delete the duplicate", with no trash area. When the Immich reconcile stores a phone original that matches a Takeout copy in `google-only/` (automatic tier 1 or 2), identical copies keep the phone original; otherwise the Takeout copy is kept only if it has strictly more pixels, and the other copy is deleted. Byte count and metadata never make a phone original lose. This supersedes "dedupe deletes nothing on Unraid" (promise 2) and the no-deletion half of promise 1 for the losing copy of a matched pair only, never anything else | #234, #199 |
| Freeing a Takeout part's zip early (#424, Nov 18, decision 1) | In the owner's words on #424: "Free a part's zip once its proof passes (amend promise 2 and the #259 retention clock): yes (phase 2, PP-10)." A part's zip is deleted once its proof holds (every entry has a verified outcome, what still waits is copied into the held store first, and the delete is journalled), not 14 days after the export is finished. Built in #487. It stayed off for Immich-managed imports until the #259 design's recovery-point proof existed; since the owner's decision of 2026-11-29 (last section) a managed ZIP goes once its import is finished and Immich confirms every photo, with no recovery point | #424, #487 |
| Held copies at an export's completion (#424, Nov 18, decision 4; confirmed in chat Nov 21) | In the owner's words on #424: "Held copies after the export completes: free them at completion, not after 14 days. This differs from the design's recommendation (14 days). It also deletes staging before the 14-day rule, so the promise 2 amendment for decision 1 must cover the held store too, and PP-8 and PP-10 need to say what proves it is safe to free at completion (every held item decided and placed or recorded)." The design advised the other option, keeping held copies 14 days after completion as staging is kept today; the owner chose freeing them at completion, and confirmed it in chat on 2026-11-21. A held copy goes once the export is imported, its item is placed, held for review, skipped by an automatic, unreversed decision or a copy, each verified again, and no entry of the export failed. A held copy whose item has no decision of its own (a repeat of an earlier export, or an item only in Trash) is kept, and an `export_held_kept` event counts it | #424, #487 |
| Takeout's Trash and Archive folders (#444, Nov 18) | Trash: a photo that is only in a folder named `Trash` or `Bin` (anything the person deleted in Google Photos) is not imported: it gets no dedupe decision and no file, and the run counts it as `in Trash or Bin` in its not-imported summary, with no names. A photo that is in a year folder or in an album as well follows that copy. Archive: the owner left it undecided, so today's behaviour stands (an archived photo is placed like any other); the `Archive` folder is not an album and the item is marked `archive`, nothing else changes. Folder names are the fixed list `Trash`, `Bin`, `Archive`, matched whole and ignoring case; other languages' names are not recognised until the owner supplies them from a real export (#11). The sidecar's own flags are not read: no real export has shown their names. Nothing is deleted: the trashed files stay in staging until cleanup | #444 |

## Immich-managed storage (#259, 2026-11-09)

**Owner decision:** Immich manages and organises the library. Darkroom is a coordinator and does not keep another permanent photo library. Takeout extras go through Immich's API into its own managed storage; Darkroom must never write into Immich's filesystem directly. [Issue #259](https://github.com/AnthonyPluth/Darkroom/issues/259) records the decision; [the approved design](design/immich-managed-storage.md) defines the target, evidence and implementation gates.

The ownership decision and detailed design are **owner approved, with sign-off recorded on #259**. Gated implementation follow-ups are authorised (#265, #266); API upload/metadata assumptions remain unverified on a live server. Production uploads, cleanup and migration remain blocked by live validation and the applicable safety and backup/restore gates. Keep the dedicated Darkroom share and all current safety checks until those follow-ups complete.

| Earlier decision | Effect of #259 |
| --- | --- |
| #199 question 2: permanent copies in `originals/` alongside the Pixel copies | Superseded as the target. Immich holds the durable original; temporary API downloads feed the separate, capped Pixel transport folder |
| #199 legacy import and first-run order | Read-only legacy intake and Takeout-first ordering remain. The destination becomes a verified managed Immich asset, not a new permanent `originals/legacy/` copy; existing rows and sources require backfill |
| #199 question 6 and per-destination confirmation | Preserved: an unreversed automatic tier 1/2 Takeout match for that Pixel's Google account and person is the pruning signal. Only the source for placement/reversal changes from `originals/` to a verified Immich original |
| #199 reversal, size cap and late Immich arrivals | Preserve requeue, the 50 GB default cap and the always-send rule for independently arriving phone resources. Source receipts must prevent Darkroom's Takeout uploads from becoming an import loop; detailed routing follows the approved design and its validation gates |
| External libraries for `google-only/` and library rescans | Superseded as the destination for new imports. Do not detach old libraries until custody and metadata are verified and all mappings are migrated |
| #234 local losing-copy deletion | Its quality preference remains. Its authority to unlink a losing Darkroom-owned file does not authorise deleting, trashing or replacing an Immich asset. The approved first version requires owner resolution of distinct-byte quality conflicts; automatic Immich deletion would require a separate explicit decision and safety review |
| #199 safety of a durable copy in both Immich and `originals/` | Superseded for the target. There is no independent Darkroom copy; an Immich database/media backup and rehearsed restore are prerequisites, and API read-back is not a backup |
| iPhone behaviour, browser credential policy and alert delivery | Unchanged by #259. Darkroom gains no authority over phone clearing, typing credentials or a new delivery channel |

**Proposals, not owner decisions yet:** 14 days of successful-import retention after whole-export verification, pinned unresolved imports/reviews, no automatic Immich asset deletion/replacement, and the staged migration/rollback sequence in the design. Existing `media_items` identities, `duplicate_removals` history and `pixel_copies` obligations are preserved through additive backfill; no migration automatically deletes old source folders. The design's other proposal, separately gated missing-field enrichment of an existing asset, was first decided against on 2026-11-24 and then brought back the same day, as the one-key design of #574 ([below](#existing-asset-enrichment-returns-548-reversed-574-2026-11-24)); it is designed there and not built.

Pinned v3.3.6 OpenAPI/source inspection supports the expected upload endpoint, multipart fields and `created`/`duplicate` responses. It does not prove a successful upload, cross-user isolation, metadata round trip or cleanup safety on the deployment. The prior #202 spike observed reads/checksums only. A disposable-instance write spike and the stronger-model deletion-safety review requested in #259 remain gates before implementation.

## One container for everything (#284, 2026-11-09)

**Owner decisions.** [Issue #284](https://github.com/AnthonyPluth/Darkroom/issues/284) records them; [the design](design/single-container.md) carries them out on paper. Nothing is implemented, and the current runtime (two containers and a hand-configured Syncthing) stays until the design's gated steps land.

| Item | Decision | Source |
| --- | --- | --- |
| One-stop shop | Darkroom handles the whole process end to end and is dead simple to get running: ultimately one container for everything, coordinated and executed by Darkroom | #284 |
| Pixel transport | Syncthing, or its sync function, is integrated into Darkroom. Darkroom owns pairing, folders, Send Only, the `*.xmp` ignore pattern, device IDs and removal, instead of a Syncthing configured by hand | #284 |
| The browser | The Takeout worker joins the same container and may do so in the first phase; the separate container remains as the fallback. Everything is local-only and never exposed publicly, so the owner sees no security concern in the browser sharing the container. The design states the residual risk (the browser is signed in to Google accounts and holds their profiles; Darkroom holds the sealed API keys and the key that unseals them) and what stays: no Darkroom secret in the browser's environment, Chrome's sandbox and its seccomp profile | #284 |
| Zero-configuration secrets and addresses | The browser token is generated by Darkroom at startup and is never a user setting; the browser's addresses (`DARKROOM_URL`, `VNC_URL`) are derived or go away; other hand-set values are generated, derived or asked once in a first-run wizard | #284 |
| Immich | Stays a separate application coordinated through its API, exactly as #259 decided | #259, #284 |

| Earlier decision or text | Effect of #284 |
| --- | --- |
| Two containers, `darkroom` and `darkroom-browser` (SPEC, Deployment and stack; `docs/deploy/browser.md`) | Superseded by one container, kept as the fallback for one minor release, then removed (#327); rollback is pinning the previous release |
| Syncthing set up by hand on Unraid as the Pixels' peer, with a hand-written `.stignore` (SPEC phases 1 and 5; #9) | Superseded as the target: Darkroom runs and configures it. The Pixels keep their own Syncthing app |
| #199 question 2 and question 6, and #216: a transient Send Only folder per Pixel, pruned by Darkroom on the Takeout match, capped by size | Unchanged. Only who configures the transport changes; Syncthing's progress never becomes a reason to prune |
| A shared `DARKROOM_BROWSER_TOKEN` and the `DARKROOM_URL` and `VNC_URL` settings (`docs/deploy/browser.md`) | Superseded: generated and internal, or gone. Removed with the fallback (#327); `check-config` and the start-up log name them as set and ignored |
| Promises 1 to 6 (`AGENTS.md`) and the #259 replacement promises | Unchanged |

**Answers of 2026-11-10 to the design's open questions** (#284):

| Item | Decision |
| --- | --- |
| Order | The browser moves into the container first, then the settings and wizard, then Syncthing |
| Users | One unprivileged user for everything (app, browser, Syncthing). No separate users, no group arrangement, no second mappings for permission reasons, no root init that drops privileges. This was not the design's recommendation. What it gives up, stated once: operating-system permissions no longer stop the browser or Syncthing from writing under the share, so promises 1 and 2 rest on the existing Semgrep rules, the tests and the provider boundaries, not on file permissions |
| Seccomp profile on Unraid | Kept, as one manual host step |
| Generated secret key | In appdata beside the database, with `DARKROOM_SECRET_KEY` as an override |
| First-run wizard | Open to the first visitor from a private address until the first successful sign-in. Amended on 2026-11-16 (below): the passing test sign-in no longer closes it |
| Volumes | State in appdata, including browser profiles; the working folders on a second mapping |
| Syncthing network | Local discovery only, with host networking |
| Syncthing identity | Fresh; each Pixel is paired once |
| Pairing | QR scan plus approval in Darkroom, never automatic |
| A Pixel holding files Darkroom already pruned | Fixed manually only |
| Deep scan #54 | Scoped re-scans after the browser phase and after the Syncthing phase |
| Separate browser container | Kept for one minor release after the one container is the default |

**Answers of 2026-11-16 on the first-run wizard** (#303, #344, #346), given in the session that built the wizard's API, amending the "First-run wizard" row above:

| Item | Decision |
| --- | --- |
| The wizard's order | The wizard keeps the full order of `design/single-container.md` section 8 (Welcome, Address, Sign-in with a test sign-in, Immich, People, Google accounts, Pixels, Alert emails, Done), and the API is extended so it can run. Asked how to handle the API as built, where a passing test sign-in closes the wizard before People, Google accounts and Pixels, the owner answered: "Extend the API - we should never provide a worse experience just so the tests pass" |
| First-run wizard, after the test sign-in | Before the test, unchanged: open to the one first visitor from a private address who claims it. The passing test sign-in signs that account in and ends that phase for good. The wizard then stays open, only to a request carrying both that browser's claim and the tested account's session under the same address and header conditions, until the first of Finish setup, the tested session ending, a sign-in by another account, or 7 days after the test. Asked how long after the passing test the wizard stays reachable, the owner chose "7 days (Recommended)" |
| When stored settings apply | At once, without a restart; precedence stays environment, then stored, then default (#346) |
| The six open points of #358 | Accepted as built: "Accept all as built (Recommended)". After the test the address and sign-in routes answer 409; a claim after the test answers 200 to the pair and 401 to everyone else; finishing before the test answers 409; a stored public address counts at once in the `Host` and `Origin` checks; another account's sign-in is detected by its user row; after the test the wizard does not close merely because `OIDC_*` is set in the environment |
| The wizard's design | Signed off: the owner commented "signed off" on [#344](https://github.com/AnthonyPluth/Darkroom/pull/344#issuecomment-6926275008); the sign-off is recorded on [#303](https://github.com/AnthonyPluth/Darkroom/issues/303#issuecomment-6926281385) |

Two known gaps from review remain open in the design (the order of the reconciler and the placed-copy check; the placement cutoff when a queued copy is adopted).

Everything the design says about Syncthing's REST API, Chromium in the merged image and Unraid's networking is unverified until its spikes are written up; none of it has been run.

## A date or place corrected in Google Photos wins (#438, 2026-11-18)

**Owner decision** (comment on [#438](https://github.com/AnthonyPluth/Darkroom/issues/438), relayed by the coordinating session): use the corrected value from Google Photos when the person edited a date or place there. The sidecar's edited values win, for dates and for places, and for what is carried into a matched phone original's XMP; the file's own EXIF is the fallback.

| Item | As built |
| --- | --- |
| Places | `geoData` (the person's edit) is read before `geoDataExif`; a non-zero sidecar place replaces the file's EXIF place in the record (`gps_source` `google`) and is written to XMP where it differs from the file's own. |
| Dates | The record's capture time stays the file's own, so matching against the phone copy and the `google-only/` folder are unchanged (the owner's decision on #469: keep the file's time for matching and carry Google's corrected date separately). A `photoTakenTime` more than 14 hours from the file's own capture time is a correction that is written to XMP only, recomputed from the stored sidecar JSON. |
| Matching time | A place Google corrected changes the record's place only. Every time field (instant, wall clock, offset, source) stays what the file itself gives, including a `gps_lookup` at the file's own GPS, so a Takeout copy matches its phone copy as before. |
| XMP | The same rules for a Takeout copy and for a matched phone original; a date is written for an original only as a correction, never to fill a gap, with the zone of Google's position, the file's position or the file's own offset, and with no offset when none is known (#445); an existing XMP value is never overwritten; nothing is written to media (promise 5). |
| Not decided by the owner | The 14-hour threshold (the issue's), no distance threshold for places (any difference beyond rounding counts), no review hold, and taking the file's own offset as a zone source for a correction. A correction with no zone follows #445: the clock with no offset, never `+00:00`. |
| A borrowed sidecar replaced by the video's own | A later export stores the incoming JSON and its flag together; the refresh rules are unchanged (no dates, no re-added values), so an own place that differs from a borrowed one the video's GPS never matched is not corrected by the refresh (a known limitation, not a regression against main). |
| A video whose place Google moved across zones | A QuickTime video (UTC instant) keeps the file's own wall clock, offset and month folder, so matching reads the same time on both sides; only the corrected place is carried (the owner's decision on #469). |

## The XMP date when the time zone is unknown (#445, 2026-11-18)

**Owner decision.** [Issue #445](https://github.com/AnthonyPluth/Darkroom/issues/445) asked what `xmp.created_text` should write when a Google-only item has Google's `photoTakenTime` instant but no position to give its zone. The owner answered, relayed by the coordinating session: "when a photo's time zone is unknown, write the local time with no offset in XMP. Do not invent `+00:00`."

| Item | Decision | Source |
| --- | --- | --- |
| `XMP-photoshop:DateCreated` with a position | Unchanged: the local time at the position's offset at that instant, with the offset | #445 |
| `XMP-photoshop:DateCreated` with no position | The clock time with no offset (`2019:07:04 12:30:15`). With no zone known, the clock written is the UTC reading of Google's instant, so it is not a claim about where the photo was taken; the stored `captured_utc` is unchanged. Never `+00:00` | #445 |
| Options not taken | No XMP date at all; a household default offset setting | #445 |

## One part at a time per export, and Google's download count (#500, 2026-11-20)

**Owner decision (#500).** The owner reported: "Darkroom is showing `Part 13 has used all 5 of Google's downloads, so Takeout won't let Darkroom download it again. Ask Takeout for a new export of Google Photos instead.` However Google is showing that it only used 4 of the 5 downloads. Can we disable multiple simultaneous downloads and get it to look at the json at the top of the page to determine number of attempts?" #500 asks for Google's per-part count to be the authority for the budget when it is known, lowering Darkroom's own count if need be (loosening the old rule "Google's count never lowers Darkroom's"), with Darkroom's own count as the fallback, and for one part of an export at a time, reversing the staggered downloads of #463 (a new part every 10 minutes, at most 2 downloading at once). Downloads for different accounts' exports still run at the same time (#496).

| Item | Decision | Source |
| --- | --- | --- |
| Parts of one export | One at a time: the next part is clicked when the one before has been kept or has failed. The interval, the "at most 2" and the back-off after prompts are gone, with no setting | #500 |
| Parts of different accounts' exports | Still download at the same time; the free-space reservation counts every downloading part | #496, #500 |
| The download budget | Google's `Number of times already downloaded` for the part when it is known, read before each attempt and by the status check, lower or higher than Darkroom's; Darkroom's own counter only when Google's is unknown | #500 |
| When the counter goes down | Only when Google's count is read for a part that is not downloading, and (status check) no download job for the export is open, and (download job) the job has not already clicked that part itself, since Google may not have counted that click yet. On such a retry the job still sends Google's count when it is higher than Darkroom's count after the last click, so it can only raise ours. Never while downloading; never on an unknown count. These limits only keep the count higher than #500 alone would; they were not asked for by the owner and are Darkroom's own guard against a count read before Google has caught up | #500 (limits: this change) |

## The scheduled Pixel job's key grants (#535, 2026-11-23)

**Owner decision.** Recorded on [pull request #555](https://github.com/AnthonyPluth/Darkroom/pull/555#issuecomment-7115935945) by the Claude Code session on the owner's behalf. The question: "The backfill reads and uploads with the person's key set up with five 'import' grants. The hourly Pixel job reads the same person's key, but its check demands exactly the four 'read' grants, so it would reject that key and every converted Pixel copy would stay held. How should the Pixel job read?" The owner chose **"Accept either approved key"**: "The Pixel job accepts the person's own non-admin key if it has exactly the read grants or exactly the import grants, and still only issues read requests. No new key to store or set up; the Pixel job simply doesn't reject a key that can also upload."

| Item | Decision | Source |
| --- | --- | --- |
| The Pixel job's reader | `ManagedReader` access `read_or_import` (`jobs.pixel_readers`): the person's own key: for a non-admin user exactly the approved read grants or exactly the approved import grants, every other set refused; an administrator's own key is accepted with any grants since #620 (below). The configured `IMMICH_ADMIN_KEY` is still refused as a person's key. It issues read requests only; `upload` and `bulk_check` still require access `import` | #535, [#555](https://github.com/AnthonyPluth/Darkroom/pull/555#issuecomment-7115935945) |
| Options not taken | A separate read-only key per person; not converting Pixel copies until such a key exists | #535 |

## The recovery-point gate's defaults (#545, 2026-11-24 and 2026-11-27)

**Superseded on 2026-11-29 by [Delete a managed ZIP once Immich verifies it](#delete-a-managed-zip-once-immich-verifies-it-2026-11-29) (below).** The answers RPG-1 to RPG-9 and the first answer's acceptance no longer describe the code: the 14-day wait (RPG-4), the begin/finish hook (RPG-1), the health thresholds (RPG-2), the rehearsal and its staleness (RPG-3), the boundary acceptance (RPG-8) and the CLI records (RPG-7) are removed. RPG-5 and RPG-6 (a zip stays until its photo is enriched or in Immich's managed library) still hold, as part of the new rule's "everything accounted for". RPG-9's 30 seconds is still the read deadline. The text below is kept as history.

**First answer (2026-11-24).** The owner accepted the proposed defaults of `docs/design/recovery-point-gate.md`: one acceptance of the remote-deletion boundary for the whole installation, and the accepted boundary stores a SHA-256 of the text shown, which the gate's check counts only when it matches the current text. Recorded on #545 (https://github.com/AnthonyPluth/Darkroom/issues/545#issuecomment-7131017264), which also says: "The owner's backup tool and the thresholds are still unanswered; the design's own constants and the begin/finish command contract apply until they are."

**Second answer (2026-11-27).** Recorded on #545 ([comment 7224482454](https://github.com/AnthonyPluth/Darkroom/issues/545#issuecomment-7224482454)). The comment is posted under the owner's account and says it was "recorded by the agent": it is the agent's summary of answers given in session, and the owner's own words are not in the issue. The whole text: "Owner answers (recorded by the agent, 2026-11-27): RPG-1 begin/finish hook. RPG-2 24 h / 3 days, ordinary alerts. RPG-3 rehearsal never goes stale until withdrawn. RPG-4 release only after 14 days. RPG-5 zip stays pinned until enrichment. RPG-6 zip waits for the backfill (G6). RPG-7 CLI only. RPG-9 30 s lock wait." RPG-n is question n of the design's section 10. RPG-8 is not in the comment; the 2026-11-24 answer above settles it.

| Question (design section 10) | Answer | What the code does |
| --- | --- | --- |
| 1. The backup integration | "begin/finish hook": the `run.py recovery-point begin` and `finish` contract. The comment does not name the backup tool, and no other answer in #545 does, so which tool calls the hook is still the owner's | `run.py recovery-point begin` and `finish` (slice B) |
| 2. Health thresholds | "24 h / 3 days, ordinary alerts": a backup open longer than 24 hours counts as failed, units waiting on coverage for 3 days raise the stale alert, and both go through the ordinary alert channel (not pushed separately) | `retention_gate.OPEN_LIMIT` is 24 hours and `STALE_AFTER` is 3 days; alerts `retention:backup_failed` and `retention:backup_stale` |
| 3. When a rehearsal goes stale | "rehearsal never goes stale until withdrawn": no upgrade, database change or age ends it | No age or version check: the record stores the versions, and `run.py retention withdraw rehearsal` ends it |
| 4. Release before 14 days | "release only after 14 days": a managed export's zips and held copies are not freed before the 14-day window, unlike own-folder imports (#424, decision 1 above) | `retention_gate.WINDOW` is 14 days |
| 5. Photos whose Google metadata is not in Immich | "zip stays pinned until enrichment": no explicit discard | G7 keeps the zip; existing-asset enrichment returned on 2026-11-24 (below) |
| 6. Keepers not yet in Immich's managed library | "zip waits for the backfill (G6)": not the old-folder rules | G6, refusal `keeper_not_managed` |
| 7. Where the owner records | "CLI only": no page in the app | `run.py retention` commands only |
| 8. One acceptance or one per person | One acceptance for the installation (2026-11-24 answer above) | `retention accept-boundary` |
| 9. How long the write lock may wait | "30 s lock wait" | `retention_gate.READ_DEADLINE` is 30 seconds |

## Existing-asset enrichment returns (#548 reversed, #574, 2026-11-24)

**Owner decision, reversing the same day's earlier one.** On [#548](https://github.com/AnthonyPluth/Darkroom/issues/548#issuecomment-7121490970) the owner first decided "no `asset.update` grant ... So there is no enrichment path: Darkroom never changes the metadata of an asset already in Immich." He then reversed it ([comment 7132386267](https://github.com/AnthonyPluth/Darkroom/issues/548#issuecomment-7132386267)): existing-asset enrichment comes back, filling only fields the existing asset lacks and never overwriting a present value, opt-in per person, with a before and after receipt for every change, read back and verified; "Nothing is built, and the key check keeps refusing `asset.update`, until the design is approved, the live-spike enrichment row has run on a disposable user, and the review gates pass. `not_enriched` holds keep working as designed in the meantime." (The spike gate was waived for the dormant slice 2 on 2026-11-29, see the section "Existing-asset enrichment, slice 2" below.)

**The answers below were recorded by the agent from the owner's answers given in session** (the comments on [#574](https://github.com/AnthonyPluth/Darkroom/issues/574) carry the comment ids named; they are not the owner's own text). **The owner approved the design in session on 2026-11-24, recorded by the agent in [#574 comment 7140641892](https://github.com/AnthonyPluth/Darkroom/issues/574#issuecomment-7140641892).** Slice 2 may be built before the section 16 spikes have run, by the owner's waiver of 2026-11-29 (below), but only dormant; every other gate (the spikes before anything uses it, the review gates) still applies. The design is [existing-asset-enrichment.md](design/existing-asset-enrichment.md); its section 18 lists every answer and where it is applied.

| Item | Decision | Source |
| --- | --- | --- |
| One key, no separate enrichment key | Each person keeps the one Immich key Darkroom already holds, and for a person who opts in it carries all permissions, including `asset.update`. Darkroom cannot check an exact permission set, so it checks the key's user (whoami; an administrator's key is accepted since #620), the server version, the key's listing, ownership of every asset and a code allowlist whose only changing routes are the two import routes and `PUT /api/assets/<id>` from one function. Immich limits nothing then; Darkroom's code does. A person who has not opted in keeps exactly the read grants or exactly the import grants, as before | #574, 7134442957 and 7134540874 |
| Verification | A separate read of the asset after the write, with the same key, must show the intended values and that nothing else changed before the photo is marked safe. This is a metadata read, never a download of the original; for an upload's bytes, the rule of 2026-11-30 ("Upload verification" below) replaces the unedited download with Immich's reported checksum and size | #574, 7134540874; #536 |
| Present values | A present value is never overwritten; a Google value that differs from a present one keeps the hold (Q9, reversing the earlier "let Google's date win"). A file-time fallback date counts as missing (Q11) | #574, 7134540874 and 7134385591 |
| Order of the fields | Description ships first. Date and place fills wait until the live spikes E3, E4, E5, E8 and E16 have run and the owner has recorded them on #266 (Q4) | #574, 7134385591 |
| Opt-in and visibility | Opt-in per person by any signed-in member, one switch for every field (Q1, Q2); commands and events only, no status page (Q5); opting out erases the stored key (Q8); enrichment is refused where no sign-in is configured (S5) | #574, 7134385591 and 7134540874 |
| The key page | A page in the app enters the key, and the command line stays. The owner waives promise 6's design sign-off for that page and, by O2, for the opt-in switch on it. Any signed-in member may enter another person's key, bound to that person by whoami (O7). This waiver covers that page and switch only | #574, 7134385591 and 7135686330 |
| Key lifetime | The key does not expire: it is sealed until removed and ends with sign-in loss or opt-out (O3, S1, reversing the 90-day `expires_at`). For an email-admitted person there is no time limit at all, and the gap where no session can be rechecked is accepted (O10, O11) | #574, 7135686330, 7136524244 and 7139597639 |
| What the key's end stops | Erasing the one key (opt-out, sign-in ending) also stops that person's imports, backfill and Pixel source until a key is entered again (O1), and the reconcile, recorded and alerted (O9) | #574, 7135686330 and 7136524244 |
| Revoking | Darkroom does not revoke the key in Immich (no `DELETE`); the output and the alert tell the person to revoke it there (O4) | #574, 7139527473 |
| Tier 2 and 3 keepers | Enriched, reading "the file lacks it" from the keeper's bytes (Q6); a keeper whose bytes no longer match the version the decision used is refused (O5); enrichment stays limited to keepers of automatic tier 2 and 3 decisions, with exceptions staying with #554 and Live Photo halves with #553 (O6) | #574, 7134385591 and 7139527473 |
| The waiting hold | The hold list says "Waiting to fill in what Immich lacks."; after 7 days "Still waiting after 7 days. Needs your attention." (Q10, O8). This is the owner's approved wording | #574, 7134385591 and 7139527473 |
| Other answers | C2's offset on a present date is a fill (Q3); S2 a code boundary plus Semgrep and tests; S3 no write cap; S4 a freshness deadline of 2 s | #574, 7134385591 and 7134540874 |
| The person's Immich key | Keeps its meaning for a person who has not opted in: exactly the read grants or exactly the import grants ([design](design/immich-managed-storage.md), section 8). For a non-admin user the code keeps refusing `asset.update` and `all` until the design's slice 2 lands; an administrator's key is accepted with any grants since #620 | #548, #535 |
| `not_enriched` holds | Keep working as designed ([design](design/terminal-holds.md), section 3): shown for review and resolved by the owner (accept the asset as it is with Google's values kept recorded in Darkroom, record an offset in Darkroom, or check again after fixing it in Immich by hand). Enrichment, once built and on, is another way such a hold ends; it does not remove the owner's resolutions | #548, #574 |
| Superseded | The earlier 2026-11-24 decision "no `asset.update` grant, and no enrichment" and its rows "Existing-asset enrichment: Not built" and "A duplicate whose existing asset lacks Google's values: owner resolution only"; the managed-storage design's statement that the key never holds `asset.update`; promise 2's clause that the scheduled job's reader accepts only the read or import grants (the owner's decision of 2026-11-23 on #535), for a person who opts in, when the design's slices 0 and 2 land | #548, #574 |

## The per-person switch's page (#542, 2026-11-27)

**Recorded by the agent from the owner's answer given in session** ([#542 comment 7224479542](https://github.com/AnthonyPluth/Darkroom/issues/542#issuecomment-7224479542)).

| Decision | Answer | Source |
| --- | --- | --- |
| A web page for the per-person switch | A page on the People page. The question was "Does the per-person switch get a web page?" and the owner answered "Page on people, no design signoff needed". This waives promise 6's design sign-off for that page; the waiver covers that page only. It is a separate slice and not built | #542, 7224479542 |
| The reconcile at `on` | A catalogue-only reconcile runs at `on` and `stopped`, and `request(on)` is refused while `DARKROOM_PIXEL_IMMICH_SOURCE` is off | #542, 2026-11-27 |
| Failed and expired old-way exports; cleanup and freeing; a stopped person's new export | The switch does not wait for failed or expired exports; cleanup and part freeing stay kept until cutover; a stopped person's fresh export waits with one alert and is never imported the old way | #542, 2026-11-27 |

## The Immich controls on the People page (#630, 2026-11-29)

**Owner decision.** Recorded on [issue #630](https://github.com/AnthonyPluth/Darkroom/issues/630) from the session. Asked for it: "Could we also make managed imports configurable in the Ui and add a backfill button?" Where: "On each person's card on the People page (Recommended)". Controls, all four chosen: "Managed imports: turn on / turn off, with state and refusal reasons", "Backfill: start / stop", "Backfill: skip photos with missing GPS option", "Backfill progress and exceptions summary". Design: "Waive it, the agent chooses (Recommended)".

| Item | Decision | Source |
| --- | --- | --- |
| Design sign-off | Promise 6's sign-off is waived for these controls only, as for the retry button (#529) and the progress bar (#621). The agent chose placement, words and states following the existing pages and listed them in the pull request for the owner to change | #630 |
| What they do | The same domain functions as `run.py managed-imports` and `managed-backfill` (`darkroom/domain/managed_switch_command.py`, `managed_backfill_command.py`); nothing the CLI refuses is possible from the page, and a refusal shows the CLI's fixed text | #630 |
| Who may use them | Any signed-in member, as for the other person settings (`PATCH /api/people/{id}`) | #630 |
| Turning off | Where it would make the person `stopped`, the API refuses without `confirmed: true` and the page asks first | #630 |

## Retrying a per-part export's failed items from the Exports page (#529, 2026-11-27)

| Question | Decision | Where recorded |
| --- | --- | --- |
| Design sign-off | The owner waived promise 6's design sign-off for #529: "Skip the design sign-off, you have my permission". It covers this one control (its placement, words and states) and nothing else. The comment was posted by the agent on the owner's behalf, quoting the owner | #529, https://github.com/AnthonyPluth/Darkroom/issues/529#issuecomment-7228671645 |
| The control | In Earlier exports, an imported per-part export with failed items shows "N items couldn't be imported. Retry failed items tries them again and keeps everything already imported." and a **Retry failed items** button. It calls `POST /api/exports/{id}/import` and retries all the export's failed items at once; it has no confirmation step because it deletes nothing | #529 |
| Refused parts | Unchanged: an explicit import request re-queues failed parts only, never refused ones (#551). "It doesn't try again on its own" stays on the refused and failed sentences, which are still true | #529, #551 |

## An administrator's Immich key is accepted for managed storage (#620, 2026-11-28)

**Owner decision.** Recorded on [issue #620](https://github.com/AnthonyPluth/Darkroom/issues/620#issuecomment-7241478268) as a quote of the owner's words, posted by the Claude Code session on the owner's behalf. The owner's two Immich users are both administrators, so the rule recorded under #535 (the reader accepts only the person's own non-admin key with the approved grants) kept `managed-imports on` from switching either person on; both were refused with "managed Immich access refuses an administrator's key; nothing was changed". The owner replied: "Screw that, remove the restriction". Asked how, the owner chose "Accept admin keys everywhere" (not a per-person opt-in) and "Allow any grants" (an all-permission admin key may work). Before that the owner was told in plain words that an admin user's key can do in Immich whatever that user may, and that Darkroom's request allowlist and the per-asset owner check are what limit Darkroom.

| Item | Decision | Source |
| --- | --- | --- |
| What is accepted | `ManagedReader.check_access` accepts a key whose Immich user is an administrator (`isAdmin: true`) for `read`, `import` and `read_or_import`, whatever grants the key lists; the grants are not read for it | #620, [the owner's quote](https://github.com/AnthonyPluth/Darkroom/issues/620#issuecomment-7241478268) |
| What is still checked | The key's `users/me` id equals the person's `immich_user_id` and recorded owner id; `isAdmin` is a boolean (a missing or non-boolean answer is still refused); (#626 removed the server version check). For a non-admin key the exact-grants check is unchanged. The configured `IMMICH_ADMIN_KEY` (the service's own rescan key) is still refused as a person's key | #620 |
| What the key can now do | An administrator's key can do in Immich whatever its user may, including delete, trash, update and admin routes and reading any user's data, and Immich limits none of it. Darkroom's code still limits what Darkroom sends: the provider's request allowlist has no delete, trash, restore, bulk update or key route, uploads and checksum lookups are scoped by Immich to the key's own user, and every asset read is refused unless its `ownerId` is the person's own, so nothing of another person's is read or written because of this change. A leaked sealed key is therefore worth more than a narrow one; it stays sealed with `secretbox` and out of every log, reply and error | #620 |
| What it says | `managed-imports on` for an administrator's key prints that its permissions are not checked, so a key that lacks one Darkroom needs fails at upload instead of being refused now. No grants floor is added | #620 |
| Not taken | A per-person setting for it; any new route or UI | #620 |

## The Immich version check is removed everywhere (#626, 2026-11-29)

**Owner decision.** Recorded on [issue #626](https://github.com/AnthonyPluth/Darkroom/issues/626#issuecomment-7249752588) as a verbatim quote from the session. The owner is on Immich v3.4.2, which `MANAGED_VERSIONS` (`v3.3.6`, `v3.4.1`) refused, and asked "Can we eliminate the block entirely?". Offered "Remove it for imports, keep it for the delete gate (Recommended)", "Remove it everywhere" (no version check at all, including the release gate, with the risk that if a future Immich changes what its API returns the gate could free a zip it should keep) and "Keep the list, just add v3.4.2", the owner chose **"Remove it everywhere"**.

| Item | Decision | Source |
| --- | --- | --- |
| What is removed | `MANAGED_VERSIONS`, the `/api/server/about` read in `ManagedReader.check_access` and its refusal "this Immich version is not supported for managed access"; the retention gate's requirement that `--immich-version` is in a fixed set | #626 |
| What it means | Darkroom no longer limits itself to Immich versions it has been checked against, for imports, reads and the backfill and also for the gate that frees Takeout zips and held copies (the managed release gate and the recovery-point rehearsal), which treats Immich's reads as proof the data is safe | #626 |
| Verification | No version is claimed verified. Only `v3.3.6` and `v3.4.1` ever had source inspection and `v3.4.1` alone a live run (#266); nothing was run against v3.4.2 or any other version, and the #266 live checks for the owner's version are still the owner's to do | #626 |
| What the retention gate still takes | `--immich-version` must be a release tag written `vX.Y.Z` and is recorded as given | #626 |
| Still checked | The key's `users/me` id is the person's own, `isAdmin` is a boolean, the exact grants for a non-admin key, the request allowlist and the per-asset owner check. Existing-asset enrichment's own version list (`ENRICH_VERSIONS`, a design, not code) is not touched | #626 |

## A finish resumes at its first unfinished item (#647, 2026-11-29)

**Owner request.** "can we make the import processes resumable? Right now they start over from the beginning on a restart". Asked which step started over, the owner confirmed the finish step of an export, and chose "Skip what's finished": on a restart pick up at the first unfinished sub-stage or item, never redo finished work, and never end with duplicates or half-written files. Hardening a crash in the middle of one item was not requested. The owner waived design sign-off (backend only). Recorded by the agent on the owner's behalf, quoting the request.

| Item | Decision | Source |
| --- | --- | --- |
| What resumes | The finish of an export (`finish_export.stages`): an entry measured and saved is not measured again (`takeout_entries.measured_run_id`, the import run that measured it), the sidecar count carries on from its last committed chunk (`import_runs.sidecars_checked` with the running counts), and everything that was already per item (filling, deciding, uploads with a committed receipt) stays so | #647 |
| What a restart may still repeat | Database-only work (the canonical picture, judging the undecided, canonicalise's single transaction), the measuring that placing a tier 4 or 5 item needs, one idempotent Immich rescan request per changed library | #647 |
| Result | The decisions, files, items, run row and summary equal an uninterrupted finish's, checked by crashing after each kind of commit and resuming (`tests/test_finish_resume.py`, `tests/test_finish_export.py`'s `CrashTests`) | #647 |
| Schema | Migration 0069 adds two nullable integer columns, no boolean | #647 |
| Not taken | Crash-mid-item hardening, resuming part ingest or unpack differently, a durable state for the rescan | #647 |

## Existing-asset enrichment, slice 2: the provider layer, description only (#653, 2026-11-29)

**The owner's waiver, 2026-11-29.** Asked (by the coordinating session, through its question tool) whether the owner's go-ahead to build enrichment waives the live-spike gate for slice 2, the owner answered "Waive it, build now". The answer is recorded on [#653, comment 7259911909](https://github.com/AnthonyPluth/Darkroom/issues/653#issuecomment-7259911909), posted by the coordinating session; it is not the owner's own text. It means slice 2 may be built before the spikes run. It does not mean the code may be used: it stays dormant, and the section 16 rows (at least E1, E2, E6, E9, E10, E11, E13 and E14) must run and be recorded on #266 before any route, command or job reaches it, and before slices 3 onward enable anything. Slices 3 onward are not waived by this answer.

**The cut and choices below are the agent's, not owner decisions.** The owner asked for the remaining Immich-managed work to be built, description fills first, and the design (#575, section 17) names the slices. This records how the agent cut slice 2 and the choices it made where the design left room; the owner can overrule any row. Nothing here is reachable: no module calls the new code, `people` has no opt-in column yet, and `run.py` has no enrichment command.

| Item | Decision | Source |
| --- | --- | --- |
| What slice 2 builds | The provider layer for the description only: `EnrichReader`, `ManagedReader`'s `all` form, the `enriching` flag and the one allowlisted route `PUT /api/assets/<canonical uuid>`, `Client.update_asset`, the fake's lost-answer mode, five Semgrep rules, the allowlist, key, overwrite and leak tests. It writes nothing end to end: a description reaches Immich only when slices 3 (key lifecycle), 4 (plan and journal) and 5 (apply path) exist | [design](design/existing-asset-enrichment.md) section 17, #653 |
| Cut from the design's slice 2 | `ENRICH_VERSIONS` (no Immich version check, #626 and #627). The `all` form is a parameter of `ManagedReader`, not "accepted only for an opted-in person", because `people.managed_enrichment` arrives in slice 3, whose `usable_key` decides the form; so that nobody can ask for it before then, `form="all"` is refused for any access but `read`, only `EnrichReader` builds one (Semgrep `darkroom-immich-update-one-caller` and `tests/test_immich_enrich_invariants.py`), and the import and Pixel readers cannot be the all form. The import-linter contracts wait for `managed_enrich.py`; the Semgrep rules and `tests/test_immich_enrich_invariants.py` hold the same boundary meanwhile | #653 |
| Description only, in the provider | `Client.open` refuses an `enriching` call that is not a `PUT` with exactly the description body, and `EnrichReader.fill` refuses any body that is not exactly `{"description": <non-blank text>}` before any request: no other field, no null, no blank text, no NUL. Widening it is the date and place pull requests, after the owner records E3, E4, E5, E8 and E16 on #266 (Q4) | design sections 3.2 and 4, #653 |
| Never overwrite, twice | `fill` reads the asset itself, after `check_access()`, and refuses with a fixed text unless the asset is the person's own managed original, on the timeline, with a `livePhotoVideoId` field that is null, extracted, and a `description` field that is present and null or whitespace-only; a missing field is never read as empty, so it fails closed. The planner (slice 5) decides again from its own fresh read; the provider's check is the second lock. A value that is not text counts as present | design principle 1, #653 |
| The key's form | A non-admin key must list exactly `all` for `EnrichReader` (any other list, including `all` with other grants, is refused with "the Immich key must list exactly the all permission for enrichment" before an asset is read); an administrator's key is accepted with any grants (#620). What Immich lists for an `all` key is spike row E1, not read here: if E1 shows another list, the check is changed to it | design 5.1, #620, #653 |
| A key without the permission | An `all` listing says nothing about `asset.update` (Darkroom cannot see an absent permission). If Immich answers 403 to the write, `fill` raises `NotPermitted` with a fixed text and nothing changes | design 5.1, #653 |
| Lost answer | A write that applied but whose answer was lost is not sent again: the retry reads the description as present and refuses. The receipt per asset (crash resume at the row level) is slice 4 and 5's journal | design section 9, #653 |
| The recovery-point gate | Unchanged by this slice, and since 2026-11-29 superseded (below). This slice releases no zip and clears no `not_enriched` hold, so a gap still pins its zip (RPG-5, `tests/test_managed_retention.py`). When the apply path lands, a zip is released only when the field is verified and a fresh Immich read shows it (the design's section 12 no longer needs a recovery point) | design section 12, #653 |
| Not verified | Everything ran against the fake Immich. No row of section 16 has run on a real server: what Immich lists for an `all` key (E1), that `exifInfo.description` is null or an empty string for an unfilled asset (E2), that the write is stored as sent (E2) and the sidecar Immich writes afterwards (E8) are all unobserved, and nothing is to be used before E1, E2, E6, E9, E10, E11, E13 and E14 pass (the waiver above allows building, not using) | design section 16, #653 |


## Live Photo compounds from Takeout (#547, 2026-11-27)

**Owner answers.** Recorded on #547 ([comment 7224480533](https://github.com/AnthonyPluth/Darkroom/issues/547#issuecomment-7224480533)), posted under the owner's account and saying it was "recorded by the agent": the owner's own words are not in the issue. The whole text: "Owner answers (recorded by the agent, 2026-11-27): LPC-1 lone half stays held (`live_partial`). LPC-2 ambiguous pairing stays held (`live_ambiguous`). LPC-3 upload the video without a `visibility` field. LPC-4 existing unlinked/linked-elsewhere asset: hold as `compound_conflict`. LPC-5 unknown video offset: hold the whole compound." LPC-n is question n of `docs/design/live-photo-compounds.md` section 11, and each answer is that question's interim behaviour, so the code that already shipped is what the owner chose.

| Item | Decision | Source |
| --- | --- | --- |
| LPC-1, a lone half | Stays held in the inbox as `live_partial` | #547, 7224480533 |
| LPC-2, an ambiguous pairing | Stays held as `live_ambiguous` | #547, 7224480533 |
| LPC-3, the video between the halves | Uploaded without a `visibility` field (what the live spike did); a failed pair can leave a visible short video, and Darkroom never hides or removes an asset | #547, 7224480533 |
| LPC-4, linking to something already in Immich | A video already there as a visible standalone video, or a still already there unlinked or linked elsewhere, is held as `compound_conflict`; Darkroom does not change an asset it did not create | #547, 7224480533 |
| LPC-5, the video's offset is unknown | The whole Live Photo is held, as for any resource with an unknown offset | #547, 7224480533 |

## Same-shot holds (#546, 2026-11-24 and 2026-11-27)

**Approach (2026-11-24).** Recorded on #546 ([comment 7121463395](https://github.com/AnthonyPluth/Darkroom/issues/546#issuecomment-7121463395)): "**Owner decision (2026-11-24): same-instant hold, not a catalogue refresh.** A Takeout photo that is a different-byte same shot of an asset already in the person's Immich library goes into a `same_shot` hold that the owner resolves. Until the owner resolves it, nothing is uploaded and nothing is deleted. The design does not use a catalogue refresh into `managed_asset_versions`, and it does not upload both." The comment adds that no resolution deletes, trashes or replaces an Immich asset, and that #554 uses the same hold.

**Answers (2026-11-27).** Recorded on #546 ([comment 7224481556](https://github.com/AnthonyPluth/Darkroom/issues/546#issuecomment-7224481556)), posted under the owner's account and saying it was "recorded by the agent": the owner's own words are not in the issue. The whole text: "Owner answers (recorded by the agent, 2026-11-27): SSH-1 1 second window. SSH-2 hold trashed/offline/external candidates. SSH-3 `run.py same-shot list/resolve` is the interim CLI. SSH-4 bulk `--tier2 --action represented` for #554, owner-run only. SSH-5 \"Already in Immich\" is not proof of Google backup. SSH-6 the review screen shows a thumbnail, which needs `asset.view` added to the approved grants (design must say so)." SSH-n is question n of `docs/design/same-shot-hold.md` section 9.

| Item | Decision | What the code does |
| --- | --- | --- |
| SSH-1, tolerance | A 1 second window | `same_shot.TOLERANCE_SECONDS` is 1.0 |
| SSH-2, trashed, offline and external candidates | They hold too | `same_shot` classes a candidate as managed, external, offline or trashed |
| SSH-3, the interim command | `run.py same-shot list` and `resolve` until a review screen is signed off | Built (`run.py same_shot`, `same_shot_resolution`) |
| SSH-4, bulk action for #554 | `same-shot resolve --tier2 --action represented`, run by the owner only, never automatically | Built in #554: `same_shot_resolution.tier2` and `run.py same-shot resolve --tier2 --action represented`, owner-run only |
| SSH-5, Google proof | **Already in Immich** is an owner action and never proves Google backup, so it never lets a Pixel copy be pruned | Designed that way in `same-shot-hold.md` section 5 |
| SSH-6, the review screen's Immich side | A thumbnail, which needs `asset.view` added to the approved grants. This is the owner's choice of the design's second option; the grant is not added yet and the screen is not designed or built, so it still needs a signed-off design (promise 6) | `MANAGED_READ_PERMISSIONS` has no `asset.view` |

## Re-uploading large Google Photos videos (#591, 2026-11-27)

**Owner answers.** Recorded on #591 ([comment 7224483238](https://github.com/AnthonyPluth/Darkroom/issues/591#issuecomment-7224483238)), posted under the owner's account and saying it was "recorded by the agent": the owner's own words are not in the issue. The whole text: "Owner answers (recorded by the agent, 2026-11-27): Q1 start at 1 GiB per person, one video per approval. Q2 skip every video with album or sharing references. Q4 wait for Trash expiry only, no early permanent removal. Q5 review list and status as a section of the Review page (boards still need sign-off). Q3 is the live experiment V2-V5 on #266." Q-n is question n of `docs/design/google-photos-video-reupload.md`, "Open questions". Nothing is built; the design is a draft and no code follows until the owner approves it.

| Item | Decision | Source |
| --- | --- | --- |
| Q1, where to start | A 1 GiB minimum per person and one video per approval. The comment does not say which person, Google account or Pixel the pilot uses, which the question also asked | #591, 7224483238 |
| Q2, album and sharing references | Skip every video that has album or sharing references, in the first release | #591, 7224483238 |
| Q3, the order that works | Not decided: it is the live experiment V2 to V5 on #266. If only permanent removal first works, the design returns to #591 | #591, 7224483238 |
| Q4, after a verified replacement | Wait for Trash expiry only, with no early permanent removal. The comment does not answer the restore-reminder lead time or what happens to retained staging when replacement proof stays inconclusive | #591, 7224483238 |
| Q5, where the owner sees it | The review list and status are a section of the Review page. The boards still need the owner's sign-off (promise 6), and the comment does not answer the wording or the access check on an installation that permits sessions without sign-in | #591, 7224483238 |
| Trash length | Google documents 30 days in Trash, and the design uses 30 days. #591's body says 60 days, which is wrong; the issue text is not edited here | #591 |

## What the backfill does with a same-shot hold (#554, 2026-11-29)

**What #554 built**, on the answers in "Same-shot holds" above (SSH-4 is built here).

| Item | Behaviour | Source |
| --- | --- | --- |
| The check in the backfill | Every single Takeout item in `google-only/` goes through the same check before its first send, after the exact-duplicate check; no item is excepted by Darkroom's own tier match any more. An edited copy is held with the flag `edited` when Immich holds a candidate, and uploaded when it does not | #554 |
| The exception row | `managed_backfill_items` keeps `reason = 'same_shot'` and now carries the receipt, which names the hold; a decided hold is revisited by the next run, a pending one is not | #554 |
| Already in Immich | The next run maps the item to the candidate's version with no upload and no Pixel copy queued, and a Pixel copy whose bytes differ from the version's is never converted | #554 |
| Bulk resolution | Only a pending, unedited, one-candidate hold of a backfill item with an automatic, unreversed tier 2 decision against a mapped phone original whose version is that candidate and whose Takeout copy has no more pixels; each hold is read back by the same code as a single resolution | #554, SSH-4 |
| Live Photo pairs | A pair that looks like a phone original with other bytes is still listed as `same_shot` without a hold; the check for Live compounds waits for #547's design | #554 |
| What the backfill still never does | Delete anything, call a remover or write a file (`BackfillDeletesNothing`) | #554 |

## A read-only parity and exception report for the cutover (#652, 2026-11-29)

**Owner request.** The remaining Immich-managed work is to be built; the cutover (#536) needs per-owner parity by ID, checksum, read-back bytes and compound links, with the exceptions listed. This slice is the report; the cutover itself stays #536.

| Item | Decision | Source |
| --- | --- | --- |
| Command | `python run.py managed-parity --person <slug> [--after r<N>\|v<N>\|c<N>]`, CLI only (`darkroom/domain/managed_parity.py`, `managed_parity_command.py`). An API route or a People-page view is a follow-up that needs the owner's design sign-off | #652 |
| Read-only | Only the managed reader's read routes (key check, one asset record, the original download); no upload, trash, update or delete, no file written, no event and no database write. Checked by `tests/test_managed_parity.py` (the fake Immich sees only `GET`, every table and the tree are equal before and after, and an AST check of the modules) | #652 |
| What is compared | For each committed receipt, each other mapped version and each Live Photo compound: owner, managed custody, not trashed or offline, checksum, a fresh read-back of the original (SHA-1 and size), the still's link to its hidden video, and that the receipt, version and origin agree. The unit of the three groups differs, so a held item can be listed in two lines | #652 |
| Always reads back | The report always downloads each mapped original again, since #536's definition of parity includes read-back bytes and counts alone are not parity; there is no quick mode that could exit 0 | #652 |
| Exit status | 0 only for a run from the start with no mismatch, no exception and every original read back; 1 for anything found; 2 when it could not run or Immich stopped answering; 3 for a run with `--after`, which covers part only | #652 |
| Exceptions | The backfill's reasons with its own texts, pending same-shot holds, recorded and unapplied owner decisions, held and unfinished imports, items pending enrichment, held Live Photo compounds, and files in `google-only/` or phone originals with no mapping and no reason | #652 |
| Pending review | A pending review pair, a managed export that is not imported, and a photo of one that failed or waits are exceptions: none is in Immich yet, so none can be parity. Skip is not a review action; the pair stays pending until Keep both | #652 |
| Photos with no receipt | A tier 5 photo of a managed export that `managed_ingest.wanted()` accepts but that was held before `receipt()` ran (unreadable tags, zero bytes, a name Immich refuses, a Live Photo half) has no receipt, hold or review row, so the report counts it (`no_receipt`); so are files in `google-only/` or `originals/immich/` whose contents were never hashed (`unmapped_unhashed`), which the backfill does not select. Not exceptions because covered elsewhere: tiers 1 to 3 (matched to an existing item, which is a phone original or a mapped copy), a tier 4 pair (review), an owner-decided or reversed decision (a `review:` receipt or no photo), and every backfill item (it gets a `managed_backfill_items` row or is unmapped) | #652 |
| A version shared by two groups | A version with a receipt origin is checked through its receipt, and its recorded Live Photo link is checked there too when the receipt is not a compound member (the compound pass checks those); state, type, bytes, owner and checksum are checked on the receipt's claim as well, so no recorded property is skipped | #652 |
| Failures of Immich | Every Immich call (the batch check, a custody read, the read-back download, a Live Photo's video read, a compound's reads) ends an outage, a timeout, a rejected key (401, 403) or a 5xx in the stopped report (exit 2, a position to resume from, at the last claim finished, and no mismatch recorded). Only a definite not-found (404 or Immich's "not readable" 400), a trashed, offline, external or other-owner answer, a checksum or read-back mismatch, or a reply Darkroom cannot understand (`unreadable`) is a mismatch. Table-driven in `tests/test_managed_parity.py`'s `FailureKindTests` | #652 |
| What each recorded property is compared against | Receipt: asset ID, owner (intent), source SHA-1 (Immich's checksum), expected bytes (read-back size), verified SHA-1 and bytes (agree with the source), snapshot kind (Immich's type); version: state, SHA-1, bytes, kind, linked video, origin; compound: members equal receipts, roles, distinct IDs, still `IMAGE` linked to a hidden `VIDEO`; Immich: exists, owner, no library, not trashed, not offline. Each is compared once, by the group that owns the row (receipts, versions without a receipt origin, compounds); a version with a receipt is compared on its receipt's claim. Not compared: the metadata Immich extracted since the receipt committed, which is recorded at commit and not re-read here (albums and other Immich-side state are not recorded by Darkroom) | #652 |
| Output | Counts, fixed texts and Darkroom's own row numbers (`r12`); never a key, URL, Immich ID, file name or path | #652 |
| Same-shot backfill (#554) | In progress; the report reads the same tables, so mapped same-shot items are covered and held ones listed once it lands, with no change here | #652 |
| Not a backup | Parity shows what Immich holds now, not that it can be restored (design section 9) | #652 |

## Google's time sets the offset when no place is known (2026-11-29)

**Owner decision** (asked with the question tool in the coordinating session, relayed by it): the question was how a managed import or backfill should treat a photo whose clock has no offset, that has no place, and that has Google's capture instant (a great many photos were held `unknown_offset` for that reason). The answer: "Trust Google when no place."

| Item | As built |
| --- | --- |
| The rule | When no place is known (the file has none and Google's sidecar gives none), `managed_metadata.taken_of` takes the offset that the photo's clock and Google's UTC instant differ by, if it is a real zone offset: a multiple of 15 minutes from -12:00 to +14:00, within 2 seconds of rounding (the same agreement #437 uses for the record's own time, `ingest.metadata.zone_offset`). The capture time's source is `sidecar_offset`. Immich cannot work an offset out of a photo with no place, so the upload's XMP carries `exif:DateTimeOriginal` and `photoshop:DateCreated` with that offset, and the read-back must show that instant and offset as for every other photo |
| A place is known | Unchanged. The place's zone at that instant must equal the derived offset; a place in another zone, or one with no zone, still holds `unknown_offset`. A known place that agrees adds nothing to the XMP |
| Still held | No Google instant; a difference that is not a multiple of 15 minutes, is out of range, or is more than 2 seconds off; a sidecar borrowed from a Live Photo's still (it does not correct). A QuickTime video's UTC instant with no place is not covered (both times are UTC, so there is no offset to read) |
| Matching time and XMP rules | Unchanged (the entries above, #437, #438, #445): the rule only changes the managed capture time's offset and what a managed upload's own XMP carries |
| Photos already held | `finish_ready` re-reads each receipt held `unknown_offset` that nothing has sent and that has no open owner resolution (an owner's offset or skip stays authoritative), works the offset out again from the file and the saved sidecar, and clears the hold with one guarded update under the write lock, in the same transaction that sets the backfill item to be retried. It then sends the photo. A release whose upload does not finish is sent again on each later tick (`offset_release.unsent_due`). A Live Photo compound frozen with a hold is not released: its snapshot and hold were frozen with it, and its video half has no offset to derive |

## Delete a managed ZIP once Immich verifies it (2026-11-29)

**Owner decision, asked in session and relayed by the coordinating session; it is recorded on [#545](https://github.com/AnthonyPluth/Darkroom/issues/545#issuecomment-7263549567) in a comment the coordinating session posted, not in the owner's own text.** The owner asked: "Couldn't we just delete the zips after the photos are extracted?" Offered options, the owner chose "Delete once verified in Immich", and added: "this doesn't make Immich the only copy though because these photos are already in Google, right?" The coordinating session answered that Google is a second copy only while the photos stay in Google Photos, and that if the owner later deletes them from Google or loses the account, Immich is the only copy unless the owner has their own Immich backups. The owner then said: "Yes, go."

**What it replaces.** This is the decision that replaces the 14-day wait, the recovery point and backup hook, the restore-rehearsal attestation, the remote-deletion boundary acceptance and the backup-health alerts of the recovery-point gate (#545, section above; `docs/design/recovery-point-gate.md`, now superseded). It supersedes explicitly: RPG-1 (begin/finish hook), RPG-2 (health thresholds), RPG-3 (rehearsal never stale), RPG-4 (release only after 14 days), RPG-7 (CLI records) and RPG-8 (one boundary acceptance), the gate's G1, G3, G4, G8, G9 and G10 (age, rehearsal, boundary, backup health, an eligible recovery point and its coverage) and "approved successful-import retention remains 14 days" in `docs/design/immich-managed-storage.md`. It does not touch the Pixel-folder, losing-copy, scratch or placement-copy deletions, or the own-folder (non-managed) zip freeing of #424.

**The rule, as built** (opt-in `DARKROOM_MANAGED_RELEASE_VERIFIED=1`, a new name so that an old `DARKROOM_MANAGED_RELEASE=1` does not carry over; unset or `0` keeps everything, as before). A managed export's ZIP, held copies and resolved review holds are released as soon as all of this holds:

| Condition | What checks it |
| --- | --- |
| Its import is finished and every photo from it is accounted for | `retention_gate.import_finished` (export `imported`, latest run done) and `retention_gate.dependencies` (every media entry placed in Immich through a committed receipt, skipped as a duplicate of a verified managed keeper, or discarded by the owner; any failed, unlisted, held, pending, not enriched or mismatched entry, or any uncommitted receipt in the export, keeps the ZIP) |
| Every photo from the ZIP that goes to Immich is verified there now | `retention_gate.confirm_release`: a fresh read at release time with the person's own key, under the write lock, of each asset (exists, the person's, not trashed, offline or external, checksum equal, Live Photo link intact, Google's place and date shown); Immich failing or slow keeps the ZIP |
| The local file proof passes immediately before the removal | `part_free.py`'s proof, run again under the write lock after the Immich read, unchanged |
| Nothing is held for review | A pending review in the ZIP (`held_for_review`) keeps it; a resolved one lets it go |

Everything else about what is deleted and how (paths, the one remover, XMP and originals protections) is unchanged.

**Scope the owner's words do not spell out, and why it was built this way.** (1) A resolved review hold goes as soon as it is resolved (it used to wait 14 days after resolution) because the decision removes the 14-day wait for everything. (2) A pending review keeps its ZIP: the decision is that anything held for review, unresolved or pending in a ZIP keeps that ZIP in the inbox, and a pending review item from that ZIP is exactly that (before, only the review hold stayed and the ZIP could go). (3) The opt-in is a new switch, `DARKROOM_MANAGED_RELEASE_VERIFIED=1`: the old `DARKROOM_MANAGED_RELEASE` is no longer read, so an installation that had it set to 1 under the old, stricter gate does not start deleting under this looser rule until the owner turns the new one on; `run.py retention status` says when the old one is still set. The owner may change any of these three on [#545](https://github.com/AnthonyPluth/Darkroom/issues/545#issuecomment-7263549567) or this pull request.

**What stays.** The tables `retention_attestations`, `recovery_points` and `recovery_point_assets` and the three journal columns that reference recovery points (`export_parts.release_point_id`, `takeout_entries.held_release_point_id`, `review_items.hold_release_point_id`) stay in the schema, unread and unwritten (Semgrep's `darkroom-retired-recovery-tables-unwritten` holds that for the three tables and the three columns), because dropping them needs a migration and gives nothing; a later migration may drop them. The journal for a managed release is now the existing `freeing` state alone; a row already `freeing` with a recorded point is finished the same way.

**The caveat the owner accepted.** The owner understands Immich holds the only copy once a ZIP is released and the photos are no longer in Google Photos, and that Darkroom no longer checks for a backup of Immich. Another Immich client can still trash a photo between Darkroom's last read and the removal.

## Upload verification: Immich's checksum and size, not a download (#536, 2026-11-30)

**Owner decision, asked in session and relayed by the coordinating session; it is recorded on [#536](https://github.com/AnthonyPluth/Darkroom/issues/536#issuecomment-7265070702) in a comment the coordinating session posted, not in the owner's own text.** The owner asked: "Could we simplify this process a bit - instead of uploading the downloading, could we just upload and trust that Immich has received it? Alternatively, could we just ask Immich what the size of the file is?" Offered options (trust Immich's checksum and size; checksum plus a spot-check download; keep the full download), the owner chose **"Trust Immich's checksum + size"**: skip the download, ask Immich for the asset's checksum and file size and compare them to the source. The risk the owner accepted: an upload Immich accepted but stored corrupted is not caught on this pass, because Immich's checksum is computed from the bytes it received; the ZIP release already relies on the checksum alone.

**What it replaces.** The "unedited original download through a hash check" of `docs/design/immich-managed-storage.md` section 3 step 5, and the "download's SHA-1 and size" that step 3's read-back recorded before `bytes_verified`. Nothing else in that step changes.

| Item | Decision | Source |
| --- | --- | --- |
| Where it applies | The read-back after every upload: a managed import, the backfill's uploads and its Live Photo compounds, a kept review pair, Live Photo members, a same-shot hold sent by the owner's Upload, and an offset release; and the owner-triggered recheck of a held receipt (`hold_readback`), which is the same read-back run again for a receipt that has not reached `bytes_verified` | #536 |
| The new check | `ManagedReader.verify_stored`: one `GET /api/assets/<id>` with the person's key. It needs the existing custody checks (the person's own asset, `libraryId` null, not trashed, not offline, type `IMAGE` or `VIDEO`, a canonical Live Photo link), Immich's `checksum` (base64 SHA-1, decoded by `sha1_of_checksum`) equal to the receipt's `source_sha1`, and `exifInfo.fileSizeInByte` equal to the receipt's `expected_bytes`. The receipt then records `bytes_verified` with the source's SHA-1 and size, as before | #536 |
| Other checksum | `NotCustody` of kind `other_bytes`: the receipt stays `returned` and is held `unusable`, as before | #536 |
| Different size | `ChecksumMismatch`: the receipt stays `returned` and the report is `pending`, as a download of another size gave before | #536 |
| No size reported | Fail closed. Immich fills `exifInfo` only when its metadata extraction has run, so a missing, zero, negative, non-integer or boolean `fileSizeInByte` raises `SizeNotReported`, never trusted. The read polls as many times (`managed_upload.POLLS`, 5, two seconds apart) as the metadata check does, then reports `pending` with the text "Immich has not extracted the metadata yet", and the receipt stays `returned`; the next tick reads it again without sending again. A receipt of an asset whose extraction is slow is therefore `returned`, where it used to be `bytes_verified` while its metadata was still pending | #536 |
| Immich down, refusing or failing | `pending`, as before | #536 |
| Kept: the download | The parity report (`darkroom/domain/managed_parity.py`) still downloads every original and compares its SHA-1 and size; it is the independent audit that stands behind this rule. Also kept: mapping an asset Darkroom did not upload (the backfill's phone originals and phone Live Photos, `ManagedReader.verify_original`), the same-shot "Already in Immich" read (it records the candidate's size), the Pixel placement, the reconcile and the catalogue's fingerprints. The route's allowlist is unchanged | #536 |
| Held by | `tests/test_managed_stored_check.py` (every receipt state against every Immich answer, with no download request and no bytes served by the fake; an AST check that `managed_upload`, `managed_metadata` and `hold_readback` never name a download), `tests/test_managed_parity.py`'s `CleanTests`, and the changed upload tests | #536 |
