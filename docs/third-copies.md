# Third copies

Darkroom is not a backup. It keeps Google Photos and Immich in sync, and once Immich holds a photo, Darkroom deletes its own copy: a copy on the same server as Immich only uses disk. It does not wait for Google Photos. Getting the photo to Google Photos is then the Pixel's job, and Darkroom sends the photo to the Pixel from Immich. This is not a setting: there is nothing to turn on or off (the owner's decision of 2026-12-14, paraphrased, in `docs/DECISIONS.md`).

## What may be removed

A file in a person's `google-only/` or `originals/immich/` folder, and only when all of this holds when Darkroom looks:

- Immich holds that person's own copy, not in the trash, not offline and not in an external library, with exactly the same bytes (SHA-1 and size). Darkroom reads this from Immich again just before each removal, for every file, including the ones that were already waiting when this version started, and the person must still have the same Immich user then. An earlier check is never enough on its own: if Immich's checksum or size differs at that moment, the file stays.
- Nothing in Darkroom still needs the file: a Pixel copy that has no Immich source (Darkroom would read this file to place it, or to place it again), a review, a held or unfinished Immich import, a hold, metadata still to be filled into Immich, a move to another person, an unfinished Takeout or one whose zips are still kept, a person whose imports are not yet Immich-managed, or a sidecar that may hold Google's only metadata.
- The file on disk still has the bytes that were proved. Darkroom hashes it again after setting it aside, before the removal.
- A Live Photo or motion photo goes only whole, with every half proven. One that Immich links to another video than the one Darkroom sent never goes: both files are refused as `pair_link_differs`.

Google Photos does not need to hold the photo first, and there is no minimum age. When a Takeout has already matched the photo automatically (tier 1 or 2), the tier is recorded with the removal, for information only; otherwise the record says it was not yet seen in a Takeout.

The `.xmp` sidecar beside a removed file goes with it when its Google metadata is recorded in Darkroom, unless a photo is back at the name.

## What is never removed

Anything in `originals/legacy/`, your own legacy source folder, anything in Immich or Google Photos, anything on a phone, a motion photo whose video Immich only holds inside the still, and anything Darkroom cannot prove. Darkroom only reads Immich: it never asks Immich or Google to change anything.

## Getting the photo to the Pixel

A Pixel copy with an Immich source is placed in the Pixel's folder from the person's Immich original, not from Darkroom's file, and so is a copy placed again later. A photo whose Darkroom copy is gone still reaches each Pixel that way. The Pixel queue that reads Darkroom's own files refuses a photo whose copy is removed, and a Pixel copy without an Immich source keeps the file.

## When it runs

A job runs every hour on its own thread, first a minute after Darkroom starts, and also right after an Immich reconcile that mapped photos. Each run removes at most 100 files across everyone (including removals a restart left half-done) and starts no new check after 10 minutes, so a run stays short and the write lock is held only for one file's final checks and its removal at a time. When a run stops at that bound after removing files, the next run starts a minute later, so a backlog goes in steady batches. Both numbers are fixed. A run skips while the share check fails.

Each removal is recorded in the database before the file goes, and the activity list shows a `third_copy_removed` event for it. If Darkroom restarts in the middle, the next run checks everything again before it finishes the removal or puts the file back. If it then finds a file already gone without a sign that it deleted it, it records `third_copy_found_gone` instead, and `status` counts those apart.

## Dry run and status

```
python run.py third-copies dry-run
python run.py third-copies dry-run --person <slug>
python run.py third-copies status
```

The dry run lists what would be removed (item id, Immich asset id, folder and Google tier, or "not yet seen in a Takeout") and how many files are kept for each reason, and removes nothing. It reads Immich and hashes each file, so it can take a while. `status` shows how many removals are recorded.

## Old settings

The Settings page no longer has a third-copy section. A switch, minimum age or per-run number stored by an earlier version is cleared when the database is upgraded (migration 0090) and was never read by this version, so a stored "off" does not stop removal. `DARKROOM_THIRD_COPY_REMOVAL`, `DARKROOM_THIRD_COPY_MIN_AGE_DAYS` and `DARKROOM_THIRD_COPY_PER_RUN` are ignored: `serve` and `python run.py check-config` warn while one is set, so remove them from `.env`.
