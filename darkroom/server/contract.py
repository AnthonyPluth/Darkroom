from __future__ import annotations

from typing import Literal, NotRequired, TypedDict


class Health(TypedDict):
    ok: bool
    version: str


class Version(TypedDict):
    version: str
    commit: str | None


class Me(TypedDict):
    sub: str
    email: str
    name: str
    groups: list[str]


class AlertView(TypedDict):
    id: int
    kind: str
    subject: str
    message: str
    link: str | None
    opened: float


class AccountState(TypedDict):
    id: int
    email: str
    session_state: str
    session_checked: float | None
    schedule_end: float | None


class PixelSyncthing(TypedDict):
    pixel_id: int
    name: str
    state: Literal["not_syncing", "not_paired", "device_id_invalid", "device_id_shared", "folder_removed", "folder_path_refused", "checking", "held", "waiting", "not_seen",
                   "sending", "connected", "not_connected"]
    copies: int
    files: int
    days: int
    completion: float | None
    last_seen: float | None
    others: list[str]
    checking_since: float | None
    checked_copies: int | None
    copies_to_check: int | None


class SyncthingCard(TypedDict):
    state: Literal["starting", "running", "down", "settings_failed", "version", "key", "share_check_failed"]
    reason: str | None
    since: float | None
    pixels: list[PixelSyncthing]


class PixelState(TypedDict):
    id: int
    name: str
    google_account_id: int
    last_sync: float | None
    syncthing: PixelSyncthing | None


class PersonStatus(TypedDict):
    id: int
    slug: str
    name: str
    indexed: int
    with_gps: int
    unknown_time: int
    index_skipped: int
    accounts: list[AccountState]
    pixels: list[PixelState]
    last_import: float | None
    unmatched: int | None
    alerts: list[AlertView]


class InProgressTransfer(TypedDict):
    kind: Literal["transfer"]
    id: int
    recipient: str
    moved: int
    failed: int
    total: int


class InProgressFinding(TypedDict):
    kind: Literal["finding"]
    id: int
    recipient: str
    found: int
    reason: str | None


class InProgressImport(TypedDict):
    kind: Literal["import"]
    id: int
    created_at: float | None
    part: int | None
    parts: int
    photos_done: int | None
    photos: int | None
    finishing: FinishingView | None


class InProgressBackfill(TypedDict):
    kind: Literal["backfill"]
    id: int
    name: str
    done: int
    left: int
    exceptions: int


class InProgressHeld(TypedDict):
    kind: Literal["held"]
    released: int


class InProgressDownload(TypedDict):
    kind: Literal["download"]
    id: int
    created_at: float | None
    part: int
    parts: int
    bytes_done: int | None
    bytes: int | None


class Status(TypedDict):
    worker_last_seen: float | None
    people: list[PersonStatus]
    in_progress: list[InProgressTransfer | InProgressFinding | InProgressImport | InProgressBackfill | InProgressHeld | InProgressDownload]
    alerts: list[AlertView]
    syncthing: SyncthingCard


class Ok(TypedDict):
    ok: bool


class DemoSyncthingBody(TypedDict):
    state: Literal["running", "down", "share_check_failed", "pixel_not_connected", "pixel_not_accepted", "pixel_accepted"]


class DemoParityBody(TypedDict):
    state: Literal["disagreements", "stopped", "no_key"]


class DemoTransfersBody(TypedDict):
    state: Literal["seeded", "moves_unreadable"]


class DemoBackfillBody(TypedDict):
    state: Literal["changed", "live", "account"]


class DemoImmichBody(TypedDict):
    person: str
    state: Literal["not_ready", "pausing", "on"]


class PersonView(TypedDict):
    id: int
    name: str
    slug: str
    email: str | None
    immich_user_id: str | None
    immich_library_id: str | None
    has_immich_key: bool
    created: float


class People(TypedDict):
    people: list[PersonView]


class PersonReply(TypedDict):
    person: PersonView


class PersonCreateBody(TypedDict):
    name: str
    slug: NotRequired[str]
    email: NotRequired[str | None]
    immich_user_id: NotRequired[str | None]
    immich_library_id: NotRequired[str | None]
    immich_api_key: NotRequired[str | None]


