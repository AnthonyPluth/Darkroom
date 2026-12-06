# Third copies

Once Immich and Google Photos both hold a photo, Darkroom can delete its own copy, so Immich has one copy and Google Photos has one copy. This is off until you turn it on.

## What may be removed

A file in a person's `google-only/` or `originals/immich/` folder, and only when all of this holds when Darkroom looks:

- Immich holds that person's own copy, not in the trash, not offline and not in an external library, with exactly the same bytes (SHA-1 and size), read again from Immich just before the removal, by the same Immich user the person still has then.
- Google Photos holds it: a Takeout that finished importing matched it automatically by its bytes or by its capture time and camera (tier 1 or 2), for an account that serves the person. For a copy that came from a Takeout, a Takeout that Google created later must have shown the same bytes again (the order they were imported in does not count, and a Takeout you uploaded by hand never counts, because Darkroom cannot tell when Google made it; neither does one you asked Google for before the account's scheduled exports began, which Darkroom files the same way).
- Nothing in Darkroom still needs the file (a Pixel copy waiting or in the Pixel's folder, a review, a held or unfinished Immich import, a hold, metadata still to be filled into Immich, a move to another person, an unfinished Takeout or one whose zips are still kept, or a sidecar that may hold Google's only metadata).
- The file on disk still has the bytes that were proved.
- Both proofs are at least as old as the minimum age on the Settings page (30 days unless you change it, from 7 to 3650; a stored value Darkroom cannot read counts as 30). Darkroom reads it again under the write lock just before each removal, so a minimum age raised during a run applies to the next file.
- A Live Photo or motion photo goes only whole, with every half proven.

The `.xmp` sidecar beside a removed file goes with it when its Google metadata is recorded in Darkroom, unless a photo is back at the name.

## What is never removed

Anything in `originals/legacy/`, your own legacy source folder, anything in Immich or Google Photos, anything on a phone, a motion photo whose video Immich only holds inside the still, and anything Darkroom cannot prove. Darkroom never asks Immich or Google to change anything.

## Dry run

```
python run.py third-copies dry-run
python run.py third-copies dry-run --person <slug>
```

It lists what would be removed (item id, Immich asset id, folder and Google tier) and how many files are kept for each reason, and removes nothing, whether or not removal is on. It reads Immich and hashes each file, so it can take a while. `python run.py third-copies status` shows the settings and how many removals are recorded.

## Turning it on

Open Setup, then Settings, and press **Turn removal on…**: the confirm says what will be deleted and points at the dry run, and nothing changes until you confirm. Each change is recorded as a `setting_changed` event naming who made it. Once a day, an hour after cleanup, Darkroom removes at most the per-day number on the Settings page (20 unless you change it, from 1 to 200) in all, trying first the photos it looked at least recently. Each removal is recorded in the database before the file goes, and the activity list shows a `third_copy_removed` event for it. If Darkroom restarts in the middle and then finds a file already gone without a sign that it deleted it, it records `third_copy_found_gone` instead, and `status` counts those apart. **Turn removal off** on the same page stops it at once, with no confirm, even in the middle of a run: Darkroom reads the stored switch at the start of each person's run and again under the write lock just before each removal (the Settings page changes it under the same lock), so a file set aside when the switch goes off is put back and recorded as refused (`removal_off`), and no recorded removal is finished: one whose file was already gone when a run stopped stays recorded as pending, with its sidecar left where it is, and is finished at the first run after removal is turned back on. No restart is needed, and a switch Darkroom cannot read counts as off. The per-day number is read once, when the daily run starts; a change applies from the next run. Once the old `DARKROOM_THIRD_COPY_REMOVAL` has been moved to the Settings page, setting it to `0` no longer stops removal; while it is still set and removal is on, the start-up log and `python run.py check-config` say so plainly. While it is off, the daily run deletes nothing; it only puts back a file that a run stopped partway (a restart, say) had set aside.
