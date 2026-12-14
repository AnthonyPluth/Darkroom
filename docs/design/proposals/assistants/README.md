# Assistants: the Settings section and the approval page (awaiting sign-off)

**Status: awaiting the owner's sign-off (#795, #799, and the switch added in #807).** These are new screens built against the existing Settings design language and the sign-in pages' style; nothing here is signed off. The images in `images/` are `make verify`'s own, from the `settings` and `assistant-consent` flows on the demo data, at phone (440) and desktop (1280) width.

| Screen | Phone | Desktop |
| --- | --- | --- |
| Settings, Assistants section, Let assistants run jobs off | `images/settings-assistants-phone.png` | `images/settings-assistants-desktop.png` |
| Settings, Assistants section, Let assistants run jobs on | `images/settings-assistants-on-phone.png` | `images/settings-assistants-on-desktop.png` |
| Disconnect confirm | `images/disconnect-confirm-phone.png` | `images/disconnect-confirm-desktop.png` |
| Approval page (`/oauth/authorize`), switch off | `images/approval-page-phone.png` | `images/approval-page-desktop.png` |
| Approval page (`/oauth/authorize`), switch on | `images/approval-page-switch-on-phone.png` | `images/approval-page-switch-on-desktop.png` |

What each shows and why is in `docs/DECISIONS.md` ("A read-only diagnostics connector for AI assistants", 2026-12-13, and "Assistants can start jobs, behind a Settings switch", 2026-12-14).