class PersonPatchBody(TypedDict):
    name: NotRequired[str]
    email: NotRequired[str | None]
    immich_user_id: NotRequired[str | None]
    immich_library_id: NotRequired[str | None]
    immich_api_key: NotRequired[str | None]


class ImmichWaiting(TypedDict):
    code: str | None
    text: str
    exports: list[int]


class ImmichSwitchView(TypedDict):
    state: Literal["not_ready", "pausing", "on", "unknown"]
    since: float | None
    key_saved: bool
    waiting: ImmichWaiting | None
    side_effect: str | None
    given_up: list[int]


class ImmichException(TypedDict):
    reason: str
    text: str
    count: int


class ImmichBackfillView(TypedDict):
    on: bool
    mapped: int
    already_in_immich: int
    left: int
    exceptions: list[ImmichException]
    last_run: float | None


class ImmichPersonView(TypedDict):
    person_id: int
    switch: ImmichSwitchView
    backfill: ImmichBackfillView


class ImmichControls(TypedDict):
    people: list[ImmichPersonView]


class ImmichChanged(TypedDict):
    person: ImmichPersonView
    notes: list[str]


class ManagedBackfillBody(TypedDict):
    on: bool


GooglePasswordState = Literal["none", "saved", "refused", "unreadable"]


class AccountView(TypedDict):
    id: int
    email: str
    default_person_id: int
    session_state: str
    session_checked: float | None
    schedule_created: float | None
    schedule_end: float | None
    renew_from: float | None
    served_people: list[int]
    google_password: GooglePasswordState
    created: float


class Accounts(TypedDict):
    accounts: list[AccountView]


class AccountReply(TypedDict):
    account: AccountView


class AccountCreateBody(TypedDict):
    email: str
    default_person_id: int
    google_password: NotRequired[str]


class AccountPatchBody(TypedDict):
    email: NotRequired[str]
    default_person_id: NotRequired[int]
    google_password: NotRequired[str | None]


class ScheduleCheckedBody(TypedDict):
    found: NotRequired[bool]


class PixelQueue(TypedDict):
    queued: int
    placed: int
    held: int
    not_queueable: dict[str, int]


class PixelView(TypedDict):
    id: int
    name: str
    syncthing_device_id: str | None
    google_account_id: int
    people_ids: list[int]
    last_sync: float | None
    created: float
    queue: NotRequired[PixelQueue]


class Pixels(TypedDict):
    pixels: list[PixelView]
    syncthing: list[PixelSyncthing]


class PixelReply(TypedDict):
    pixel: PixelView


class PixelCreateBody(TypedDict):
    name: str
    google_account_id: int
    syncthing_device_id: NotRequired[str | None]
    people_ids: NotRequired[list[int]]


class PixelPatchBody(TypedDict):
    name: NotRequired[str]
    google_account_id: NotRequired[int]
    syncthing_device_id: NotRequired[str | None]
    people_ids: NotRequired[list[int]]


class PixelPairBody(TypedDict):
    device_id: str
    confirmed: bool


class ReleaseFolderBody(TypedDict):
    confirmed: bool


class OwnDevice(TypedDict):
    device_id: str


class WaitingDevice(TypedDict):
    device_id: str
    name: str


class PairedPixel(TypedDict):
    connected: bool
    folder: Literal["accepted", "not_accepted", "unknown"]
    last_seen: float | None


class WaitingDevices(TypedDict):
    devices: list[WaitingDevice]
    paired: PairedPixel | None


class EventView(TypedDict):
    id: int
    time: float
    type: str
    subject: str
    detail: str | None


class Events(TypedDict):
    events: list[EventView]


class LogLine(TypedDict):
    time: float
    process: str
    event: str
    fields: dict[str, int | float | str | bool]


class Logs(TypedDict):
    lines: list[LogLine]
    older: float | None


class BrowserJobView(TypedDict):
    id: int
    account_id: int
    kind: str
    status: str
    created: float
    started: float | None
    heartbeat: float | None
    finished: float | None
    browser_opened: float | None
    message: str
    needs_check: bool
    checked: str | None
    has_capture: bool
    capture_files: list[str]


