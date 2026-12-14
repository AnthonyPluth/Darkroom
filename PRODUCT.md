# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

The primary user is the owner: the parent who runs the household's photo system on a home server. They open Darkroom mostly on their phone, in short visits, to answer two questions: is everything moving, and if not, what is stuck and what does it need from me. (Confirmed by the owner, 2026-12-14.)

Other family members can sign in (the spec's `parents` and `family` groups). What they need from the app is not confirmed.

## Product Purpose

Darkroom keeps each family member's photos in two places: their Immich library at home and Google Photos off site. Photos from the iPhones arrive in Immich and Darkroom carries them to Google Photos through an old Pixel. Photos that exist only in Google Photos arrive through Google Takeout and Darkroom carries them to Immich.

Darkroom is a coordinator, not a library and not a backup. It holds a photo only for as long as it takes to deliver it. (Owner's decisions of 2026-11-09 and 2026-12-14.)

Success: every photo is in both places, and when one is not, the app says which, why, and what would unblock it, without the owner having to dig.

## Positioning

It runs unattended on hardware the family already owns, and it will not guess with someone's photos: when it cannot be sure, it stops and asks.

## Operating Context

- One container on the home server, beside Immich. Syncthing carries files to the Pixels. A browser worker runs Google Takeout and needs a person only for a Google sign-in.
- Long-running work: imports of tens of thousands of photos, moves between people, per-person backfills.
- Thousands of photos can be waiting for a choice at once.
- An AI assistant can be connected to read status and logs, and, once the owner turns it on, to act for them.

## Capabilities and Constraints

- Screens today: Status, Exceptions and a per-photo detail, Exports, Imports, People, Move photos, Immich check, Remote browser, Logs, Settings, sign-in, and a first-run setup wizard.
- Every Exceptions choice is a decision about someone's photos. The owner decided there is no bulk Leave out.
- No screen ships without the owner's sign-off on its design (promise 6 in `AGENTS.md`).
- The app's terms are kept: Exceptions, Needs you, On it, Leave out, Check again, Pixel, export, import.
- Problems the owner named with the app as it is (2026-12-14): it is hard to see what is stuck and why; it is too dense and wordy; it looks plain or dated; it is poor on the phone.
- The app stays dark (the owner's choice of 2026-12-14 for the redesign).

## Brand Commitments

- The name Darkroom.
- The mark the owner chose, "Negative": a cream film frame with sprocket holes, a dark window, an amber sun and mountain (`docs/design/brand/`).
- Plain words. The app says what happened and what to do next, with a count.

## Evidence on Hand

- The signed-off boards in `docs/design/web/`, the Exceptions proposal in `docs/design/proposals/exceptions/`, and the screenshots in `docs/screenshots/`.
- Demo data (`make verify`, the demo server) with realistic people, exports, Pixels and exceptions.
- No testimonials, user numbers or public claims exist. None are to be invented.

## Product Principles

1. Lead with what is stuck and why, then what it needs.
2. The phone is the first screen, not the fallback.
3. Fewer words. A count and a reason beat a paragraph.
4. Never guess with a photo. A choice that affects photos is the person's, and the app shows what it will do before it does it.
5. Waiting is shown as waiting. A page that is loading or a job that is running says so.

## Accessibility & Inclusion

No standard has been set. Open decision.
