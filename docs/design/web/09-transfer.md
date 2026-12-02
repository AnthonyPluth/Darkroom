# Move photos (slice 1 of #669, read only)

The owner approved these screens as shown on 2026-11-30. The approval was asked in session (AskUserQuestion) after the owner saw the screenshots, and relayed by the coordinating session, not the owner's own text; it is recorded on [#669](https://github.com/AnthonyPluth/Darkroom/issues/669#issuecomment-7290074855). `frontend/src/pages/Transfer.svelte` is built to it.

The page is at `/transfer` and is not in the main navigation or the phone tab bar. A navigation link is not part of this design and is a follow-up for a separate change.

Images, all from `make verify` on demo data (made-up names, dates and `IMG_41xx.JPG` file names):

- Camera list: `docs/screenshots/transfer-desktop.png` and `docs/screenshots/transfer-phone.png`.
- Review grid and confirm summary: the `transfer-camera-grid` flow (`frontend/verify/flows/transfer-camera-grid.json`) writes `flow-transfer-camera-grid-grid-desktop.png` and `-grid-phone.png` to `artifacts/verify/`. Those are not committed, because only a page's images may be (`fleet checks`); the owner saw them in the pull request.

Uses only the tokens and classes of the signed-off set (`card`, `btn`, `btn-primary`, `input`, `label`, the `ink`, `line`, `raised`, `warn` colours); no token was added or changed.

## Screens

1. **Camera list.** Heading "Move photos" with the sentence "Pick a camera in your Immich library, look through its photos, then choose who they would go to. Nothing is moved from here yet." Under the label "Cameras in your library", one card per camera, largest first: the camera's name (make and model, or "Unknown camera" for photos with neither), its photo count at the right, its first and last capture day, and three sample thumbnails. A card shows "Some of these dates are in UTC because Immich has no time zone for those photos." when a photo has no time zone. Below: "Photos only for now: videos are not listed." and, when the library listing was cut short, "Your library is large, so only the first photos Darkroom could read are counted here." Cards sit in one column at phone width, two at 768 px and three from 1280 px.
2. **Review grid.** An "All cameras" button, then a card with the camera's name, "N photos, first to last day", a From and a To date input, and Tick all and Untick all. A line says "All N photos selected" or "K of N photos selected". Each photo is a 4:3 thumbnail with a checkbox at its top left (all ticked; an unticked photo is dimmed) and its file name below. Two columns at phone width, three from 480 px, five from 768 px, six from 1280 px. With no photo in the dates: "No photos from this camera fall in those dates."
3. **Confirm summary.** A card "Who receives them" with a "Receiving person" choice ("Choose a person" first; or, when no one else has an Immich key, "No one else has an Immich key saved yet, so there is no one to move photos to."). The sentence "N photos would move to Name, leave your library and be kept in your Immich trash." (the person is "the person you choose" until one is chosen; "Tick at least one photo to see what a transfer would do." when none is ticked), then "Albums, stacks, faces and favourites are not carried over." The primary button "Move N photos" is disabled, with "Transfers arrive in the next change, so this button does nothing yet." beside it (below it at phone width).
4. **Not ready and failures.** A card "Not ready yet" with the reason when the sign-in matches no person, the person has no Immich key or Darkroom has no Immich address; a failed load shows the message with Try again.

## Slice 2a (the engine, no screen)

