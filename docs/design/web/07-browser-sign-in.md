# Remote browser: opening Google's sign-in, and no empty display

Signed off by the owner, AnthonyPluth, on 2026-12-22 (#867). A text spec of the states as built, shown by `make verify` in `docs/screenshots/browser*-phone.png` and `browser*-desktop.png`. It changes the Remote browser page (`07-browser-desktop.dc.html`, `07-browser-phone.dc.html`) only where it says so; the shell, the viewer with its Full screen and Open in new tab buttons, and the cards of waiting accounts (`07-browser-several-waiting.md`) stay as they are. It uses the existing tokens, chip, buttons and cards, and the panel of the "not set up" state.

**Changed since, and signed off by the owner, AnthonyPluth, on 2026-12-22 (#872).** What the first sign-off covered showed the viewer only once Google's page waited for a person. Three things now differ, and each is marked "(since)" below: the viewer shows from the moment the browser is open, the account it opens for has its Opening card above the viewer until its page waits, and a page Darkroom doesn't recognise is handed to the person after about 10 seconds. They use no new words, colours or controls.

**Where Sign in goes.** Sign in on People and in the setup wizard, and "Open remote browser" on Status for a sign-in or a wrong account, open the Remote browser page for that account, and the page opens Google's sign-in by itself. So does the link of the two alerts. No button, label or place changes on those pages.

**The panel.** The viewer is there only while a browser job is running or waiting for a person. Otherwise the panel holds a bold line and a muted line, centred, at the height of the "not set up" panel. The first of these that applies is shown:

| State | Bold line | Muted line |
| --- | --- | --- |
| A job is waiting for a person | the viewer | |
| (since) A sign-in is opening, its browser is open, whatever page it shows so far, and the worker is heard from | the viewer | |
| Opening, the browser not open yet | Opening Google's sign-in for {email}… | It shows here in a few seconds. After 20 seconds: This is taking longer than usual. The browser may still be finishing something else; the sign-in opens here as soon as it can. |
| Opening, with the browser open or not, but the worker isn't heard from (the chip reads "Worker not responding" or "Worker not seen yet") | The remote browser isn't responding | Darkroom last heard from it {time} ago. (or: Darkroom hasn't heard from it yet.) Google's sign-in for {email} opens here once it's back. If it stays like this, restart Darkroom. |
| Didn't open | Google's sign-in for {email} didn't open | What happened: Darkroom's refusal, or "The browser stopped before the sign-in was done" with the job's reason. Below it, a **Try again** button |
| Another job is running | the viewer | |
| Closed, an account needs a sign-in | The remote browser is closed | Press Sign in above and Google's sign-in opens here. |
| Closed, nothing needed | The remote browser is closed | It opens here when Google needs a sign-in. Nothing needs one now. |

**Sign-in needed cards.** Above the panel, one card for each account that needs a sign-in and has none waiting, opening or just failed: the "Sign-in needed" chip, "Sign in to {email}", "Google signed this account out, so Darkroom can't fetch its exports until you sign in again.", and a **Sign in** button. They also show while another account's window is open. They have the look of the existing sign-in card.

**While another account's window is up.** A second account's opening or failed sign-in is a card above the panel with the same words, and the window stays.

**(since) While the browser is open and Google's page still loads.** The viewer is in the panel, and "Opening Google's sign-in for {email}…" is a card above it for every account that is opening, the one whose browser is open included. No card says whose window is on screen until Darkroom knows it (`07-browser-several-waiting.md`), and none of these accounts has a "Sign-in needed" card. The page keeps looking every 1.5 seconds. When Google's page waits for the person, the account's waiting card takes the Opening card's place: at once for a page known by its words, at the second look a second later for any other page of Google's sign-in, and after about 10 seconds for a page Darkroom doesn't know.

**Notices**, a card above the panel:

- An old link, or a sign-in no longer needed: {email} doesn't need a sign-in. There is nothing to do here.
- The sign-in just finished: {email} is signed in. Darkroom is checking its exports now.
- The link's account was deleted: This link is for a Google account that isn't in Darkroom any more. There is nothing to sign in to.

**The waiting card's words.** "within a minute" becomes "within a few seconds". For a sign-in of an account that already has a schedule, "After Connect finishes, use Create schedule on the Exports page to set up exports." becomes "It then checks this account's exports and carries on with any download that was waiting."; an account with no schedule keeps the old sentence.