class BrowserView(TypedDict):
    vnc_url: str | None
    worker_last_seen: float | None
    on_screen_job: int | None


class BrowserJobs(TypedDict):
    jobs: list[BrowserJobView]


class BrowserJobReply(TypedDict):
    job: BrowserJobView


class SignInReply(TypedDict):
    job: BrowserJobView | None


class WorkerJob(TypedDict):
    id: int
    kind: str
    account: str
    payload: dict[str, object]


class WorkerReply(TypedDict):
    job: WorkerJob | None


class EnqueueBody(TypedDict):
    account_id: int
    kind: str


class ClaimBody(TypedDict):
    worker: NotRequired[str]
    lane: NotRequired[Literal["any", "interactive"]]
    wait: NotRequired[int]


class StartedBody(TypedDict):
    worker: NotRequired[str]


class HeartbeatBody(TypedDict):
    pass


class ProgressBody(TypedDict):
    message: str


class OnScreenBody(TypedDict):
    pass


class OpenedBody(TypedDict):
    folders_ms: int
    start_ms: int


class WaitingBody(TypedDict):
    reason: str
    left_because: NotRequired[str]


class PasswordBody(TypedDict):
    pass


class PasswordReply(TypedDict):
    password: str | None
    saved: float | None


class PasswordOutcomeBody(TypedDict):
    saved: float
    outcome: Literal["accepted", "refused"]


class DoneBody(TypedDict):
    result: NotRequired[dict[str, object]]


class FailedBody(TypedDict):
    message: str
    reason: NotRequired[str]
    failure_dir: NotRequired[str]
    files: NotRequired[list[str]]


class DownloadPlanBody(TypedDict):
    pass


class DownloadPartPlan(TypedDict):
    number: int
    bytes: int | None
    status: str
    filename: str | None
    downloads_used: int
    attempts: int
    max_downloads: int
    max_attempts: int
    sign_in_prompts: int


class DownloadPlan(TypedDict):
    export_id: int
    google_id: str
    person: str
    folder: str
    part_count: int
    parts: list[DownloadPartPlan]


class PartBody(TypedDict):
    event: Literal["space", "attempt", "progress", "done", "failed", "clicked", "prompted"]
    bytes: NotRequired[int]
    filename: NotRequired[str]
    reason: NotRequired[Literal["corrupt", "wrong_size", "not_started", "interrupted", "bad_name", "asked_to_verify"]]
    downloading: NotRequired[int]
    since_click: NotRequired[int]
    since_answer: NotRequired[int]
    clicks: NotRequired[int]
    google_downloads: NotRequired[int | None]


class PartReply(TypedDict):
    allowed: bool
    gave_up: bool
    paused_for_space: bool
    part: DownloadPartPlan


KeptReason = Literal["failed_item", "missing", "not_plain", "empty", "not_a_zip", "damaged", "symlink_entry", "outside", "file_and_folder", "device_entry",
                     "unreadable_entry", "name_too_long", "duplicate_name", "too_many_entries", "too_large", "zip_bomb", "sidecars_too_big", "size_lies",
                     "listing_differs", "bytes_differ"]


ImportFailureCode = Literal["files", "database", "metadata", "placing", "memory", "unexpected"]


class ImportFailure(TypedDict):
    code: ImportFailureCode
    error: str


class ExportPartDetail(TypedDict):
    number: int
    filename: str | None
    bytes: int | None
    progress: int
    downloads_used: int
    attempts: int
    status: str
    ingest_state: str
    entries: int
    entries_done: int
    held: int
    held_waiting_sidecar: int
    held_waiting_export: int
    failed_items: int
    kept_reason: KeptReason | None
    import_failure: ImportFailure | None
    freed: bool
    bytes_freed: int


class ExportPartView(TypedDict):
    number: int
    status: str


class FinishingView(TypedDict):
    phase: str
    done: int | None
    total: int | None


class ExportView(TypedDict):
    id: int
    account_id: int
    kind: str
    created_at: float | None
    ready_at: float | None
    expires_at: float | None
    part_count: int | None
    status: str
    stage: str | None
    parts: list[ExportPartDetail]
    finishing: FinishingView | None
    parts_ingested: int
    held_waiting_sidecar: int
    held_waiting_export: int
    bytes_freed: int
    retry_allowed: bool
    retry_refusal: str | None
    import_retry_allowed: bool
    failed_items: int
    item_retry_allowed: bool


