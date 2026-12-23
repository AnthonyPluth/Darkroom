# A saved Google password (awaiting the owner's sign-off)

**Not signed off.** The owner decided on 2026-12-22 that Darkroom may store an account's Google password (docs/DECISIONS.md); the screens and words below are how it was built and still need the owner's approval. The images are `docs/screenshots/account-form*.png`, `people-passwords-*.png` and `browser-refused-*.png`, written by `make verify`.

No token, colour, class or component was added: the form uses `Field`, `input` and the checkbox of the Immich API key ("Remove the saved key"), the table and the card use `Chip` and `text-warn`.

## The account form (People, and the setup wizard's Google accounts step)

A field "Google password" under "Default person", of type password, always empty when the form opens.

| State | Above the field, in the warning colour | Under the field | Checkbox |
| --- | --- | --- | --- |
| None saved | | Optional. Stored encrypted and never shown again. Darkroom types it only into Google's own password prompt for this account. Google may still ask you for a code or a passkey. | |
| Saved | | A password is saved and is never shown again. Type a new one to replace it. Darkroom types it only into Google's own password prompt for this account. Google may still ask you for a code or a passkey. | Remove the saved password |
| Refused | Google didn't accept the saved password, so Darkroom stopped typing it. Type the right one here. | As saved | Remove the saved password |
| Can't be read | Darkroom can't read the saved password any more. Type it here again. | As saved | Remove the saved password |

- While the email is changed and a password is saved, the form also says "Changing the email removes the saved password."
- The checkbox can't be used while a new password is typed. Nothing changes until Save.
- A saved password goes back to "None saved" by itself when the member who saved it last may no longer sign in to Darkroom. Nothing says who saved it or why it went. While that member has only been away for more than 30 days it still shows as saved, though Darkroom does not use it until they sign in again.
- Every password saved before Darkroom recorded who saved it goes back to "None saved" once, at that upgrade (migration 0098). Nothing on screen says why.
- "Refused" is also what shows after three attempts in a row whose outcome Darkroom never learnt (a crash or a restart in the middle of a sign-in).

## People

The Session column shows a second chip only when someone has to act: "Password not accepted" (refused) or "Save password again" (can't be read). A saved password that works shows nothing.

## Remote browser

A waiting account whose saved password was refused gets one more line in its card, in the warning colour: "Google didn't accept the saved password. Save the right one with Edit on the People page." (the last two words link to `/people`). It is not shown for a wrong account.

## Setup, step 5

The text's last sentence changes from "Darkroom never sees the password; you type it into Google yourself." to "You type the password into Google yourself, or save it here and Darkroom types it when Google asks."

## Phone and desktop

The form is the same at both widths. In the People table the second chip sits beside the first and wraps under it when there is no room.
