# The assistant connector decides for groups of photos, and runs jobs

## Intent

About 4,000 photos sit on the Exceptions page, each waiting for a choice. Deciding them one at a time in the app is not workable, and the owner does not want to relay between the app and an assistant. The connector at `/mcp` is read only today (#799). This change lets a connected assistant apply one Exceptions choice to a group of photos, after the owner has seen what the group is and agreed in chat, and lets it start the jobs a person can already start from the app.

## Goals

- The owner turns this on once, in Settings. It is off by default.
- The assistant can see the photos waiting for a choice as groups: by person, kind of exception and reason, with the choices Darkroom offers for each group and how many photos each choice is offered for.
- The assistant asks for a preview of one choice for one group. The preview fixes the exact photos. The owner sees the count, a sample and the choice in chat and says yes or no.
- Applying a preview records, for each photo, the same decision a click on the Exceptions page records, through the same code and the same checks.
- Each decision records that it came through an assistant connection, which connection, and for which person.
- The assistant can start the jobs a signed-in person can start from the app.

## Non-goals

- Leave out of Immich, in any form, for one photo or many (the owner's decision of 2026-12-13 and 2026-12-14).
- Taking a photo off the Pixels (`off-pixels`). It stops a photo reaching Google Photos, so it is treated like Leave out. This is my call; the owner can overturn it.
- Choices that need an answer per photo: setting a capture time, picking a companion for a Live Photo.
- Undoing a Leave out.
- Anything that deletes, and any setting. The cleanup and third-copy jobs cannot be started from the connector.
- Group decisions in the web app itself.
- New standing rules. #804 covers those.

## Anti-goals

- A decision applied to a photo that was not in the preview the owner saw.
- A decision applied after the switch was turned off, the connection was disconnected, or its person can no longer sign in.
- An assistant's decision that cannot be told apart from the owner's own click afterwards.
- A photo decided through the connector that the same person could not have decided in the app.
- A long apply that holds the database write lock and stalls the app.

## Constraints

- Promise 2: nothing here deletes. A test lists the choices the connector can apply and fails if Leave out, `off-pixels` or an undo is among them.
- Promise 6: the Settings switch, and any place the app shows that a decision came through an assistant, need the owner's sign-off on the design before they merge.
- No new environment variable. The switch is a Settings value.
- Darkroom cannot see the chat, so it cannot check that the owner said yes. What it can hold: the switch, the binding of an apply to a stored preview, and the tool annotations that make claude.ai ask before a tool that changes something runs. The docs say this plainly.
- The connector keeps its rules from #799: no file paths, keys, secrets or email addresses in a reply; access ends when the person's does.

## Approaches

1. **Preview, then apply a stored batch (chosen).** `preview` writes a short-lived batch row holding the exact photo ids, the choice and who asked. `apply` takes only the batch id. Photos that changed since the preview are skipped and counted. The owner agrees to a fixed set, and work that finishes in the background between preview and apply does not void the batch.
2. **Stateless: apply repeats the filter with a digest of the previewed set.** No new table, but any photo leaving the group between preview and apply refuses the whole apply. With thousands of photos and jobs running, that would happen most of the time.
3. **One tool call per photo.** No binding and thousands of approvals. This is the problem being solved.
4. **More standing rules instead.** Right for choices that are always the same (#804). It does not help where the owner wants to look at a group first.

## Design

### Connections approved before this change

The owner's decision of 2026-12-14: connections can read and write. A connection approved before this change can act as soon as the Settings switch is on, with no second approval. The approval page and Settings → Assistants no longer say the assistant cannot change anything: they say what it can do once the switch is on and what it never can (Leave out, deleting, settings). That wording is a design change and needs sign-off. The grant's scope is renamed or widened so the token no longer claims to be read only; how is left to the builder.

### The switch

- A Settings value, off by default, shown in Settings → Assistants: one switch that lets assistants run jobs and decide for groups of photos. The exact label and sentence are part of the design sign-off.
- While it is off, every tool below answers with an error saying it is turned off and where to turn it on. The tools are always listed, so a connected assistant can tell the owner the feature exists.
- Turning it off takes effect on the next call. A batch previewed while it was on cannot be applied while it is off.

### Tools

| Tool | Changes something | What it does |
| --- | --- | --- |
| `exception_groups` | No | Photos in Needs you, grouped by person, kind and reason. For each group: the count, the oldest and newest waiting time, and each choice Darkroom offers with how many of the group's photos it is offered for. Takes an optional person. |
| `preview_decision` | Stores a preview only | Takes a person, kind, reason and choice (and a Google account for the source-account choice). Answers with a batch id, when it expires, the count, a sample of up to 20 photos (file name, taken date, source, how long it has waited), the choice in plain words, and how many photos in the group the choice is not offered for and so are left out of the batch. |
| `apply_decision` | Yes | Takes a batch id. Applies the choice to each photo in the batch that still qualifies. Answers with counts: applied, skipped because the photo changed, failed with the reason. Calling it again for the same batch answers with the same result and applies nothing twice. |
| `batch` | No | The state and result of a batch by id, so an assistant that lost the reply can read it. |
| `run_job` | Yes | Starts one job by name, from the list of jobs a person can start in the app. Answers with what the app's own button answers. |

`preview_decision` is listed as read only: it changes no photo, job or setting. `apply_decision` and `run_job` are listed as not read only and not destructive, so claude.ai asks before each call.

### Which choices

The choices the Exceptions page offers that need no answer per photo: Check again, Send as is, the safe name, Split, Send the half alone, Accept the parts, New Live Photo, New copy, Send to Immich, Source account, Retry Pixels, Send alone. Whether a choice is offered for a photo is decided by the code that decides it for the page (`backfill_actions` and what it calls), not by a second list. The connector's own list only narrows that one.

### Batches

- A batch holds: who asked (the connection and its person), the filter, the choice, the photo ids, when it was made, when it expires (30 minutes), and its state (previewed, applying, applied, expired) with the result counts.
- A batch is at most 1,000 photos. A larger group is previewed in several batches, each agreed on its own. `preview_decision` says how many photos remain in the group beyond the batch.
- A batch can be applied only by the connection that previewed it.
- Expired and applied batches are kept 14 days for the record, then removed by the cleanup that already removes old rows.

### Applying

- Each photo is decided through the same domain function the page's route calls, as the connection's person. If that function refuses (the photo was resolved, its reason changed, the choice is no longer offered, a job is working on it), the photo is skipped and counted with the reason.
- The write lock is taken for a small group of photos at a time, not for the whole batch, so the app stays responsive. If the apply is interrupted, the batch stays in `applying` and a second `apply_decision` carries on with the photos not yet decided.
- Choices that start work (a send, a retry) hand that work to the person's backfill batch the way Run all now does (#801), instead of running each photo on its own.
- A decision row records the connection and batch it came from. The app keeps showing who the decision was made for; showing "through an assistant" on the photo's timeline waits for a signed-off design and is not in the first pull request.

### Who may decide what

- In the app today, any signed-in person can decide any person's exception; the person is recorded, not used as a filter. The connector follows the app: it can list and decide for every person's photos. (My call, to match the app. A stricter rule would belong in the app first.)
- "The connection's person" below means the person matched from the email the connection was approved with, as `review.person_of_session` does. It is who the decision is recorded for. The tools' person argument is a different thing: whose photos the group holds.
- A connection that matches no person (sign-in off, demo, an email with no person) cannot preview or apply. It gets an error saying why.

### Kinds of exception

- Choices apply to backfill exceptions only. They are the only kind whose choices need no answer per photo.
- `exception_groups` lists holds and possible duplicates too, with their counts and Check again as the only choice. Their own choices (skip, keep both, the time choices) stay in the app.
- Check again writes no decision row; it queues a run request. The connection and batch are recorded on the run request as well.

### Live Photo choices

Split, Accept the parts, New Live Photo and Send the half alone also decide a photo's partners. The preview adds each photo's partners to the batch and counts them in what the owner sees. At apply, a photo whose partners are not all in the batch is skipped and counted, so nothing outside the preview is decided.

### Jobs

The owner's decision of 2026-12-14: any scheduled job that deletes no files. That is Run all now and Check exports now, which the app has buttons for, The Immich check, the reconcile and the Pixel tend were taken off the list (2026-12-14 and 2026-12-15), because they remove files or wake the reconcile; Run all now does not hand the backfill to the batch for the same reason. A test holds the list, and fails if a job that deletes files is added to it. Cleanup and third copies are never on it.

### Failure paths

| Case | The assistant sees |
| --- | --- |
| Switch off | An error naming the switch and where it is |
| Unknown or expired batch, or another connection's | An error saying to preview again |
| No photo in the group takes the choice | An empty preview with the reason, and no batch |
| Database busy | An error saying nothing was applied, or how many were, and that calling again carries on |
| Some photos refused | Counts by reason in the result, not an error |

### Records and docs

- The kept log gets a line for each preview and apply (connection, person, choice, counts), so the Logs page and the `logs` tool show them.
- `SECURITY.md`, `AGENTS.md` (the connector is no longer read only; what it can never do), `docs/DECISIONS.md` and the connector's own instructions text are updated. The owner's words are paraphrased, never quoted.
- `.github/agent-review/invariants.md` is not edited without the owner's go-ahead for this change.

### Checks

- Each tool refuses with the switch off.
- A batch applies only the stored ids: a photo that joins the group after the preview is not decided.
- A photo that changed after the preview is skipped.
- A second apply decides nothing again.
- An expired batch, another connection's batch, and a disconnected or signed-out person's batch are refused.
- The list of choices excludes Leave out, `off-pixels` and undo.
- A decision made through the connector equals the decision the route makes for the same photo, apart from the recorded origin.
- `run_job`'s list matches the app's routes and excludes cleanup and third copies.
- Replies carry no file path, key or email address.

## Left to the builder

- Table and column names, the migration, and whether the origin is a column on the decision rows or a linking table.
- The group size per write-lock hold, measured so a 1,000-photo apply does not stall a page.
- The exact tool descriptions and error sentences.
- Splitting into pull requests. Suggested: (1) the switch, `run_job` and the Settings design for sign-off; (2) groups, preview and apply.