class ExportSchedule(TypedDict):
    account_id: int
    last_export_at: float | None
    next_export_at: float | None


class Exports(TypedDict):
    exports: list[ExportView]
    schedules: list[ExportSchedule]


class ExportReply(TypedDict):
    export: ExportView


class RetryDownloadReply(TypedDict):
    export: ExportView
    retried: bool


class CheckNowReply(TypedDict):
    jobs: list[BrowserJobView]
    skipped: int


class ImportView(TypedDict):
    id: int
    export_id: int
    account_id: int | None
    export_kind: str | None
    export_created_at: float | None
    part_count: int | None
    parts: list[ExportPartView]
    started: float
    finished: float | None
    stage: str | None
    status: str
    added: int
    skipped_t1: int
    skipped_t2: int
    skipped_t3: int
    review: int
    missing_gps: int
    failed: int
    sidecars_unreadable: int | None
    sidecars_repaired: int | None
    unmatched_by_person: dict[str, int]
    not_imported: dict[str, int] | None
    orphan_sidecars: int | None
    unpaired_media: int | None
    error: str | None
    phase: str | None
    phase_done: int | None
    phase_total: int | None


class Imports(TypedDict):
    imports: list[ImportView]


class ImportReply(TypedDict):
    run: ImportView


class ImportTick(TypedDict):
    running: bool
    finished_at: float | None


class ImportQueued(TypedDict):
    export_id: int
    status: str
    stage: str | None
    per_part: bool
    parts_requeued: int
    items_requeued: int
    run_requeued: bool


class ReviewSummary(TypedDict):
    id: int
    status: str
    decision_id: int
    export_id: int
    account_id: int
    tier: int
    reason: str
    decided_at: float
    reversed: bool
    resolved_at: float | None
    undo_until: float | None
    kept_in_immich: bool
    name: str | None
    library_name: str | None
    person_id: int | None
    kept_item_id: int | None
    kept_person_id: int | None
    decided_by_person_id: int | None


class Reviews(TypedDict):
    reviews: list[ReviewSummary]
    pending: int
    before: int


class ReviewSide(TypedDict):
    name: str | None
    path: str | None
    bytes: int | None
    captured_utc: float | None
    captured_local: str | None
    offset_minutes: int | None
    make: str | None
    model: str | None
    width: int | None
    height: int | None
    duration_ms: int | None
    is_video: bool


class LibrarySide(ReviewSide):
    item_id: int
    person_id: int
    source: str


class ExportSide(ReviewSide):
    held: bool


class PersonChoice(TypedDict):
    id: int
    name: str


class ReviewDetail(TypedDict):
    review: ReviewSummary
    library: LibrarySide | None
    export: ExportSide
    phash_distance: int | None
    served_people: list[PersonChoice]
    default_person_id: int | None


class ReviewReply(TypedDict):
    review: ReviewSummary


class HoldFacts(TypedDict, total=False):
    wall_clock: str | None
    file_utc: float | None
    google_utc: float | None
    place_known: bool
    description_length: int | None
    description_unwritable: bool
    kind: str
    link: str
    differs: list[str]
    immich_taken: str | None
    immich_offset: int | None
    intended_taken: str | None
    intended_offset: int | None


class HoldResolution(TypedDict):
    id: int
    receipt_id: int
    hold: Literal["unknown_offset", "no_instant", "unwritable", "not_enriched", "not_settled", "unusable"]
    action: Literal["offset", "use_google", "capture_time", "drop_description", "accept", "record_offset", "recheck", "skip"]
    offset_minutes: int | None
    taken_local: str | None
    state: Literal["recorded", "applied", "undone", "superseded"]
    result: str | None
    decided_by_person_id: int | None
    decided_at: float
    applied_at: float | None
    undone_at: float | None
    can_undo: bool


