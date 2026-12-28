# Feature gotchas

Hand-edited. `tools/user_feature_map.py` merges these into [feature-map.md](feature-map.md) (generated; never edit that one). A `## <name>` heading must be a page (`sign-in`, `status`, `people`) or a flow's name (a file in `frontend/verify/flows/`), and only `- ` bullets go under it. Demo data only; no real names, emails or photo paths. General advice is in [gotchas.md](gotchas.md).

## sign-in
- The browser is signed out: `tools/control goto sign-in` clears the demo session cookie, and any other `goto` signs it in again.
- The 401 from `/api/me` shows in the console as one error line. It is the signed-out answer, and `make verify` allows exactly that line here.
- `Continue with Pocket ID` leads to `/auth/login`, which a demo server answers with "Demo mode" and no provider.

## status
- The demo has one Google account that needs a sign-in, so Status lists it under "Needs you"; dates show relative to the frozen day (2026-06-15).
- "Open remote browser" and each person's link lead to other pages of the app; `goto` them by name.

## people
- Every person, account and Pixel has its own Edit button: name it with the person (`click button "Edit Avery Example"`) or pass `--nth`.
- Forms here change demo data only; `reset` puts it back. Put no real email, name or Immich key in one.

## people-passwords
- `make verify` answers the page's account list with made-up states of a saved Google password (`frontend/verify/account-states.mjs`): the first account refused, the second one unreadable. A plain visit shows the demo's accounts with none saved.

## account-form
- `make verify` opens the form after the page loads: `account-form` with Add account, `account-form-saved` and `account-form-refused` with Edit on the first account, whose state is made up. `tools/control goto account-form` opens only the People page: click the button yourself.

## pairing-not-connected
- `make verify` opens Edit on Casey's Pixel, then Pair again, and presses Check now. What the check finds (`pairing-not-connected`, `pairing-not-accepted`, `pairing-accepted`) is made up in `frontend/verify/pixel-states.mjs`. `tools/control goto pairing-accepted` opens only the People page: press the buttons yourself.

## pixel-pair-again
- `demo_post` to `/api/demo/syncthing` sets what the demo's Syncthing says of Casey's Pixel (`pixel_not_connected`, `pixel_not_accepted`, `pixel_accepted`), and nobody new waits meanwhile. With `running`, the seeded state, a made-up phone starts waiting at the second read.

## open-people
- Starts on Status and follows Status's own link into People and devices, which opens the page directly, not the Setup list. People is no longer in the navigation: it is under Setup (`/manage`).

## setup-navigation
- The navigation is Status, Exceptions, Exports, then Setup: below a rule in the sidebar at desktop, last of four in the tab bar at phone width. A setup page marks Setup current (`a[href='/manage'][aria-current=page]`, the visible one of the two navigations) and starts with "← Setup".

## sign-out
- Starts signed in on People, clears the session cookie and reloads, so the last screenshot is the sign-in page.

## exports
- The demo has one Google account that needs a sign-in and one with a working session; Connect and Create schedule only queue browser jobs the demo has no worker for.

## imports
- With the import (make verify, `start --with-import`) the demo has two runs; a plain `start` has only the earlier one, a recorded row. The newer one is a real import of a made-up export (`tools/demo_import.py`) with 4 added, 7 skipped as duplicates, 2 sent to review and 3 missing GPS. The list of photos with no location is the three videos of the originals, whichever run it is under; filters and the paging change what the list shows, not the demo data.

## exceptions
- Needs you holds the recorded pending pair (IMG_0101), the demo's held photos (IMG_1082, IMG_4101, IMG_4102, IMG_1078, IMG_1074) and Avery's backfill exceptions; with the import (make verify, `start --with-import`) it also holds the two likely re-encodes the import held back (IMG_0001(1) and IMG_0102(1)). Darkroom is on it holds the waiting entries of an unfinished export, whose 21 waiting for a sidecar collapse into one group card ("Show 21"); a group of more than one photo opens on Show, and a photo's longer explanation and facts sit behind its Details button, while its name links to its detail page. Compare opens the pair view at `/exceptions?compare=<pair id>`, and `/review` opens Needs you filtered to possible duplicates. Skip, the offsets, keep both and undo change demo data; `reset` puts it back.

## browser
- A plain demo visit has no VNC address and shows the not-set-up state. `make verify` with `browser` or one of the `browser-*` pages, and the `browser-*` flows, use a synthetic viewer served from the session's own loopback address, labelled as made-up demo data, and answer the page's job list and its Sign in from `frontend/verify/browser-states.mjs`. This checks each state of the page, viewer sizing and full-screen controls without opening Google or a real VNC server.
- The pages show one state each: `browser` closed with a sign-in needed, `browser-opening`, `browser-failed`, `browser-closed` with nothing needed, `browser-waiting` with the viewer open, `browser-loading` with the browser open while Google's page still loads, and `browser-two` with one account's browser open while another account's sign-in opens.
- `browser-refused` is `browser-waiting` for an account whose saved Google password was refused.

## setup-welcome
- The `setup-*` images come from `make verify`'s own walk through the wizard, on two empty servers with `DARKROOM_WIZARD=1` and a made-up sign-in provider (`frontend/verify/setup.mjs`), one per width; `make verify PAGES="setup-welcome"` runs the whole walk.
- The Immich step checks the address with Immich before storing it, so the walk first saves `http://127.0.0.1:9`, where nothing answers (`setup-immich-refused`, the 422 the walk allows in the console), then the made-up Immich that `tools/verify_sign_in.py` starts beside the sign-in provider (`--immich`).
- The control session's demo server has the wizard off, so `goto setup-welcome` there shows Welcome, and Start setup leads only to "Setup isn't open".
- The images carry the servers' loopback ports (the Address field and the callback URL), which change on every run.
