# Faster Photo Moves Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A camera move runs as fast as Immich and the disk allow, and no page stalls while one runs.

**Architecture:** The transfer engine keeps its one thread and its per-photo state machine, but carries a photo through every state in one pass and works the queue on a time budget. The progress page stops listing photos: the server sends counts and a grouped summary of failures. Counts come from one grouped query.

**Tech Stack:** Python 3.15, SQLAlchemy, `unittest`; Svelte 5, Vitest; `make check`, `make test-pg`, `make verify`.

**Spec:** `docs/superpowers/specs/2026-12-02-faster-moves-design.md`

## Global Constraints

- Promise 2 is unchanged: a record is committed before the Immich call it guards; "trashed" is recorded only after Immich confirms; every existing check before a trash call still runs for every photo; one `transfer_item_trashed` event per photo.
- Every existing test in `tests/test_transfer_engine.py`, `tests/test_transfer_skips.py` and `tests/test_transfer_camera_move.py` passes without its assertions being weakened. A test that pinned "one state per run" is rewritten to pin the same safety property across one pass, with a `Removes-Test:` trailer only if a test truly goes.
- No comments or docstrings in code. Time through `darkroom/dates.py`. Routes typed in `darkroom/server/contract.py`; after a route or contract change run `make api-contract` and `make feature-map`.
- No new colour or token. The only design change is the progress page losing its photo grid (owner's decision of 2026-12-02), recorded in `docs/DECISIONS.md` and `docs/design/web/09-transfer.md`.
- Log counts and fixed texts only.

## Review Focus

- A crash between any two states of one photo inside a single pass: the next run finishes or refuses it, never a second copy, never zero copies. (Task 4)
- The budget running out mid-photo: the photo is left in a committed state and picked up next run. (Task 4)
- Immich unreachable mid-pass: the run stops at once, as today, and does not spin through the queue for the whole budget. (Task 4)
- A move with thousands of refused photos sharing a few reasons, and one with thousands of distinct reasons: the failure summary stays bounded. (Task 2)
- Two active transfers: neither starves the other of the budget. (Task 4)
- A 10,000-photo camera: finding ends and every photo is planned once. (Task 5)
- A server restart mid-move: the move carries on without anyone opening the page. (Task 4)

---

### Task 1: Counts from one grouped query

**Files:**
- Modify: `darkroom/domain/transfer_view.py` (`counts_of`, `summary_of`, `listing`)
- Test: `tests/test_transfer_start.py`

**Interfaces:**
- Produces: `counts_for(opened: Session, transfer_ids: Sequence[int]) -> dict[int, dict[str, int]]`, each value with the keys of `contract.TransferCounts` (`planned`, `verified`, `trash_requested`, `trashed`, `refused`, `held`, `total`); a transfer with no items maps to all zeros. `summary_of(opened, transfer, counts)` takes the counts instead of loading rows.

- [ ] **Step 1:** Write `test_counts_come_from_the_database_and_match_the_rows`: seed one transfer with items in every state, two non-terminal ones with a reason; assert `counts_for` equals the dict the old `counts_of(rows)` gave. Add `test_the_recent_list_runs_a_fixed_number_of_queries` counting statements with a SQLAlchemy `before_cursor_execute` listener for 1 and for 20 transfers and asserting the two counts are equal.
- [ ] **Step 2:** Run `poetry run python -m unittest tests.test_transfer_start`; expect both to fail.
- [ ] **Step 3:** Implement `counts_for` as one `SELECT transfer_id, state, count(*), sum(case when reason is not null and state not in TERMINAL then 1 else 0 end) ... GROUP BY transfer_id, state`; `listing` and `detail` use it; `listing` loads recipients in one query.
- [ ] **Step 4:** Run the module; expect pass. Run it under `make test-pg` scope for this module.
- [ ] **Step 5:** Commit `perf: count a move's photos in the database`.

### Task 2: The progress reply carries no photos

**Files:**
- Modify: `darkroom/domain/transfer_view.py` (`detail`), `darkroom/server/contract.py` (`TransferDetail`, new `TransferFailure`; remove `TransferItemView` if nothing else uses it), `darkroom/domain/demo.py` if it builds the detail
- Generated: `docs/openapi.json`, `frontend/src/lib/api-types.ts`, `docs/feature-map.json`
- Test: `tests/test_transfer_start.py`

**Interfaces:**
- Produces: `TransferDetail = {"transfer": TransferSummary, "failures": list[TransferFailure]}` with `TransferFailure = {"reason": str, "count": int, "waiting": bool}`: one entry per distinct reason among refused photos (`waiting` false) and among non-terminal photos with a reason (`waiting` true), most photos first, at most `MOST_REASONS = 20` entries; the rest are folded into a last entry whose reason is `OTHER_REASONS = "other reasons"`.

- [ ] **Step 1:** Tests: `test_the_detail_lists_no_photos_and_groups_failures_by_reason` (3 refused with reason A, 1 with B, 2 waiting with C → three entries in that order, no `items` key); `test_more_than_twenty_reasons_are_folded_into_one_line` (25 distinct reasons → 21 entries, the last `OTHER_REASONS` with count 5); `test_the_detail_of_six_thousand_photos_runs_a_fixed_number_of_queries`.
- [ ] **Step 2:** Run; expect fail.
- [ ] **Step 3:** Implement with one `GROUP BY reason, state in TERMINAL` query; update the contract types; `make api-contract && make feature-map`.
- [ ] **Step 4:** Run `tests.test_transfer_start`, `tests.test_every_route` and the contract checks; expect pass.
- [ ] **Step 5:** Commit `perf: a move's progress reply carries counts and grouped failures, not photos`.

### Task 3: The progress page without the photo grid

**Files:**
- Modify: `frontend/src/components/MoveProgress.svelte`, `frontend/src/lib/transfer.ts` (remove `itemLabel`, `ItemLabel`; add `failureLine`), `frontend/src/lib/transfer.test.ts`, the component's test, `frontend/verify/flows/` where a flow reads the grid, `docs/design/web/09-transfer.md`, `docs/DECISIONS.md`
- Generated: `docs/screenshots/transfer-*-{440,1280}.png` via `make verify`

**Interfaces:**
- Consumes: `TransferDetail` from Task 2.
- Produces: `failureLine(failure: TransferFailure): string` → `"<n> photos failed: <reason>"` or, when `waiting`, `"<n> photos waiting: <reason>"`, with `photoCount` for the number.

- [ ] **Step 1:** Vitest: `failureLine` for 1 and many, waiting and failed; component test that no `img` is rendered, the progress bar and `TRASH_NOTE` are, a failures list appears only when there are failures, and polling stops when the transfer is finished.
- [ ] **Step 2:** `make frontend-test`; expect fail.
- [ ] **Step 3:** Remove the "Each photo" section; render `failures` as a plain list under `FAILED_STAYS` in the Progress card. Nothing else on the page changes.
- [ ] **Step 4:** `make frontend-check`; then `make verify`; look at the progress page at 440 and 1280 and confirm the other Transfer images are byte-identical (`git status docs/screenshots`).
- [ ] **Step 5:** Record the decision (the owner's words of 2026-12-02: "you don't need to show any in the UI during the find/move process") in `docs/DECISIONS.md` and update the design row. Commit `feat: the move progress page shows counts only`.

### Task 4: One pass per photo, on a time budget

**Files:**
- Modify: `darkroom/domain/transfer_engine.py` (`Engine.advance`, `run_transfer`, `run_all`), `darkroom/server/jobs.py` (`TRANSFER_TICK_SECONDS`, `tick_transfers`)
- Test: `tests/test_transfer_engine.py`

**Interfaces:**
- Produces: `Engine.carry(item_id: int) -> str`: calls the existing single-step `advance` until the state stops changing or is in `TERMINAL`, at most 3 times, and returns the last state. `run_transfer(..., budget: float, clock: Callable[[], float])` replaces `limit`: it takes due items in the same order as today and carries each while `clock() < deadline`, always carrying at least one. `run_all(..., budget: float = RUN_BUDGET_SECONDS, clock=time.monotonic)` splits what is left of the budget evenly over the transfers not yet run, as `transfer_camera_move.run_all` does. Constants: `RUN_BUDGET_SECONDS = 30.0`; `jobs.TRANSFER_TICK_SECONDS = 5.0`. `transfer_library.invalidate_library` is called once per `run_transfer` that trashed anything, for each of the two people, instead of once per photo.

- [ ] **Step 1:** Tests in `JobTests`: `test_one_run_takes_a_photo_from_planned_to_trashed`; `test_one_run_moves_more_than_five_photos_when_the_budget_allows` (12 photos, a clock that never reaches the deadline → 12 trashed); `test_a_spent_budget_stops_after_the_photo_in_hand_and_the_next_run_carries_on` (a clock past the deadline after the first photo → exactly 1 trashed, the rest `planned`, a second run finishes them); `test_two_transfers_share_the_budget` (a clock that advances 10 s per photo, budget 30 → each transfer trashes at least one); `test_immich_unreachable_stops_the_run_at_once` (a reader that raises `immich.Unavailable` → one note, no further photo tried); `test_the_camera_list_cache_is_dropped_once_per_run` (count `invalidations` for 5 photos → 2). `test_a_restarted_server_carries_on_an_unfinished_move` (plan 6 photos, carry 2, then dispose the engine, open a new database engine and session on the same file and a new `run_all` → all 6 trashed, each uploaded once). In `CrashTests`, extend `test_a_crash_at_every_database_step_...` so the crash points cover every `move` of a full single pass, and the resuming run is one `run_all`.
- [ ] **Step 2:** Run `poetry run python -m unittest tests.test_transfer_engine`; expect the new ones to fail.
- [ ] **Step 3:** Implement. `advance` keeps its body; `carry` loops over it. A photo parked or noted (state unchanged) ends its `carry`. The `Unavailable` branch still breaks the loop.
- [ ] **Step 4:** Fix tests that drove three runs to reach `trashed` (the `Reaching` helpers): where a test needs to stop at `verified` or `trash_requested`, it calls `engine.advance` directly; no assertion about what is checked before a trash is changed. Run `tests.test_transfer_engine tests.test_transfer_skips tests.test_transfer_camera_move`; expect pass. Run the same three under PostgreSQL (`make test-pg` with the module names).
- [ ] **Step 5:** Commit `perf: carry each photo through a move in one pass and work the queue on a time budget`.

### Task 5: Finding photos a page at a time

**Files:**
- Modify: `darkroom/domain/transfer_engine.py` (`plan`), `darkroom/domain/transfer_camera_move.py` (`CHUNK`), `darkroom/providers/immich.py` only if a bulk read is added
- Test: `tests/test_transfer_camera_move.py`, `tests/test_transfer_start.py`

**Interfaces:**
- Consumes: `ManagedReader.custody_all` if it returns, for a list of ids, what `get_asset` returns per id with the same custody refusals; otherwise `plan` keeps `get_asset`.

- [ ] **Step 1:** Read `ManagedReader.custody_all` and `get_asset`. Write down in the commit message whether one bulk call gives kind, visibility, sha1 and live video id with the same owner check. If it does not, skip to Step 4 with `CHUNK` only.
- [ ] **Step 2:** Test `test_planning_a_page_makes_a_fixed_number_of_immich_calls` (fake Immich request counter for 25 and for 100 photos), and one negative per refusal `plan` makes today (not the person's, hidden, a video, a Live Photo whose video is not hidden) through the bulk path.
- [ ] **Step 3:** Implement the bulk read in `plan`.
- [ ] **Step 3a:** Test `test_a_camera_of_ten_thousand_photos_is_listed_in_full` in `tests/test_transfer_camera_move.py`: a fake camera of 10,000 ids, `run_all` driven until the move leaves `resolving` → state `done`, `found == 10000`, one `TransferItem` per id; and the same after a restart at page 3 (new session).
- [ ] **Step 4:** Raise `CHUNK` to the id page's size so a page is one transaction; keep `TICK_BUDGET_SECONDS`. Run the two test modules on SQLite and PostgreSQL.
- [ ] **Step 5:** Commit `perf: plan a camera's photos a page at a time`.

### Task 6: Measure, then decide on grouped writes

**Files:**
- Create: `tests/test_transfer_cost.py`

- [ ] **Step 1:** Test `test_a_photos_move_costs_no_more_database_round_trips_than_recorded`: move one single photo and one Live Photo through a full pass against the fake Immich, counting commits and `pg_advisory_xact_lock` statements (PostgreSQL) with an engine event listener; assert they are at or under the numbers measured now, as constants in the test. This pins the cost so it cannot creep.
- [ ] **Step 2:** Time 200 photos through `run_all` against the fake on PostgreSQL before and after Tasks 4 and 5; put photos per minute and commits per photo in the pull request.
- [ ] **Step 3:** If commits per photo are still a visible share of the time, list which writes can share a transaction without crossing an Immich call, and bring that list to the owner before changing the state machine. Grouping writes across photos is a follow-up pull request with its own crash tests, not part of this one.
- [ ] **Step 4:** Commit `test: pin the database cost of moving a photo`.

### Task 7: Check and hand over

- [ ] `make check`, `make test-pg`, `make verify`.
- [ ] Update the pull request description with what changed, the measurements and the Verification block (`fleet-verify-change`).
- [ ] Comment `@codex review` on the draft.