class HoldView(TypedDict):
    id: int
    source: Literal["import", "kept", "backfill"]
    person_id: int
    export_id: int | None
    name: str | None
    hold: Literal["unknown_offset", "no_instant", "unwritable", "not_enriched", "not_settled", "unusable"]
    reason: str
    facts: HoldFacts | None
    actions: list[str]
    bytes_verified_at: float | None
    updated_at: float
    resolution: HoldResolution | None


class HoldCounts(TypedDict):
    hold: dict[str, int]
    person: dict[str, int]
    source: dict[str, int]


class Holds(TypedDict):
    holds: list[HoldView]
    total: int
    counts: HoldCounts


class HoldResolveBody(TypedDict):
    action: Literal["offset", "use_google", "capture_time", "drop_description", "accept", "record_offset", "recheck", "skip"]
    offset_minutes: NotRequired[int]
    taken_local: NotRequired[str]


class HoldReply(TypedDict):
    resolution: HoldResolution


ExceptionKind = Literal["hold", "review", "backfill", "pixel", "part_entry"]
ExceptionSource = Literal["import", "kept", "backfill", "pixel"]


class ExceptionNext(TypedDict):
    step: str
    sentence: str
    due_at: float | None


class ExceptionRun(TypedDict):
    id: int
    kind: Literal["hold", "backfill"]
    item_id: int
    state: Literal["queued", "running", "done", "failed"]
    asked_by: int | None
    asked_at: float
    started_at: float | None
    finished_at: float | None
    step: str | None
    outcome: Literal["done", "unchanged", "failed", "nothing"] | None
    result: str | None


class ExceptionRunReply(TypedDict):
    run: ExceptionRun


class ExceptionRunAllReply(TypedDict):
    ids: list[int]


class ExceptionRow(TypedDict):
    kind: ExceptionKind
    id: int | None
    type: str
    state: Literal["needs_you", "on_it"]
    person_id: int | None
    source: ExceptionSource
    export_id: int | None
    name: str | None
    since: float
    wrong: str
    next: ExceptionNext | None
    retried: bool
    actions: list[str]
    last_run: ExceptionRun | None
    count: int
    ids: list[int]


class ExceptionCounts(TypedDict):
    state: dict[str, int]
    type: dict[str, int]
    person: dict[str, int]
    source: dict[str, int]


class Exceptions(TypedDict):
    state: Literal["needs_you", "on_it"]
    rows: list[ExceptionRow]
    counts: ExceptionCounts
    total: int
    grouped: bool
    page: int
    page_size: int


class ExceptionStep(TypedDict):
    last_step: str | None
    outcome: Literal["done", "unchanged", "failed", "not_reached"] | None
    tries: int | None
    last_try_at: float | None
    next_try_at: float | None
    tick_started_at: float | None
    step_started_at: float | None


class ExceptionEvent(TypedDict):
    id: int
    time: float
    type: str
    detail: str | None


class ExceptionDecision(HoldResolution):
    made_by: Literal["person", "darkroom", "unknown"]


class ExceptionReceipt(TypedDict):
    id: int
    state: Literal["prepared", "outcome_unknown", "returned", "bytes_verified", "metadata_verified", "committed"]
    upload_outcome: Literal["created", "duplicate"] | None
    send_attempts: int
    send_lease_until: float | None
    bytes_verified_at: float | None
    metadata_verified_at: float | None
    committed_at: float | None
    updated_at: float


class EnrichmentGap(TypedDict):
    differs: list[str]
    recorded_at: float
    filled_at: float | None


class ExceptionReads(TypedDict):
    done: int
    of: int


class ExceptionHold(TypedDict):
    hold: Literal["unknown_offset", "no_instant", "unwritable", "not_enriched", "not_settled", "unusable", "declined"]
    facts: HoldFacts | None
    receipt: ExceptionReceipt
    decisions: list[ExceptionDecision]
    enrichment_gap: EnrichmentGap | None
    reads: ExceptionReads | None


class ExceptionBackfillDecision(TypedDict):
    id: int
    action: Literal["leave_out", "send_as_is", "capture_time", "safe_name", "companion", "split", "half_alone", "accept_parts", "new_live", "send_new", "send_to_immich",
                    "source_account", "off_pixels", "retry_pixels", "send_alone"]
    prior_reason: str
    decided_by: int | None
    decided_at: float
    undone_at: float | None
    undone_by: int | None
    sha1: str | None
    prior_sha1: str | None
    offset_minutes: int | None
    taken_local: str | None
    upload_name: str | None
    companion_id: int | None
    companion: str | None
    account_id: int | None
    account: str | None