The transfer itself is built behind no route and no screen (#669 slice 2a): `darkroom/domain/transfer_engine.py` and the `transfers.tick` job, recorded in [DECISIONS.md](../../DECISIONS.md). The confirm button above stays disabled. The screens slice 2b adds (the confirm button made live, a progress and result page, the failure list, the key-not-an-administrator message and the trash retention days) need the owner's sign-off first (promise 6).

## Slice 2b (the move made live)

The owner approved these screens as shown on 2026-12-01 (promise 6), including the 1000-photo cap per move, no trash retention number in the note, thumbnails instead of file names, the seventh phone tab and the "Move photos" navigation link. The approval was asked in session (AskUserQuestion) after the owner saw the screenshots, and relayed by the coordinating session, not the owner's own text. The copy is as built; `frontend/src/lib/transfer.ts` holds it. The camera list, review grid and confirm card of slice 1 are kept, with these changes:

- The introduction no longer says nothing is moved. The move button, "Move N photos", is enabled once photos are ticked (at most 1000) and a person is chosen; otherwise it is disabled with the reason beside it.
- The button opens a confirmation, "Move N photos to Name?", with the sentence "N photos move to Name, leave your library and are kept in your Immich trash.", the not-carried line, how it goes and the trash note.
- A progress page ("Moving to Name", "Moved to Name"): a bar with how many photos have moved and how many failed, the trash note, and under it one line per reason, "N photos failed: reason" or "N photos waiting: reason" (at most 20 reasons, the rest as "other reasons", one line for failed photos and one for waiting ones). It shows no photo and no thumbnail (the owner's decision of 2026-12-02; it listed each photo's thumbnail and state before). It asks again every 5 seconds until the move finishes.
- "Recent moves" on the camera list opens a move's page.
- Approved by the owner on 2026-12-01, asked directly in session and relayed by the coordinating session, not the owner's own text: "Recent moves" also shows under a failed camera list and under the "Not ready yet" card, because it reads only Darkroom's own records, so a running or finished move can still be opened when Immich is down or the key is gone. In those states the thumbnails on the progress page may be the grey placeholder, because the source photo can no longer be read.
- When the person's key is not an administrator's, a card "Your Immich key can't move photos yet" shows the fixed message and "Nothing was moved. Your photos are all still in your library."
- "Move photos" is a link in the navigation.

Images (`make verify`, demo data): the `transfer-move`, `transfer-key` and `transfer-progress` flows write `flow-transfer-<flow>-<name>-desktop.png` and `-phone.png` to `artifacts/verify/` (not committed); the page's images are `docs/screenshots/transfer-desktop.png` and `-phone.png`.


## Whole-camera move, preview and hiding (#686)

Approved by the owner as shown on 2026-12-02 (promise 6), from the owner's decisions of 2026-12-01 and 2026-12-02, relayed by the coordinating session, not the owner's own text, and recorded in [DECISIONS.md](../../DECISIONS.md). The copy is in `frontend/src/lib/transfer.ts`, the screens in `frontend/src/pages/Transfer.svelte` and `frontend/src/components/CameraMove.svelte`. It uses only the signed-off tokens and classes. It replaces the ticking of photos and the 1000-photo cap of slice 2b.

- **Camera list.** Each card has a "Hide" button under it (named "Hide <camera>" for a screen reader). After hiding, "<camera> is hidden." with Undo shows under the list. When any camera is hidden, a button "N hidden cameras" opens a card "Hidden cameras" with the line "Hiding a camera only removes it from this list. Its photos stay in your library and you can show it again." and each camera's name, count and Show. The cut-off notice about a large library is gone.
- **Camera view.** "Showing 50 of N photos" (or "All N photos" when there are 50 or fewer) and "This is only a preview. Moving takes every photo from this camera in the dates you chose, not just the ones shown here." The photos are the same thumbnails with file names and no tick boxes; Tick all and Untick all are gone. From and To still narrow the camera, and the summary names them ("All 120 photos from Example ProCam 7 from 5 Mar 2016 to 5 Apr 2016 would move to Blair Example, leave your library and be kept in your Immich trash."). The button reads "Move all N photos", disabled with its reason until a person is chosen or when no photo falls in the dates.
- **Confirmation.** "Move all N photos to Name?" with the same notes as before.
- **After confirming.** While the server is still finding the camera's photos, a card "Finding photos" says "Finding this camera's photos. Copying starts once they are all found." and "N photos found so far."; the progress page appears below it as soon as the first photos are planned and its total grows. While it waits (Immich unreachable, key not ready) the card says why. A move that stops shows "The move stopped" with its reason (or the key card of slice 2b), and what was planned stays on the page.

Images (`make verify`, demo data): the `transfer-camera-grid`, `transfer-hide`, `transfer-move` and `transfer-key` flows write `flow-transfer-<flow>-<name>-desktop.png` and `-phone.png` to `artifacts/verify/` (not committed); the page's images are `docs/screenshots/transfer-desktop.png` and `-phone.png`. The "Finding photos" card is covered by `frontend/src/pages/Transfer.svelte.test.ts`; the demo server completes a move at once, so no screenshot shows it.

## Unfinished moves, too-wide ranges and estimated counts (#686)

Approved by the owner as shown in the screenshots on 2026-12-02 (promise 6), relayed by the coordinating session, not the owner's own text. It joins phrases that were already approved and adds the few below. Images: the `transfer-unfinished` flow writes `flow-transfer-unfinished-<name>-desktop.png` and `-phone.png` (`cards`, `stopped`, `listing`, `unreadable`) to `artifacts/verify/`, and `transfer-camera-grid` shows the camera list.

- **Finding a move again.** A move that is still listing, waiting or failed (in the last 7 days) shows as a card under "Recent moves", in the same card style as a recent move: "N photos to Name" and beneath it "Finding photos", the waiting reason ("Waiting, will try again: ..."), or "The move stopped: reason". A move that has already planned photos shows only this card, not its transfer as well. Opening it shows the "Finding photos" or "The move stopped" card and the progress page. If the list cannot be loaded, a region "Moves being prepared" shows the message "Couldn't load the moves still being prepared" (or the server's) with Try again.
- **A range that is too wide.** When a date range cannot be counted (the camera has more than 30,000 photos in the widened window), the camera view keeps the From and To inputs and shows the message "that camera has too many photos to count one date range here; narrow the dates or move without dates" with Try again.
- **An estimated count.** When photos shared with the person may be in a camera's count and the camera is too big to check, the card and the camera view say "about N photos", and the camera view adds "This count may include photos that are shared with you, so it can be higher than what moves."