class ExceptionCompanion(TypedDict):
    id: int
    name: str


class ExceptionAccount(TypedDict):
    id: int
    email: str


class ExceptionBackfill(TypedDict):
    outcome: Literal["mapped", "exception", "covered", "declined", "owner_declined"]
    reason: str | None
    checked_at: float
    listed: bool
    decisions: list[ExceptionBackfillDecision]
    companions: list[ExceptionCompanion]
    accounts: list[ExceptionAccount]


class ExceptionDetail(TypedDict):
    kind: ExceptionKind
    id: int
    type: str
    state: Literal["needs_you", "on_it", "finished"]
    person_id: int | None
    source: ExceptionSource
    export_id: int | None
    name: str | None
    since: float
    wrong: str
    next: ExceptionNext | None
    retried: bool
    actions: list[str]
    last_run: ExceptionRun | None
    runs: list[ExceptionRun]
    hold: NotRequired[ExceptionHold]
    backfill: NotRequired[ExceptionBackfill]
    step: ExceptionStep
    events: list[ExceptionEvent]


class ExceptionDecided(TypedDict):
    exception: ExceptionDetail


class ExceptionSent(TypedDict):
    exception: ExceptionDetail
    run: ExceptionRun


class ExceptionCompanionBody(TypedDict):
    companion_id: int


class ExceptionAccountBody(TypedDict):
    account_id: int


class ExceptionCaptureTimeBody(TypedDict):
    offset_minutes: int
    taken_local: str


class TransferRecipient(TypedDict):
    id: int
    name: str


class TransferCamera(TypedDict):
    id: str
    label: str
    count: int
    samples: list[str]
    first: str
    last: str
    approximate: bool
    estimate: bool


class TransferHiddenCamera(TypedDict):
    id: str
    label: str
    count: int


class TransferHidden(TypedDict):
    hidden: bool


class TransferCameras(TypedDict):
    ready: bool
    code: Literal["no_person", "no_key", "no_immich"] | None
    reason: str | None
    cameras: list[TransferCamera]
    hidden: list[TransferHiddenCamera]
    recipients: list[TransferRecipient]


class TransferCameraSummary(TypedDict):
    id: str
    label: str
    count: int
    first: str
    last: str
    approximate: bool
    estimate: bool


class TransferPhoto(TypedDict):
    id: str
    name: str
    taken: str


class TransferPhotos(TypedDict):
    camera: TransferCameraSummary
    photos: list[TransferPhoto]
    total: int
    recipients: list[TransferRecipient]


class TransferStartBody(TypedDict):
    recipient: int
    photos: list[str]


class TransferCounts(TypedDict):
    planned: int
    verified: int
    trash_requested: int
    trashed: int
    refused: int
    held: int
    total: int


class TransferSummary(TypedDict):
    id: int
    recipient: str
    state: Literal["active", "finished"]
    started: float
    counts: TransferCounts


class TransferStarted(TypedDict):
    transfer: TransferSummary | None
    planned: int
    reopened: int
    refused: int
    skipped: int


class TransferCameraMoveBody(TypedDict):
    recipient: int
    since: str
    until: str


class TransferCameraMoveView(TypedDict):
    id: int
    state: Literal["resolving", "done", "failed"]
    found: int
    reason: str | None
    code: Literal["not_admin"] | None
    transfer: TransferSummary | None


class TransferCameraMoveItem(TypedDict):
    id: int
    state: Literal["resolving", "failed"]
    found: int
    reason: str | None
    recipient: str
    transfer: int | None


class TransferCameraMoves(TypedDict):
    moves: list[TransferCameraMoveItem]


class TransferList(TypedDict):
    transfers: list[TransferSummary]


class TransferFailure(TypedDict):
    reason: str
    count: int
    waiting: bool


class TransferDetail(TypedDict):
    transfer: TransferSummary
    failures: list[TransferFailure]


class ResolveBody(TypedDict):
    action: Literal["keep_both"]


class DecisionView(TypedDict):
    id: int
    export_id: int
    account_id: int
    name: str | None
    path: str | None
    person_id: int | None
    tier: int
    reason: str
    decided_by: str
    decided_at: float
    reversed_at: float | None
    matched_item_id: int | None
    takeout_item_id: int | None
    review_status: str | None


class Decisions(TypedDict):
    decisions: list[DecisionView]
    total: int
    page: int
    page_size: int


class DecisionReply(TypedDict):
    decision: DecisionView


class MediaView(LibrarySide):
    id: int
    export_id: int | None
    lat: float | None
    lon: float | None


class MediaList(TypedDict):
    media: list[MediaView]
    total: int
    page: int
    page_size: int


class MediaReply(TypedDict):
    media: MediaView


class ReassignBody(TypedDict):
    person_id: int


SwitchableAlert = Literal["syncthing_down", "syncthing_settings_failed", "syncthing_version", "share_check_failed", "pixel_held"]


class SwitchSetting(TypedDict):
    on: bool
    default: bool


class NumberSetting(TypedDict):
    value: int
    default: int
    least: int
    most: int | None


class AlertSetting(TypedDict):
    kind: SwitchableAlert
    title: str
    on: bool


class SettingsView(TypedDict):
    import_stall_minutes: NumberSetting
    pixel_folder_cap_gb: NumberSetting
    alerts: list[AlertSetting]
    assistants_act: SwitchSetting


class SettingsBody(TypedDict):
    import_stall_minutes: NotRequired[int]
    pixel_folder_cap_gb: NotRequired[int]
    alerts_off: NotRequired[list[SwitchableAlert]]
    assistants_act: NotRequired[bool]


class SetupSetting(TypedDict):
    variable: str
    source: Literal["environment", "stored", "default"]
    set: bool
    value: str | None


class SetupProposal(TypedDict):
    oidc_issuer: str
    oidc_client_id: str
    has_client_secret: bool
    oidc_allowed_groups: list[str]
    oidc_allowed_emails: list[str]


class SetupState(TypedDict):
    settings: list[SetupSetting]
    redirect_uri: str | None
    proposal: SetupProposal | None
    phase: Literal["before_test", "after_test"]
    tested_email: str | None


class SetupAddressBody(TypedDict):
    public_url: str


class SetupImmichBody(TypedDict):
    immich_url: str


class SetupAlertsBody(TypedDict):
    resend_api_key: NotRequired[str]
    alert_email_from: str
    alert_email_to: str


class SetupSignInBody(TypedDict):
    oidc_issuer: str
    oidc_client_id: str
    oidc_client_secret: NotRequired[str]
    oidc_allowed_groups: list[str]
    oidc_allowed_emails: list[str]


class SetupTestStart(TypedDict):
    location: str


class ParityLink(TypedDict):
    path: str
    label: str


class ParityLine(TypedDict):
    code: str
    text: str
    count: int
    link: ParityLink | None


class ParitySection(TypedDict):
    group: str
    title: str
    count: int
    lines: list[ParityLine]


ParityCode = Literal["no_person", "no_key", "refused"]


class ParityReport(TypedDict):
    ready: bool
    code: ParityCode | None
    reason: str | None
    receipts: int
    versions: int
    compounds: int
    backfill_on: bool
    imports_state: str
    checked: int
    at_parity: int
    limit: int
    capped: bool
    stopped: bool
    mismatch_total: int
    mismatches: list[ParityLine]
    exception_total: int
    sections: list[ParitySection]
    checked_at: float | None


class RetentionReason(TypedDict):
    reason: Literal["import_not_finished", "receipt_not_committed", "keeper_not_managed", "held_for_review", "metadata_not_in_immich", "release_pending", "held_copy_needed"]
    count: int


class RetentionExport(TypedDict):
    id: int
    created_at: float | None
    reasons: list[RetentionReason]


class Retention(TypedDict):
    totals: list[RetentionReason]
    exports: list[RetentionExport]


class AssistantConnection(TypedDict):
    id: int
    client: str | None
    who: str
    created: float
    last_used: float | None


class Assistants(TypedDict):
    url: str | None
    reason: str | None
    connections: list[AssistantConnection]
